"""Controller-owned routing rules and schema for versioned collaboration policies."""

import hashlib
import json
import re
from pathlib import Path
from typing import Annotated, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.identifiers import Name, Objective

Mode = Literal["single", "pipeline", "parallel", "debate", "review_repair"]
Role = Literal[
    "pm", "architect", "engineer", "reviewer", "qa", "researcher", "operator"
]
Engine = Literal["codex", "claude", "gemini"]
DataClass = Literal["public", "internal", "restricted"]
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

    @model_validator(mode="after")
    def check_origin(self):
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


class Profile(PolicyModel):
    provider: Name
    model: Name
    auth: Literal["api_key", "oauth", "local"]
    endpoint: str
    credential_file: Path | None = None
    quota_group: Name
    classes: frozenset[DataClass] = frozenset({"public"})
    max_calls: int = Field(50, ge=1, le=1000000)
    token_budget: int | None = Field(None, gt=0)
    max_seconds: int = Field(20, ge=1, le=120)
    enabled: bool = True

    @model_validator(mode="after")
    def secure_endpoint(self):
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
        groups: dict[str, tuple[int, int | None]] = {}
        owners: dict[Path, tuple[str, str]] = {}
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
            name: {**p.model_dump(mode="json"), "classes": sorted(p.classes)}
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


class TeamRequest(PolicyModel):
    objective: Objective
    kind: Kind | None = None
    single_role: Role | None = None
    account_reads: dict[Role, tuple[Name, ...]] = Field(default_factory=dict)
    mode: Mode | None = None
    data_class: DataClass = "internal"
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

    def task_kind(self) -> Kind:
        if self.kind is not None:
            return self.kind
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

    def planned(self, proposal: Proposal) -> "TeamRequest":
        return self.model_copy(
            update={
                "kind": self.kind or proposal.kind,
                "mode": self.mode or proposal.mode,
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
