"""Versioned project notes, durable message delivery and private Git snapshots."""

import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from core.documents import Document, document
from core.team_policy import digest
from workflows.pipeline import read_regular_file
from workflows.plans import RequestContext

Section = Literal[
    "project",
    "requirements",
    "architecture",
    "decisions",
    "progress",
    "risks",
    "acceptance",
]
MessageType = Literal[
    "task_assignment",
    "task_result",
    "question",
    "answer",
    "review",
    "revision_request",
    "approval_request",
    "error",
    "handoff",
]


class ProjectStore:
    def __init__(self, db: Database[Document], ctx: RequestContext):
        self.db: Database[Document] = db
        self.ctx: RequestContext = ctx
        self.scope: Document = {
            "principal_id": ctx.principal_id,
            "project_id": ctx.project_id,
        }

    def memory(self, version: int | None = None) -> Document:
        scope = (
            {**self.scope, "version": version} if version is not None else self.scope
        )
        row = self.db.project_memory.find_one(scope, sort=[("version", -1)])
        if row is None and version not in (None, 0):
            raise ValueError("Unknown project memory version")
        return (
            {"version": row["version"], "sections": row["sections"]}
            if row
            else {"version": 0, "sections": {}}
        )

    def remember(
        self, expected: int, section: Section, body: str, source: str
    ) -> Document:
        if not body.strip() or len(body) > 16000:
            raise ValueError("Invalid project note")
        prev = self.memory()
        if prev["version"] != expected:
            raise ValueError("Project memory version changed")
        entry = {
            **self.scope,
            "_id": digest([self.scope, expected + 1]),
            "version": expected + 1,
            "source": source,
            "sections": {**document(prev["sections"]), section: body},
        }
        try:
            _ = self.db.project_memory.insert_one(entry)
        except DuplicateKeyError:
            raise ValueError("Project memory version changed") from None
        return {"version": expected + 1, "section": section}

    def progress(self, stages: list[str]) -> None:
        origin = "run/" + self.ctx.run_id
        while not self.db.project_memory.find_one({**self.scope, "source": origin}):
            previous = self.memory()
            try:
                _ = self.remember(
                    int(str(previous["version"])),
                    "progress",
                    f"{self.ctx.run_id}: verified stages " + ", ".join(stages),
                    origin,
                )
                return
            except ValueError:
                if self.memory()["version"] == previous["version"]:
                    raise

    def export(self, root: Path, version: int | None = None) -> Path:
        snapshot = self.memory(version)
        target = root / "memory" / digest(self.scope) / str(snapshot["version"])
        target.mkdir(parents=True, exist_ok=True)
        sections = document(snapshot["sections"])
        for section in (
            "project",
            "requirements",
            "architecture",
            "decisions",
            "progress",
            "risks",
            "acceptance",
        ):
            _ = (target / (section.upper() + ".md")).write_text(
                str(sections.get(section, "")), encoding="utf-8"
            )
        for group in ("tasks", "research", "reviews", "test_reports", "artifacts"):
            (target / group).mkdir(exist_ok=True)
        return target

    def send(
        self,
        sender: str,
        recipient: str,
        kind: MessageType,
        content: str,
        key: str,
        artifacts: tuple[str, ...] = (),
    ) -> str:
        if not content.strip() or len(content) > 32000:
            raise ValueError("Invalid message")
        message = digest([self.ctx.run_id, sender, recipient, key])
        row = {
            **self.scope,
            "run_id": self.ctx.run_id,
            "sender": sender,
            "recipient": recipient,
            "type": kind,
            "content": content,
            "artifacts": list(artifacts),
            "requires_response": kind
            in ("question", "revision_request", "task_assignment"),
        }
        _ = self.db.agent_messages.update_one(
            {"_id": message, **row}, {"$setOnInsert": {"consumed": False}}, upsert=True
        )
        return message

    def inbox(self, recipient: str) -> list[Document]:
        return list(
            self.db.agent_messages.find(
                {
                    **self.scope,
                    "run_id": self.ctx.run_id,
                    "recipient": recipient,
                    "consumed": False,
                }
            ).sort("_id", 1)
        )

    def ack(self, recipient: str, ids: list[str]) -> None:
        _ = self.db.agent_messages.update_many(
            {
                **self.scope,
                "run_id": self.ctx.run_id,
                "recipient": recipient,
                "_id": {"$in": ids},
            },
            {"$set": {"consumed": True}},
        )


