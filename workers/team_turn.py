"""Run one bounded collaboration turn. Results are always taken from CLI output."""

from collections.abc import Mapping
from pathlib import Path

from core.documents import load_document
from core.team_policy import Agent
from workers._process import CommandOutput, capture_command, command_wrapper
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
    with native_runtime(agent, workspace, path, tools, timeout, effort=effort) as (wrap, bound):
        token = command_wrapper.set(wrap)
        try:
            return _turn(agent, prompt, workspace, logs, path, timeout, model, bound, response_schema, effort)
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
    if agent.engine == "codex":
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
        output = CommandOutput(
            capture.returncode, capture.stdout_path, capture.stderr_path
        )
        return WorkerReply(output, turn.status, turn.final_message, turn.error)
    if tools:
        raise ValueError("Gemini text worker cannot use GUI resources")
    policy = Path(__file__).resolve().parents[1] / "config/gemini-readonly.toml"
    command = [
        "gemini",
        "--skip-trust",
        "--approval-mode",
        "plan",
        "--admin-policy",
        str(policy),
        "--extensions",
        "none",
        "--output-format",
        "json",
        *(["--model", model] if model else []),
        "--prompt",
        "Answer the task supplied on stdin.",
    ]
    output = capture_command(
        command,
        prompt,
        workspace,
        logs,
        worker_home=agent.home,
        worker_path=path,
        timeout=timeout,
        stdout_name="stdout.json",
    )
    if output.returncode:
        return WorkerReply(output, "process_failed", error="Gemini CLI failed")
    try:
        reply = load_document(output.stdout_path.read_bytes())
    except ValueError:
        return WorkerReply(output, "invalid_output", error="Invalid Gemini JSON")
    answer = reply.get("response")
    if reply.get("error") or not isinstance(answer, str) or not answer.strip():
        return WorkerReply(output, "invalid_output", error="Missing Gemini response")
    return WorkerReply(output, "completed", text=answer)
