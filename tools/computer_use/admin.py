"""Start an isolated desktop or administer its grants and local VNC viewer."""

import argparse
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import NoReturn

from core.emergency import check_running, epoch
from core.locks import locked

from .desktop import Desktop
from .policy import Policy


class Arguments(argparse.Namespace):
    action: str = ""
    root: Path = Path()
    display: int = 0
    seconds: int = 900
    actions: int = 150
    password_file: Path | None = None
    web_port: int = 6080
    rfb_port: int = 5910
    lease_file: Path | None = None
    browser_args: list[str] | None = None
    parent_netns: int | None = None


@contextmanager
def child(
    command: list[str], desktop: Desktop | None = None
) -> Generator[subprocess.Popen[bytes], None, None]:
    with subprocess.Popen(
        command,
        cwd=desktop.env["HOME"] if desktop else None,
        env=desktop.env if desktop else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        start_new_session=True,
    ) as process:
        try:
            yield process
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                _ = process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)


def supervise(processes: list[subprocess.Popen[bytes]], lease: Path | None = None) -> NoReturn:
    started_epoch = epoch()
    while all(process.poll() is None for process in processes):
        check_running()
        if lease is not None and not lease.is_file():
            raise RuntimeError("Desktop membership revoked")
        if started_epoch != epoch():
            raise RuntimeError("Desktop lease predates emergency stop")
        time.sleep(0.2)
    raise RuntimeError("A desktop service exited")


def start(desktop: Desktop, parent_netns: int | None = None) -> None:
    policy = desktop.policy
    network = Path("/proc/self/ns/net").stat().st_ino
    if parent_netns is None:
        # Give Xvfb and the desktop a native local X11 socket in their own network.
        os.execv(
            "/usr/bin/unshare",
            [
                "unshare",
                "--user",
                "--map-current-user",
                "--net",
                sys.executable,
                "-B",
                "-m",
                "tools.computer_use.admin",
                "start",
                "--root",
                str(policy.directory.parent),
                "--display",
                str(policy.display),
                "--parent-netns",
                str(network),
            ],
        )
    if network == parent_netns or socket.if_nameindex() != [(1, "lo")]:
        raise RuntimeError("XFCE requires a dedicated loopback-only network namespace")
    authority = Path(desktop.env["XAUTHORITY"])
    with locked(policy.directory / "runtime.lock", wait=False), ExitStack() as children:
        if (
            Path(f"/tmp/.X11-unix/X{policy.display}").exists()
            or Path(f"/tmp/.X{policy.display}-lock").exists()
        ):
            raise ValueError("Display number is in use")
        authority.touch(mode=0o600)
        _ = subprocess.run(
            ["xauth", "-q", "-f", str(authority)],
            env=desktop.env,
            check=True,
            input=f"add :{policy.display} . {secrets.token_hex(16)}\n".encode(),
        )
        xserver = children.enter_context(
            child(
                [
                    "Xvfb",
                    f":{policy.display}",
                    "-screen",
                    "0",
                    "1024x768x24",
                    "-auth",
                    str(authority),
                    "-nolisten",
                    "tcp",
                ],
                desktop,
            )
        )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and xserver.poll() is None:
            try:
                _ = desktop.size()
                break
            except RuntimeError:
                time.sleep(0.05)
        else:
            raise RuntimeError("Private display failed to start")
        session = children.enter_context(
            child(
                [
                    *desktop.sandbox(),
                    "--share-net",
                    "--",
                    "dbus-run-session",
                    "--",
                    "startxfce4",
                ],
                desktop,
            )
        )
        supervise([xserver, session])


def owns_listener(pid: int, port: int) -> bool:
    """Verify readiness against the Linux listener owned by this child."""
    proc = Path("/proc") / str(pid)
    try:
        sockets = {os.readlink(fd) for fd in (proc / "fd").iterdir()}
        return any(
            fields[1] == f"0100007F:{port:04X}" and fields[3] == "0A"
            and f"socket:[{fields[9]}]" in sockets
            for line in (proc / "net/tcp").read_text().splitlines()[1:]
            if len(fields := line.split()) >= 10
        )
    except FileNotFoundError:
        return False


