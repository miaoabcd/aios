"""Durable, request-bound collaboration graphs for supervised local work."""

import hashlib
import json
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.mongodb import MongoDBSaver
from langgraph.graph import END, START, StateGraph
from pydantic import Field, TypeAdapter
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError
from typing_extensions import TypedDict

from core.agent_registry import Registry, WorkerBlocked
from core.cancellation import TaskCancelled, monitor_cancellation
from core.documents import (
    Document,
    document,
    is_document,
    is_string_list,
    string_field,
)
from core.emergency import action_window, private_state_dir
from core.locks import locked
from core.model_manager import ModelManager
from core.team_policy import (
    ROLE_GUIDES,
    ROUTES,
    Management,
    Mode,
    PolicyModel,
    Role,
    TeamRequest,
    digest,
)
from core.tool_receipts import audited, observations
from tools.linux_runtime import isolated_command
from workers.mcp import StdioTool
from workers.team_turn import run_turn
from workflows.plans import RequestContext
from workflows.scheduling import Lease, QueueSpec
from workflows.team_store import MessageType, ProjectStore, Workspaces
from workflows.verification import RecoveryError


class WorkerMessage(PolicyModel):
    recipient: Role
    type: MessageType
    content: str = Field(min_length=1, max_length=6000, pattern=r"\S")


class Answer(PolicyModel):
    messages: list[WorkerMessage] = Field(default_factory=list, max_length=8)
    text: str = Field(min_length=1, max_length=24000, pattern=r"\S")
    verdict: Literal["pass", "revise", "information"] = "information"
    files: dict[str, str] = Field(default_factory=dict, max_length=32)


class Arbitration(PolicyModel):
    summary: str = Field(min_length=1, max_length=6000)
    disagreements: list[str] = Field(max_length=16)


class StepState(TypedDict):
    revision: str
    round: int
    status: str
    last: list[str]
    evidence: list[str]


