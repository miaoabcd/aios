"""Explicit stdio servers admitted by the controller for one engineering turn."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol


class BrowserCheck(Protocol):
    origin: str
    title: str


@dataclass(frozen=True)
class StdioTool:
    command: str
    args: tuple[str, ...]
    env: dict[str, str]
    # Controller metadata only. A temporary scheduler grant must not change
    # the identity of the configured tool whose capability we verify.
    schedule_probe: BrowserCheck | None = None
    binding: "StdioTool | None" = None

    def config(self) -> dict[str, object]:
        return {"command": self.command, "args": list(self.args), "env": self.env}


def cli_tool_args(engine: str, servers: Mapping[str, StdioTool] | None) -> list[str]:
    if not servers:
        return []
    if engine == "claude":
        return [
            "--mcp-config",
            json.dumps({"mcpServers": {k: v.config() for k, v in servers.items()}}),
            "--allowedTools",
            ",".join("mcp__" + key + "__*" for key in servers),
        ]
    options: list[str] = []
    for key, server in servers.items():
        prefix = "mcp_servers." + key
        fields: dict[str, object] = {"command": server.command, "args": server.args}
        fields.update({"env." + name: value for name, value in server.env.items()})
        if key.startswith("browser-"):
            # The assigned project's broker validates the destination on every navigation.
            fields["tools.browser_navigate.approval_mode"] = "approve"
        for field, value in fields.items():
            options += [
                "-c",
                prefix + "." + field + "=" + json.dumps(value, ensure_ascii=False),
            ]
    return options
