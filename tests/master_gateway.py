"""Exercise the MCP gateway with the official client and a real stdio subprocess."""

import subprocess
import sys
import unittest
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import cast

import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from core.documents import document
from core.master_tool_guard import (
    DEFAULT_POLICY,
    GATEWAY,
    check_tool_list,
    load_allowed_operations,
)
from tests.workspace import WorkspaceTest

MODULE = "tools.orchestrator_mcp.server"
ROOT = DEFAULT_POLICY.parents[1]


class MasterGatewayTest(unittest.IsolatedAsyncioTestCase, WorkspaceTest):
    @property
    def policy(self) -> Path:
        return self.root / "policy.yaml"

    def configure(self, **overrides: object) -> None:
        policy = document(cast(object, yaml.safe_load(DEFAULT_POLICY.read_text(encoding="utf-8"))))
        document(policy["master_tools"]).update(overrides)
        _ = self.policy.write_text(yaml.safe_dump(policy), encoding="utf-8")

    @asynccontextmanager
    async def connect(self, policy: Path):
        params = StdioServerParameters(command=sys.executable, cwd=ROOT, args=[
            "-B", "-m", MODULE, "--config", str(policy), "--codex-home", str(self.root),
        ])
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=10)) as client,
        ):
            info = await client.initialize()
            self.assertEqual(info.serverInfo.name, GATEWAY)
            yield client

    async def test_client_lists_and_calls_only_configured_tools(self):
        async with self.connect(DEFAULT_POLICY) as client:
            tools = await client.list_tools()
            self.assertIsNone(tools.nextCursor)
            check_tool_list(load_allowed_operations(DEFAULT_POLICY), GATEWAY, (tool.name for tool in tools.tools))
            self.assertEqual([tool.name for tool in tools.tools], ["list_agents"])
            self.assertEqual(tools.tools[0].inputSchema, {
                "type": "object", "properties": {}, "additionalProperties": False,
            })
            for name, arguments in [("submit_plan", {}), ("list_agents", {"user_id": "someone"})]:
                self.assertTrue((await client.call_tool(name, arguments)).isError)
            result = await client.call_tool("list_agents", {})
            self.assertFalse(result.isError)
            self.assertEqual(result.structuredContent, {"agents": [
                {"id": "codex", "engine": "codex", "roles": ["engineer", "reviewer"]},
            ]})
            self.assertNotIn(str(self.root), str(result.content))

    async def test_direct_call_with_empty_allowlist_is_denied_before_discovery(self):
        self.configure(allowed_operations=[])
        async with self.connect(self.policy) as client:
            result = await client.call_tool("list_agents", {})
            self.assertTrue(result.isError)
            self.assertIsNone(result.structuredContent)
            self.assertEqual((await client.list_tools()).tools, [])

    def test_missing_handler_prevents_startup(self):
        self.configure(allowed_operations=["list_agents", "submit_plan"])
        result = subprocess.run([sys.executable, "-B", "-m", MODULE, "--config", str(self.policy)],
                                cwd=ROOT, input="", text=True, capture_output=True, timeout=15, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("submit_plan", result.stderr)

    def test_rejects_ambiguous_or_permissive_configuration(self):
        for overrides in [
            {"default": "allow"}, {"fail_closed": False}, {"fail_closed": 1},
            {"allowed_gateway": "other"}, {"native_tools": ["terminal"]},
            {"allowed_operations": "list_agents"}, {"allowed_operations": ["list_agents", "list_agents"]},
            {"unrecognized": True},
        ]:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.configure(**overrides)
                _ = load_allowed_operations(self.policy)
        _ = self.policy.write_text(DEFAULT_POLICY.read_text() + "  allowed_operations: []\n")
        with self.assertRaisesRegex(ValueError, "unique"):
            _ = load_allowed_operations(self.policy)

    def test_inventory_must_match_gateway_and_names_exactly(self):
        allowed = frozenset({"list_agents"})
        for gateway, names in [(GATEWAY, []), (GATEWAY, ["list_agents", "terminal"]),
                               (GATEWAY, ["list_agents", "list_agents"]), ("other", ["list_agents"])]:
            with self.subTest(gateway=gateway, names=names), self.assertRaises(ValueError):
                check_tool_list(allowed, gateway, names)
