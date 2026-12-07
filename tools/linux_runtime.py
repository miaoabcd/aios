"""Minimum filesystem for an unprivileged, network-isolated Linux GUI process."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def socket_directory(directory: Path) -> Generator[Path, None, None]:
    """Bind Unix sockets inside long project paths through a short Linux fd path."""
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield Path(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)


def isolated_command(
    home: Path,
    *,
    display: int | None = None,
    authority: Path | None = None,
    cwd: str = "/home/desktop",
) -> list[str]:
    cmd = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--symlink",
        "usr/sbin",
        "/sbin",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/etc",
        "--dir",
        "/run",
        "--perms",
        "0700",
        "--dir",
        "/run/desktop",
        "--bind",
        str(home),
        "/home/desktop",
        "--chdir",
        cwd,
        "--clearenv",
        "--setenv",
        "HOME",
        "/home/desktop",
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "XDG_RUNTIME_DIR",
        "/run/desktop",
        "--setenv",
        "NO_AT_BRIDGE",
        "1",
    ]
    for name in (
        "fonts",
        "X11",
        "xdg",
        "alternatives",
        "ld.so.cache",
        "ssl/certs",
        "localtime",
        "machine-id",
    ):
        path = Path("/etc") / name
        if path.exists():
            cmd.extend(["--ro-bind", str(path), str(path)])
    if (display is None) != (authority is None):
        raise ValueError("Bind both the display and its authority")
    if display is not None and authority is not None:
        socket = f"/tmp/.X11-unix/X{display}"
        cmd.extend(
            [
                "--dir",
                "/tmp/.X11-unix",
                "--ro-bind",
                socket,
                socket,
                "--ro-bind",
                str(authority),
                "/run/Xauthority",
                "--setenv",
                "DISPLAY",
                f":{display}",
                "--setenv",
                "XAUTHORITY",
                "/run/Xauthority",
            ]
        )
    # GLib, GTK and Chromium need a user entry. Keep the host accounts out of the runtime.
    identity = home.parent / "identity"
    identity.mkdir(mode=0o700, exist_ok=True)
    for name, value in (
        (
            "passwd",
            f"desktop:x:{os.getuid()}:{os.getgid()}:Desktop:/home/desktop:/bin/false\n",
        ),
        ("group", f"desktop:x:{os.getgid()}:\n"),
    ):
        path = identity / name
        if not path.exists():
            _ = path.write_text(value)
        cmd.extend(["--ro-bind", str(path), f"/etc/{name}"])
    return cmd