def viewer(desktop: Desktop, args: Arguments) -> None:
    password = args.password_file
    if (
        password is None
        or not password.is_absolute()
        or password.resolve() != password
        or not password.is_file()
        or password.stat().st_uid != os.getuid()
        or password.stat().st_mode & 0o077
    ):
        raise ValueError("Supply a private VNC password file owned by the controller")
    if args.web_port == args.rfb_port or not all(
        1024 <= p <= 65535 for p in (args.web_port, args.rfb_port)
    ):
        raise ValueError("Choose two distinct unprivileged loopback ports")
    policy = desktop.policy
    control = args.action == "takeover"
    with (
        locked(
            policy.directory / ("human.lock" if control else "view.lock"), wait=False
        ),
        ExitStack() as services,
    ):
        if control:
            policy.change_mode("human")
            _ = services.callback(policy.change_mode, "idle", end_takeover=True)
            if args.browser_args:
                from .xfce_browser import SOCKET_NAME

                home = Path(desktop.env["HOME"])
                endpoint = home / SOCKET_NAME
                endpoint.unlink(missing_ok=True)
                bridge = services.enter_context(
                    child(
                        [
                            sys.executable,
                            "-B",
                            "-m",
                            "tools.computer_use.browser_bridge",
                            str(home),
                            *args.browser_args,
                        ]
                    )
                )
                deadline = time.monotonic() + 5
                while not endpoint.is_socket():
                    if bridge.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError("Desktop browser launcher failed to start")
                    time.sleep(0.05)
        options = [] if control else ["-viewonly"]
        vnc = services.enter_context(
            child(
                [
                    "x11vnc",
                    "-localhost",
                    "-listen",
                    "127.0.0.1",
                    "-no6",
                    "-noremote",
                    "-noclipboard",
                    "-forever",
                    "-shared",
                    *options,
                    "-rfbauth",
                    str(password),
                    "-rfbport",
                    str(args.rfb_port),
                ],
                desktop,
            )
        )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and vnc.poll() is None:
            if not owns_listener(vnc.pid, args.rfb_port):
                time.sleep(0.05)
                continue
            try:
                with socket.create_connection(
                    ("127.0.0.1", args.rfb_port), timeout=0.3
                ) as probe:
                    if probe.recv(12).startswith(b"RFB "):
                        break
            except OSError:
                pass
            time.sleep(0.05)
        else:
            raise RuntimeError("VNC failed to start")
        web = services.enter_context(
            child(
                [
                    "websockify",
                    "--web=/usr/share/novnc",
                    f"127.0.0.1:{args.web_port}",
                    f"127.0.0.1:{args.rfb_port}",
                ],
                desktop,
            )
        )
        deadline = time.monotonic() + 5
        while not owns_listener(web.pid, args.web_port):
            if web.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("noVNC failed to start")
            time.sleep(0.05)
        if args.lease_file is not None:
            _ = services.callback(args.lease_file.unlink, missing_ok=True)
            if not args.lease_file.is_file():
                raise RuntimeError("Desktop membership revoked")
            print("READY", flush=True)
        supervise([vnc, web], args.lease_file)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument(
        "action", choices=["start", "grant", "revoke", "view", "takeover"]
    )
    _ = parser.add_argument("--root", required=True, type=Path)
    _ = parser.add_argument("--display", required=True, type=int)
    _ = parser.add_argument("--seconds", type=int, default=900)
    _ = parser.add_argument("--actions", type=int, default=150)
    _ = parser.add_argument("--password-file", type=Path)
    _ = parser.add_argument("--web-port", type=int, default=6080)
    _ = parser.add_argument("--rfb-port", type=int, default=5910)
    _ = parser.add_argument("--lease-file", type=Path, help=argparse.SUPPRESS)
    _ = parser.add_argument("--browser-args", nargs=argparse.REMAINDER)
    _ = parser.add_argument("--parent-netns", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args(namespace=Arguments())
    _ = os.umask(0o077)
    policy = Policy(args.root, args.display)

    def interrupt(_signum: int, _frame: object) -> NoReturn:
        raise KeyboardInterrupt

    _ = signal.signal(signal.SIGTERM, interrupt)
    try:
        if args.action == "start":
            start(Desktop(policy), args.parent_netns)
        elif args.action == "grant":
            print(policy.grant(args.seconds, args.actions))
        elif args.action == "revoke":
            with locked(policy.directory / "human.lock", wait=False):
                policy.change_mode("idle", end_takeover=True)
        else:
            viewer(Desktop(policy), args)
    except KeyboardInterrupt:
        return
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
