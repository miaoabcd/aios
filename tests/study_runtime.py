"""Replay the documented research scenario with deterministic workers and genuine GUI receipts."""

import hashlib
import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from textwrap import dedent
from typing import ClassVar
from unittest.mock import patch

from pydantic import SecretStr

from core.accounts import Accounts, AccountSpec
from core.documents import document, string_field
from core.team_policy import TeamRequest
from tests.control_runtime import platform
from tests.team_runtime import CollaborationFixture
from workflows.collaboration import Collaboration
from workflows.publishing import Publishing

FIXTURES = Path(__file__).parent / "fixtures"


class StudyTests(CollaborationFixture):
    capacity: ClassVar[int] = 2

    def test_two_authorized_workers_read_a_bound_api_resource(self):
        policy = self.policy()
        with (
            platform() as (origin, _, _),
            patch.dict(
                os.environ,
                {
                    "AIOS_STATE_DIR": str(self.root / "state"),
                    "HOME": str(self.root / "private"),
                },
            ),
        ):
            first = self.setup_team(policy, "read-codex")
            service = Publishing(Accounts(self.db, first.ctx, policy))
            spec = AccountSpec(
                id=self.root.name,
                platform="generic_api",
                origin=origin,
                external_user_id="123",
                credential_ref="reader",
                policy_version=policy.version,
                grants={"researcher": ["read"]},
            )
            _ = service.accounts.register(spec)
            vault = service.vault(spec)
            vault.keys.create(1)
            _ = vault.store(SecretStr("generic-fixture"), 1)
            _ = service.authorize(spec.id)
            for name in ("codex", "claude"):
                path = self.root / "bin" / name
                program = path.read_text().replace(
                    "    answer=json.dumps(answer)",
                    "    assert 'generic-fixture' not in task\n    answer['text']=next(iter(material['account_observations'].values()))['text']\n    answer=json.dumps(answer)",
                )
                _ = path.write_text(program)
                team = Collaboration(
                    self.db, self.cfg.context("p", "read-" + name), policy
                )
                req = TeamRequest(
                    objective="Summarize the registered resource",
                    mode="single",
                    assignments={"researcher": name},
                    account_reads={"researcher": (spec.id,)},
                )
                _ = team.submit(req, {})
                self.assertEqual(self.dispatch(team), "completed")
                self.assertEqual(
                    team.proof("researcher-1")["text"], "Scoped observation"
                )

    def test_historical_inventory_study(self):
        project = self.root / "project"
        site = self.root / "site"
        site.mkdir()
        _ = shutil.copyfile(
            FIXTURES / "hyperliquid-order-book.html", site / "index.html"
        )
        self.bind_browser(site, "Observation-7261")
        policy = self.policy()
        tools = self.cfg.tool_servers()["p"]
        browse = self.setup_team(policy, "sources")
        _ = browse.submit(
            TeamRequest(
                objective="Read the saved order book documentation",
                kind="browser",
                resources=("browser:alpha",),
                assignments={"operator": "claude"},
            ),
            tools,
        )
        self.assertEqual(self.dispatch(browse), "completed")
        source = browse.proof("operator-1")
        self.assertIn("price and then time", string_field(source, "text"))
        self.assertIn("browser_snapshot", str(source["gui_observations"]))

        # The source material and run identifiers pass through admitted project files.
        model = (FIXTURES / "inventory_model.py").read_text()
        candles = (FIXTURES / "hyperliquid-eth-2025-01.json").read_text()
        _ = (project / "candles.json").write_text(candles)
        _ = (project / "research.txt").write_text(string_field(source, "text"))
        raw = self.cfg.model_dump(mode="json")
        raw["projects"]["p"]["source_files"] = [
            "calc.py",
            "candles.json",
            "research.txt",
        ]
        _ = (self.root / "controller.json").write_text(json.dumps(raw))
        metrics = "def summarize(trace):\n    return {'sessions':len(trace),'max_inventory':max((abs(row['position']) for row in trace),default=0)}\n"
        _ = (project / "metrics.py").write_text("# Inventory statistics\n")
        for engine in ("codex", "claude", "gemini"):
            worker = self.root / "bin" / engine
            code = worker.read_text()
            hook = (
                dedent("""
                if "inventory" in material["objective"]:
                    bars=json.loads(material["files"]["candles.json"])
                    assert "price and then time" in material["files"]["research.txt"]
                    if role=="researcher":
                        answer["text"]="Nine daily ETH bars; queue position unavailable."
                    if role=="architect":
                        answer["text"]="Center quotes on previous close, skew by signed inventory, enforce position cap."
                    if role=="engineer":
                        answer["files"]={"metrics.py":METRICS} if "statistics" in material["objective"] else {"calc.py":MODEL}
                        if "integrate" in material["objective"]:
                            answer["files"]={"calc.py": material["files"]["calc.py"]+"\\n# Statistics supplied by metrics.summarize.\\n"}
                        answer["text"]="Delivered daily-bar simulator with lagged decision inputs."
                    if role=="reviewer":
                        answer["text"]="Daily aggregates cannot establish queue ordering, fees or actual execution."
                    if role=="qa":
                        assert material["controller_test"]["passed"]
                        answer["text"]="Historical replay, prefix invariance, caps and rejection checks passed."
            """)
                .replace("MODEL", repr(model))
                .replace("METRICS", repr(metrics))
            )
            code = code.replace(
                "    answer=json.dumps(answer)",
                "\n".join("    " + line for line in hook.splitlines())
                + "\n    answer=json.dumps(answer)",
            )
            _ = worker.write_text(code)

        research = Collaboration(
            self.db, self.cfg.context("p", "independent-study"), policy
        )
        _ = research.submit(
            TeamRequest(
                objective="Compare inventory evidence",
                mode="parallel",
                assignments={"researcher": "codex", "reviewer": "gemini"},
            ),
            {},
        )
        self.assertEqual(self.dispatch(research), "completed")
        notes = [
            string_field(research.proof(role + "-1"), "text")
            for role in ("researcher", "reviewer")
        ]
        self.assertIn("queue", notes[0])
        _ = (project / "research.txt").write_text(
            string_field(source, "text") + "\n" + "\n".join(notes)
        )

        _ = (project / "test_calc.py").write_text(
            dedent("""
            import json, unittest
            from pathlib import Path
            from calc import replay
            class Historical(unittest.TestCase):
                def test_causality_and_bounds(self):
                    bars=json.loads(Path("candles.json").read_text())
                    trace=replay(bars)
                    self.assertEqual(len(trace),8)
                    self.assertTrue(any(r["position"] for r in trace))
                    for n in range(2,len(bars)+1):
                        self.assertEqual(replay(bars[:n]),trace[:n-1])
                        altered=bars[:n-1]+[{**bars[n-1],"c":bars[n-1]["h"]}]
                        self.assertEqual(replay(altered)[-1]["bid"],trace[n-2]["bid"])
                        self.assertLessEqual(abs(trace[n-2]["position"]),2)
                    with self.assertRaises(ValueError):
                        replay([bars[0],bars[0]])
                    print("Inventory history",json.dumps(trace))
        """)
        )
        _ = (project / "test_metrics.py").write_text(
            "import unittest\nfrom metrics import summarize\nclass Stats(unittest.TestCase):\n def test_bounds(self): self.assertEqual(summarize([{'position':-2}]),{'sessions':1,'max_inventory':2})\n"
        )
        branches: list[tuple[Collaboration, str]] = []
        for module, test, worker in (
            ("calc.py", "test_calc.py", "codex"),
            ("metrics.py", "test_metrics.py", "claude"),
        ):
            ctx = self.cfg.context("p", "implement-" + module[:-3]).model_copy(
                update={
                    "source_files": [
                        Path(module),
                        Path("candles.json"),
                        Path("research.txt"),
                    ],
                    "test_file": Path(test),
                }
            )
            team = Collaboration(self.db, ctx, policy)
            _ = team.submit(
                TeamRequest(
                    objective="inventory statistics"
                    if module == "metrics.py"
                    else "inventory simulator",
                    kind="development",
                    mode="single",
                    assignments={"engineer": worker},
                ),
                {},
            )
            branches.append((team, module))
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.dispatch, team) for team, _ in branches]
            self.assertEqual([job.result() for job in jobs], ["completed", "completed"])
        for team, module in branches:
            self.assertTrue(document(team.result()["controller_test"])["passed"])
            proof = team.proof("engineer-1")
            verified = team.ws.snapshot(string_field(proof, "revision"), team.ctx)
            _ = (project / module).write_text(verified[module])
        raw["projects"]["p"]["source_files"] = ["calc.py","candles.json","research.txt","metrics.py"]
        _ = (self.root / "controller.json").write_text(json.dumps(raw))
        test_path = project / "test_calc.py"
        _ = test_path.write_text(
            test_path.read_text().replace(
                "self.assertEqual(len(trace),8)",
                "from metrics import summarize\n        self.assertEqual(summarize(trace)['sessions'],8)",
            )
        )
        build = Collaboration(
            self.db, self.cfg.context("p", "inventory-implementation"), policy
        )
        _ = build.submit(
            TeamRequest(
                objective="integrate the inventory backtest and statistics",
                mode="pipeline",
                kind="development",
                assignments={"engineer": "codex", "reviewer": "gemini", "qa": "claude"},
            ),
            {},
        )
        self.assertEqual(self.dispatch(build), "completed")
        report = build.result()
        qa = build.proof("qa-1")
        evidence = document(qa["controller_test"])
        self.assertTrue(evidence["passed"])
        self.assertIn("Inventory history", string_field(evidence, "output_tail"))
        self.assertIn("position cap", string_field(build.proof("architect-1"), "text"))
        self.assertIn("worker_results", report)
        # A browser operator inspects the generated local report, bound to its QA receipt.
        marker = "Observation-" + str(
            int(
                hashlib.sha256(string_field(evidence, "sha256").encode()).hexdigest()[
                    :8
                ],
                16,
            )
        )
        _ = (site / "index.html").write_text(
            "<h1>"
            + marker
            + "</h1><p>Eight simulated sessions. Open items: queue depth, intraday ordering and fees. Human approval required for any live deployment.</p>"
        )
        observe = Collaboration(self.db, self.cfg.context("p", "report-gui"), policy)
        _ = observe.submit(
            TeamRequest(
                objective="Inspect the local inventory report",
                kind="browser",
                resources=("browser:alpha",),
                assignments={"operator": "claude"},
            ),
            tools,
        )
        self.assertEqual(self.dispatch(observe), "completed")
        self.assertIn(marker, string_field(observe.proof("operator-1"), "text"))
