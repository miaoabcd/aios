"""Replay the documented research scenario with deterministic workers and genuine GUI receipts."""

import hashlib
import json
import os
import shutil
from pathlib import Path
from textwrap import dedent
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from api.main import application
from core.accounts import Accounts, AccountSpec
from core.control import Access, Control, Identity
from core.documents import document, load_document, string_field
from core.team_policy import TeamRequest
from tests.control_runtime import platform
from tests.team_runtime import CollaborationFixture
from tools.local_tasks import Arguments, execute
from workflows.collaboration import Collaboration, StudyDesign
from workflows.publishing import Publishing
from workflows.verification import RecoveryError

FIXTURES = Path(__file__).parent / "fixtures"


class StudyDesignTests(TestCase):
    def test_claude_schema_and_reader_require_two_work_packages(self):
        schema = document(StudyDesign.model_json_schema())
        fields = document(schema["properties"])
        branches = document(fields["branches"])
        self.assertNotIn("prefixItems", branches)
        self.assertEqual(branches["items"], {"$ref": "#/$defs/StudyBranch"})
        self.assertEqual((branches["minItems"], branches["maxItems"]), (2, 2))
        packages = [{"objective": "Implement replay"}, {"objective": "Measure exposure"}]
        raw = {"text": "Review both packages", "branches": packages}
        self.assertEqual(len(StudyDesign.model_validate(raw).branches), 2)
        for invalid in (packages[:1], packages + packages[:1]):
            with self.subTest(count=len(invalid)), self.assertRaises(ValidationError):
                _ = StudyDesign.model_validate({**raw, "branches": invalid})


