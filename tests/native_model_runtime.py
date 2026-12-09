"""Exercise native clients and their isolated model transports."""

import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from functools import partial
from http.server import (
    BaseHTTPRequestHandler,
    SimpleHTTPRequestHandler,
    ThreadingHTTPServer,
)
from pathlib import Path
from unittest.mock import patch

from typing_extensions import override

from core.documents import document, load_document
from core.team_policy import Agent
from tools.stdio_binding import serve_local
from workers.native_runtime import codex_permissions, native_runtime
from workers.team_turn import run_turn


class NativeModelTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("codex"), "Codex CLI is required")
    def test_subscription_sandbox_keeps_login_outside_worker_commands(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            owner, work, home = root / "owner", root / "work", root / "worker"
            for directory in (owner / ".codex", home, work):
                directory.mkdir(parents=True)
            login = owner / ".codex/auth.json"
            _ = login.write_text("synthetic marker")
            login.chmod(0o600)
            agent = Agent(
                engine="codex",
                home=home,
                model_origin="https://chatgpt.com",
                roles=frozenset({"engineer"}),
                max_calls=1,
                max_concurrent=1,
            )
            with (
                patch.object(Path, "home", return_value=owner),
                native_runtime(
                    agent, work, os.environ["PATH"], None, 15, writable=True
                ) as (wrap, _),
            ):
                command = wrap(
                    [
                        "codex",
                        "sandbox",
                        "-P",
                        "worker",
                        *codex_permissions(True),
                        "--",
                        "/bin/sh",
                        "-c",
                        "echo ok > result && ! test -r /run/worker-cli/auth.json && ! test -r /proc/1/root/run/worker-cli/auth.json",
                    ]
                )
                _ = subprocess.run(
                    command, capture_output=True, env={}, check=True, timeout=15
                )
            self.assertEqual((work / "result").read_text().strip(), "ok")
            self.assertEqual(login.read_text(), "synthetic marker")
            placeholder = home / ".codex/auth.json"
            self.assertFalse(placeholder.exists() and placeholder.stat().st_size)

    def test_https_model_transport_allows_only_bound_origin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home, work, commands = root / "home", root / "work", root / "bin"
            for path in (home, work, commands):
                path.mkdir(mode=0o700)
            # Exercise the worker launcher with a TLS client and no provider credentials.
            (commands / "codex").symlink_to("/usr/bin/curl")
            cert, key = work / "ca.pem", root / "key.pem"
            _ = subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                    "-days",
                    "1",
                    "-subj",
                    "/CN=model.example",
                    "-addext",
                    "subjectAltName=DNS:model.example",
                ],
                capture_output=True,
                check=True,
            )
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            data = root / "provider"
            data.mkdir()
            _ = (data / "models").write_text("local TLS response")
            agent = Agent(
                engine="codex",
                home=home,
                roles=frozenset({"researcher"}),
                max_concurrent=1,
                max_calls=1,
                model_origin="https://model.example:8443",
            )
            with ThreadingHTTPServer(
                ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(data))
            ) as provider:
                provider.socket = tls.wrap_socket(provider.socket, server_side=True)
                # Substitute only the host-side DNS and dial. The namespace, proxy,
                # socket mount, TLS handshake and hostname verification are real.
                public_ip = "1.1.1.1"
                with (
                    serve_local(provider),
                    socket.create_connection(
                        ("127.0.0.1", provider.server_port)
                    ) as local,
                    patch(
                        "workers.native_runtime.socket.getaddrinfo",
                        return_value=[
                            (
                                socket.AF_INET,
                                socket.SOCK_STREAM,
                                0,
                                "",
                                (public_ip, 8443),
                            )
                        ],
                    ) as resolve,
                    patch(
                        "workers.native_runtime.socket.create_connection",
                        return_value=local,
                    ) as dial,
                    native_runtime(agent, work, str(commands), None, 10) as (
                        wrap,
                        _tools,
                    ),
                ):
                    for origin, expected in (
                        ("https://model.example:8443", "200"),
                        ("https://other.example:8443", "403"),
                        ("https://model.example:9443", "403"),
                    ):
                        with self.subTest(origin=origin):
                            request = wrap(
                                [
                                    "codex",
                                    "-sS",
                                    "--max-time",
                                    "5",
                                    "--cacert",
                                    "ca.pem",
                                    "--write-out",
                                    "%{http_connect}",
                                    origin + "/models",
                                ]
                            )
                            result = subprocess.run(
                                request,
                                env={},
                                capture_output=True,
                                text=True,
                                check=False,
                                timeout=10,
                            )
                            if expected == "200":
                                self.assertEqual(result.returncode, 0, result.stderr)
                                self.assertEqual(result.stdout, "local TLS response200")
                            else:
                                self.assertNotEqual(result.returncode, 0)
                                self.assertEqual(result.stdout, expected, result.stderr)
                    resolve.assert_called_once_with(
                        "model.example", 8443, type=socket.SOCK_STREAM
                    )
                    dial.assert_called_once_with((public_ip, 8443), timeout=8)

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
        levels: list[object] = []

        class Endpoint(BaseHTTPRequestHandler):
            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                paths.append(self.path)
                body_in = load_document(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                if ":streamGenerateContent" in self.path:
                    generation = document(body_in.get("generationConfig", {}))
                    levels.append(document(generation.get("thinkingConfig", {})).get("thinkingLevel"))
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
                    models=frozenset({"gemini-3-flash-preview"}),
                )
                reply = run_turn(
                    agent,
                    "Answer in one line.",
                    work,
                    root / "logs",
                    os.environ["PATH"],
                    50,
                    model="gemini-3-flash-preview",
                    effort="low",
                )
                self.assertIn("LOW", levels, str(paths))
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
