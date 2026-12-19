"""Worker assignments shared by project admission, execution and the console."""

from pathlib import Path
from typing import Literal

from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from core import antigravity
from core.documents import Document
from core.identifiers import Name
from core.team_policy import Agent, Engine, Management, PolicyModel, digest

WorkerEffort = Literal["minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
WORKER_EFFORTS: dict[Engine, tuple[WorkerEffort, ...]] = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("low", "medium", "high", "xhigh", "max", "ultra"),
    "gemini": ("low", "medium", "high", "xhigh"),
}


def worker_choices(agent: Agent) -> Document:
    if agent.engine == "gemini":
        models = antigravity.model_choices(agent.models)
        return {
            "models": models,
            "efforts": [v for v in antigravity.LEVELS if any(v in antigravity.MODELS[m] for m in models)],
            "model_efforts": {m: list(antigravity.MODELS[m]) for m in models},
            "default_model": models[0], "default_effort": "medium",
        }
    return {"models": sorted(agent.models), "efforts": list(WORKER_EFFORTS[agent.engine])}


class WorkerOptions(PolicyModel):
    model: Name | None = None
    effort: WorkerEffort | None = None


class ProjectWorkers(PolicyModel):
    # None inherits the installation's pool. An empty mapping pauses new assignments.
    workers: dict[Name, Name | WorkerOptions | None] | None

    @staticmethod
    def key(project: str, workspace: Path) -> str:
        return digest([project, str(workspace.resolve())])

    @classmethod
    def load(
        cls, db: Database[Document], project: str, workspace: Path
    ) -> "ProjectWorkers":
        row = db.project_workers.find_one(
            {"_id": cls.key(project, workspace)}, {"_id": 0, "workers": 1}
        )
        return cls.model_validate(row or {"workers": None})

    def save(
        self, db: Database[Document], project: str, workspace: Path, policy: Management,
        *, previous: "ProjectWorkers | None" = None,
    ) -> None:
        for name in self.workers or {}:
            agent = policy.agents.get(name)
            if agent is None or not agent.enabled:
                raise ValueError("Unknown or disabled project worker")
            if not self.supports_effort(name, agent.engine):
                raise ValueError(f"Unsupported {agent.engine} worker effort: {self.effort_for(name)}")
            if not self.allows_model(name, agent):
                raise ValueError("Model outside worker policy")
        query: Document = {"_id": self.key(project, workspace)}
        if previous is not None:
            query.update(previous.model_dump())
        try:
            _ = db.project_workers.update_one(query, {"$set": self.model_dump()}, upsert=True)
        except DuplicateKeyError:
            raise ValueError("Worker configuration changed; reopen the project") from None

    def includes(self, name: str) -> bool:
        return self.workers is None or name in self.workers

    def effective(self, name: str, agent: Agent, requested: str | None = None) -> WorkerOptions:
        model = self.model_for(name) or requested
        effort = self.effort_for(name)
        if agent.engine == "gemini":
            model = model or antigravity.model_choices(agent.models)[0]
            effort = effort or "medium"
        return WorkerOptions(model=model, effort=effort)

    def allows_model(
        self, name: str, agent: Agent, requested: str | None = None
    ) -> bool:
        selected = self.model_for(name)
        if agent.engine == "gemini":
            if selected and requested and requested != selected:
                return False
            try:
                _ = antigravity.model_id(agent.models, selected or requested, self.effort_for(name))
            except ValueError:
                return False
            return True
        if not self.supports_effort(name, agent.engine):
            return False
        if selected:
            return requested in (None, selected) and (
                not agent.models or selected in agent.models
            )
        return requested is None or requested in agent.models

    def model_for(self, name: str) -> str | None:
        setting = (self.workers or {}).get(name)
        return setting.model if isinstance(setting, WorkerOptions) else setting

    def effort_for(self, name: str) -> WorkerEffort | None:
        setting = (self.workers or {}).get(name)
        return setting.effort if isinstance(setting, WorkerOptions) else None

    def supports_effort(self, name: str, engine: Engine) -> bool:
        effort = self.effort_for(name)
        return effort is None or effort in WORKER_EFFORTS[engine]
