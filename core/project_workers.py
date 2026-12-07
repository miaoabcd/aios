"""Worker assignments shared by project admission, execution and the console."""

from pathlib import Path

from pymongo.database import Database

from core.documents import Document
from core.identifiers import Name
from core.team_policy import Agent, Management, PolicyModel, digest


class ProjectWorkers(PolicyModel):
    # None inherits the installation's pool. An empty mapping pauses new assignments.
    workers: dict[Name, Name | None] | None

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
        self, db: Database[Document], project: str, workspace: Path, policy: Management
    ) -> None:
        for name in self.workers or {}:
            agent = policy.agents.get(name)
            if agent is None or not agent.enabled:
                raise ValueError("Unknown or disabled project worker")
            if not self.allows_model(name, agent):
                raise ValueError("Model outside worker policy")
        _ = db.project_workers.update_one(
            {"_id": self.key(project, workspace)},
            {"$set": self.model_dump()},
            upsert=True,
        )

    def includes(self, name: str) -> bool:
        return self.workers is None or name in self.workers

    def allows_model(
        self, name: str, agent: Agent, requested: str | None = None
    ) -> bool:
        selected = self.model_for(name)
        if selected:
            return requested in (None, selected) and (
                not agent.models or selected in agent.models
            )
        return requested is None or requested in agent.models

    def model_for(self, name: str) -> str | None:
        return (self.workers or {}).get(name)
