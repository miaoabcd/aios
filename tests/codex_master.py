"""Exercise the Codex native planning protocol, failover and administrator model edits."""

import hashlib
import os
import time
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.main import application
from core.control import Access
from core.documents import load_document
from core.model_manager import ModelFault, ModelManager, WaitingMaster
from core.team_policy import Agent, Management, Proposal, digest
from tests.control_runtime import ManagementFixture
from tests.team_runtime import provider
from tools.hermes_team import ManagementCall


class CodexMasterTests(ManagementFixture):
    def cli_manager(self, engine: str) -> tuple[ModelManager, Path]:
        config = Management.model_validate(
            {
                "version": "login-recovery",
                "primary": engine,
                "agents": {},
                "profiles": {
                    engine: {
                        "provider": engine,
                        "model": engine + "-test",
                        "auth": engine + "_cli",
                        "quota_group": engine + "-" + self.root.name,
                        engine + "_executable": "/opt/" + engine,
                    }
                },
            }
        )
        sandbox = self.root / ("dummy-" + engine)
        key = "CODEX_HOME" if engine == "codex" else "CLAUDE_CONFIG_DIR"
        previous = os.environ.get(key)
        if previous is None:
            self.addCleanup(os.environ.pop, key, None)
        else:
            self.addCleanup(os.environ.__setitem__, key, previous)
        os.environ[key] = str(sandbox)
        login = sandbox / ("auth.json" if engine == "codex" else ".credentials.json")
        login.parent.mkdir(parents=True, exist_ok=True)
        login.touch(mode=0o600)
        return ModelManager(self.db, config), login

    def test_cli_relogin_retries_next_request_without_resetting_limits(self):
        answer = (
            {
                "choices": [
                    {"message": {"content": '{"kind":"question","mode":"single"}'}}
                ]
            },
            2,
            "test",
        )
        for name in ("claude", "codex"):
            manager, login = self.cli_manager(name)
            ident = manager.health_key(name, manager.profile(name))
            with patch.object(
                manager, "_call", side_effect=[ModelFault("AUTH_REQUIRED"), answer]
            ) as send:
                for request in ("expired", "unchanged"):
                    with self.assertRaises(WaitingMaster):
                        _ = manager.decide(request, "public", {}, Proposal)
                self.assertEqual(send.call_count, 1)
                replacement = login.with_suffix(".new")
                replacement.touch(mode=0o600)
                _ = replacement.replace(login)
                _ = manager.decide("new-login", "public", {}, Proposal)
                self.assertEqual(send.call_count, 2)
                self.assertIsNotNone(
                    self.db.model_health.find_one({"_id": ident, "state": "ok"})
                )
            with patch.object(
                manager, "_call", side_effect=ModelFault("RATE_LIMIT", 300)
            ) as send:
                with self.assertRaises(WaitingMaster):
                    _ = manager.decide("limited", "public", {}, Proposal)
                login.touch()
                with self.assertRaises(WaitingMaster):
                    _ = manager.decide(
                        "still-limited", "public", {}, Proposal, probe=name
                    )
                self.assertEqual(send.call_count, 1)

    def test_old_auth_sleep_and_same_login_probe(self):
        manager, login = self.cli_manager("codex")
        ident = manager.health_key("codex", manager.profile("codex"))
        now = time.time()
        for elapsed, probe in ((2, None), (31, None), (0, "codex")):
            _ = self.db.model_health.replace_one(
                {"_id": ident},
                {
                    "_id": ident,
                    "state": "AUTH_REQUIRED",
                    "checked": now - elapsed,
                    "until": now + 3500,
                },
                upsert=True,
            )
            if elapsed == 31:
                os.utime(login, (now - 100, now - 100))
            with (
                patch.object(
                    manager, "_call", side_effect=ModelFault("AUTH_REQUIRED")
                ) as send,
                self.assertRaises(WaitingMaster),
            ):
                _ = manager.decide("test", "public", {}, Proposal, probe=probe)
            self.assertEqual(send.call_count, 1)
            health = self.db.model_health.find_one({"_id": ident}) or {}
            self.assertLessEqual(
                float(str(health["until"])) - float(str(health["checked"])), 30
            )

    def test_worker_changes_keep_verified_master_selections(self):
        policy = Management.model_validate(
            {
                "version": "test",
                "primary": "primary",
                "approved_fallback": "alternate",
                "agents": {},
                "profiles": {
                    name: {
                        "auth": "claude_cli",
                        "provider": "claude",
                        "model": "claude-base",
                        "quota_group": "a",
                        "claude_executable": "/opt/claude",
                    }
                    for name in ("primary", "alternate")
                },
            }
        )
        manager = ModelManager(self.db, policy)
        legacy = digest(["claude-cli-model", policy.fingerprint(), "primary"])
        _ = self.db.model_selection.insert_one({"_id": legacy, "model": "claude-old"})
        self.assertEqual(manager.profile("primary").model, "claude-old")
        _ = self.db.model_selection.update_one(
            {"_id": manager.model_override_key("primary")},
            {"$set": {"model": "claude-tested"}},
            upsert=True,
        )
        _ = self.db.model_selection.insert_one(
            {"_id": manager.selection_key(), "profile": "alternate"}
        )
        agent = Agent(
            engine="codex",
            home=self.root / "extra",
            roles=frozenset({"researcher"}),
            max_calls=10,
            max_concurrent=1,
        )
        changed = policy.model_copy(update={"agents": {"extra": agent}})
        updated = ModelManager(self.db, changed)
        self.assertNotEqual(changed.fingerprint(), policy.fingerprint())
        self.assertEqual(updated.profile("primary").model, "claude-tested")
        self.assertEqual(updated.profile("alternate").model, "claude-base")
        self.assertEqual(updated.selection().get("profile"), "alternate")
        other = changed.model_copy(update={"version": "other"})
        self.assertEqual(
            ModelManager(self.db, other).profile("primary").model, "claude-base"
        )
        self.assertFalse(ModelManager(self.db, other).selection())

    fixture: ClassVar[str] = """#!/usr/bin/python3
import json, os, pathlib, sys
assert sys.argv[1] == "app-server"
assert os.getcwd() == "/job" and "AIOS_MONGO_URI" not in os.environ
assert "--disable" in sys.argv and "shell_tool" in sys.argv
home=pathlib.Path.home()/".codex"
def send(**msg):
    print(json.dumps(msg), flush=True)
for line in sys.stdin:
    req=json.loads(line)
    method=req["method"]
    if method=="initialized": continue
    i=req["id"]
    p=req["params"]
    if method=="initialize":
        assert p["capabilities"]["experimentalApi"]
        send(id=i,result={})
    elif method=="account/read":
        if p["refreshToken"]:
            assert not (home/"only-host").exists()
            assert not (home/"config.toml").exists()
            (home/"config.toml").write_text('model_reasoning_effort = "low"')
            (home/"auth.json").write_text("fixture")
        send(id=i,result={"account": {"type":"chatgpt"}})
    elif method=="thread/start":
        assert p["ephemeral"] and p["environments"]==[] and p["approvalPolicy"]=="never" and p["sandbox"]=="read-only"
        assert p["config"]["model_reasoning_effort"] == "medium"
        assert not (home/"only-host").exists()
        assert (home/"auth.json").read_text() in ("fixture","stale")
        model=p["model"]
        send(id=i,result={"thread":{"id":"t"},"model":model})
    elif method=="turn/start":
        assert p["environments"]==[]
        ctx={"threadId":"t","turnId":"u"}
        if model=="gpt-rerouted":
            send(method="model/rerouted",params={**ctx,"toModel":"gpt-other"})
        send(id=i,result={"turn":{"id":"u"}})
        if (home/"auth.json").read_text()=="stale":
            send(method="turn/completed",params={**ctx,"turn":{"id":"u","status":"failed","error":{"message":"401 unauthorized"}}})
            continue
        material=json.loads(p["input"][0]["text"])
        assert "restricted-sentinel" not in str(material)
        tools=material["available_functions"]
        answer={"name":tools[0]["function"]["name"],"arguments":{}} if tools else {"kind":"question","mode":"single"}
        item={"type":"agentMessage","phase":"final_answer","text":json.dumps(answer)}
        if model=="gpt-tool": item={"type":"commandExecution"}
        send(method="item/completed",params={**ctx,"item":item})
        send(method="thread/tokenUsage/updated",params={**ctx,"tokenUsage":{"total":{"totalTokens":12}}})
        send(method="turn/completed",params={**ctx,"turn":{"id":"u","status":"completed"}})
"""

    def test_failover_login_model_and_tool_receipts(self):
        ctl = self.control()
        login = Path.home() / ".codex"
        login.mkdir(parents=True)
        (login / "auth.json").touch(mode=0o600)
        _ = (login / "auth.json").write_text("stale")
        _ = (login / "config.toml").write_text('model_reasoning_effort = "xhigh"')
        (login / "only-host").touch()
        exe = self.root / "codex"
        _ = exe.write_text(self.fixture)
        exe.chmod(0o700)
        with provider(503) as (url, attempts):
            policy = Management.model_validate(
                {
                    "version": "step5",
                    "agents": {},
                    "primary": "main",
                    "approved_fallback": "sol",
                    "profiles": {
                        "main": {
                            "auth": "local",
                            "model": "test",
                            "provider": "local",
                            "endpoint": url,
                            "quota_group": "main",
                            "classes": ["public", "internal"],
                        },
                        "sol": {
                            "auth": "codex_cli",
                            "codex_executable": exe,
                            "model": "gpt-6.2-sol",
                            "provider": "openai",
                            "quota_group": "sol",
                            "classes": ["public", "internal"],
                        },
                    },
                }
            )
            manager = ModelManager(self.db, policy)
            tool = "mcp__aios_orchestrator__list_agents"
            result = manager.decide(
                "step5-failover",
                "internal",
                {},
                ManagementCall,
                tools=[{"type": "function", "function": {"name": tool}}],
            )
            self.assertEqual(result.name, tool)
            self.assertEqual(len(attempts), 2)
            self.assertIsNotNone(
                self.db.model_usage.find_one(
                    {
                        "run_id": "step5-failover",
                        "fallback": True,
                        "actual_model": "gpt-6.2-sol",
                        "selection_reason": "approved fallback",
                        "tokens": 12,
                        "status": "ok",
                    }
                )
            )
            self.assertEqual((login / "auth.json").read_text(), "fixture")
            self.assertEqual(
                (login / "config.toml").read_text(), 'model_reasoning_effort = "xhigh"'
            )
            with self.assertRaises(WaitingMaster):
                _ = manager.decide(
                    "restricted",
                    "restricted",
                    {"objective": "restricted-sentinel"},
                    Proposal,
                )
            self.assertEqual(
                self.db.model_usage.count_documents({"run_id": "restricted"}), 0
            )
            token = "codex-model-admin" * 3
            access = Access(
                tokens={hashlib.sha256(token.encode()).hexdigest(): ctl.actor}
            )
            with TestClient(
                application(self.db, ctl.cfg, policy, access),
                headers={"Authorization": "Bearer " + token},
            ) as http:
                path = "/admin/models/sol/codex-model?project=p"
                for candidate in ("gpt-rerouted", "gpt-tool"):
                    self.assertEqual(
                        http.put(path, json={"model": candidate}).status_code, 409
                    )
                self.assertEqual(manager.profile("sol").model, "gpt-6.2-sol")
                self.assertEqual(
                    http.put(path, json={"model": "gpt-another"}).status_code, 200
                )
                self.assertEqual(
                    ModelManager(self.db, policy).profile("sol").model, "gpt-another"
                )
                info = load_document(http.get("/models?project=p").content)
                self.assertEqual((info["selected"], info["fallback"]), ("main", "sol"))
