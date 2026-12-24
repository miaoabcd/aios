"""Expose a single native client, its own HOME, and explicitly bound transports."""

import ipaddress
import os
import selectors
import shutil
import socket
import socketserver
import tempfile
from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from typing_extensions import override

from core import antigravity
from core.emergency import state_dir
from core.native_login import WorkerLoginRequired, login_path, private_login
from core.project_skills import MOUNT, active_skills
from core.team_policy import Agent
from core.vault_keys import vault_directory
from tools.browser.inside import PROXY_URL, origin_socket
from tools.linux_runtime import isolated_command
from tools.stdio_binding import serve_local, stdio_socket
from workers.login_retry import SharedLogin, active_login
from workers.mcp import StdioTool

ROOT = Path(__file__).resolve().parents[1]
SUBSCRIPTION_ORIGINS = {
    "codex": "https://chatgpt.com",
    "claude": "https://api.anthropic.com",
    "gemini": antigravity.ORIGIN,
}


def subscription_worker(agent: Agent) -> bool:
    return agent.engine == "gemini" or (
        agent.engine in SUBSCRIPTION_ORIGINS
        and agent.model_origin == SUBSCRIPTION_ORIGINS[agent.engine]
    )


def agy_login(executable: Path) -> list[Path]:
    installed = shutil.which("agy", path=os.environ.get("AIOS_WORKER_PATH", os.environ.get("PATH")))
    if not installed or Path(installed).resolve() != executable:
        raise ValueError("Expected the deployment's trusted agy executable")
    paths = [antigravity.login_home() / name for name in antigravity.LOGIN_FILES]
    # The native CLI requires the session marker even when it has zero bytes.
    if not all(private_login(f) and (f.name.endswith("-session") or f.stat().st_size) for f in paths):
        raise WorkerLoginRequired("gemini")
    return paths


def host_login(agent: Agent, executable: Path) -> Path | None:
    """Only the deployment user's trusted native launcher may use the matching login."""
    if agent.engine == "gemini" or not subscription_worker(agent):
        return None
    installed = shutil.which(
        agent.engine, path=os.environ.get("AIOS_WORKER_PATH", os.environ.get("PATH"))
    )
    if not installed or Path(installed).resolve() != executable:
        return None
    login = login_path(agent.engine)
    if not login.is_file():
        return None
    if not private_login(login):
        raise ValueError("Expected a private native CLI login")
    return login


def subscription_available(agent: Agent, path: str) -> bool:
    native = shutil.which(agent.executable, path=path)
    if not native or not agent.home.is_dir():
        return False
    try:
        if agent.engine == "gemini":
            return bool(agy_login(Path(native).resolve()))
        login = host_login(agent, Path(native).resolve())
        if login is None:
            relative = (
                ".codex/auth.json"
                if agent.engine == "codex"
                else ".claude/.credentials.json"
            )
            login = agent.home / relative
        return login.is_file() and login.stat().st_size > 0
    except (OSError, ValueError):
        return False


def codex_permissions(writable: bool) -> list[str]:
    mode = "write" if writable else "read"
    return [
        "-c",
        'default_permissions="worker"',
        "-c",
        f'permissions.worker.filesystem={{":minimal"="read", ":workspace_roots"={{"."="{mode}",".git"="read",".codex"="read",".agents"="read",".aws"="deny"}}, "/opt"="read", "/run/worker-cli/tmp"="read", "/run/worker-cli/auth.json"="deny"}}',
        "-c",
        "permissions.worker.network.enabled=false",
    ]


def _bind_origin(stack: ExitStack, sockets: Path, args: list[str], index: int,
                 host: str, port: int, local: bool, timeout: float) -> None:
    class Origin(socketserver.StreamRequestHandler):
        @override
        def handle(self) -> None:
            targets = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            ips = [ipaddress.ip_address(str(row[4][0])) for row in targets]
            if not ips or any(
                (
                    not ip.is_loopback
                    if local
                    else not ip.is_global or ip.is_multicast
                )
                for ip in ips
            ):
                return
            with (
                socket.create_connection(
                    (str(ips[0]), port), timeout=8
                ) as upstream,
                selectors.DefaultSelector() as sel,
            ):
                client = cast(socket.socket, self.connection)
                _ = sel.register(client, selectors.EVENT_READ, upstream)
                _ = sel.register(upstream, selectors.EVENT_READ, client)
                while events := sel.select(timeout=timeout):
                    for key, _mask in events:
                        body = cast(socket.socket, key.fileobj).recv(65536)
                        if not body:
                            return
                        cast(socket.socket, key.data).sendall(body)

    sock = sockets / f"model-{index}"
    relay = socketserver.ThreadingUnixStreamServer(str(sock), Origin)
    relay.daemon_threads = True
    _ = stack.enter_context(serve_local(relay))
    args += ["--ro-bind", str(sock), "/run/origin.sock" if local else origin_socket(index)]


def _proxy_env(args: list[str]) -> None:
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        args += ["--setenv", var, PROXY_URL]