class Collaboration:
    def __init__(
        self,
        db: Database[Document],
        ctx: RequestContext,
        policy: Management,
        timeout: float = 120,
    ):
        ctx.validate_paths()
        if ctx.artifact_root is None:
            raise ValueError("Missing artifact root")
        self.db: Database[Document] = db
        self.ctx: RequestContext = ctx
        self.policy: Management = policy
        self.timeout: float = timeout
        self.scope: Document = {
            "_id": ctx.run_id,
            "principal_id": ctx.principal_id,
            "project_id": ctx.project_id,
            "request_id": ctx.request_id,
            "kind": "team",
        }
        admitted = db.workflow_runs.find_one(
            self.scope, {"policy_snapshot": 1, "policy_hash": 1}
        )
        if admitted and "policy_snapshot" in admitted:
            pinned = Management.model_validate(admitted["policy_snapshot"])
            if pinned.fingerprint() != admitted["policy_hash"]:
                raise RecoveryError("Stored policy snapshot mismatch")
            self.policy = policy = pinned
        self.store: ProjectStore = ProjectStore(db, ctx)
        self.registry: Registry = Registry(db, policy, ctx.worker_path)
        self.manager: ModelManager = ModelManager(db, policy)
        self.ws: Workspaces = Workspaces(
            ctx.artifact_root.resolve() / "teams" / ctx.run_id
        )
        self.heartbeat: threading.Lock = threading.Lock()

    @action_window()
    def intent(self, req: TeamRequest) -> None:
        source = {
            **self.scope,
            "input": req.model_dump(mode="json"),
            "binding": self.ctx.model_dump(mode="json"),
        }
        try:
            _ = self.db.team_requests.update_one(
                source, {"$setOnInsert": {"status": "received"}}, upsert=True
            )
        except DuplicateKeyError:
            raise ValueError("Request already binds different instructions") from None

    def waiting(self, reason: str) -> Document:
        if not self.db.team_requests.update_one(
            {**self.scope, "status": {"$ne": "cancelled"}}, {"$set": {"status": reason}}
        ).matched_count:
            return self.status()
        return {
            "run_id": self.ctx.run_id,
            "request_id": self.ctx.request_id,
            "status": reason,
        }

    def assignments(
        self, req: TeamRequest, mode: Mode, tools: Mapping[str, StdioTool]
    ) -> dict[str, str]:
        primary: Role = (
            "operator"
            if req.task_kind() in ("browser", "desktop")
            else (
                "engineer"
                if req.task_kind() in ("small_change", "development", "bug")
                else "researcher"
            )
        )
        roles: list[Role]
        if req.single_role and mode != "single":
            raise ValueError("single_role requires single mode")
        if mode == "single":
            primary = req.single_role or (
                next(iter(req.assignments)) if len(req.assignments) == 1 else primary
            )
            if (primary == "operator") != bool(req.resources):
                raise ValueError(
                    "Operator and scoped GUI resources must be assigned together"
                )
            roles = [primary]
        elif mode in ("parallel", "debate"):
            roles = ["researcher", "reviewer"]
        elif mode == "review_repair":
            roles = ["engineer", "reviewer", "qa"]
        else:
            roles = [
                "architect",
                "operator" if primary == "operator" else "engineer",
                "reviewer",
                "qa",
            ]
        if mode == "pipeline" and ("pm" in req.assignments or "pm" in req.models):
            roles.insert(0, "pm")
        if (set(req.assignments) | set(req.models) | set(req.account_reads)) - set(
            roles
        ):
            raise ValueError("Override outside the selected workflow")
        candidates: dict[Role, list[str]] = {}
        for role in roles:
            names = (
                [req.assignments[role]]
                if role in req.assignments
                else sorted(self.policy.agents)
            )
            candidates[role] = [
                name
                for name in names
                if self.registry.eligible(
                    name, role, req.data_class, req.models.get(role)
                )
                and min(self.registry.available(self.policy.agents[name])) > 0
                and (
                    role != "operator"
                    or all(
                        self.registry.resource_verified(name, key, tools[key])
                        for key in req.resources
                    )
                )
            ]

        def assign(index: int, chosen: dict[str, str]) -> dict[str, str] | None:
            if index == len(roles):
                return chosen
            role = roles[index]
            for name in candidates[role]:
                if role == "reviewer" and name in (
                    chosen.get("engineer"),
                    chosen.get("researcher"),
                    chosen.get("operator"),
                ):
                    continue
                if (
                    mode == "debate"
                    and role == "reviewer"
                    and {
                        self.policy.agents[name].engine,
                        self.policy.agents[chosen["researcher"]].engine,
                    }
                    != {"codex", "claude"}
                ):
                    continue
                result = assign(index + 1, {**chosen, role: name})
                if result is not None:
                    return result
            return None

        chosen = assign(0, {})
        if chosen is None:
            raise WorkerBlocked("No eligible independent worker assignment")
        return chosen

    @action_window()
    def submit(self, req: TeamRequest, tools: Mapping[str, StdioTool]) -> Document:
        mode = req.mode or ROUTES[req.task_kind()]
        if req.rounds > self.policy.max_rounds:
            raise ValueError("Requested rounds exceed policy")
        if req.resources and (
            req.task_kind() not in ("browser", "desktop")
            or set(req.resources) - set(tools)
        ):
            raise ValueError(
                "GUI resources must be explicitly registered for this project"
            )
        if req.task_kind() in ("browser", "desktop") and (
            not req.resources
            or mode not in ("single", "pipeline")
            or any(not r.startswith(req.task_kind() + ":") for r in req.resources)
        ):
            raise ValueError("An operator needs a matching, scoped GUI resource")
        binding = self.ctx.model_dump(mode="json")
        immutable = {
            "team_request": req.model_dump(mode="json"),
            "queue_binding": binding,
            "mode": mode,
        }
        old = self.db.workflow_runs.find_one(self.scope)
        if old:
            if any(old[k] != v for k, v in immutable.items()):
                raise ValueError("Request already has a different plan")
            return self.status()
        try:
            roles = self.assignments(req, mode, tools)
        except WorkerBlocked:
            if not self.db.team_requests.find_one(self.scope):
                self.intent(req)
            return self.waiting("waiting_worker")
        if "engineer" in roles:
            _ = self.ctx.regression_test()
        row = {
            **self.scope,
            **immutable,
            "policy_hash": self.policy.fingerprint(),
            "policy_version": self.policy.version,
            "policy_snapshot": self.policy.model_dump(mode="json"),
            "team_roles": roles,
            "memory": self.store.memory(),
            "queue_spec": QueueSpec(resources=req.resources).model_dump(mode="json"),
            "queue": {"state": "queued", "created": time.time()},
        }
        with locked(private_state_dir() / "team-admission.lock"):
            if self.db.team_requests.find_one(
                {**self.scope, "status": "cancelled"}, {"_id": 1}
            ):
                return self.status()
            try:
                _ = self.db.workflow_runs.insert_one(row)
            except DuplicateKeyError:
                if not self.db.workflow_runs.find_one({**self.scope, **immutable}):
                    raise ValueError("Conflicting request") from None
        return self.status()

    def cancel_pending(self) -> bool:
        with locked(private_state_dir() / "team-admission.lock"):
            if self.db.workflow_runs.find_one(self.scope, {"_id": 1}):
                return False
            return bool(
                self.db.team_requests.update_one(
                    self.scope, {"$set": {"status": "cancelled"}}
                ).matched_count
            )

    def record(self) -> Document:
        row = self.db.workflow_runs.find_one(self.scope)
        if not row or row.get("queue_binding") != self.ctx.model_dump(mode="json"):
            raise ValueError("No task for this request")
        return row

    def status(self) -> Document:
        if not self.db.workflow_runs.find_one(self.scope, {"_id": 1}):
            pending = self.db.team_requests.find_one(
                {**self.scope, "binding": self.ctx.model_dump(mode="json")}
            )
            if pending:
                return {
                    "run_id": self.ctx.run_id,
                    "request_id": self.ctx.request_id,
                    "status": pending["status"],
                }
        row = self.record()
        queue = document(row["queue"])
        return {
            "request_id": self.ctx.request_id,
            "run_id": self.ctx.run_id,
            "mode": row["mode"],
            "status": queue.get("outcome")
            if queue["state"] == "done"
            else queue["state"],
            "assignments": row["team_roles"],
        }

    def proof(self, stage: str) -> Document:
        ident = self.ctx.run_id + "/" + stage
        e = self.db.executions.find_one(
            {
                "_id": ident,
                "run_id": self.ctx.run_id,
                "request_id": self.ctx.request_id,
                "project_id": self.ctx.project_id,
                "principal_id": self.ctx.principal_id,
                "stage": stage,
                "state": "finished",
            }
        )
        if not e:
            raise RecoveryError("Unconfirmed worker execution")
        evidence = document(e["evidence"])
        identity = {
            "run_id": self.ctx.run_id,
            "request_id": self.ctx.request_id,
            "task_id": stage,
            "execution_id": ident,
            "policy_version": self.policy.version,
        }
        hashes = document(evidence["hashes"])
        if not hashes or any(evidence.get(k) != v for k, v in identity.items()):
            raise RecoveryError("Worker proof differs from its execution binding")
        for name, sha in hashes.items():
            path = self.ws.root / name
            if (
                path.resolve() != path
                or not path.is_relative_to(self.ws.root)
                or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != sha
            ):
                raise RecoveryError("Artifact verification failed")
        return evidence

    def result(self) -> Document:
        state = self.status()
        if state["status"] != "completed":
            return state
        row = self.record()
        report = document(row["report"])
        refs = report["evidence"]
        if not is_string_list(refs) or not refs:
            raise RecoveryError("Missing worker proof")
        proofs = [self.proof(s) for s in refs]
        test = report.get("controller_test")
        if is_document(test):
            path = self.ws.root / string_field(test, "log")
            if (
                path.resolve() != path
                or not path.is_relative_to(self.ws.root)
                or not path.is_file()
                or test.get("passed") is not True
                or hashlib.sha256(path.read_bytes()).hexdigest() != test.get("sha256")
            ):
                raise RecoveryError("Single-worker test receipt failed verification")
        return {
            **state,
            "worker_results": proofs,
            "controller_test": test,
            "summary": report.get("summary"),
            "disagreements": report.get("disagreements", []),
            "policy_version": row["policy_version"],
        }

    def _check(self, lease: Lease, boundary: bool = False) -> None:
        with self.heartbeat:
            lease.check(boundary=boundary)
            if self.db.workflow_runs.find_one(
                {**self.scope, "decision": "cancel_requested"}, {"_id": 1}
            ):
                raise TaskCancelled()

    def verify_sources(self, revision: str, stage: str) -> Document:
        tree = self.ws.integration_tree(revision)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            runner = Path(__file__).with_name("_run_regression.py").resolve()
            cmd = isolated_command(home, cwd="/work") + [
                "--ro-bind",
                str(tree),
                "/work",
                "--ro-bind",
                str(runner),
                "/check.py",
                "--",
                "/usr/bin/python3",
                "-I",
                "-B",
                "/check.py",
                str(self.ctx.test_file),
                "/home/desktop/result",
            ]
            proc = subprocess.run(
                cmd, capture_output=True, timeout=self.timeout, check=False
            )
            log = self.ws.root / (stage + ".test.log")
            _ = log.write_bytes(proc.stdout + proc.stderr)
            receipt = home / "result"
            valid = receipt.is_file() and receipt.read_text() == str(proc.returncode)
            if not valid:
                raise RecoveryError("Verifier did not produce a receipt")
            return {
                "passed": proc.returncode == 0,
                "exit_code": proc.returncode,
                "log": log.name,
                "output_tail": (proc.stdout + proc.stderr)[-6000:].decode(
                    errors="replace"
                ),
                "sha256": hashlib.sha256(log.read_bytes()).hexdigest(),
            }

    def turn(
        self,
        lease: Lease,
        row: Document,
        req: TeamRequest,
        role: Role,
        stage: str,
        rev: str,
        inputs: list[str],
        servers: Mapping[str, StdioTool],
    ) -> Document:
        ident = self.ctx.run_id + "/" + stage
        if self.db.executions.find_one({"_id": ident, "state": "finished"}):
            saved = self.proof(stage)
            ids = saved["message_ids"]
            if is_string_list(ids):
                self.store.ack(role, ids)
            return saved
        name = string_field(document(row["team_roles"]), role)
        handoffs: list[Document] = []
        for upstream in inputs:
            evidence = self.proof(upstream)
            handoff: Document = {
                "stage": upstream,
                "revision": evidence["revision"],
                "verdict": evidence["verdict"],
                "artifacts": evidence["hashes"],
            }
            upstream_test = evidence.get("controller_test")
            if is_document(upstream_test):
                handoff["test"] = upstream_test
            patch = upstream + ".patch"
            if patch in document(evidence["hashes"]):
                handoff["patch"] = (self.ws.root / patch).read_text()[:24000]
            handoffs.append(handoff)
            _ = self.store.send(
                string_field(evidence, "role"),
                role,
                "handoff",
                string_field(evidence, "text"),
                stage + ":" + upstream,
                (upstream,),
            )
        notes = self.store.inbox(role)
        ids = [string_field(n, "_id") for n in notes]
        sources = self.ws.snapshot(rev, self.ctx)
        material: Document = {
            "objective": req.objective,
            "role": role,
            "stage": stage,
            "role_guide": ROLE_GUIDES[role],
            "verified_inputs": handoffs,
            "assigned_roles": list(document(row["team_roles"])),
            "memory": row["memory"],
            "inputs": [
                {"from": n["sender"], "type": n["type"], "content": n["content"]}
                for n in notes
            ],
            "files": sources,
            "editable_files": list(map(str, self.ctx.source_files))
            if role == "engineer"
            else [],
            "acceptance": "Return one JSON object with text, verdict (pass/revise/information), and files (replacement text keyed by editable filename). Review and QA require pass or revise. Cite evidence and preserve disagreements. Optionally send messages to assigned roles using messages: [{recipient,type,content}].",
        }
        if accounts := req.account_reads.get(role):
            from core.accounts import Accounts
            from workflows.publishing import Publishing

            handler = Publishing(Accounts(self.db, self.ctx, self.policy))
            material["account_observations"] = {
                account: handler.read(account, role)
                for account in dict.fromkeys(accounts)
            }
        if role == "qa" and self.ctx.test_file is not None:
            material["controller_test"] = self.verify_sources(rev, stage)
        from tools.team_skills import ROOT

        skills = [self.policy.agents[name].engine + "-worker"]
        if role == "operator":
            skills.extend(
                "browser-use" if resource.startswith("browser:") else "computer-use"
                for resource in req.resources
            )
        material["skills"] = {
            skill: (ROOT / "skills" / skill / "SKILL.md").read_text()
            for skill in skills
        }
        prompt = json.dumps(material, ensure_ascii=False)
        audits = (
            {key: self.ws.root / (stage + "-" + key + ".jsonl") for key in servers}
            if role == "operator"
            else {}
        )
        agent_tools = {key: audited(servers[key], path) for key, path in audits.items()}
        with self.registry.allocate(
            name, role, req.data_class, req.models.get(role)
        ) as agent:
            self._check(lease, True)
            try:
                _ = self.db.executions.insert_one(
                    {
                        "_id": ident,
                        "run_id": self.ctx.run_id,
                        "principal_id": self.ctx.principal_id,
                        "project_id": self.ctx.project_id,
                        "request_id": self.ctx.request_id,
                        "stage": stage,
                        "state": "started",
                        **lease.stage_fields(),
                    }
                )
            except DuplicateKeyError:
                raise RecoveryError(
                    "Stage already started; reconcile the worker"
                ) from None
            work = self.ws.clone(stage, rev)
            with monitor_cancellation(lambda: self._check(lease)):
                reply = run_turn(
                    agent,
                    prompt,
                    work,
                    self.ws.root / "logs",
                    self.ctx.worker_path,
                    self.timeout,
                    req.models.get(role),
                    agent_tools,
                )
            if reply.status not in ("completed", "review_received") or not reply.text:
                raise RecoveryError("Worker produced no successful turn")
            answer = Answer.model_validate_json(reply.text)
            if any(
                msg.recipient not in document(row["team_roles"])
                for msg in answer.messages
            ):
                raise ValueError("Message recipient is outside the admitted team")
            if (
                role in ("reviewer", "qa")
                and row["mode"] not in ("debate", "parallel")
                and answer.verdict == "information"
            ):
                raise ValueError("Review requires an explicit decision")
            if answer.files and role != "engineer":
                raise ValueError("This role cannot change files")
            if self.ws.git(work, "status", "--porcelain"):
                raise RecoveryError(
                    "Unexpected change outside structured worker response"
                )
            new_rev, patch = (
                self.ws.freeze(
                    stage, work, answer.files, set(map(str, self.ctx.source_files))
                )
                if answer.files
                else (rev, "")
            )
            text_path = self.ws.root / (stage + ".json")
            _ = text_path.write_text(answer.model_dump_json())
            proof_files = [reply.output.stdout_path, text_path]
            observed = {key: observations(path, key) for key, path in audits.items()}
            proof_files.extend(audits.values())
            if patch:
                patch_path = self.ws.root / (stage + ".patch")
                _ = patch_path.write_text(patch)
                proof_files.append(patch_path)
            test = material.get("controller_test")
            if is_document(test):
                proof_files.append(self.ws.root / string_field(test, "log"))
            evidence: Document = {
                "request_id": self.ctx.request_id,
                "run_id": self.ctx.run_id,
                "execution_id": ident,
                "task_id": stage,
                "role": role,
                "worker_id": name,
                "engine": agent.engine,
                "attempt": 1,
                "policy_version": self.policy.version,
                "status": "verified",
                "text": answer.text,
                "verdict": answer.verdict,
                "revision": new_rev,
                "input_sha256": digest(material),
                "message_ids": ids,
                "outgoing": [msg.model_dump() for msg in answer.messages],
                "gui_observations": observed,
                "controller_test": test,
                "hashes": {
                    str(p.relative_to(self.ws.root)): hashlib.sha256(
                        p.read_bytes()
                    ).hexdigest()
                    for p in proof_files
                },
            }
            self._check(lease)
            if not self.db.executions.update_one(
                {"_id": ident, "state": "started", **lease.stage_filter()},
                {"$set": {"state": "finished", "evidence": evidence}},
            ).matched_count:
                raise RecoveryError("Lost stage lease")
            self.store.ack(role, ids)
            return evidence

    def execute(self, lease: Lease, servers: Mapping[str, StdioTool]) -> str:
        stopped = threading.Event()
        failures: list[RecoveryError] = []

        def renew() -> None:
            while not stopped.wait(max(0.25, lease.ttl / 4)):
                try:
                    with self.heartbeat:
                        lease.check()
                except RecoveryError as exc:
                    failures.append(exc)
                    return

        thread = threading.Thread(target=renew, daemon=True)
        thread.start()
        try:
            result = self._execute(lease, servers)
            if failures:
                raise failures[0]
            return result
        finally:
            stopped.set()
            thread.join()

    def _execute(self, lease: Lease, servers: Mapping[str, StdioTool]) -> str:
        row = self.record()
        if row["policy_hash"] != self.policy.fingerprint():
            raise WorkerBlocked("Active run requires its admitted policy version")
        req = TeamRequest.model_validate(row["team_request"])
        mode = req.mode or ROUTES[req.task_kind()]
        rev = self.ws.initialize(self.ctx)
        graph: StateGraph[StepState, None, StepState, StepState] = StateGraph(StepState)

        def deliver(item: Document) -> None:
            stage = string_field(item, "task_id")
            for index, message in enumerate(
                TypeAdapter(list[WorkerMessage]).validate_python(
                    item.get("outgoing", [])
                )
            ):
                _ = self.store.send(
                    string_field(item, "role"),
                    message.recipient,
                    message.type,
                    message.content,
                    f"{stage}/message/{index}",
                    (stage,),
                )

        def perform(role: Role, stage: str, s: StepState) -> StepState:
            item = self.turn(
                lease, row, req, role, stage, s["revision"], s["last"], servers
            )
            deliver(item)
            return {
                **s,
                "last": [stage],
                "evidence": [*s["evidence"], stage],
                "revision": string_field(item, "revision"),
            }

        def pair(s: StepState) -> StepState:
            roles: tuple[Role, Role] = ("researcher", "reviewer")
            names = [r + "-" + str(s["round"]) for r in roles]
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [
                    pool.submit(
                        self.turn,
                        lease,
                        row,
                        req,
                        r,
                        name,
                        s["revision"],
                        s["last"],
                        servers,
                    )
                    for r, name in zip(roles, names, strict=True)
                ]
                verified = [job.result() for job in jobs]
            for item in verified:
                deliver(item)
            return {
                **s,
                "round": s["round"] + 1,
                "last": names,
                "evidence": [*s["evidence"], *names],
            }

        def build_node(role: Role):
            def node(s: StepState) -> StepState:
                return perform(role, role + "-" + str(s["round"]), s)

            return node

        def decisions(s: StepState) -> Literal["pass", "repair", "stop"]:
            info = self.proof(s["last"][0])
            test = info["controller_test"]
            if info["verdict"] == "pass" and (
                test is None or document(test)["passed"] is True
            ):
                return "pass"
            return (
                "repair"
                if mode == "review_repair" and s["round"] < req.rounds
                else "stop"
            )

        def repair(s: StepState) -> StepState:
            return {**s, "round": s["round"] + 1}

        def stop(s: StepState) -> StepState:
            return {**s, "status": "changes_required"}

        assignments = document(row["team_roles"])
        if mode in ("debate", "parallel"):
            _ = graph.add_node("pair", pair)
            _ = graph.add_edge(START, "pair")
            if mode == "debate":

                def repeat(s: StepState) -> Literal["pair", "finish"]:
                    return "pair" if s["round"] <= req.rounds else "finish"

                _ = graph.add_conditional_edges(
                    "pair", repeat, {"pair": "pair", "finish": END}
                )
            else:
                _ = graph.add_edge("pair", END)
        else:
            ordered: list[Role] = [r for r in ROLE_GUIDES if r in assignments]
            if "operator" in ordered:
                ordered = (
                    [
                        r
                        for r in ("pm", "architect", "operator", "reviewer", "qa")
                        if r in assignments
                    ]
                    if mode == "pipeline"
                    else ["operator"]
                )
            _ = graph.add_edge(START, ordered[0])
            _ = graph.add_node("stop", stop)
            _ = graph.add_edge("stop", END)
            if mode == "review_repair":
                _ = graph.add_node("repair", repair)
                _ = graph.add_edge("repair", "engineer")
            for i, role in enumerate(ordered):
                _ = graph.add_node(role, build_node(role))
                next_node = ordered[i + 1] if i + 1 < len(ordered) else END
                if role in ("reviewer", "qa"):
                    targets = {"pass": next_node, "stop": "stop"}
                    if mode == "review_repair":
                        targets["repair"] = "repair"
                    _ = graph.add_conditional_edges(role, decisions, targets)
                else:
                    _ = graph.add_edge(role, next_node)
        initial: StepState = {
            "revision": rev,
            "round": 1,
            "status": "completed",
            "last": [],
            "evidence": [],
        }
        compiled = graph.compile(
            checkpointer=MongoDBSaver(self.db.client, db_name=self.db.name)
        )
        config: RunnableConfig = {
            "configurable": {"thread_id": "team-" + self.ctx.run_id}
        }
        snapshot = compiled.get_state(config)
        values: object = snapshot.values
        if not values or snapshot.next:
            values = compiled.invoke(
                None if values else initial, config, durability="sync"
            )
        state = TypeAdapter(StepState).validate_python(values)
        report: Document = {"evidence": state["evidence"]}
        if mode == "parallel":
            report["summary"] = "\n".join(
                stage + ": " + string_field(self.proof(stage), "text")
                for stage in state["last"]
            )
        if mode == "debate":
            conclusions = [
                string_field(self.proof(stage), "text") for stage in state["evidence"]
            ]
            cached = row.get("arbitration")
            if cached is None:
                decision = self.manager.decide(
                    self.ctx.run_id,
                    req.data_class,
                    {"objective": req.objective, "positions": conclusions},
                    Arbitration,
                )
                if not self.db.workflow_runs.update_one(
                    lease.run_filter(), {"$set": {"arbitration": decision.model_dump()}}
                ).matched_count:
                    raise RecoveryError("Lost arbitration lease")
            else:
                decision = Arbitration.model_validate(cached)
            report.update(
                summary=decision.summary, disagreements=decision.disagreements
            )
            if req.task_kind() == "audit":
                _ = self.store.send(
                    "master",
                    "reviewer",
                    "review",
                    decision.model_dump_json(),
                    "arbitration",
                    tuple(state["last"]),
                )
                review = self.turn(
                    lease,
                    row,
                    req,
                    "reviewer",
                    "final-review",
                    state["revision"],
                    state["last"],
                    servers,
                )
                deliver(review)
                state["evidence"].append("final-review")
                if review["verdict"] != "pass":
                    state["status"] = "changes_required"
        if mode == "single" and "engineer" in assignments:
            test = self.verify_sources(state["revision"], "single")
            report["controller_test"] = test
            if test["passed"] is not True:
                state["status"] = "changes_required"
        self._check(lease)
        if not self.db.workflow_runs.update_one(
            lease.run_filter(), {"$set": {"report": report}}
        ).matched_count:
            raise RecoveryError("Lost publication lease")
        if state["status"] == "completed":
            self.store.progress(state["evidence"])
        return state["status"]
