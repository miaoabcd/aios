import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from workers.claude import run_claude_review


class ClaudeReviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "reviewer-home"
        self.bin_dir = self.root / "bin"
        self.home.mkdir()
        self.bin_dir.mkdir()

    def review(self, stdout: str, exit_code: int = 0):
        # Record the real subprocess invocation separately from its simulated reply.
        cli = self.bin_dir / "claude"
        cli.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "print(json.dumps({'args': sys.argv[1:], 'input': sys.stdin.read(), "
            "'files': os.listdir('.'), 'home': os.environ['HOME'], "
            "'has_control_env': 'AIOS_MONGO_URI' in os.environ}), file=sys.stderr)\n"
            f"sys.stdout.write({stdout!r})\n"
            f"sys.exit({exit_code})\n",
            encoding="utf-8",
        )
        cli.chmod(0o700)
        return run_claude_review(
            "补丁、原测试和验证日志", self.root / "logs",
            worker_home=self.home, worker_path=str(self.bin_dir),
        )

    def test_receives_review_with_tools_disabled_and_only_supplied_materials(self):
        text = "需修改。\n\n请核对负数用例。"
        reply = {"type": "result", "subtype": "success", "is_error": False, "result": text}
        with patch.dict(os.environ, {"AIOS_MONGO_URI": "test-marker"}):
            result = self.review(json.dumps(reply))
        self.assertEqual((result.status, result.text, result.error), ("review_received", text, None))
        invocation = json.loads(result.output.stderr_path.read_text())
        self.assertEqual(invocation["args"], [
            "-p", "--safe-mode", "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
            "--no-session-persistence", "--output-format", "json",
        ])
        self.assertIn("补丁、原测试和验证日志", invocation["input"])
        self.assertEqual(invocation["files"], [])
        self.assertEqual(invocation["home"], str(self.home))
        self.assertFalse(invocation["has_control_env"])
        self.assertEqual(json.loads(result.output.stdout_path.read_text()), reply)

    def test_process_failure_overrides_success_looking_reply(self):
        result = self.review('{"type":"result","subtype":"success","is_error":false,"result":"OK"}', 7)
        self.assertEqual((result.status, result.text, result.output.returncode), ("process_failed", None, 7))

    def test_empty_stdout_or_blank_review(self):
        for stdout in ("", " \n", '{"type":"result","subtype":"success","is_error":false,"result":"  "}'):
            with self.subTest(stdout=stdout):
                result = self.review(stdout)
                self.assertEqual((result.status, result.text), ("empty_reply", None))

    def test_cli_reported_error_is_not_review_text(self):
        for subtype, is_error in (("error_during_execution", False), ("success", True)):
            with self.subTest(subtype=subtype):
                result = self.review(json.dumps({
                    "type": "result", "subtype": subtype, "is_error": is_error, "result": "quota exceeded",
                }))
                self.assertEqual((result.status, result.text, result.error), ("model_error", None, "quota exceeded"))

    def test_malformed_or_incomplete_envelopes(self):
        for stdout in ('{"type":', "[]", '{"type":"assistant","result":"OK"}',
                       '{"type":"result","subtype":"success","result":"not verified"}',
                       '{"type":"result","subtype":"success","is_error":false,"result":12}'):
            with self.subTest(stdout=stdout):
                result = self.review(stdout)
                self.assertEqual((result.status, result.text), ("invalid_output", None))
