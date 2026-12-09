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
from typing import Literal, get_args

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.mongodb import MongoDBSaver
from langgraph.graph import END, START, StateGraph
from pydantic import Field, TypeAdapter
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError
from typing_extensions import TypedDict

from core.agent_registry import Registry, WorkerBlocked
from core.attachments import file_sha256
from core.browser_access import WaitingSite, requested_site
from core.cancellation import TaskCancelled, monitor_cancellation
from core.documents import (
    Document,
    document,
    is_document,
    is_string_list,
    string_field,
)
from core.emergency import action_window, private_state_dir
from core.google_drive import DriveProject
from core.identifiers import Objective
from core.locks import locked
from core.model_manager import ModelManager
from core.project_budget import ProjectBudget
from core.project_skills import ProjectSkills, active_skills
from core.project_workers import ProjectWorkers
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
from workers.mcp import StdioTool
from workers.team_turn import run_turn
from workflows.deliverables import Delivery, freeze, output_folders, producing_stage
from workflows.pipeline import frozen_cargo_inputs, read_regular_file, run_regression
from workflows.plans import RequestContext
from workflows.scheduling import Lease, QueueSpec
from workflows.team_store import MessageType, ProjectStore, Workspaces
from workflows.verification import RecoveryError


class WorkerMessage(PolicyModel):
    recipient: Role | Literal["branch_2"]
    type: MessageType
    content: str = Field(min_length=1, max_length=6000, pattern=r"\S")


class Answer(PolicyModel):
    messages: list[WorkerMessage] = Field(default_factory=list, max_length=8)
    text: str = Field(min_length=1, max_length=24000, pattern=r"\S")
    verdict: Literal["pass", "revise", "information"] = "information"
    files: dict[str, str] = Field(default_factory=dict, max_length=32)


class DeliveryAnswer(Answer):
    delivery: Delivery


class Arbitration(PolicyModel):
    summary: str = Field(min_length=1, max_length=6000)
    disagreements: list[str] = Field(max_length=16)


class StudyBranch(PolicyModel):
    objective: Objective
    files: tuple[str, ...] = ()


class StudyDesign(Answer):
    branches: tuple[StudyBranch, ...] = Field(min_length=2, max_length=2)


