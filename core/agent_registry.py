"""Persist verified roles, current health and atomic per-agent call allocations."""

import json
import secrets
import shutil
import subprocess
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from core.documents import Document, document, load_document
from core.native_login import WorkerLoginRequired
from core.project_budget import ProjectBudget, ProjectLimitReached
from core.project_models import ProjectDataDenied
from core.project_workers import ProjectWorkers
from core.resources import use_resource
from core.team_policy import Agent, DataClass, Management, Role, digest
from core.tool_receipts import audited, observations
from workers.mcp import StdioTool
from workers.native_runtime import (
    native_runtime,
    subscription_available,
    subscription_worker,
)
from workers.team_turn import run_turn

# Tiny, verifiable role exercises use synthetic data and have no side effects.
CAPABILITIES: dict[Role, tuple[str, ...]] = {
    "pm": ("requirements_analysis",),
    "architect": ("architecture_design",),
    "engineer": ("coding", "debugging"),
    "qa": ("testing",),
    "researcher": ("evidence_analysis",),
    "reviewer": ("code_review",),
    "operator": ("browser_use", "computer_use"),
}

EXERCISES: dict[Role, tuple[str, str]] = {
    "pm": (
        "Which acceptance criterion can be measured: 'pleasant' or '100ms'?",
        "100ms",
    ),
    "architect": (
        "If service A requires B at startup, which starts first: A or B?",
        "B",
    ),
    "engineer": ("In Python, what does len([1, 2, 3]) return?", "3"),
    "reviewer": (
        "A patch replaces x + 1 by x - 1 for an increment function. Return pass or revise.",
        "revise",
    ),
    "qa": ("A test expected 4 and observed 5. Return pass or fail.", "fail"),
    "researcher": (
        "Source A measured 7; source B contains no observation. Which provides evidence: A or B?",
        "A",
    ),
}


class WorkerBlocked(ValueError):
    """No healthy, authorized worker is currently available."""


