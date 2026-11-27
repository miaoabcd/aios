"""Start an isolated desktop or administer its grants and local VNC viewer."""

import argparse
import os
import secrets
import signal
import socket
import subprocess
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


@contextmanager
def child(
    command: list[str], desktop: Desktop
) -> Generator[subprocess.Popen[bytes], None, None]:
    with subprocess.Popen(
        command,
        cwd=desktop.env["HOME"],
        env=desktop.env,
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


def supervise(processes: list[subprocess.Popen[bytes]]) -> NoReturn:
    started_epoch = epoch()
    while all(process.poll() is None for process in processes):
        check_running()
        if started_epoch != epoch():
            raise RuntimeError("Desktop lease predates emergency stop")
        time.sleep(0.2)
    raise RuntimeError("A desktop service exited")


def start(desktop: Desktop) -> None:
    policy = desktop.policy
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
                [*desktop.sandbox(), "--", "dbus-run-session", "--", "startxfce4"],
                desktop,
            )
        )
        supervise([xserver, session])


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
            try:
                with socket.create_connection(
                    ("127.0.0.1", args.rfb_port), timeout=0.3
                ) as probe:
                    if probe.recv(12).startswith(b"RFB "):
                        break
            except OSError:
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
        supervise([vnc, web])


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
    args = parser.parse_args(namespace=Arguments())
    _ = os.umask(0o077)
    policy = Policy(args.root, args.display)

    def interrupt(_signum: int, _frame: object) -> NoReturn:
        raise KeyboardInterrupt

    _ = signal.signal(signal.SIGTERM, interrupt)
    try:
        if args.action == "start":
            start(Desktop(policy))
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
