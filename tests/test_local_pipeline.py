import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent

from workflows.pipeline import run_local_fix


class LocalPipelineTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bin = self.root / "bin"
        self.project = self.root / "fixture"
        self.codex_home = self.root / "codex-home"
        self.claude_home = self.root / "claude-home"
        for directory in (self.bin, self.project, self.codex_home, self.claude_home):
            directory.mkdir()
        self.module = Path("calculator.py")
        self.test_file = Path("test_calculator.py")
        self.original = b"def subtract(a, b):\n    return abs(a - b)"
        self.fixed = b"def subtract(a, b):\n    return a - b"
        (self.project / self.module).write_bytes(self.original)
        (self.project / self.test_file).write_text(dedent("""\
            import unittest
            from calculator import subtract

            class SignTest(unittest.TestCase):
                def test_signed_difference(self):
                    print("checking the original regression")
                    self.assertEqual(subtract(1, 2), -1)
        """), encoding="utf-8")
        self.review_input = self.claude_home / "received"
        self.install("claude", """
            import json, sys
            from pathlib import Path
            (Path.home() / "received").write_text(sys.stdin.read(), encoding="utf-8")
            print(json.dumps({"type": "result", "is_error": False, "subtype": "success",
                              "result": "需修改"}))
        """)

    def install(self, name, body):
        cli = self.bin / name
        cli.write_text(f"#!{sys.executable}\n" + dedent(body), encoding="utf-8")
        cli.chmod(0o700)

    def install_codex(self, updated, extra=""):
        events = dedent("""
            print('{"type":"item.completed","item":{"type":"agent_message","text":"All tests passed."}}')
            print('{"type":"turn.completed"}')
        """)
        self.install("codex", "from pathlib import Path\n"
                     + f"Path('calculator.py').write_bytes({updated!r})\n" + extra + events)

    def run_fix(self):
        return run_local_fix("修复减法", self.project, self.root / "logs",
                             source_files=[self.module], test_file=self.test_file,
                             codex_home=self.codex_home, claude_home=self.claude_home,
                             worker_path=str(self.bin))

    def test_reviewer_receives_verified_patch_original_test_and_both_runs(self):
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
        self.assertTrue(self.review_input.read_text(encoding="utf-8").endswith(materials))
        evidence = json.loads(materials)
        self.assertEqual(evidence["patch"], patch.decode())
        self.assertEqual(evidence["patch_sha256"], hashlib.sha256(patch).hexdigest())
        self.assertEqual(evidence["files"][str(self.module)], self.fixed.decode())
        self.assertEqual(evidence["files"][str(self.test_file)], (self.project / self.test_file).read_text())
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

    def test_modifying_the_test_cannot_make_the_fix_pass(self):
        self.install_codex(self.fixed, "Path('test_calculator.py').write_text('')\n")
        result = self.run_fix()
        self.assertEqual(result.status, "implementation_failed")
        self.assertIsNone(result.after)
        self.assertFalse(self.review_input.exists())

    def test_early_interpreter_exit_is_not_a_passing_test(self):
        self.install_codex(b"import os\nos._exit(0)\n")
        result = self.run_fix()
        self.assertEqual(result.status, "tests_failed")
        self.assertFalse(self.review_input.exists())

    def test_already_passing_or_broken_baseline_stops_before_codex(self):
        for source, before_code in ((self.fixed, 0), (b"broken =", 2)):
            with self.subTest(before_code=before_code):
                (self.project / self.module).write_bytes(source)
                result = self.run_fix()
                self.assertEqual(result.status, "baseline_failed_to_reproduce")
                self.assertEqual(result.before.returncode, before_code)
                self.assertFalse(self.review_input.exists())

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