class Registry:
    def __init__(
        self,
        db: Database[Document],
        policy: Management,
        worker_path: str,
        budget: ProjectBudget | None = None,
        roster: ProjectWorkers | None = None,
    ):
        self.roster: ProjectWorkers = roster or ProjectWorkers(workers=None)
        self.db: Database[Document] = db
        self.policy: Management = policy
        self.path: str = worker_path
        self.budget: ProjectBudget | None = budget

    def agent(self, name: str) -> Agent:
        agent = self.policy.agents[name]
        model = self.roster.model_for(name)
        return (
            agent.model_copy(update={"models": agent.models | {model}})
            if model and agent.engine != "gemini"
            else agent
        )

    def key(self, name: str) -> str:
        model = self.roster.model_for(name)
        parts = [self.policy.fingerprint(), name]
        if effort := self.roster.effort_for(name):
            return digest([*parts, {"model": model, "effort": effort}])
        return digest([*parts, model] if model else parts)

    def probe(
        self,
        name: str,
        role: Role,
        logs: Path,
        resource: str | None = None,
        tool: StdioTool | None = None,
        expected: str | None = None,
        *,
        url: str | None = None,
        data_class: DataClass | None = None,
        timeout: float = 120,
    ) -> Document:
        agent = self.policy.agents[name]
        if (
            not self.roster.includes(name)
            or not self.roster.allows_model(name, agent)
            or role not in agent.roles
            or not agent.enabled
        ):
            raise WorkerBlocked("Role disabled")
        agent = self.agent(name)
        if role == "operator" and (
            not resource or not tool or not expected or agent.engine == "gemini"
        ):
            raise WorkerBlocked(
                "An operator probe requires a registered GUI resource and an observed verification string"
            )
        classification: DataClass = data_class or ("internal" if resource else "public")
        if classification not in agent.data_classes:
            raise WorkerBlocked("Worker does not accept this probe data class")
        state = "unavailable"
        version = ""
        nonce = secrets.token_hex(12)
        try:
            exe = shutil.which(agent.executable, path=self.path)
            if not exe or not agent.home.is_dir():
                raise WorkerBlocked("CLI or HOME unavailable")
            with self.permit(agent, data=classification), tempfile.TemporaryDirectory() as wd:
                with native_runtime(agent, Path(wd), self.path, None, 15) as (
                    wrap,
                    _tools,
                ):
                    version = subprocess.check_output(
                        wrap([agent.executable, "--version"]),
                        cwd=wd,
                        env={},
                        text=True,
                        stderr=subprocess.DEVNULL,
                        timeout=15,
                    ).splitlines()[0][:120]
                exercise, solution = EXERCISES.get(role, ("", ""))
                prompt = "Capability probe " + json.dumps(
                    {
                        "role": role,
                        "question": exercise,
                        "nonce": nonce,
                        "format": "Return JSON with nonce and answer. Use the shortest exact answer.",
                    }
                )
                if role == "operator" and tool and resource and expected:
                    instruction = (
                        "Open the configured test page and read its verification string."
                        if resource.startswith("browser:")
                        else "Inspect the granted desktop screenshot and read its verification string."
                    )
                    if resource.startswith("browser:") and url:
                        instruction = f"Navigate to {url}, take a browser snapshot, and read its exact page title."
                    elif "--site" in tool.args:
                        instruction += " Test URL: http://127.0.0.1:8787/"
                    elif resource.startswith("browser:") and "--origin" in tool.args:
                        origin = tool.args[tool.args.index("--origin") + 1]
                        instruction = f"Navigate to {origin}/, take a browser snapshot, and read its exact page title."
                    reply = run_turn(
                        agent,
                        instruction + " Return only the observed string.",
                        Path(wd),
                        logs,
                        self.path,
                        timeout,
                        model=self.roster.model_for(name),
                        effort=self.roster.effort_for(name),
                        tools={
                            resource.replace(":", "-"): audited(
                                tool, logs / (nonce + ".jsonl")
                            )
                        },
                    )
                    _ = observations(logs / (nonce + ".jsonl"), resource)
                    nonce = expected
                else:
                    reply = run_turn(
                        agent,
                        prompt,
                        Path(wd),
                        logs,
                        self.path,
                        30,
                        self.roster.model_for(name),
                        effort=self.roster.effort_for(name),
                    )
                if reply.status in ("completed", "review_received") and reply.text:
                    if role == "operator":
                        valid = reply.text.strip() == nonce
                    else:
                        data = load_document(reply.text)
                        valid = (
                            data.get("nonce") == nonce
                            and str(data.get("answer", "")).casefold()
                            == solution.casefold()
                        )
                    if valid:
                        state = "ready"
        except (ProjectDataDenied, WorkerLoginRequired):
            raise
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            state = "unavailable"
        attestation = {
            "state": state,
            "expires": time.time() + self.policy.health_seconds,
        }
        update: Document = {
            "agent_id": name,
            "policy_version": self.policy.version,
            "engine": agent.engine,
            "version": version,
            f"probes.{role}": attestation,
        }
        if tool and resource:
            update["resources." + digest([resource, (tool.binding or tool).config()])] = {
                **attestation,
                "capability": "browser_use"
                if resource.startswith("browser:")
                else "computer_use",
            }
        _ = self.db.agents.update_one(
            {"_id": self.key(name)}, {"$set": update}, upsert=True
        )
        return {"agent_id": name, "role": role, "health": state, "cli_version": version}

    def eligible(
        self, name: str, role: Role, data: DataClass, model: str | None = None
    ) -> bool:
        agent = self.policy.agents.get(name)
        if (
            not self.roster.includes(name)
            or not agent
            or not agent.enabled
            or role not in agent.roles
            or data not in agent.data_classes
            or not self.roster.allows_model(name, agent, model)
        ):
            return False
        if role != "operator" and subscription_worker(agent):
            return subscription_available(agent, self.path)
        return self.verified(name, role)

    def verified(self, name: str, role: Role) -> bool:
        return (
            self.db.agents.find_one(
                {
                    "_id": self.key(name),
                    f"probes.{role}.state": "ready",
                    f"probes.{role}.expires": {"$gt": time.time()},
                },
                {"_id": 1},
            )
            is not None
        )

    def resource_verified(self, name: str, resource: str, tool: StdioTool) -> bool:
        key = "resources." + digest([resource, (tool.binding or tool).config()])
        return (
            self.db.agents.find_one(
                {
                    "_id": self.key(name),
                    key + ".state": "ready",
                    key + ".expires": {"$gt": time.time()},
                },
                {"_id": 1},
            )
            is not None
        )

    def ensure_browser(
        self, name: str, key: str, tool: StdioTool, artifacts: Path | None,
        timeout: float, *, resource_root: Path | None = None,
    ) -> None:
        probe = (tool.binding or tool).schedule_probe
        if probe is None or (self.verified(name, "operator") and self.resource_verified(name, key, tool)):
            return
        if name not in self.policy.agents or artifacts is None:
            raise WorkerBlocked("Scheduled browser worker unavailable")
        # Admission needs the shared lock. During dispatch the controller
        # already holds the exclusive lock and the child must use its grant.
        if tool.binding is None and resource_root is None:
            raise WorkerBlocked("Missing browser allocation")
        with use_resource(resource_root, key, None) if resource_root is not None else nullcontext():
            result = self.probe(
                name, "operator", artifacts / "probes", key, tool, probe.title,
                url=probe.origin + "/", data_class="public", timeout=timeout,
            )
        if result["health"] != "ready":
            raise WorkerBlocked("Scheduled browser check did not pass")

    def available(self, agent: Agent) -> tuple[int, int]:
        key = digest([agent.engine, str(agent.home.resolve())])
        row = self.db.worker_usage.find_one({"_id": key}) or {}
        used = int(
            str(
                document(row.get("calls", {})).get(
                    datetime.now(timezone.utc).strftime("%Y%m%d"), 0
                )
            )
        )
        live = self.db.worker_usage.aggregate(
            [
                {"$match": {"_id": key}},
                {"$unwind": "$active"},
                {"$match": {"active.until": {"$gt": time.time()}}},
                {"$count": "used"},
            ]
        )
        item = next(live, None)
        occupied = item["used"] if item else 0
        return max(0, agent.max_concurrent - int(str(occupied))), max(
            0, agent.max_calls - used
        )

    def inventory(self, data: DataClass) -> list[Document]:
        now = time.time()

        def fresh(value: object) -> bool:
            row = document(value)
            return row.get("state") == "ready" and float(str(row.get("expires", 0))) > now

        result: list[Document] = []
        for name, agent in self.policy.agents.items():
            if (
                not self.roster.includes(name)
                or not agent.enabled
                or data not in agent.data_classes
            ):
                continue
            local_text = subscription_worker(agent) and subscription_available(
                agent, self.path
            )
            slots, remaining = self.available(agent)
            evidence = (
                self.db.agents.find_one(
                    {"_id": self.key(name)}, {"resources": 1, "probes": 1}
                )
                or {}
            )
            probes = document(evidence.get("probes", {}))
            verified: list[Role] = [
                role for role in sorted(agent.roles) if fresh(probes.get(role, {}))
            ]
            roles = sorted(
                role
                for role in agent.roles
                if self.roster.allows_model(name, agent)
                and (
                    local_text
                    if subscription_worker(agent) and role != "operator"
                    else role in verified
                )
            )
            observed = {
                str(v["capability"])
                for item in document(evidence.get("resources", {})).values()
                if fresh(item) and "capability" in (v := document(item))
            }
            selected = self.roster.effective(name, agent)
            result.append(
                {
                    "agent_id": name,
                    "engine": agent.engine,
                    "model": selected.model,
                    "effort": selected.effort,
                    "roles": sorted(agent.roles),
                    "verified_roles": verified,
                    "eligible_roles": roles,
                    "capabilities": sorted(
                        {c for r in agent.roles for c in CAPABILITIES[r]}
                    ),
                    "verified_capabilities": sorted(
                        {
                            c
                            for r in verified
                            if r != "operator"
                            for c in CAPABILITIES[r]
                        }
                        | (observed if "operator" in verified else set())
                    ),
                    "health": "ready" if roles else "unknown",
                    "available_slots": slots,
                    "quota_status": "available" if remaining else "exhausted",
                    "remaining_calls": remaining,
                    "max_concurrent": agent.max_concurrent,
                    "policy_version": self.policy.version,
                }
            )
        return result

    @contextmanager
    def allocate(
        self,
        name: str,
        role: Role,
        data: DataClass,
        model: str | None = None,
        *,
        operation: str | None = None,
    ) -> Generator[Agent, None, None]:
        if not self.eligible(name, role, data, model):
            raise WorkerBlocked(f"Worker unavailable for {role}: {name}")
        agent = self.agent(name)
        with self.permit(agent, data=data, operation=operation):
            yield agent

    @contextmanager
    def permit(
        self, agent: Agent, *, data: DataClass, operation: str | None = None
    ) -> Generator[None, None, None]:
        if self.budget is not None:
            self.budget.model_policy().check_data(data)
        # Shared across projects, policy revisions and aliases of this native worker HOME.
        key = digest([agent.engine, str(agent.home.resolve())])
        permit = uuid4().hex
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        counter = "calls." + day
        col = self.db.worker_usage
        with suppress(DuplicateKeyError):
            _ = col.update_one(
                {"_id": key}, {"$setOnInsert": {"active": []}}, upsert=True
            )
        until = time.time()
        _ = col.update_one(
            {"_id": key}, {"$pull": {"active": {"until": {"$lte": until}}}}
        )
        hold = col.update_one(
            {
                "_id": key,
                f"active.{agent.max_concurrent - 1}": {"$exists": False},
                "$or": [
                    {counter: {"$lt": agent.max_calls}},
                    {counter: {"$exists": False}},
                ],
            },
            {
                "$inc": {counter: 1},
                "$push": {"active": {"id": permit, "until": until + 7500}},
            },
        )
        if not hold.matched_count:
            raise WorkerBlocked("Worker capacity or daily quota exhausted")
        try:
            if self.budget is not None:
                try:
                    self.budget.reserve(operation or ("probe/" + permit), call=True)
                except ProjectLimitReached:
                    _ = col.update_one({"_id": key}, {"$inc": {counter: -1}})
                    raise
            yield
        finally:
            _ = col.update_one({"_id": key}, {"$pull": {"active": {"id": permit}}})
