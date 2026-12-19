"""Controller-owned routing rules and schema for versioned collaboration policies."""

import hashlib
import json
import re
from pathlib import Path
from typing import Annotated, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core import antigravity
from core.documents import document
from core.identifiers import Name, Objective

Mode = Literal["single", "pipeline", "parallel", "debate", "review_repair", "study", "editorial"]
Role = Literal[
    "pm", "architect", "engineer", "reviewer", "qa", "researcher", "operator"
]
Engine = Literal["codex", "claude", "gemini"]
DataClass = Literal["public", "internal", "restricted"]
DEFAULT_TASK_DATA_CLASS: DataClass = "public"
Kind = Literal[
    "question",
    "small_change",
    "development",
    "research",
    "analysis",
    "audit",
    "bug",
    "browser",
    "desktop",
]
ROUTES: dict[Kind, Mode] = {
    "question": "single",
    "small_change": "single",
    "development": "pipeline",
    "research": "parallel",
    "analysis": "debate",
    "audit": "debate",
    "bug": "review_repair",
    "browser": "single",
    "desktop": "pipeline",
}

ROLE_GUIDES: dict[Role, str] = {
    "pm": "Extract requirements and measurable acceptance criteria.",
    "architect": "Describe the design, constraints, interfaces and risks.",
    "engineer": "Implement only the requested change in the admitted source files.",
    "reviewer": "Independently review the supplied evidence. Identify defects and disagreements.",
    "qa": "Evaluate the acceptance criteria and the controller's test evidence. Report pass or revise.",
    "researcher": "Answer from the supplied evidence and explicitly identify uncertainty.",
    "operator": "Use only the GUI resource granted for this task and report the observed outcome.",
}


class PolicyModel(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        extra="forbid", frozen=True, hide_input_in_errors=True
    )


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


class Agent(PolicyModel):
    engine: Engine
    home: Path
    model_origin: str | None = None
    roles: frozenset[Role]
    enabled: bool = True
    data_classes: frozenset[DataClass] = frozenset({"public", "internal"})
    max_concurrent: int = Field(1, ge=1, le=16)
    max_calls: int = Field(100, ge=1, le=1000000)
    models: frozenset[Name] = frozenset()

    @property
    def executable(self) -> str:
        return "agy" if self.engine == "gemini" else self.engine

    @model_validator(mode="after")
    def check_origin(self):
        if self.engine == "gemini":
            if self.model_origin not in (None, antigravity.ORIGIN):
                raise ValueError("Gemini uses the fixed Antigravity subscription endpoint")
            if not self.models.issubset(antigravity.MODELS):
                raise ValueError("Use Gemini base model IDs without effort suffixes")
            if "operator" in self.roles:
                raise ValueError("Gemini subscriptions support text roles only")
        if self.model_origin:
            url = urlsplit(self.model_origin)
            if (
                not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
                or url.path not in ("", "/")
                or (
                    url.scheme != "https"
                    and not (
                        url.scheme == "http"
                        and url.hostname == "127.0.0.1"
                        and url.port
                    )
                )
            ):
                raise ValueError(
                    "Use one HTTPS model origin or an explicit IPv4 loopback model port"
                )
        return self


DailyModelCalls = Annotated[int, Field(ge=0, le=1_000_000)]


class ModelCallLimit(PolicyModel):
    max_calls: Annotated[DailyModelCalls, Field(strict=True)] | None


