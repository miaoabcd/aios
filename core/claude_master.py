"""Run the installed subscription CLI as a tool-free model for Hermes."""

import asyncio
import os
from pathlib import Path

from core.documents import Document, document, is_document, load_document, string_field
from core.native_login import login_path
from core.planning_cli import CliFault, cli_process, planning_message, planning_prompt
from core.team_policy import Profile

# Native sign-in, token renewal and inference all stay in the official client.
HOSTS = (
    "api.anthropic.com",
    "platform.claude.com",
    "console.anthropic.com",
    "claude.ai",
)


def claude_login(_: Path) -> list[str]:
    config = login_path("claude").parent
    if (
        not config.is_dir()
        or config.resolve() != config
        or config.stat().st_uid != os.getuid()
    ):
        raise CliFault("AUTH_REQUIRED")
    return [
        "--bind",
        str(config),
        "/home/desktop/.claude",
        "--setenv",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "1",
        "--setenv",
        "NODE_USE_ENV_PROXY",
        "1",
    ]


async def run_cli(profile: Profile, prompt: str, instruction: str) -> Document:
    args = [
        "-p",
        "--model",
        profile.model,
        "--safe-mode",
        "--tools",
        "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
        "--output-format",
        "json",
        "--system-prompt",
        instruction,
    ]
    async with cli_process(
        profile.claude_executable, HOSTS, args, claude_login
    ) as proc:
        try:
            raw, _ = await asyncio.wait_for(
                proc.communicate(prompt.encode()), profile.max_seconds
            )
        except asyncio.TimeoutError as exc:
            raise CliFault("SERVICE_ERROR") from exc
    if not raw.strip():
        raise CliFault("SERVICE_ERROR")
    envelope = load_document(raw)
    if (
        proc.returncode
        or envelope.get("is_error") is not False
        or envelope.get("subtype") != "success"
    ):
        error = str(envelope.get("result", "")).lower()
        if any(
            term in error
            for term in ("not logged in", "login", "authentication", "401", "403")
        ):
            raise CliFault("AUTH_REQUIRED")
        if any(
            term in error
            for term in ("429", "rate limit", "usage limit", "hit your limit")
        ):
            raise CliFault("RATE_LIMIT")
        raise CliFault("PROVIDER_ERROR")
    return envelope


def claude_message(
    profile: Profile, payload: Document
) -> tuple[Document, int | None, str]:
    instruction, prompt = planning_prompt(payload)
    envelope = asyncio.run(run_cli(profile, prompt, instruction))
    if envelope.get("type") != "result" or profile.model not in document(
        envelope.get("modelUsage")
    ):
        raise CliFault("MODEL_MISMATCH")
    result = string_field(envelope, "result")
    message = planning_message(result, payload.get("tools"))
    usage = envelope.get("usage")
    tokens: int | None = None
    if is_document(usage):
        counts = [
            usage.get("input_tokens"),
            usage.get("output_tokens"),
            usage.get("cache_creation_input_tokens", 0),
            usage.get("cache_read_input_tokens", 0),
        ]
        if all(type(value) is int and value >= 0 for value in counts):
            tokens = sum(value for value in counts if isinstance(value, int))
    return message, tokens, profile.model
