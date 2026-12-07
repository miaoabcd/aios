"""Ask an ephemeral, environment-free Codex CLI thread for one planning decision."""

import asyncio
import json
from collections import deque
from pathlib import Path

from core.documents import Document, document, is_document, load_document, string_field
from core.native_login import login_path, private_login
from core.planning_cli import CliFault, cli_process, planning_message, planning_prompt
from core.team_policy import Profile

HOSTS = ("chatgpt.com",)
DISABLED = (
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "hooks",
    "multi_agent",
    "multi_agent_v2",
    "computer_use",
    "code_mode",
    "code_mode_host",
    "view_image",
    "image_generation",
    "skill_search",
)


def login_file() -> Path:
    login = login_path("codex")
    if not private_login(login):
        raise CliFault("AUTH_REQUIRED")
    return login


def codex_login(home: Path) -> list[str]:
    (home / ".codex").mkdir(mode=0o700)
    return ["--ro-bind", str(login_file()), "/home/desktop/.codex/auth.json"]


def failure(error: object) -> CliFault:
    detail = str(error).lower()
    if any(
        key in detail for key in ("modelnotfound", "model_not_found", "model not found")
    ):
        return CliFault("MODEL_UNAVAILABLE")
    if any(
        key in detail
        for key in (
            "401",
            "403",
            "unauthorized",
            "refresh token",
            "refresh_token",
            "not logged",
            "authentication",
        )
    ):
        return CliFault("AUTH_REQUIRED")
    if any(
        key in detail
        for key in ("429", "ratelimit", "rate limit", "usagelimit", "usage limit")
    ):
        return CliFault("RATE_LIMIT")
    return CliFault("SERVICE_ERROR")


class Protocol:
    def __init__(self, proc: asyncio.subprocess.Process):
        if not proc.stdin or not proc.stdout:
            raise CliFault("CLI_UNAVAILABLE")
        self.writer: asyncio.StreamWriter = proc.stdin
        self.reader: asyncio.StreamReader = proc.stdout
        self.early: deque[Document] = deque()

    async def send(self, msg: Document) -> None:
        self.writer.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())
        await self.writer.drain()

    async def receive(self) -> Document:
        line = await self.reader.readline()
        if not line:
            raise CliFault("SERVICE_ERROR")
        msg = load_document(line)
        if "method" in msg and "id" in msg:
            raise CliFault("UNEXPECTED_TOOL")
        return msg

    async def request(self, i: int, method: str, params: Document) -> Document:
        await self.send({"id": i, "method": method, "params": params})
        while True:
            msg = await self.receive()
            if msg.get("id") == i:
                if "error" in msg:
                    raise failure(msg["error"])
                return document(msg["result"])
            if method == "turn/start":
                self.early.append(msg)

    async def initialize(self) -> None:
        _ = await self.request(
            1,
            "initialize",
            {
                "clientInfo": {"name": "hermes_planner", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        await self.send({"method": "initialized"})

    async def account(self, *, refresh: bool) -> None:
        response = await self.request(4, "account/read", {"refreshToken": refresh})
        account = response.get("account")
        if not is_document(account) or account.get("type") != "chatgpt":
            raise CliFault("AUTH_REQUIRED")


def server_arguments() -> list[str]:
    args = [
        "app-server",
        "--listen",
        "stdio://",
        "-c",
        'web_search="disabled"',
        "-c",
        "analytics.enabled=false",
        "-c",
        "feedback.enabled=false",
    ]
    for feature in DISABLED:
        args.extend(["--disable", feature])
    return args


async def refresh_login(profile: Profile) -> None:
    # Only the native account RPC can renew the shared login. This process receives no task.
    def account_store(_: Path) -> list[str]:
        return ["--bind", str(login_file().parent), "/home/desktop/.codex"]

    async with cli_process(
        profile.codex_executable,
        (*HOSTS, "auth.openai.com"),
        server_arguments(),
        account_store,
    ) as proc:
        rpc = Protocol(proc)
        await rpc.initialize()
        await rpc.account(refresh=True)


async def decision(
    profile: Profile, instruction: str, prompt: str
) -> tuple[str, int | None, str]:
    async with cli_process(
        profile.codex_executable, HOSTS, server_arguments(), codex_login
    ) as proc:
        rpc = Protocol(proc)
        await rpc.initialize()
        await rpc.account(refresh=False)
        thread = await rpc.request(
            2,
            "thread/start",
            {
                "model": profile.model,
                "modelProvider": "openai",
                "cwd": "/job",
                "baseInstructions": instruction,
                "ephemeral": True,
                "approvalPolicy": "never",
                "sandbox": "read-only",
                "environments": [],
                "dynamicTools": [],
            },
        )
        selected = string_field(thread, "model")
        if selected != profile.model:
            raise CliFault("MODEL_MISMATCH")
        thread_id = string_field(document(thread["thread"]), "id")
        started = await rpc.request(
            3,
            "turn/start",
            {
                "threadId": thread_id,
                "environments": [],
                "input": [{"type": "text", "text": prompt}],
            },
        )
        turn_id = string_field(document(started["turn"]), "id")
        result: str | None = None
        tokens: int | None = None
        while True:
            event = rpc.early.popleft() if rpc.early else await rpc.receive()
            method = event.get("method")
            params = document(event.get("params", {}))
            if (
                params.get("threadId") != thread_id
                or params.get("turnId", turn_id) != turn_id
            ):
                continue
            if method == "model/rerouted":
                if params.get("toModel") != selected:
                    raise CliFault("MODEL_MISMATCH")
            elif method == "thread/tokenUsage/updated":
                value = document(document(params["tokenUsage"])["total"]).get(
                    "totalTokens"
                )
                if type(value) is int and value >= 0:
                    tokens = value
            elif method in ("item/started", "item/completed"):
                item = document(params["item"])
                kind = item.get("type")
                if kind not in ("userMessage", "agentMessage", "reasoning"):
                    raise CliFault("UNEXPECTED_TOOL")
                if (
                    method == "item/completed"
                    and kind == "agentMessage"
                    and item.get("phase") != "commentary"
                ):
                    result = string_field(item, "text")
            elif method == "turn/completed":
                turn = document(params["turn"])
                if turn.get("id") != turn_id:
                    continue
                if turn.get("status") != "completed":
                    raise failure(turn.get("error"))
                if not result:
                    raise CliFault("INVALID_OUTPUT")
                return result, tokens, selected


async def authenticated_decision(
    profile: Profile, instruction: str, prompt: str
) -> tuple[str, int | None, str]:
    try:
        return await decision(profile, instruction, prompt)
    except CliFault as exc:
        if str(exc) != "AUTH_REQUIRED":
            raise
    await refresh_login(profile)
    return await decision(profile, instruction, prompt)


def codex_message(
    profile: Profile, payload: Document
) -> tuple[Document, int | None, str]:
    instruction, prompt = planning_prompt(payload)
    try:
        result, tokens, model = asyncio.run(
            asyncio.wait_for(
                authenticated_decision(profile, instruction, prompt),
                profile.max_seconds,
            )
        )
    except asyncio.TimeoutError as exc:
        raise CliFault("SERVICE_ERROR") from exc
    return planning_message(result, payload.get("tools")), tokens, model
