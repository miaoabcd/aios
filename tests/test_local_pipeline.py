import hashlib
import json
import sys
from pathlib import Path
from textwrap import dedent
from typing import ClassVar, cast
from unittest.mock import patch as mock_patch

from core.documents import load_document, string_field
from tests.workspace import WorkspaceTest, override
from workflows.pipeline import LocalWorker, ReviewEvidence, run_local_fix


class LocalPipelineTest(WorkspaceTest):
    @property
    def project(self) -> Path:
        return self.root / "fixture"

    @property
    def codex_home(self) -> Path:
        return self.root / "codex-home"

    @property
    def claude_home(self) -> Path:
        return self.root / "claude-home"

    @property
    def review_input(self) -> Path:
        return self.claude_home / "received"

    module: ClassVar[Path] = Path("calculator.py")
    test_file: ClassVar[Path] = Path("test_calculator.py")
    original: ClassVar[bytes] = b"def subtract(a, b):\n    return abs(a - b)"
    fixed: ClassVar[bytes] = b"def subtract(a, b):\n    return a - b"

    @override
    def setUp(self) -> None:
        for directory in (self.bin_dir, self.project, self.codex_home, self.claude_home):
            directory.mkdir()
        _ = (self.project / self.module).write_bytes(self.original)
        _ = (self.project / self.test_file).write_text(dedent("""\
            import unittest
            from calculator import subtract

            class SignTest(unittest.TestCase):
                def test_signed_difference(self):
                    print("checking the original regression")
                    self.assertEqual(subtract(1, 2), -1)
        """), encoding="utf-8")
        self.install("claude", """
            import json, sys
            from pathlib import Path
            (Path.home() / "received").write_text(sys.stdin.read(), encoding="utf-8")
            print(json.dumps({"type": "result", "is_error": False, "subtype": "success",
                              "result": "需修改"}))
        """)

    def install(self, name: str, body: str) -> None:
        cli = self.bin_dir / name
        _ = cli.write_text(f"#!{sys.executable}\n" + dedent(body), encoding="utf-8")
        cli.chmod(0o700)

    def install_codex(self, updated: bytes, extra: str = "") -> None:
        events = dedent("""
            print('{"type":"item.completed","item":{"type":"agent_message","text":"All tests passed."}}')
            print('{"type":"turn.completed"}')
        """)
        self.install("codex", "from pathlib import Path\n"
                     + f"Path('calculator.py').write_bytes({updated!r})\n" + extra + events)

    def run_fix(self, *, engineer: str = "codex", reviewer: str = "claude",
                workers: dict[str, LocalWorker] | None = None):
        return run_local_fix("修复减法", self.project, self.root / "logs",
                             source_files=[self.module], test_file=self.test_file,
                             codex_home=self.codex_home, claude_home=self.claude_home,
                             worker_path=str(self.bin_dir), engineer=engineer, reviewer=reviewer, workers=workers)

    def test_reviewer_receives_verified_patch_original_test_and_both_runs(self):
        test_path = self.project / self.test_file
        test_bytes = test_path.read_bytes().replace(b"\n", b"\r\n") + "# 回归测试".encode()
        _ = test_path.write_bytes(test_bytes)
        self.install_codex(self.fixed)
        result = self.run_fix()
        self.assertEqual(result.status, "review_received")
        if result.review is None or result.patch_path is None or result.after is None:
            self.fail("Missing review, patch or independent test output")
        self.assertEqual(result.review.text, "需修改")
        self.assertEqual((self.project / self.module).read_bytes(), self.original)
        patch = result.patch_path.read_bytes()
        self.assertIn(b"-    return abs(a - b)\n", patch)
        self.assertIn(b"+    return a - b\n", patch)
        self.assertIn(b"\\ No newline at end of file", patch)
        self.assertTrue(all(path.is_relative_to(result.run_dir) for path in (
            result.before.stderr_path, result.after.stderr_path, result.review.output.stdout_path)))
        materials = (result.run_dir / "review-input.json").read_text(encoding="utf-8")
        prompt = self.review_input.read_text(encoding="utf-8")
        self.assertTrue(prompt.endswith(materials))
        self.assertIn("未独立复算", prompt.removesuffix(materials))
        evidence = cast(ReviewEvidence, json.loads(materials))
        self.assertEqual(evidence["workers"], {
            "engineer": {"id": "codex", "engine": "codex"},
            "reviewer": {"id": "claude", "engine": "claude"},
        })
        self.assertEqual(evidence["patch"], patch.decode())
        self.assertEqual(evidence["patch_sha256"], hashlib.sha256(patch).hexdigest())
        self.assertEqual(evidence["files"][str(self.module)], self.fixed.decode())
        baseline = evidence["baseline_test"]
        self.assertEqual(baseline["content"].encode("utf-8"), test_bytes)
        self.assertEqual(baseline["sha256"], hashlib.sha256(test_bytes).hexdigest())
        self.assertEqual(evidence["files"][evidence["test_file"]].encode("utf-8"), test_bytes)
        patch_digest = hashlib.sha256(patch).hexdigest()
        test_digest = hashlib.sha256(test_bytes).hexdigest()
        self.assertEqual(evidence["controller_sha256_checks"], {
            "patch": {"declared": patch_digest, "computed": {
                "saved_file": patch_digest, "review_text_utf8": patch_digest}, "matched": True},
            "baseline_test": {"declared": test_digest, "computed": {
                "baseline_text_utf8": test_digest, "retest_text_utf8": test_digest}, "matched": True},
        })
        self.assertEqual((evidence["before"]["exit_code"], evidence["after"]["exit_code"]), (1, 0))
        self.assertIn("AssertionError", evidence["before"]["stderr"])
        self.assertIn("checking the original regression", evidence["after"]["stdout"])
        self.assertIn("Ran 1 test", evidence["after"]["stderr"])
        self.assertIn("OK", evidence["after"]["stderr"])

    def test_failed_fix_stops_before_review_even_if_codex_claims_success(self):
        self.install_codex(b"def subtract(a, b):\n    return b - a\n")
        result = self.run_fix()
        self.assertEqual(result.status, "tests_failed")
        if result.after is None or result.patch_path is None:
            self.fail("Missing test failure evidence")
        self.assertIn("AssertionError", result.after.stderr_path.read_text())
        self.assertTrue(result.patch_path.is_file())
        self.assertFalse(self.review_input.exists())

    def test_changed_patch_after_write_blocks_review_despite_passing_tests(self):
        self.install_codex(self.fixed)
        write_bytes = Path.write_bytes

        def changed_write(path: Path, data: bytes) -> int:
            return write_bytes(path, data + b"changed" if path.name == "fix.patch" else data)

        with mock_patch.object(Path, "write_bytes", changed_write):
            result = self.run_fix()
        self.assertEqual(result.status, "verification_failed")
        if result.after is None or result.error is None:
            self.fail("Missing test result or integrity failure")
        self.assertEqual(result.after.returncode, 0)
        self.assertIn("patch", result.error)
        self.assertFalse(self.review_input.exists())

    def test_modifying_the_test_cannot_make_the_fix_pass(self):
        self.install_codex(self.fixed, "Path('test_calculator.py').write_text('')\n")
        result = self.run_fix()
        self.assertEqual(result.status, "implementation_failed")
        self.assertIsNone(result.after)
        self.assertFalse(self.review_input.exists())

    def test_early_interpreter_exit_is_not_a_passing_test(self):
        self.install_codex(b"import os\nos._exit(0)\n")
        result = self.run_fix()
        self.assertEqual(result.status, "verifier_error")
        if result.after is None:
            self.fail("Missing process exit")
        self.assertEqual(result.after.returncode, 0)
        self.assertEqual(result.error, "Missing or invalid retest verifier receipt")
        self.assertFalse(self.review_input.exists())

    def test_already_passing_or_broken_baseline_stops_before_codex(self):
        self.install("codex", "from pathlib import Path\n(Path.home() / 'started').touch()")
        for source, before_code in ((self.fixed, 0), (b"broken =", 2)):
            with self.subTest(before_code=before_code):
                _ = (self.project / self.module).write_bytes(source)
                result = self.run_fix()
                self.assertEqual(result.status, "baseline_failed_to_reproduce")
                self.assertEqual(result.before.returncode, before_code)
                self.assertFalse(self.review_input.exists())
                self.assertFalse((self.codex_home / "started").exists())

    def test_incomplete_turn_and_empty_patch_stop_before_verification(self):
        self.install("codex", """print('{"type":"turn.started"}')""")
        for label in ("incomplete", "empty"):
            with self.subTest(label=label):
                if label == "empty":
                    self.install_codex(self.original)
                result = self.run_fix()
                self.assertEqual(result.status, "implementation_failed")
                self.assertIsNone(result.after)
                self.assertFalse(self.review_input.exists())

    def test_review_process_failure_preserves_the_test_result(self):
        self.install_codex(self.fixed)
        self.install("claude", "raise SystemExit(7)")
        result = self.run_fix()
        self.assertEqual(result.status, "review_failed")
        if result.review is None or result.after is None:
            self.fail("Missing failed review or successful test evidence")
        self.assertEqual(result.review.status, "process_failed")
        self.assertEqual(result.after.returncode, 0)

    def install_claude_engineer(self, updated: bytes | None = None) -> None:
        if updated is None:
            updated = self.fixed
        self.install("claude", dedent("""
            import json, sys
            from pathlib import Path
            (Path.home() / "args").write_text(json.dumps(sys.argv[1:]))
        """) + f"Path('calculator.py').write_bytes({updated!r})\n"
           + """print('{"type":"result","is_error":false,"subtype":"success","result":"edited"}')""")

    def install_codex_reviewer(self, events: str) -> None:
        self.install("codex", dedent("""
            import json, sys
            from pathlib import Path
            (Path.home() / "invocation").write_text(json.dumps({
                "args": sys.argv[1:], "files": sorted(p.name for p in Path.cwd().iterdir()),
                "prompt": sys.stdin.read(),
            }))
        """) + events)

    def test_swapped_workers_use_role_specific_tools_and_receive_verified_evidence(self):
        self.install_claude_engineer()
        self.install_codex_reviewer(dedent("""
            print('{"type":"item.completed","item":{"type":"agent_message","text":"需修改"}}')
            print('{"type":"turn.completed"}')
        """))
        result = self.run_fix(engineer="claude", reviewer="codex")
        self.assertEqual(result.status, "review_received")
        if result.review is None or result.after is None:
            self.fail("Missing independent verification or review")
        self.assertEqual((result.before.returncode, result.after.returncode), (1, 0))
        self.assertEqual(result.review.text, "需修改")
        writer_args = cast(list[str], json.loads((self.claude_home / "args").read_text()))
        self.assertEqual(set(writer_args[writer_args.index("--tools") + 1].split(",")), {"Read", "Edit"})
        reader = load_document((self.codex_home / "invocation").read_bytes())
        reader_args = cast(list[str], reader["args"])
        self.assertEqual(reader_args[reader_args.index("--sandbox") + 1], "read-only")
        self.assertEqual(reader["files"], [])
        materials = (result.run_dir / "review-input.json").read_text()
        self.assertTrue(string_field(reader, "prompt").endswith(materials))
        self.assertIn("未独立复算", string_field(reader, "prompt").removesuffix(materials))
        evidence = cast(ReviewEvidence, json.loads(materials))
        checks = evidence["controller_sha256_checks"]
        self.assertEqual(checks["patch"]["computed"]["saved_file"], evidence["patch_sha256"])
        self.assertEqual(checks["baseline_test"]["computed"]["retest_text_utf8"], evidence["baseline_test"]["sha256"])
        self.assertEqual(evidence["baseline_test"]["content"], evidence["files"][evidence["test_file"]])
        self.assertEqual(evidence["workers"], {
            "engineer": {"id": "claude", "engine": "claude"},
            "reviewer": {"id": "codex", "engine": "codex"},
        })

    def test_named_worker_override_applies_to_only_one_role_and_one_task(self):
        self.install_codex(self.fixed)
        other_home = self.root / "second-reviewer"
        other_home.mkdir()
        workers = {"second": LocalWorker("claude", other_home, frozenset({"reviewer"}))}
        first = self.run_fix(reviewer="second", workers=workers)
        second = self.run_fix()
        self.assertEqual((first.status, second.status), ("review_received", "review_received"))
        self.assertTrue(self.review_input.is_file())
        self.assertTrue((other_home / "received").is_file())
        for run, reviewer in ((first, "second"), (second, "claude")):
            plan = cast(dict[str, dict[str, str]], json.loads((run.run_dir / "workers.json").read_bytes()))
            self.assertEqual(plan["engineer"]["id"], "codex")
            self.assertEqual(plan["reviewer"], {"id": reviewer, "engine": "claude"})

    def test_bad_worker_selection_stops_before_baseline(self):
        self.install_codex(self.fixed)
        workers = {"audit": LocalWorker("claude", self.claude_home, frozenset({"reviewer"})),
                   "missing-home": LocalWorker("codex", self.root / "absent", frozenset({"engineer"}))}
        for role, name, reason in (("reviewer", "unknown", "registered"), ("engineer", "audit", "role"),
                                   ("engineer", "missing-home", "HOME")):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, f"{role}.*{name}.*{reason}"):
                _ = self.run_fix(workers=workers, engineer=name if role == "engineer" else "codex",
                             reviewer=name if role == "reviewer" else "claude")
        (self.bin_dir / "claude").chmod(0o600)
        with self.assertRaisesRegex(ValueError, "reviewer.*claude.*executable"):
            _ = self.run_fix()
        self.assertFalse((self.root / "logs").exists())

    def test_reviewer_only_override_reuses_engine_in_a_fresh_read_only_session(self):
        self.install("codex", dedent("""
            import sys
            from pathlib import Path
            mode = sys.argv[sys.argv.index("--sandbox") + 1]
            if mode == "workspace-write":
                code = Path("calculator.py")
                code.write_bytes(code.read_bytes().replace(b"abs(a - b)", b"a - b"))
            else:
                assert mode == "read-only" and not list(Path.cwd().iterdir())
                assert '"patch_sha256"' in sys.stdin.read()
            print('{"type":"item.completed","item":{"type":"agent_message","text":"done"}}')
            print('{"type":"turn.completed"}')
        """))
        (self.bin_dir / "claude").unlink()
        result = self.run_fix(reviewer="codex")
        self.assertEqual(result.status, "review_received")
        self.assertEqual(len(list(result.run_dir.glob("codex-*/stdout.jsonl"))), 2)

    def test_swapped_roles_still_require_independent_passing_tests(self):
        self.install_claude_engineer(b"def subtract(a, b):\n    return abs(b - a)")
        self.install_codex_reviewer("raise SystemExit(7)")
        result = self.run_fix(engineer="claude", reviewer="codex")
        self.assertEqual(result.status, "tests_failed")
        self.assertFalse((self.codex_home / "invocation").exists())

    def test_swapped_worker_protocol_failures_stop_at_correct_stage(self):
        self.install_claude_engineer()
        self.install_codex_reviewer("""print('{"type":"turn.started"}')""")
        result = self.run_fix(engineer="claude", reviewer="codex")
        self.assertEqual(result.status, "review_failed")
        if result.review is None:
            self.fail("Expected the incomplete Codex review")
        self.assertEqual(result.review.status, "incomplete")
        (self.codex_home / "invocation").unlink()
        self.install("claude", """print('{"type":"result","subtype":"error","is_error":true,"result":"quota"}')""")
        result = self.run_fix(engineer="claude", reviewer="codex")
        self.assertEqual((result.status, result.error), ("implementation_failed", "quota"))
        self.assertIsNone(result.after)
        self.assertFalse((self.codex_home / "invocation").exists())