def _transport(args: list[str]) -> list[str]:
    args += ["--ro-bind", str(ROOT / "tools/browser/inside.py"), "/opt/transport.py"]
    return ["/usr/bin/python3", "-I", "/opt/transport.py"]


def agy_transport(stack: ExitStack, root: Path, args: list[str], timeout: float) -> list[str]:
    """Attach only the fixed Antigravity subscription origins to an isolated runtime."""
    _proxy_env(args)
    for index, host in enumerate(antigravity.HOSTS):
        _bind_origin(stack, root, args, index, host, 443, False, timeout)
    return [*_transport(args), "sites", *(h + ":443" for h in antigravity.HOSTS), "--", "/opt/agy"]


@contextmanager
def _agy_runtime(exe: Path, timeout: float) -> Generator[Callable[[list[str]], list[str]], None, None]:
    # Only the controller-supplied text enters this namespace. Neither a persistent
    # CLI profile nor repository-local rules, MCP servers or hooks are loaded.
    logins = agy_login(exe)
    with tempfile.TemporaryDirectory(prefix="agy-turn-") as directory, ExitStack() as stack:
        root = Path(directory)
        home = root / "home"
        home.mkdir(mode=0o700)
        args = isolated_command(home, cwd="/job")
        args += ["--dir", "/job", "--ro-bind", str(exe), "/opt/agy"]
        for login, name in zip(logins, antigravity.LOGIN_FILES, strict=True):
            args += ["--ro-bind", str(login), "/home/desktop/" + name]
        runner = agy_transport(stack, root, args, timeout)

        def wrap(command: list[str]) -> list[str]:
            if command[0] != "agy":
                raise ValueError("Unexpected native engine")
            return [*args, "--", *runner, *command[1:]]

        token = active_login.set(None)
        try:
            yield wrap
        finally:
            active_login.reset(token)


