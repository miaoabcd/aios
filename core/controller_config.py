"""Trusted project, worker and GUI bindings shared by local controller commands."""

import os
import re
import sys
from pathlib import Path
from typing import Annotated, ClassVar, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from pymongo.database import Database

from core.documents import Document, string_field
from core.emergency import check_restore_files, state_dir
from core.project_permissions import BrowserSites, Permissions, https_origin
from core.project_products import ArticleReviewRounds
from core.resources import DEFAULT_DESKTOP_APPS, DesktopApp, default_resource_root
from workers.mcp import StdioTool
from workflows.pipeline import LocalWorker, Role
from workflows.plans import ProjectBinding, RequestContext


def managed_projects_root() -> Path:
    return Path.home() / "work" / "agentWorks"


class WorkerConfig(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")
    engine: Literal["codex", "claude"]
    home: Path
    roles: frozenset[Role]


class BrowserProbe(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")
    origin: Annotated[str, AfterValidator(https_origin)]
    title: str = Field(min_length=1, max_length=256)


class BrowserBinding(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")
    root: Path
    chrome: Path
    site: Path | None = None
    origin: str | None = None
    schedule_probe: BrowserProbe | None = None
    persistent: bool = False
    display: int | None = None
    authority: Path | None = None

    def args(self, name: str) -> list[str]:
        if (self.site is None) == (self.origin is None) or (self.display is None) != (
            self.authority is None
        ):
            raise ValueError(
                "Configure one browser site/origin and pair display with authority"
            )
        flags = [
            "tools.browser.server",
            "--project",
            name,
            "--root",
            str(self.root),
            "--chrome",
            str(self.chrome),
        ]
        flags += (
            ["--site", str(self.site)]
            if self.site is not None
            else ["--origin", str(self.origin)]
        )
        if self.display is not None:
            flags += [
                "--display",
                str(self.display),
                "--authority",
                str(self.authority),
            ]
        return flags + (["--persistent"] if self.persistent else [])


class DesktopBinding(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")
    root: Path
    grant_file: Path
    applications: frozenset[DesktopApp] = DEFAULT_DESKTOP_APPS
    viewer_password_file: Path | None = None
    web_port: int | None = Field(default=None, ge=1024, le=65535)
    rfb_port: int | None = Field(default=None, ge=1024, le=65535)

    def args(self, name: str) -> list[str]:
        return [
            "tools.computer_use.server",
            "--display",
            name,
            "--root",
            str(self.root),
            "--grant-file",
            str(self.grant_file),
            "--applications",
            *sorted(self.applications),
        ]


ProjectTools = dict[str, BrowserBinding | DesktopBinding]


class Config(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")
    team_policy: Path | None = None
    principal_id: str = "local-operator"
    projects: dict[str, ProjectBinding]
    workers: dict[str, WorkerConfig]
    project_tools: dict[str, ProjectTools] = Field(default_factory=dict)
    permission_scopes: dict[str, str] = Field(default_factory=dict)
    permission_roots: dict[str, Path] = Field(default_factory=dict)
    article_review_limits: dict[str, ArticleReviewRounds] = Field(default_factory=dict)
    capacity: int = Field(default=1, ge=1, le=64)
    resource_root: Path = Field(default_factory=default_resource_root)
    lease_seconds: int = Field(default=15, ge=2, le=3600)
    timeout: float = Field(default=1800, gt=0, le=7200)

    def permission_project(self, project: str) -> str:
        return self.permission_scopes.get(project, project)

    def permission_root(self, project: str) -> Path:
        return self.permission_roots.get(project, self.resource_root)

    def permission_args(self, project: str) -> list[str]:
        args = [
            "--permission-project",
            self.permission_project(project),
            "--resource-root",
            str(self.resource_root),
        ]
        if project in self.permission_roots:
            args.extend(["--permission-root", str(self.permission_root(project))])
        return args

    def gui_permissions(self, project: str) -> Permissions:
        browsers: dict[str, BrowserSites] = {}
        desktops: dict[str, tuple[DesktopApp, ...]] = {}
        for key, item in self.project_tools.get(project, {}).items():
            if isinstance(item, BrowserBinding):
                browsers[key] = BrowserSites(
                    local=item.site is not None,
                    origins=(item.origin,) if item.origin else (),
                )
            else:
                desktops[key] = tuple(sorted(item.applications))
        return Permissions(browsers=browsers, desktops=desktops)

    def tool_servers(self) -> dict[str, dict[str, StdioTool]]:
        registry: dict[str, dict[str, StdioTool]] = {}
        for project, bindings in self.project_tools.items():
            if project not in self.projects:
                raise ValueError("Tool configured for an unknown project")
            servers: dict[str, StdioTool] = {}
            for key, binding in bindings.items():
                browser = isinstance(binding, BrowserBinding)
                pattern = (
                    r"browser:([A-Za-z0-9_-]{1,80})"
                    if browser
                    else r"desktop:([1-9][0-9]{0,2})"
                )
                match = re.fullmatch(pattern, key)
                if match is None:
                    raise ValueError("Tool binding does not match its resource")
                env = {
                    "PATH": os.environ.get("AIOS_BROWSER_PATH", os.environ["PATH"])
                    if browser
                    else os.environ["PATH"],
                    "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                    "AIOS_STATE_DIR": str(state_dir()),
                }
                servers[key] = StdioTool(
                    sys.executable,
                    (
                        "-B",
                        "-m",
                        *binding.args(match[1]),
                        *self.permission_args(project),
                    ),
                    env,
                    schedule_probe=binding.schedule_probe if browser and not binding.persistent else None,
                )
            registry[project] = servers
        return registry

    def registry(self) -> dict[str, LocalWorker]:
        return {
            key: LocalWorker(w.engine, w.home, w.roles)
            for key, w in self.workers.items()
        }

    def context(self, project: str, request: str) -> RequestContext:
        check_restore_files()
        binding = self.projects.get(project)
        if (
            binding is None
            or binding.project_id != project
            or binding.artifact_root is None
        ):
            raise ValueError("Unknown project or missing artifact root")
        return RequestContext.model_validate(
            {
                **binding.model_dump(),
                "principal_id": self.principal_id,
                "request_id": request,
            }
        )

    def lookup(
        self, db: Database[Document], project: str, run_id: str
    ) -> tuple[RequestContext, Document]:
        run = db.workflow_runs.find_one(
            {
                "_id": run_id,
                "project_id": project,
                "principal_id": self.principal_id,
                "submission.status": "accepted",
            }
        )
        if run is None:
            raise ValueError("Run unavailable for this project")
        context = self.context(project, string_field(run, "request_id"))
        if (
            context.run_id != run_id
            or str(context.project.resolve()) != run["project"]
            or [str(path) for path in context.source_files] != run["sources"]
            or str(context.test_file) != run["test"]
            or context.cargo_inputs != run.get("cargo_inputs", {})
            or (
                "queue_binding" in run
                and run["queue_binding"] != context.model_dump(mode="json")
            )
        ):
            raise ValueError("Stored run differs from the configured project binding")
        return context, run