class Workspaces:
    def __init__(self, root: Path):
        self.root: Path = root
        self.seed: Path = root / "baseline"

    def git(self, cwd: Path, *args: str) -> bytes:
        return subprocess.run(
            [
                "/usr/bin/git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "user.name=Controller",
                "-c",
                "user.email=controller@localhost",
                *args,
            ],
            cwd=cwd,
            env={
                "HOME": str(self.root),
                "LANG": "C.UTF-8",
                "PATH": "/usr/bin:/bin",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
            },
            check=True,
            capture_output=True,
            timeout=30,
        ).stdout

    def initialize(self, ctx: RequestContext) -> str:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.seed.exists():
            return self.git(self.seed, "rev-parse", "HEAD").decode().strip()
        with tempfile.TemporaryDirectory(dir=self.root, prefix="prepare-") as temp:
            seed = Path(temp) / "baseline"
            seed.mkdir(mode=0o700)
            _ = self.git(seed, "init", "-q", "-b", "baseline")
            for name in ctx.files():
                if any(part.startswith(".") for part in name.parts):
                    raise ValueError("Reserved workspace path")
                dest = seed / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                _ = dest.write_bytes(read_regular_file(ctx.project.resolve(), name))
            _ = self.git(seed, "add", "--all")
            _ = self.git(
                seed, "commit", "--allow-empty", "-qm", "Authorized project snapshot"
            )
            _ = seed.rename(self.seed)
        return self.git(self.seed, "rev-parse", "HEAD").decode().strip()

    def clone(self, stage: str, rev: str) -> Path:
        work = self.root / ("work-" + stage)
        _ = self.git(
            self.root,
            "clone",
            "-q",
            "--no-local",
            "--no-checkout",
            str(self.seed),
            str(work),
        )
        _ = self.git(work, "checkout", "-q", "--detach", rev)
        _ = self.git(work, "remote", "remove", "origin")
        return work

    def freeze(
        self, stage: str, work: Path, files: dict[str, str], allowed: set[str]
    ) -> tuple[str, str]:
        if set(files) - allowed:
            raise ValueError("Worker proposed an unauthorized path")
        for name, body in files.items():
            path = work / name
            if path.resolve() != path or not path.is_file():
                raise ValueError("Invalid candidate file")
            _ = path.write_text(body, encoding="utf-8")
        patch = self.git(work, "diff", "--no-ext-diff", "--").decode()
        _ = self.git(work, "add", "--all")
        _ = self.git(work, "commit", "--allow-empty", "-qm", stage)
        rev = self.git(work, "rev-parse", "HEAD").decode().strip()
        _ = self.git(self.seed, "fetch", "-q", str(work), "HEAD:refs/heads/" + stage)
        return rev, patch

    def snapshot(self, rev: str, ctx: RequestContext) -> dict[str, str]:
        return {
            str(name): self.git(self.seed, "show", rev + ":" + str(name)).decode()
            for name in ctx.files()
        }

    def integration_tree(self, rev: str) -> Path:
        tree = self.root / ("verified-" + rev)
        if not tree.exists():
            _ = self.git(self.seed, "worktree", "add", "-q", "--detach", str(tree), rev)
        if self.git(tree, "rev-parse", "HEAD").decode().strip() != rev or self.git(
            tree, "status", "--porcelain"
        ):
            raise ValueError("Integration worktree differs from its approved revision")
        return tree
