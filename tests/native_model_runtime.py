"""Acceptance for the installed Gemini client with a private Gemini API endpoint."""

import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from typing_extensions import override

from core.team_policy import Agent
from workers.native_runtime import native_runtime
from workers.team_turn import run_turn


class NativeModelTests(unittest.TestCase):
    def test_installed_worker_versions_in_private_mount(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            work.mkdir()
            for engine in ("codex", "claude", "gemini"):
                with self.subTest(engine=engine):
                    home = root / engine
                    home.mkdir(mode=0o700)
                    agent = Agent.model_validate(
                        {"engine": engine, "home": home, "roles": ["researcher"]}
                    )
                    with native_runtime(agent, work, os.environ["PATH"], None, 15) as (
                        wrap,
                        _tools,
                    ):
                        result = subprocess.run(
                            wrap([engine, "--version"]),
                            cwd=work,
                            env={},
                            capture_output=True,
                            text=True,
                            timeout=20,
                            check=False,
                        )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertRegex(result.stdout, r"\d+\.\d+")

    def test_installed_gemini_uses_only_bound_provider(self):
        paths: list[str] = []

        class Endpoint(BaseHTTPRequestHandler):
            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                paths.append(self.path)
                _ = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                streaming = ":streamGenerateContent" in self.path
                result = {
                    "candidates": [
                        {
                            "index": 0,
                            "content": {
                                "role": "model",
                                "parts": [{"text": "Gemini verified"}],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 2,
                        "candidatesTokenCount": 2,
                        "totalTokenCount": 4,
                    },
                }
                body = json.dumps(result)
                raw = ("data: " + body + "\n\n" if streaming else body).encode()
                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "text/event-stream" if streaming else "application/json",
                )
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                _ = self.wfile.write(raw)

        with (
            tempfile.TemporaryDirectory() as directory,
            ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as host,
        ):
            thread = threading.Thread(target=host.serve_forever, daemon=True)
            thread.start()
            try:
                root = Path(directory)
                home = root / "home"
                work = root / "workspace"
                work.mkdir()
                settings = home / ".gemini"
                settings.mkdir(parents=True)
                origin = f"http://127.0.0.1:{host.server_port}"
                _ = (settings / "settings.json").write_text(
                    json.dumps(
                        {"security": {"auth": {"selectedType": "gemini-api-key"}}}
                    )
                )
                token = settings / "api-key"
                token.touch(mode=0o600)
                _ = token.write_text("fixture-only")
                agent = Agent(
                    engine="gemini",
                    home=home,
                    roles=frozenset({"researcher"}),
                    max_calls=10,
                    max_concurrent=1,
                    model_origin=origin,
                    models=frozenset({"gemini-2.5-flash"}),
                )
                reply = run_turn(
                    agent,
                    "Answer in one line.",
                    work,
                    root / "logs",
                    os.environ["PATH"],
                    50,
                    model="gemini-2.5-flash",
                )
                self.assertEqual(
                    reply.text,
                    "Gemini verified",
                    reply.output.stderr_path.read_text()[-3000:]
                    + reply.output.stdout_path.read_text()[-900:],
                )
                self.assertTrue(
                    any("GenerateContent" in p or "generateContent" in p for p in paths)
                )
            finally:
                host.shutdown()
                thread.join()