class Profile(PolicyModel):
    provider: Name
    model: Name
    auth: Literal["api_key", "oauth", "local", "claude_cli", "codex_cli"]
    endpoint: str | None = None
    claude_executable: Path | None = None
    codex_executable: Path | None = None
    credential_file: Path | None = None
    quota_group: Name
    classes: frozenset[DataClass] = frozenset({"public"})
    max_calls: DailyModelCalls | None = None
    token_budget: int | None = Field(None, gt=0)
    max_seconds: int = Field(20, ge=1, le=120)
    enabled: bool = True

    @model_validator(mode="after")
    def secure_endpoint(self):
        if self.auth == "codex_cli":
            if self.codex_executable is None or not self.codex_executable.is_absolute():
                raise ValueError("Configure the installed native Codex CLI binary")
            if any(
                value is not None
                for value in (
                    self.endpoint,
                    self.credential_file,
                    self.claude_executable,
                )
            ):
                raise ValueError("Codex CLI manages its own provider and login")
            return self
        if self.codex_executable is not None:
            raise ValueError("Only Codex CLI profiles take a Codex executable")
        if self.auth == "claude_cli":
            if (
                self.claude_executable is None
                or not self.claude_executable.is_absolute()
            ):
                raise ValueError(
                    "Configure the absolute path to the installed Claude CLI"
                )
            if self.endpoint is not None or self.credential_file is not None:
                raise ValueError(
                    "Claude CLI manages its own provider endpoint and login"
                )
            if not self.model.startswith("claude-"):
                raise ValueError("Use a full Claude model ID")
            return self
        if self.claude_executable is not None or not self.endpoint:
            raise ValueError("Configure a chat endpoint for this profile")
        url = urlsplit(self.endpoint)
        if (
            (
                url.scheme != "https"
                and not (url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"})
            )
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Configure an HTTPS or loopback chat endpoint")
        if self.auth != "local" and (
            self.credential_file is None or not self.credential_file.is_absolute()
        ):
            raise ValueError(
                "API and OAuth profiles require a dedicated absolute credential file"
            )
        if self.auth == "local" and self.credential_file is not None:
            raise ValueError("A local profile cannot inherit a credential")
        return self


class Management(PolicyModel):
    version: Name
    hermes_executable: Path | None = None
    agents: dict[Name, Agent]
    profiles: dict[Name, Profile] = Field(default_factory=dict)
    primary: Name | None = None
    approved_fallback: Name | None = None
    health_seconds: int = Field(3600, ge=1, le=86400)
    max_rounds: int = Field(3, ge=1, le=3)

    @model_validator(mode="after")
    def check_references(self):
        for name in (self.primary, self.approved_fallback):
            if name is not None and name not in self.profiles:
                raise ValueError("Unknown profile")
        if self.primary is not None and self.primary == self.approved_fallback:
            raise ValueError("Primary and fallback must differ")
        homes = [a.home.resolve() for a in self.agents.values()]
        if any(
            a.is_relative_to(b)
            for i, a in enumerate(homes)
            for j, b in enumerate(homes)
            if i != j
        ) or any(not a.home.is_absolute() for a in self.agents.values()):
            raise ValueError("Each worker needs a distinct absolute HOME")
        groups: dict[str, tuple[int | None, int | None]] = {}
        owners: dict[Path, tuple[str, str | None]] = {}
        for p in self.profiles.values():
            if p.credential_file and owners.setdefault(
                p.credential_file.resolve(), (p.provider, p.endpoint)
            ) != (p.provider, p.endpoint):
                raise ValueError(
                    "Distinct provider endpoints need separate credentials"
                )
            if p.credential_file and any(
                p.credential_file.resolve().is_relative_to(h) for h in homes
            ):
                raise ValueError("Master credential inside a worker HOME")
            limits = (p.max_calls, p.token_budget)
            if groups.setdefault(p.quota_group, limits) != limits:
                raise ValueError("Shared quota groups require identical limits")
        return self

    def fingerprint(self) -> str:
        # Canonicalize sets, whose iteration order changes between processes.
        agents = {
            name: [
                agent.engine,
                str(agent.home),
                agent.model_origin,
                sorted(agent.roles),
                agent.enabled,
                sorted(agent.data_classes),
                agent.max_concurrent,
                agent.max_calls,
                sorted(agent.models),
            ]
            for name, agent in self.agents.items()
        }
        profiles = {
            name: {
                **p.model_dump(
                    mode="json",
                    exclude={
                        key
                        for key in ("claude_executable", "codex_executable")
                        if getattr(p, key) is None
                    },
                ),
                "classes": sorted(p.classes),
            }
            for name, p in self.profiles.items()
        }
        return digest(
            [
                self.version,
                str(self.hermes_executable),
                agents,
                profiles,
                self.primary,
                self.approved_fallback,
                self.health_seconds,
                self.max_rounds,
            ]
        )


class Proposal(PolicyModel):
    assignments: dict[Role, Name] = Field(default_factory=dict)
    kind: Kind
    mode: Mode | None = None


DeliverableKind = Literal["none", "files", "report"]


def no_delivery(value: object) -> bool:
    return value == "none"


class TeamRequest(PolicyModel):
    objective: Objective
    deliverable_kind: DeliverableKind = Field(default="none", exclude_if=no_delivery)
    kind: Kind | None = None
    single_role: Role | None = None
    account_reads: dict[Role, tuple[Name, ...]] = Field(default_factory=dict)
    mode: Mode | None = None
    data_class: DataClass = DEFAULT_TASK_DATA_CLASS
    assignments: dict[Role, Name] = Field(default_factory=dict)
    models: dict[Role, Name] = Field(default_factory=dict)
    rounds: int = Field(default=2, ge=1, le=3)
    resources: tuple[
        Annotated[
            str,
            Field(pattern=r"^(desktop:[1-9][0-9]{0,2}|browser:[A-Za-z0-9_-]{1,80})$"),
        ],
        ...,
    ] = ()

    @classmethod
    def from_record(cls, value: object) -> "TeamRequest":
        # Before the public default, a stored task without a grade meant internal.
        return cls.model_validate({"data_class": "internal", **document(value)})

    def task_kind(self) -> Kind:
        if self.kind is not None:
            return self.kind
        if self.resources and self.mode != "study" and not self.requests_study():
            return "browser" if self.resources[0].startswith("browser:") else "desktop"
        patterns: tuple[tuple[Kind, str], ...] = (
            ("audit", r"安全审[核计查]|security (?:audit|review)"),
            ("bug", r"修复|修bug|修错|\b(?:bug|debug|regression)\b|\bfix\b"),
            ("desktop", r"桌面|desktop|computer use"),
            ("browser", r"浏览器|网页操作|browser|navigate to"),
            ("research", r"多来源|调研|多源|research|multiple sources"),
            (
                "analysis",
                r"数学分析|量化|辩论|debate|mathematical analysis|quantitative",
            ),
            ("small_change", r"小改|小修改|small change|minor edit"),
            ("development", r"完整开发|开发|实现|implement|develop|build a"),
        )
        for kind, pattern in patterns:
            if re.search(pattern, self.objective, re.IGNORECASE):
                return kind
        return "question"

    def requests_study(self) -> bool:
        return bool(
            re.search(
                r"(?:比较|对比|研究|调研|compare|research).*(?:采购建议|生成.{0,8}报告|recommendation|reviewed report|并行实现|并行开发|parallel implementation|回测|backtest)",
                self.objective,
                re.IGNORECASE | re.DOTALL,
            )
        )

    def study_role(self) -> Literal["researcher", "engineer"]:
        if self.task_kind() in ("small_change", "development", "bug") or (
            self.kind is None
            and re.search(
                r"并行实现|并行开发|parallel implementation|回测|backtest",
                self.objective,
                re.IGNORECASE,
            )
        ):
            return "engineer"
        return "researcher"

    def planned(self, proposal: Proposal) -> "TeamRequest":
        if self.mode == "editorial":
            return self  # The commissioning product already binds every editorial stage.
        mode = self.mode or ("study" if self.requests_study() else proposal.mode)
        kind = self.kind or proposal.kind
        if self.kind is None and self.resources and mode != "study":
            kind = self.task_kind()
        if mode == "study" and self.kind is None and self.study_role() == "engineer":
            kind = "development"
        return self.model_copy(
            update={
                "kind": kind,
                "mode": mode,
                "assignments": {**proposal.assignments, **self.assignments},
            }
        )


def bounded_response(text: str) -> str | None:
    return {
        "你好": "你好，请告诉我任务目标。",
        "hello": "Hello. What would you like to work on?",
        "/help": "请提供任务目标，或使用 status 查询进度。",
    }.get(text.strip().casefold())


def safe_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", value):
        raise ValueError("Invalid identifier")
    return value
