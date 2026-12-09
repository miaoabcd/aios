import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

from core.documents import is_string_list, load_document, string_field
from tests.workspace import WorkspaceTest, override
from workers._process import CommandOutput
from workers.claude import (
    MAX_CLAUDE_RECEIPT_BYTES,
    parse_claude_review,
    run_claude,
    run_claude_review,
)
from workers.session import NativeSession


class ClaudeReviewTest(WorkspaceTest):
    @property
    def home(self) -> Path:
        return self.root / "reviewer-home"


    @override
    def setUp(self) -> None:
        self.home.mkdir()
        self.bin_dir.mkdir()

    def install_reply(self, stdout: str, exit_code: int = 0):
        # Record the real subprocess invocation separately from its simulated reply.
        cli = self.bin_dir / "claude"
        _ = cli.write_text(
            f"""#!{sys.executable}
import json, os, sys
print(json.dumps({{'args': sys.argv[1:], 'input': sys.stdin.read(),
                  'files': os.listdir('.'), 'home': os.environ['HOME'],
                  'has_control_env': 'AIOS_MONGO_URI' in os.environ}}), file=sys.stderr)
sys.stdout.write({stdout!r})
sys.exit({exit_code})
""",
            encoding="utf-8",
        )
        cli.chmod(0o700)

    def review(self, stdout: str, exit_code: int = 0):
        self.install_reply(stdout, exit_code)
        return run_claude_review(
            "补丁、原测试和验证日志", self.root / "logs",
            worker_home=self.home, worker_path=str(self.bin_dir),
        )

    def test_structured_turn_requires_a_separate_result_object(self):
        work = self.root / "work"
        work.mkdir()
        envelope: dict[str, object] = {"type": "result", "subtype": "success", "is_error": False,
                                       "result": 'Prose followed by {"text":"unverified"}'}
        schema: dict[str, object] = {"type": "object", "properties": {"text": {"type": "string"}}}
        for structured in (None, {"text": "verified"}):
            if structured is not None:
                envelope["structured_output"] = structured
            self.install_reply(json.dumps(envelope))
            reply = run_claude("Observe the page", work, self.root / "logs", worker_home=self.home,
                               worker_path=str(self.bin_dir), read_only=True, response_schema=schema,
                               model="worker-model", effort="high")
            args = load_document(reply.output.stderr_path.read_bytes())["args"]
            assert is_string_list(args)
            self.assertEqual(args[args.index("--model") + 1], "worker-model")
            self.assertEqual(args[args.index("--effort") + 1], "high")
            if structured is None:
                self.assertEqual(reply.status, "invalid_output")
            else:
                self.assertEqual(reply.status, "review_received")
                self.assertEqual(load_document(reply.text or ""), structured)

    def test_receives_review_with_tools_disabled_and_only_supplied_materials(self):
        text = "需修改。\n\n请核对负数用例。"
        reply = {"type": "result", "subtype": "success", "is_error": False, "result": text}
        with patch.dict(os.environ, {"AIOS_MONGO_URI": "test-marker"}):
            result = self.review(json.dumps(reply))
        self.assertEqual((result.status, result.text, result.error), ("review_received", text, None))
        invocation = load_document(result.output.stderr_path.read_text())
        self.assertEqual(invocation["args"], [
            "-p", "--safe-mode", "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
            "--no-session-persistence", "--output-format", "json",
        ])
        self.assertIn("补丁、原测试和验证日志", string_field(invocation, "input"))
        self.assertEqual(invocation["files"], [])
        self.assertEqual(invocation["home"], str(self.home))
        self.assertFalse(invocation["has_control_env"])
        self.assertEqual(json.loads(result.output.stdout_path.read_text()), reply)

    def test_reused_session_records_id_from_the_verified_envelope(self):
        ident = "00000000-0000-4000-8000-000000000001"
        self.install_reply(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                       "result": "ok", "session_id": ident}))
        saved: list[str] = []
        workspace = self.root / "work"
        workspace.mkdir()
        session = NativeSession(self.root / "session", ident, saved.append)
        reply = run_claude("Check", workspace, self.root / "logs", worker_home=self.home,
                           worker_path=str(self.bin_dir), session=session)
        self.assertEqual((reply.text, saved), ("ok", [ident]))

    def test_oversized_envelope_returns_invalid_output(self):
        source = self.root / "result.json"
        with source.open("wb") as output:
            _ = output.truncate(MAX_CLAUDE_RECEIPT_BYTES + 1)
        reply = parse_claude_review(CommandOutput(0, source, self.root / "stderr"))
        self.assertEqual(reply.status, "invalid_output")
        self.assertEqual(reply.error, "Claude result envelope exceeds 40 MiB")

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
