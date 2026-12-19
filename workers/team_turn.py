"""Run one bounded collaboration turn. Results are always taken from CLI output."""

from collections.abc import Mapping
from pathlib import Path

from core.team_policy import Agent
from workers._process import CommandOutput, command_wrapper
from workers.antigravity import run_agy
from workers.claude import run_claude
from workers.codex import run_codex
from workers.mcp import StdioTool
from workers.native_runtime import native_runtime
from workers.reply import WorkerReply


def run_turn(
    agent: Agent,
    prompt: str,
    workspace: Path,
    logs: Path,
    path: str,
    timeout: float,
    model: str | None = None,
    tools: Mapping[str, StdioTool] | None = None,
    *,
    effort: str | None = None,
    response_schema: dict[str, object] | None = None,
) -> WorkerReply:
    with native_runtime(agent, workspace, path, tools, timeout) as (wrap, bound):
        token = command_wrapper.set(wrap)
        try:
            return _turn(
                agent,
                prompt,
                workspace,
                logs,
                path,
                timeout,
                model,
                bound,
                response_schema,
                effort,
            )
        finally:
            command_wrapper.reset(token)


def _turn(
    agent: Agent,
    prompt: str,
    workspace: Path,
    logs: Path,
    path: str,
    timeout: float,
    model: str | None = None,
    tools: Mapping[str, StdioTool] | None = None,
    response_schema: dict[str, object] | None = None,
    effort: str | None = None,
) -> WorkerReply:
    if agent.engine == "gemini":
        return run_agy(agent, prompt, workspace, logs, path, timeout, model, effort)
    if model and model not in agent.models:
        raise ValueError("Worker model is outside its allowlist")
    if agent.engine == "claude":
        return run_claude(
            prompt,
            workspace,
            logs,
            worker_home=agent.home,
            worker_path=path,
            timeout=timeout,
            read_only=True,
            model=model,
            effort=effort,
            servers=tools,
            response_schema=response_schema,
        )
    capture = run_codex(
        prompt,
        workspace,
        logs,
        worker_home=agent.home,
        worker_path=path,
        timeout=timeout,
        read_only=True,
        model=model,
        effort=effort,
        servers=tools,
    )
    turn = capture.parse_turn()
    output = CommandOutput(capture.returncode, capture.stdout_path, capture.stderr_path)
    return WorkerReply(output, turn.status, turn.final_message, turn.error)
