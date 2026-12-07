import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

from core.documents import load_document
from tests.workspace import WorkspaceTest, override
from workers.codex import run_codex


class CodexWorkerTest(WorkspaceTest):
    @property
    def workspace(self) -> Path:
        return self.root / "workspace"

    @property
    def worker_home(self) -> Path:
        return self.root / "worker-home"

    @property
    def logs(self) -> Path:
        return self.root / "logs"


    @override
    def setUp(self) -> None:
        for directory in (self.workspace, self.worker_home, self.bin_dir):
            directory.mkdir()

    def install_cli(self, body: str) -> None:
        cli = self.bin_dir / "codex"
        _ = cli.write_text(f"#!{sys.executable}\n" + dedent(body), encoding="utf-8")
        cli.chmod(0o700)

    def capture(self, prompt: str = "Fix subtraction.", *, timeout: float = 1800):
        return run_codex(prompt, self.workspace, self.logs, worker_home=self.worker_home,
                         worker_path=str(self.bin_dir), timeout=timeout)

    def test_normal_output_is_captured_for_verification(self):
        self.install_cli("""
            import json, os, sys
            print(json.dumps({
                "args": sys.argv[1:], "prompt": sys.stdin.read(), "cwd": os.getcwd(),
                "home": os.environ["HOME"], "control_env_visible": "AIOS_MONGO_URI" in os.environ,
            }), file=sys.stderr)
            print('{"type":"item.completed","item":{"type":"agent_message","text":"Fixed."}}')
            print('{"type":"turn.completed"}')
        """)
        prompt = "修复减法。\nKeep the original test."
        with patch.dict(os.environ, {"AIOS_MONGO_URI": "test-marker"}):
            result = self.capture(prompt)
        self.assertEqual((result.capture_status, result.returncode), ("pending_verification", 0))
        events = [json.loads(line) for line in result.stdout_path.read_text().splitlines()]
        self.assertEqual(events[0]["item"]["text"], "Fixed.")
        self.assertEqual(events[1]["type"], "turn.completed")
        turn = result.parse_turn()
        self.assertEqual((turn.status, turn.final_message), ("completed", "Fixed."))
        invocation = load_document(result.stderr_path.read_text())
        self.assertEqual(invocation, {
            "args": ["--ask-for-approval", "never", "exec", "--ephemeral", "--skip-git-repo-check",
                     "--ignore-user-config", "--sandbox", "workspace-write", "--json", "-"],
            "prompt": prompt, "cwd": str(self.workspace), "home": str(self.worker_home),
            "control_env_visible": False,
        })

    def test_nonzero_exit_takes_precedence_over_stdout(self):
        self.install_cli("""
            import sys
            print('{"type":"turn.started"}')
            print("model unavailable", file=sys.stderr)
            sys.exit(7)
        """)
        result = self.capture()
        self.assertEqual((result.capture_status, result.returncode), ("process_failed", 7))
        self.assertEqual(result.parse_turn().status, "process_failed")
        self.assertIn("turn.started", result.stdout_path.read_text())
        self.assertIn("model unavailable", result.stderr_path.read_text())

    def test_empty_or_whitespace_stdout_and_retry_logs(self):
        paths: set[Path] = set()
        for output in ("", " \n\t"):
            with self.subTest(output=output):
                self.install_cli(f"import sys\nsys.stdout.write({output!r})\n"
                                 + "print('diagnostic', file=sys.stderr)\n")
                result = self.capture()
                self.assertEqual((result.capture_status, result.returncode), ("empty_output", 0))
                self.assertEqual(result.stdout_path.read_text(), output)
                paths.add(result.stdout_path)
        self.assertEqual(len(paths), 2)
        self.assertEqual({path.read_text() for path in paths}, {"", " \n\t"})

    def test_timeout_raises_instead_of_returning_a_result(self):
        self.install_cli("""
            import fcntl, os, time
            from pathlib import Path

            role = "child" if os.fork() == 0 else "worker"
            with (Path.home() / role).open("w") as marker:
                fcntl.flock(marker, fcntl.LOCK_EX)
                marker.write("locked")
                marker.flush()
                time.sleep(30)
        """)
        with self.assertRaises(subprocess.TimeoutExpired):
            _ = self.capture(timeout=2)
        deadline = time.monotonic() + 2
        for role in ("worker", "child"):
            with self.subTest(role=role), (self.worker_home / role).open() as marker:
                self.assertEqual(marker.read(), "locked")
                while True:
                    try:
                        fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            self.fail(f"Timed-out {role} retained its lock")
                        time.sleep(0.02)