def parse_worker_answer(raw: str, *, design: bool, delivery: bool = False) -> Answer:
    text = raw.strip()
    opening, _, body = text.partition("\n")
    if opening.rstrip() in {"```json", "```"} and body.endswith("\n```"):
        text = body.removesuffix("\n```")
    schema = StudyDesign if design else DeliveryAnswer if delivery else Answer
    return schema.model_validate_json(text)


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
            self.scope, {"policy_snapshot": 1, "policy_hash": 1, "project_workers": 1}
        )
        if admitted and "policy_snapshot" in admitted:
            pinned = Management.model_validate(admitted["policy_snapshot"])
            if pinned.fingerprint() != admitted["policy_hash"]:
                raise RecoveryError("Stored policy snapshot mismatch")
            self.policy = policy = pinned
        self.budget: ProjectBudget = ProjectBudget(
            db, ctx.project_id, ctx.project, ctx.artifact_root
        )
        self.store: ProjectStore = ProjectStore(db, ctx)
        roster = (
            ProjectWorkers.model_validate({"workers": admitted.get("project_workers")})
            if admitted else ProjectWorkers.load(db, ctx.project_id, ctx.project)
        )
        self.registry: Registry = Registry(db, policy, ctx.worker_path, self.budget, roster)
        self.manager: ModelManager = ModelManager(db, policy, self.budget, principal=ctx.principal_id)
        self.ws: Workspaces = Workspaces(
            ctx.artifact_root.resolve() / "teams" / ctx.run_id
        )
        self.heartbeat: threading.Lock = threading.Lock()

    @action_window()
    def intent(self, req: TeamRequest, *, existing_only: bool = False,
               schedule_workspace: str | None = None) -> TeamRequest:
        source = {**self.scope, "binding": self.ctx.model_dump(mode="json")}
        existing = self.db.team_requests.find_one(source, {"input": 1})
        saved_input = existing["input"] if existing else None
        if existing_only and existing is None:
            # Some earlier team runs persisted only the admitted request.
            run = self.db.workflow_runs.find_one(
                {**self.scope, "kind": "team", "queue_binding": source["binding"]}, {"team_request": 1},
            )
            if run is None or "team_request" not in run:
                raise ValueError("No existing task instructions for this draft approval")
            saved_input = run["team_request"]
        if existing is not None or existing_only:
            saved = TeamRequest.from_record(saved_input)
            if "data_class" not in req.model_fields_set:
                req = req.model_copy(update={"data_class": saved.data_class})
            if req != saved:
                raise ValueError("Request already binds different instructions")
            return saved
        source["input"] = req.model_dump(mode="json")
        self.budget.model_policy().check_data(req.data_class)
        self.budget.reserve(self.ctx.run_id + "/admission")
        received = time.time()
        initial: Document = {"status": "received", "admitted": False, "received_at": received}
        if schedule_workspace is not None:
            initial["planning"] = {"state": "queued", "attempts": 0, "next": received,
                                   "schedule_workspace": schedule_workspace}
        try:
            _ = self.db.team_requests.update_one(source, {"$setOnInsert": initial}, upsert=True)
        except DuplicateKeyError:
            raise ValueError("Request already binds different instructions") from None
        _ = self.db.model_usage.update_many({"run_id": self.ctx.run_id, "scope_checked": True, "principal_id": {"$exists": False}},
                         {"$set": {"principal_id": self.ctx.principal_id, "project_id": self.ctx.project_id}})
        return req

    def waiting(self, reason: str, *, limit: str | None = None) -> Document:
        details: Document = {"status": reason}
        if limit:
            details["limit"] = limit
        if not self.db.team_requests.update_one(
            {**self.scope, "status": {"$ne": "cancelled"}}, {"$set": details}
        ).matched_count:
            return self.status()
        return {
            "run_id": self.ctx.run_id,
            "request_id": self.ctx.request_id,
            **details,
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
        elif mode == "study":
            roles = ["researcher", "architect"]
            if req.resources:
                roles.insert(0, "operator")
            if req.study_role() == "engineer":
                roles.append("engineer")
            roles.extend(["reviewer", "qa"])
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
        slots: list[tuple[str, Role]] = [(r, r) for r in roles]
        if mode == "study":
            slots.insert(roles.index("reviewer"), ("branch_2", req.study_role()))
        candidates: dict[str, list[str]] = {}
        for slot, role in slots:
            names = (
                [req.assignments[role]]
                if role in req.assignments and slot == role
                else sorted(self.policy.agents)
            )
            candidates[slot] = [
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
            if index == len(slots):
                return chosen
            slot, role = slots[index]
            for name in candidates[slot]:
                if slot == "branch_2" and name == chosen[role]:
                    continue
                if role == "reviewer" and name in (
                    chosen.get("engineer"),
                    chosen.get("researcher"),
                    chosen.get("operator"),
                    chosen.get("branch_2"),
                    chosen.get("architect") if mode == "study" else None,
                ):
                    continue
                if (
                    mode == "study"
                    and role == "qa"
                    and name
                    in (
                        chosen[req.study_role()],
                        chosen["branch_2"],
                        chosen["architect"],
                    )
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
                result = assign(index + 1, {**chosen, slot: name})
                if result is not None:
                    return result
            return None

        chosen = assign(0, {})
        if chosen is None:
            raise WorkerBlocked("No eligible independent worker assignment")
        return chosen

    @action_window()
    def submit(self, req: TeamRequest, tools: Mapping[str, StdioTool]) -> Document:
        old = self.db.workflow_runs.find_one(self.scope)
        mode = (
            TypeAdapter(Mode).validate_python(old["mode"])
            if old
            else (
                req.mode
                or ("study" if req.requests_study() else ROUTES[req.task_kind()])
            )
        )
        if req.rounds > self.policy.max_rounds:
            raise ValueError("Requested rounds exceed policy")
        if mode == "study":
            if (
                req.kind == "desktop"
                or (req.kind == "browser" and not req.resources)
                or any(
                    not k.startswith("browser:") or k not in tools
                    for k in req.resources
                )
            ):
                raise ValueError("Study accepts only registered browser resources")
        elif req.resources and (
            req.task_kind() not in ("browser", "desktop")
            or set(req.resources) - set(tools)
        ):
            raise ValueError(
                "GUI resources must be explicitly registered for this project"
            )
        if (
            mode != "study"
            and req.task_kind() in ("browser", "desktop")
            and (
                not req.resources
                or mode not in ("single", "pipeline")
                or any(not r.startswith(req.task_kind() + ":") for r in req.resources)
            )
        ):
            raise ValueError("An operator needs a matching, scoped GUI resource")
        binding = self.ctx.model_dump(mode="json")
        immutable = {
            "team_request": req.model_dump(mode="json"),
            "queue_binding": binding,
            "mode": mode,
        }
        if old:
            if (TeamRequest.from_record(old["team_request"]) != req
                    or old["queue_binding"] != binding or old["mode"] != mode):
                raise ValueError("Request already has a different plan")
            _ = self.db.team_requests.update_one({**self.scope, "admitted": {"$ne": True}}, {"$set": {"admitted": True}})
            return self.status()
        self.budget.model_policy().check_data(req.data_class)
        self.budget.reserve(self.ctx.run_id + "/admission")
        try:
            roles = self.assignments(req, mode, tools)
        except WorkerBlocked:
            if not self.db.team_requests.find_one(self.scope):
                _ = self.intent(req)
            return self.waiting("waiting_worker")
        if "engineer" in roles:
            _ = self.ctx.regression_test()
        drive = DriveProject(self.db, self.ctx.project_id, self.ctx.project).binding()
        row = {
            **({"drive_delivery": {"binding": drive.model_dump(), "state": "pending", "next": 0}} if drive else {}),
            **self.scope,
            **immutable,
            "policy_hash": self.policy.fingerprint(),
            "policy_version": self.policy.version,
            "policy_snapshot": self.policy.model_dump(mode="json"),
            "team_roles": roles,
            "project_workers": self.registry.roster.workers,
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
            _ = self.db.team_requests.update_one(self.scope, {"$set": {"admitted": True}})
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
                    **(
                        {"limit": pending.get("limit")}
                        if pending["status"] == "waiting_budget"
                        else {}
                    ),
                }
        row = self.record()
        queue = document(row["queue"])
        status: Document = {
            "request_id": self.ctx.request_id,
            "run_id": self.ctx.run_id,
            "mode": row["mode"],
            "scheduler": queue["state"],
            "status": queue.get("outcome")
            if queue["state"] == "done"
            else queue["state"],
            "assignments": row["team_roles"],
        }
        if is_document(delivery := row.get("drive_delivery")):
            status["google_drive"] = {k: delivery[k] for k in ("state", "files", "error") if k in delivery}
        if status["status"] == "waiting_site":
            status["site"] = queue["site"]
        if status["status"] == "dependency_failed":
            status["failed_dependency"] = queue["failed_dependency"]
        if status["status"] == "waiting_budget":
            status["limit"] = queue.get("limit")
        if row["mode"] == "study":
            status["stages"] = [
                {"stage": stage["stage"], "state": stage["state"]}
                for stage in self.db.executions.find(
                    {"run_id": self.ctx.run_id}, {"stage": 1, "state": 1}
                ).sort("$natural", 1)
            ]
            if status["status"] == "changes_required":
                stage = string_field(document(row["report"]), "decision_stage")
                proof = self.proof(stage)
                status["feedback"] = {
                    "stage": stage,
                    "text": proof["text"],
                    "test": proof["controller_test"],
                }
        if (is_document(drive_status := status.get("google_drive")) and drive_status["state"] == "pending"
                and queue["state"] == "done" and status["status"] != "completed"):
            drive_status["state"] = "not_delivered"
        return status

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
                or file_sha256(path) != sha
            ):
                raise RecoveryError("Artifact verification failed")
        if "input_artifacts" in evidence:
            filename = stage + ".json"
            if filename not in hashes:
                raise RecoveryError("Missing study response")
            schema = StudyDesign if stage == "design" else DeliveryAnswer if "delivery_kind" in evidence else Answer
            answer = schema.model_validate_json((self.ws.root / filename).read_bytes())
            if evidence["text"] != answer.text or evidence["verdict"] != answer.verdict:
                raise RecoveryError("Study verdict differs from the verified response")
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
                or file_sha256(path) != test.get("sha256")
            ):
                raise RecoveryError("Controller test receipt failed verification")
        result: Document = {
            **state,
            "worker_results": proofs,
            "controller_test": test,
            "summary": report.get("summary"),
            "disagreements": report.get("disagreements", []),
            "policy_version": row["policy_version"],
        }
        if row["mode"] == "study":
            qa = proofs[-1]
            round_id = string_field(qa, "task_id").removeprefix("qa-")
            review = self.proof("reviewer-" + round_id)
            final = self.proof("report-" + round_id)
            report_stage = string_field(final, "task_id")
            approved_hash = string_field(
                document(final["hashes"]), report_stage + ".json"
            )
            checks = [review, qa]
            if resources := TeamRequest.from_record(row["team_request"]).resources:
                browser = self.proof("verify-browser-" + round_id)
                server_names = {key.replace(":", "-") for key in resources}
                if set(document(browser["gui_observations"])) != server_names:
                    raise RecoveryError("Missing study browser verification")
                checks.append(browser)
            if (
                qa["role"] != "qa"
                or review["role"] != "reviewer"
                or final["role"] != "architect"
                or any(
                    p["verdict"] != "pass"
                    or p["revision"] != final["revision"]
                    or document(p["input_artifacts"]).get(report_stage) != approved_hash
                    for p in checks
                )
            ):
                raise RecoveryError("Study deliverable lacks matching review and QA")
            result["summary"] = final["text"]
            if "engineer" in document(row["team_roles"]):
                if not is_document(test) or test != qa["controller_test"]:
                    raise RecoveryError("Study deliverable lacks its integration test")
                revision = string_field(final, "revision")
                baseline = self.ws.snapshot(
                    string_field(self.proof("research"), "revision"), self.ctx
                )
                result["files"] = {
                    path: body
                    for path, body in self.ws.snapshot(revision, self.ctx).items()
                    if body != baseline[path]
                }
        return result

    def _check(self, lease: Lease, boundary: bool = False) -> None:
        with self.heartbeat:
            lease.check(boundary=boundary)
            if self.db.workflow_runs.find_one(
                {**self.scope, "decision": "cancel_requested"}, {"_id": 1}
            ):
                raise TaskCancelled()

    def verify_sources(self, revision: str, stage: str) -> Document:
        tree = self.ws.integration_tree(revision)
        test = self.ctx.test_file
        if test is None:
            raise RecoveryError("No original regression test is bound to the task")
        files = {name: read_regular_file(tree, name) for name in self.ctx.files()}
        pinned = frozen_cargo_inputs(self.ctx.project.resolve(), self.ctx.cargo_inputs, self.ctx.source_files, test)
        with tempfile.TemporaryDirectory(dir=self.ws.root) as tmp:
            output, valid, cases = run_regression(files, test, Path(tmp), self.timeout, pinned, read_only=True)
            log = self.ws.root / (stage + ".test.log")
            raw = output.stdout_path.read_bytes() + output.stderr_path.read_bytes()
            _ = log.write_bytes(raw)
            if not valid:
                raise RecoveryError("Verifier did not produce a valid test receipt")
            result: Document = {
                "passed": output.returncode == 0, "exit_code": output.returncode, "log": log.name,
                "output_tail": raw[-6000:].decode(errors="replace"), "sha256": hashlib.sha256(raw).hexdigest(),
            }
            if cases is not None:
                result.update(cases=cases, target=test.stem, lock_sha256=self.ctx.cargo_inputs["Cargo.lock"])
            return result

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
        *,
        slot: str | None = None,
        branch: StudyBranch | None = None,
    ) -> Document:
        ident = self.ctx.run_id + "/" + stage
        recipient = slot or role
        if self.db.executions.find_one({"_id": ident, "state": "finished"}):
            saved = self.proof(stage)
            ids = saved["message_ids"]
            if is_string_list(ids):
                self.store.ack(recipient, ids)
            return saved
        name = string_field(document(row["team_roles"]), recipient)
        handoffs: list[Document] = []
        input_artifacts: dict[str, str] = {}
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
            if row["mode"] == "study":
                handoff["text"] = evidence["text"]
                handoff["observations"] = evidence["gui_observations"]
                input_artifacts[upstream] = string_field(
                    document(evidence["hashes"]), upstream + ".json"
                )
            patch = upstream + ".patch"
            if patch in document(evidence["hashes"]):
                handoff["patch"] = (self.ws.root / patch).read_text()[:24000]
            handoffs.append(handoff)
            _ = self.store.send(
                string_field(evidence, "role"),
                recipient,
                "handoff",
                string_field(evidence, "text"),
                stage + ":" + upstream,
                (upstream,),
            )
        notes = self.store.inbox(recipient)
        ids = [string_field(n, "_id") for n in notes]
        sources = self.ws.snapshot(rev, self.ctx)
        editable = (
            list(branch.files) if branch else list(map(str, self.ctx.source_files))
        )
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
            "editable_files": editable if role == "engineer" else [],
            "acceptance": "Return one JSON object with text, verdict (pass/revise/information), and files (replacement text keyed by editable filename). Review and QA require pass or revise. Cite evidence and preserve disagreements. Optionally send messages to assigned roles using messages: [{recipient,type,content}].",
            "allowed_message_types": list(get_args(MessageType)),
        }
        if branch:
            material["branch_objective"] = branch.objective
        if stage == "design":
            material["planning_instruction"] = (
                "Add a branches array with exactly two distinct work packages. Each has objective and files. "
                "Split the work needed for the final deliverable. Assign only disjoint subsets of the listed "
                "permitted files. Use empty file lists for evidence and reporting work."
            )
            material["permitted_branch_files"] = (
                editable if req.study_role() == "engineer" else []
            )
        if stage.startswith("report-"):
            material["role_guide"] = (
                "Synthesize a complete final deliverable from both verified branches. Cite evidence and disclose gaps."
            )
        if stage.startswith("verify-browser-"):
            material["role_guide"] = (
                "Check the report's observable claims against the authorized browser resource. Record observations and return pass or revise."
            )
        if accounts := req.account_reads.get(role):
            from core.accounts import Accounts
            from workflows.publishing import Publishing

            handler = Publishing(Accounts(self.db, self.ctx, self.policy))
            material["account_observations"] = {
                account: handler.read(account, role)
                for account in dict.fromkeys(accounts)
            }
        if (
            role == "qa"
            and self.ctx.test_file is not None
            and (row["mode"] != "study" or req.study_role() == "engineer")
        ):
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
        parked = self.db.executions.find_one({"_id": ident, "state": "waiting_site"})
        attempt = 1
        if parked:
            previous = document(parked["site"])
            decision = document(row["queue"]).get("site")
            if (
                not is_document(decision)
                or decision.get("reference") != previous["reference"]
                or decision.get("status") != "GRANTED"
            ):
                raise WaitingSite(previous)
            attempt = (
                TypeAdapter(int).validate_python(parked["attempt"], strict=True) + 1
            )
            material["approved_navigation"] = {
                "origin": document(previous["snapshot"])["origin"],
                "instruction": "Continue from the requested website. Do not repeat earlier form submissions or other external actions.",
            }
        turn_name = stage if attempt == 1 else f"{stage}-attempt-{attempt}"
        audits = (
            {key: self.ws.root / (turn_name + "-" + key + ".jsonl") for key in servers}
            if role == "operator"
            else {}
        )
        agent_tools = {key: audited(servers[key], path) for key, path in audits.items()}
        declares = "drive_delivery" in row and (
            producing_stage(row["mode"], role, stage)
            or (row["mode"] == "study" and (stage == "browse" or stage.startswith("branch-")))
        )
        folders: dict[str, Path] = {}
        verified: dict[str, dict[str, str]] = {}
        if declares:
            folders, visible = output_folders(self.ws.root, agent_tools)
            for handoff in handoffs:
                previous = string_field(handoff, "stage")
                prefix = f"deliverables/{previous}/"
                hashes = document(handoff["artifacts"])
                originals = {p.removeprefix(prefix): string_field(hashes, p) for p in hashes if p.startswith(prefix)}
                if originals:
                    verified[previous] = originals
                    folders[previous] = self.ws.root / "deliverables" / previous
                    visible[previous] = "Verified upstream files: " + ", ".join(originals)
            material["delivery"] = {
                "instruction": (
                    "Identify what the task explicitly asks to deliver. Return delivery={kind,documents}. "
                    "For final files use kind=files and list only the requested finished originals. Each document has "
                    "name (basename), source (one of the listed output folders), and empty content. Save it in the "
                    "specified GUI folder in this turn, or reference a named verified upstream file by stage. "
                    "Without a GUI, a small original can use source=utf8 or base64 "
                    "with its exact content. For a pure text report use kind=report and put the complete report "
                    "in text. If requested files could not be produced use missing. For tasks with no document "
                    "or report use none. Leave documents empty for report, missing and none."
                ),
                "output_folders": visible,
            }
        model = self.registry.roster.model_for(name) or req.models.get(role)
        with self.registry.allocate(
            name,
            role,
            req.data_class,
            req.models.get(role),
            operation=ident if attempt == 1 else f"{ident}/{attempt}",
        ) as agent:
            self._check(lease, True)
            fields: Document = {
                "run_id": self.ctx.run_id,
                "principal_id": self.ctx.principal_id,
                "project_id": self.ctx.project_id,
                "request_id": self.ctx.request_id,
                "stage": stage,
                "state": "started",
                "attempt": attempt,
                "created_at": time.time(),
                **lease.stage_fields(),
            }
            if parked:
                if not self.db.executions.update_one(
                    {
                        "_id": ident,
                        "state": "waiting_site",
                        "site.reference": document(parked["site"])["reference"],
                    },
                    {"$set": fields},
                ).matched_count:
                    raise RecoveryError("Website retry already started")
            else:
                try:
                    _ = self.db.executions.insert_one({"_id": ident, **fields})
                except DuplicateKeyError:
                    raise RecoveryError(
                        "Stage already started; reconcile the worker"
                    ) from None
            work = self.ws.clone(turn_name, rev)

            def park_requested_site() -> None:
                if site := requested_site(audits, self.ctx, stage, attempt):
                    self._check(lease)
                    if not self.db.executions.update_one(
                        {"_id": ident, "state": "started", **lease.stage_filter()},
                        {"$set": {"state": "waiting_site", "site": site}},
                    ).matched_count:
                        raise RecoveryError(
                            "Lost execution lease before website approval"
                        )
                    raise WaitingSite(site)

            try:
                library = ProjectSkills(self.ctx.project_id, self.ctx.project, self.ctx.artifact_root)
                with library.activate(), monitor_cancellation(lambda: self._check(lease)):
                    if project_skills := active_skills.get():
                        material["project_skills"] = project_skills.guides
                    reply = run_turn(
                        agent,
                        json.dumps(material, ensure_ascii=False),
                        work,
                        self.ws.root / "logs",
                        self.ctx.worker_path,
                        self.timeout,
                        model,
                        agent_tools,
                        response_schema=(
                            StudyDesign if stage == "design" else DeliveryAnswer if declares else Answer
                        ).model_json_schema()
                        if agent.engine == "claude"
                        else None,
                    )
            except (ValueError, OSError, subprocess.SubprocessError):
                park_requested_site()
                raise
            park_requested_site()
            if reply.status not in ("completed", "review_received") or not reply.text:
                raise RecoveryError("Worker produced no successful turn")
            answer = parse_worker_answer(reply.text, design=stage == "design", delivery=declares)
            if isinstance(answer, StudyDesign):
                first, second = answer.branches
                permitted = (
                    set(editable) if req.study_role() == "engineer" else set[str]()
                )
                if (
                    first.objective.strip() == second.objective.strip()
                    or set(first.files) & set(second.files)
                    or (set(first.files) | set(second.files)) - permitted
                ):
                    raise ValueError("Invalid or overlapping study work packages")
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
                self.ws.freeze(stage, work, answer.files, set(editable))
                if answer.files
                else (rev, "")
            )
            text_path = self.ws.root / (stage + ".json")
            _ = text_path.write_text(answer.model_dump_json())
            proof_files = [reply.output.stdout_path, text_path]
            if isinstance(answer, DeliveryAnswer):
                proof_files.extend(freeze(self.ws.root, stage, answer.delivery, folders, verified))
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
                "attempt": attempt,
                "policy_version": self.policy.version,
                "status": "verified",
                "text": answer.text,
                "verdict": answer.verdict,
                "revision": new_rev,
                "input_sha256": digest(material),
                "message_ids": ids,
                "model": model,
                **({"delivery_kind": answer.delivery.kind} if isinstance(answer, DeliveryAnswer) else {}),
                "outgoing": [msg.model_dump() for msg in answer.messages],
                "gui_observations": observed,
                "controller_test": test,
                "hashes": {
                    str(p.relative_to(self.ws.root)): file_sha256(p)
                    for p in proof_files
                },
            }
            self._check(lease)
            if row["mode"] == "study":
                evidence["input_artifacts"] = input_artifacts
            if not self.db.executions.update_one(
                {"_id": ident, "state": "started", **lease.stage_filter()},
                {"$set": {"state": "finished", "evidence": evidence}},
            ).matched_count:
                raise RecoveryError("Lost stage lease")
            self.store.ack(recipient, ids)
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
        req = TeamRequest.from_record(row["team_request"])
        mode = TypeAdapter(Mode).validate_python(row["mode"])
        self.budget.check_disk()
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

        def study_branches(s: StepState) -> StepState:
            _ = self.proof("design")
            design = StudyDesign.model_validate_json(
                (self.ws.root / "design.json").read_bytes()
            )
            role = req.study_role()
            names = [f"branch-{index}-{s['round']}" for index in (1, 2)]
            inputs = list(dict.fromkeys([*study_origin, "design", *s["last"]]))
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [
                    pool.submit(
                        self.turn,
                        lease,
                        row,
                        req,
                        role,
                        stage,
                        s["revision"],
                        inputs,
                        servers,
                        slot=slot,
                        branch=branch,
                    )
                    for stage, slot, branch in zip(
                        names, (role, "branch_2"), design.branches, strict=True
                    )
                ]
                first, second = (job.result() for job in jobs)
            deliver(first)
            deliver(second)
            revision = self.ws.combine(
                f"integrated-{s['round']}",
                s["revision"],
                string_field(first, "revision"),
                string_field(second, "revision"),
            )
            return {
                **s,
                "last": names,
                "evidence": [*s["evidence"], *names],
                "revision": revision,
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
                if mode in ("study", "review_repair") and s["round"] < req.rounds
                else "stop"
            )

        def repair(s: StepState) -> StepState:
            previous = s["last"]
            if mode == "study":
                previous = [
                    f"branch-1-{s['round']}",
                    f"branch-2-{s['round']}",
                    f"report-{s['round']}",
                    *previous,
                ]
            return {**s, "round": s["round"] + 1, "last": previous}

        def stop(s: StepState) -> StepState:
            return {**s, "status": "changes_required"}

        assignments = document(row["team_roles"])
        study_origin = ["browse", "research"] if req.resources else ["research"]
        if mode == "study":
            if req.resources:
                _ = graph.add_node("browse", lambda s: perform("operator", "browse", s))
                _ = graph.add_edge(START, "browse")
                _ = graph.add_edge("browse", "research")
            else:
                _ = graph.add_edge(START, "research")
            _ = graph.add_node(
                "research", lambda s: perform("researcher", "research", s)
            )
            _ = graph.add_node("design", lambda s: perform("architect", "design", s))
            _ = graph.add_node("branches", study_branches)

            def study_stage(role: Role, prefix: str, s: StepState) -> StepState:
                current = [
                    stage
                    for stage in s["evidence"]
                    if stage.endswith("-" + str(s["round"]))
                ]
                return perform(
                    role,
                    f"{prefix}-{s['round']}",
                    {**s, "last": [*study_origin, "design", *current]},
                )

            _ = graph.add_node(
                "report", lambda s: study_stage("architect", "report", s)
            )
            _ = graph.add_node(
                "reviewer", lambda s: study_stage("reviewer", "reviewer", s)
            )
            _ = graph.add_node("qa", lambda s: study_stage("qa", "qa", s))
            _ = graph.add_node("repair", repair)
            _ = graph.add_node("stop", stop)
            _ = graph.add_edge("research", "design")
            _ = graph.add_edge("design", "branches")
            _ = graph.add_edge("branches", "report")
            _ = graph.add_edge("report", "reviewer")
            if req.resources:
                _ = graph.add_node(
                    "verify-browser",
                    lambda s: study_stage("operator", "verify-browser", s),
                )
                _ = graph.add_conditional_edges(
                    "verify-browser",
                    decisions,
                    {"pass": "qa", "repair": "repair", "stop": "stop"},
                )
            _ = graph.add_conditional_edges(
                "reviewer",
                decisions,
                {
                    "pass": "verify-browser" if req.resources else "qa",
                    "repair": "repair",
                    "stop": "stop",
                },
            )
            _ = graph.add_conditional_edges(
                "qa", decisions, {"pass": END, "repair": "repair", "stop": "stop"}
            )
            _ = graph.add_edge("repair", "branches")
            _ = graph.add_edge("stop", END)
        elif mode in ("debate", "parallel"):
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
        if mode == "study":
            stage = state["last"][0]
            report["decision_stage"] = stage
            report["controller_test"] = self.proof(stage)["controller_test"]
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