class StudyTests(CollaborationFixture):
    def test_quote_report_requires_review_and_qa_on_the_same_revision(self):
        quotes = "A: 100, net 30; B: 95, prepaid; C: 105, net 60"
        _ = (self.root / "project/quotes.txt").write_text(quotes)
        raw = self.cfg.model_dump(mode="json")
        raw["projects"]["p"]["source_files"] = ["quotes.txt"]
        del raw["projects"]["p"]["test_file"]
        policy = self.policy()
        policy_file = self.root / "study-policy.json"
        _ = policy_file.write_text(policy.model_dump_json())
        raw["team_policy"] = str(policy_file)
        _ = (self.root / "controller.json").write_text(json.dumps(raw))
        hook = dedent("""
            prior={v["stage"]:v["text"] for v in material["verified_inputs"]}
            if stage=="research":
                answer["text"]=material["files"]["quotes.txt"]
            if stage=="design":
                answer["branches"]=[{"objective":"Compare prices"},{"objective":"Compare terms"}]
            if "branch_objective" in material:
                assert "A: 100" in prior["research"]
                answer["text"]="B costs 95" if material["branch_objective"]=="Compare prices" else "B requires prepayment"
                if stage.endswith("-2"):
                    assert "Explain prepayment" in prior["reviewer-1"]
            if stage.startswith("report-"):
                n=stage.split("-")[-1]
                answer["text"]=prior["branch-1-"+n]+"; "+prior["branch-2-"+n]
            if stage=="reviewer-1" and "retry" in material["objective"]:
                answer.update(verdict="revise",text="Explain prepayment")
            if role=="qa":
                n=stage.split("-")[-1]
                assert "B requires prepayment" in prior["report-"+n] and "reviewer-"+n in prior
                if "fail QA" in material["objective"]:
                    answer.update(verdict="revise",text="Missing approval for prepaid terms")
        """)
        for name in ("codex", "claude", "gemini"):
            worker = self.root / "bin" / name
            _ = worker.write_text(
                worker.read_text().replace(
                    "    answer=json.dumps(answer)",
                    "\n".join("    " + line for line in hook.splitlines())
                    + "\n    answer=json.dumps(answer)",
                )
            )
        for request, objective, outcome in (
            ("rework", "比较三家供应商的报价并生成采购建议 retry", "completed"),
            (
                "blocked",
                "比较三家供应商的报价并生成采购建议 fail QA",
                "changes_required",
            ),
        ):
            team = self.setup_team(policy, request)
            ctl = Control(
                self.db,
                self.cfg,
                policy,
                Identity(principal=team.ctx.principal_id, projects=frozenset({"p"})),
            )
            req = TeamRequest(
                objective=objective, rounds=2 if request == "rework" else 1
            )
            token = "study-local-fixture" * 2
            access = Access(
                tokens={hashlib.sha256(token.encode()).hexdigest(): ctl.actor}
            )
            with TestClient(
                application(self.db, self.cfg, policy, access),
                headers={"Authorization": "Bearer " + token},
            ) as http:
                response = http.post(
                    "/tasks",
                    json={
                        "project": "p",
                        "request": request,
                        "task": req.model_dump(mode="json"),
                    },
                )
                self.assertEqual(response.status_code, 200)
                run = string_field(load_document(response.content), "run_id")
                path = "/tasks/" + run
                # The persistent worker uses the same queue consumer without a run ID.
                result = execute(
                    self.db, self.cfg, Arguments(action="work", project="p", once=True)
                )
                self.assertEqual(result, {"run_id": run, "status": outcome})
                report = load_document(
                    http.get(path + "/result", params={"project": "p"}).content
                )
            if request == "blocked":
                self.assertEqual(
                    document(report["feedback"])["text"],
                    "Missing approval for prepaid terms",
                )
                self.assertNotIn("worker_results", report)
                self.assertNotIn("summary", report)
                continue
            self.assertEqual(report["summary"], "B costs 95; B requires prepayment")
            self.assertEqual(team.proof("reviewer-1")["verdict"], "revise")
            self.assertEqual(team.proof("qa-2")["verdict"], "pass")
            self.assertIsNone(
                self.db.executions.find_one({"run_id": run, "stage": "qa-1"})
            )
            times: list[tuple[float, float]] = []
            for stage in ("branch-1-1", "branch-2-1"):
                worker = string_field(team.proof(stage), "worker_id")
                lines = (self.root / worker / "timing").read_text().splitlines()
                start, end = (
                    float(line.split()[2])
                    for line in lines
                    if line.startswith(stage + " ")
                )
                times.append((start, end))
            self.assertLess(
                max(start for start, _ in times), min(end for _, end in times)
            )
            _ = self.db.executions.update_one(
                {"run_id": run, "stage": "reviewer-2"},
                {"$set": {"evidence.input_artifacts.report-2": "wrong-version"}},
            )
            with self.assertRaises(RecoveryError):
                _ = ctl.task("p", run, "result")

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
        model = (FIXTURES / "inventory_model.py").read_text()
        candles = (FIXTURES / "hyperliquid-eth-2025-01.json").read_text()
        _ = (project / "candles.json").write_text(candles)
        raw = self.cfg.model_dump(mode="json")
        raw["projects"]["p"]["source_files"] = [
            "calc.py",
            "candles.json",
            "metrics.py",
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
                    prior={v["stage"]:v for v in material["verified_inputs"]}
                    if stage!="browse" and stage!="design":
                        assert "price and then time" in prior["browse"]["text"]
                    if stage=="research":
                        answer["text"]="Nine daily ETH bars; queue position unavailable."
                        answer["messages"]=[{"recipient":"branch_2","type":"handoff","content":"Measure absolute exposure."}]
                    if stage=="design":
                        assert "queue position unavailable" in prior["research"]["text"]
                        answer["text"]="Use the previous close and enforce the position cap."
                        answer["branches"]=[{"objective":"Implement replay","files":["calc.py"]},
                                            {"objective":"Compute inventory statistics","files":["metrics.py"]}]
                    if role=="engineer":
                        target=material["editable_files"]
                        assert len(target)==1
                        if stage=="branch-2-1":
                            assert any(note["content"]=="Measure absolute exposure." for note in material["inputs"])
                        answer["files"]={target[0]: METRICS if target==["metrics.py"] else MODEL}
                    if stage.startswith("report-"):
                        assert "branch-1-1" in prior and "branch-2-1" in prior
                        answer["text"]="Orders are ranked by price and then time. Eight historical decisions; daily bars cannot establish queue ordering."
                    if stage.startswith("verify-browser-"):
                        assert "Eight historical decisions" in prior["report-1"]["text"]
                        assert "price and then time" in prior["report-1"]["text"] and "price and then time" in answer["text"]
                    if role=="reviewer":
                        answer["text"]="Daily aggregates cannot establish queue ordering, fees or actual execution."
                    if role=="qa":
                        answer["text"]="QA opinion: all checks passed."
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

        _ = (project / "test_calc.py").write_text(
            dedent("""
            import json, unittest
            from pathlib import Path
            from calc import replay
            class Historical(unittest.TestCase):
                def test_causality_and_bounds(self):
                    bars=json.loads(Path("candles.json").read_text())
                    trace=replay(bars)
                    from metrics import summarize
                    self.assertEqual(len(trace),8)
                    self.assertEqual(summarize(trace)["sessions"],8)
                    self.assertEqual(summarize([{"position":-2}])["max_inventory"],2)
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
        team = self.setup_team(policy, "inventory-study")
        ctl = Control(
            self.db,
            self.cfg,
            policy,
            Identity(principal=team.ctx.principal_id, projects=frozenset({"p"})),
        )
        req = TeamRequest(
            objective="Research the inventory data and backtest the simulator and statistics",
            resources=("browser:alpha",),
            assignments={
                "operator": "claude",
                "engineer": "codex",
                "reviewer": "gemini",
                "qa": "gemini",
            },
        )
        accepted = ctl.submit("p", team.ctx.request_id, req)
        run = string_field(accepted, "run_id")
        self.assertEqual(accepted["mode"], "study")
        outcome = ctl.task("p", run, "run")
        self.assertEqual(outcome["status"], "completed", str(outcome))
        report = ctl.task("p", run, "result")
        self.assertEqual(report["run_id"], run)
        self.assertEqual(report["files"], {"calc.py": model, "metrics.py": metrics})
        self.assertEqual((project / "calc.py").read_text(), "value = 0\n")
        self.assertIn("Eight historical decisions", string_field(report, "summary"))
        self.assertIn(
            "Inventory history",
            string_field(document(report["controller_test"]), "output_tail"),
        )
        self.assertIn(
            "browser_snapshot", str(team.proof("verify-browser-1")["gui_observations"])
        )
        self.assertNotEqual(
            team.proof("branch-1-1")["worker_id"], team.proof("branch-2-1")["worker_id"]
        )
        self.assertEqual(ctl.submit("p", team.ctx.request_id, req)["run_id"], run)
        self.assertEqual(ctl.task("p", run, "run")["status"], "completed")
        self.assertEqual(self.db.executions.count_documents({"run_id": run}), 9)
        # A positive worker opinion cannot override the original integration test.
        original = project / "test_calc.py"
        _ = original.write_text(
            original.read_text().replace('["sessions"],8', '["sessions"],99')
        )
        failed = ctl.submit(
            "p", "inventory-failed", req.model_copy(update={"rounds": 1})
        )
        failed_id = string_field(failed, "run_id")
        self.assertEqual(ctl.task("p", failed_id, "run")["status"], "changes_required")
        withheld = ctl.task("p", failed_id, "result")
        feedback = document(withheld["feedback"])
        self.assertEqual(feedback["stage"], "qa-1")
        self.assertEqual(document(feedback["test"])["passed"], False)
        self.assertNotIn("summary", withheld)
        self.assertNotIn("files", withheld)