@contextmanager
def native_runtime(
    agent: Agent,
    workspace: Path,
    path: str,
    tools: Mapping[str, StdioTool] | None,
    timeout: float,
    *,
    preserve_paths: bool = False,
    writable: bool = False,
) -> Generator[
    tuple[Callable[[list[str]], list[str]], dict[str, StdioTool]], None, None
]:
    native = shutil.which(agent.executable, path=path)
    if not native:
        raise ValueError("Native executable missing: " + agent.engine)
    exe = Path(native).resolve(strict=True)
    if agent.engine == "gemini":
        if tools or writable or preserve_paths or not agent.home.is_dir():
            raise ValueError("Expected a configured text-only Gemini worker")
        with _agy_runtime(exe, timeout) as launch:
            yield launch, {}
        return
    inside = str(workspace.resolve()) if preserve_paths else "/job/" + workspace.name
    args = isolated_command(agent.home, cwd=inside)
    if preserve_paths:
        home = str(agent.home.resolve())
        args += ["--bind", home, home, "--setenv", "HOME", home]
    login = host_login(agent, exe)
    if login:
        # Keep provider credentials at a stable path outside all task workspaces.
        # Only worker-local state is persisted. The login itself is a read-only mount.
        config = agent.home / ("." + agent.engine)
        config.mkdir(mode=0o700, exist_ok=True)
        if config.resolve() != config or (config / login.name).is_symlink():
            raise ValueError("Expected a worker-owned CLI configuration directory")
        if agent.home.resolve() == Path.home() or workspace.resolve().is_relative_to(
            agent.home.resolve()
        ):
            raise ValueError("Expected independent worker HOME and task workspace")
        args += [
            "--bind",
            str(config),
            "/run/worker-cli",
            "--ro-bind",
            str(login),
            "/run/worker-cli/" + login.name,
            "--setenv",
            "CODEX_HOME" if agent.engine == "codex" else "CLAUDE_CONFIG_DIR",
            "/run/worker-cli",
        ]
    args += [
        "--bind" if writable else "--ro-bind",
        str(workspace),
        inside,
        "--dir",
        "/opt/bin",
        "--setenv",
        "PATH",
        "/opt/bin:/usr/bin:/bin",
    ]
    if skills := active_skills.get():
        args += ["--ro-bind", str(skills.directory), MOUNT]
    with exe.open("rb") as stream:
        header = stream.read(200).split(b"\n", 1)[0]
    entry = "/opt/bin/" + agent.engine
    if b"node" in header and header.startswith(b"#!"):
        package = next(
            (parent for parent in exe.parents if (parent / "package.json").is_file()),
            None,
        )
        node_path = (
            os.environ.get("AIOS_WORKER_PATH", os.environ.get("PATH"))
            if login
            else path
        )
        node = shutil.which("node", path=node_path)
        if package is None or node is None:
            raise ValueError("Incomplete native Node installation")
        args += [
            "--ro-bind",
            str(package),
            "/opt/package",
            "--ro-bind",
            str(Path(node).resolve()),
            "/opt/bin/node",
            "--symlink",
            "/opt/package/" + str(exe.relative_to(package)),
            entry,
        ]
        runner = [entry]
    else:
        args += ["--ro-bind", str(exe), entry]
        runner = (
            ["/usr/bin/python3", entry]
            if header.startswith(b"#!") and b"python" in header
            else [entry]
        )
    if header.startswith(b"#!") and b"python" in header:
        interpreter_path = Path(os.fsdecode(header[2:].strip().split()[0]))
        environment = interpreter_path.parent.parent
        if interpreter_path.is_absolute() and (environment / "pyvenv.cfg").is_file():
            args += ["--ro-bind", str(environment), "/opt/worker-venv"]
            runner = ["/opt/worker-venv/bin/python", entry]
    with (
        tempfile.TemporaryDirectory(prefix="team-io-") as directory,
        ExitStack() as stack,
    ):
        sockets = Path(directory)
        if login and agent.engine == "codex":
            # Give both mount namespaces a directory of known type for the deny rule.
            # The outer mount also hides any existing project-local AWS credentials.
            cloud = workspace / ".aws"
            if cloud.is_symlink() or (cloud.exists() and not cloud.is_dir()):
                raise ValueError("Expected a directory for the protected .aws path")
            try:
                cloud.mkdir(mode=0o700)
            except FileExistsError:
                pass
            else:
                _ = stack.callback(cloud.rmdir)
            empty = sockets / "empty"
            empty.mkdir(mode=0o700)
            args += ["--ro-bind", str(empty), inside + "/.aws"]
        wrapped: dict[str, StdioTool] = {}
        for idx, (name, tool) in enumerate((tools or {}).items()):
            address = sockets / str(idx)
            _ = stack.enter_context(
                stdio_socket(
                    address, [tool.command, *tool.args], tool.env, ROOT, timeout + 10
                )
            )
            mount = f"/run/tool-{idx}.sock"
            args += ["--ro-bind", str(address), mount]
            wrapped[name] = StdioTool(
                "/usr/bin/python3", ("-I", "/opt/pipe.py", mount), {}
            )
        if wrapped:
            args += ["--ro-bind", str(ROOT / "tools/team_pipe.py"), "/opt/pipe.py"]
        if agent.model_origin:
            url = urlsplit(agent.model_origin)
            host = url.hostname
            if not host:
                raise ValueError("Missing model host")
            port = url.port or 443
            local = url.scheme == "http"

            _bind_origin(stack, sockets, args, 0, host, port, local, timeout)
            if local:
                transport = [f"local:{port}"]
            else:
                authority = (
                    f"[{host}]" if ":" in host else host.encode("idna").decode("ascii")
                )
                transport = ["sites", f"{authority}:{port}", "--"]
                _proxy_env(args)
                args += ["--setenv", "NODE_USE_ENV_PROXY", "1"]
            runner = [*_transport(args), *transport, *runner]

        protected = [
            vault_directory().resolve(),
            state_dir() / "profiles",
            ROOT / "secrets",
            ROOT / "data/local/socket",
            ROOT / "backups",
        ]
        protected.extend(
            Path(os.environ[key]).resolve()
            for key in (
                "AIOS_CONTROL_CONFIG",
                "AIOS_ACCESS_FILE",
                "AIOS_BOT_TOKEN_FILE",
                "AIOS_TEAM_POLICY",
            )
            if key in os.environ
        )
        for index, flag in enumerate(args):
            if flag in ("--bind", "--ro-bind"):
                mount = Path(args[index + 1]).resolve()
                for secret in (
                    login_path("codex"),
                    login_path("claude"),
                    *(antigravity.login_home() / name for name in antigravity.LOGIN_FILES),
                ):
                    if secret.is_relative_to(mount) and not (
                        login == secret == mount
                        and args[index + 2] == "/run/worker-cli/" + secret.name
                    ):
                        raise ValueError("Worker mount overlaps the host CLI login")
                if any(
                    item.is_relative_to(mount) or mount.is_relative_to(item)
                    for item in protected
                ):
                    raise ValueError(
                        "Worker mount overlaps the controller credential vault"
                    )

        def wrap(command: list[str]) -> list[str]:
            if command[0] != agent.engine:
                raise ValueError("Unexpected native engine")
            if login and agent.engine == "codex" and "exec" in command:
                # --sandbox takes precedence over a named permissions profile.
                index = command.index("--sandbox")
                command = [
                    *command[:index],
                    *codex_permissions(writable),
                    *command[index + 2 :],
                ]
                command[1:1] = [
                    "--disable",
                    "hooks",
                    "--disable",
                    "plugins",
                    "--disable",
                    "multi_agent",
                    "--disable",
                    "code_mode",
                    "--disable",
                    "apps",
                    "--disable",
                    "computer_use",
                ]
            if login and agent.engine == "claude" and "--safe-mode" in command:
                command = [
                    "--restricted" if part == "--safe-mode" else part
                    for part in command
                ]
            return [*args, "--", *runner, *command[1:]]

        audits = tuple(Path(tool.args[tool.args.index("--audit-file") + 1])
                       for tool in (tools or {}).values() if "--audit-file" in tool.args)
        token = active_login.set(SharedLogin(agent.engine, exe, login, audits) if login else None)
        try:
            yield wrap, wrapped
        finally:
            active_login.reset(token)
