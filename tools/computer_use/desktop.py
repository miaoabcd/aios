"""Bounded X11 actions for an already isolated, controller-owned desktop."""

import os
import re
import subprocess
import tempfile
import time
from contextlib import ExitStack
from itertools import pairwise
from pathlib import Path
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.documents import Document
from core.resources import DEFAULT_DESKTOP_APPS, DesktopApp
from tools.linux_runtime import isolated_command

from .policy import Policy


class Empty(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(strict=True, extra="forbid")


Coordinate = Annotated[int, Field(ge=0, le=8191)]


class Point(Empty):
    x: Coordinate
    y: Coordinate


class Drag(Point):
    to_x: Coordinate
    to_y: Coordinate


class Text(Empty):
    text: Annotated[str, Field(min_length=1, max_length=2000)]


class Key(Empty):
    key: Literal[
        "Return",
        "Tab",
        "Escape",
        "BackSpace",
        "Up",
        "Down",
        "Left",
        "Right",
        "ctrl+a",
        "ctrl+c",
        "ctrl+v",
        "ctrl+o",
        "ctrl+l",
        "ctrl+s",
        "ctrl+shift+s",
        "ctrl+q",
    ]


class Scroll(Empty):
    direction: Literal["up", "down"]
    steps: Annotated[int, Field(ge=1, le=20)] = 1


class Application(Empty):
    application: DesktopApp


TOOLS: dict[str, type[Empty]] = {
    "screenshot": Empty,
    "get_screen_size": Empty,
    "list_windows": Empty,
    "open_application": Application,
    "move_mouse": Point,
    "click": Point,
    "double_click": Point,
    "right_click": Point,
    "drag": Drag,
    "type_text": Text,
    "press_key": Key,
    "scroll": Scroll,
}


class Desktop:
    def __init__(
        self, policy: Policy, applications: frozenset[DesktopApp] = DEFAULT_DESKTOP_APPS
    ):
        self.policy: Policy = policy
        self.applications: frozenset[DesktopApp] = applications
        home = policy.directory / "home"
        self.env: dict[str, str] = {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "DISPLAY": f":{policy.display}",
            "XAUTHORITY": str(policy.directory / "Xauthority"),
            "XDG_RUNTIME_DIR": str(policy.directory / "runtime"),
        }
        for directory in (home, policy.directory / "runtime"):
            directory.mkdir(mode=0o700, exist_ok=True)
        self.apps: list[subprocess.Popen[bytes]] = []

    def command(self, *args: str) -> bytes:
        try:
            return subprocess.run(
                args,
                cwd=self.env["HOME"],
                env=self.env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=12,
                check=True,
            ).stdout
        except subprocess.SubprocessError:
            raise RuntimeError(
                f"Desktop command failed: {Path(args[0]).name}"
            ) from None

    def sandbox(self) -> list[str]:
        command = isolated_command(
            Path(self.env["HOME"]),
            display=self.policy.display,
            authority=Path(self.env["XAUTHORITY"]),
        )
        # Ubuntu links Writer's document filters from /usr into /etc/libreoffice.
        return [*command, "--ro-bind-try", "/etc/libreoffice", "/etc/libreoffice"]

    def size(self) -> tuple[int, int]:
        width, height = map(int, self.command("xdotool", "getdisplaygeometry").split())
        if not (
            1 <= width <= 4096 and 1 <= height <= 2160 and width * height <= 4096 * 2160
        ):
            raise ValueError("Unsupported screen dimensions")
        return width, height

    def windows(self, application: DesktopApp | None = None) -> dict[int, str]:
        windows: dict[int, str] = {}
        allowed = (
            self.applications
            if application is None
            else self.applications.intersection({application})
        )
        writer_windows: set[int] = set()
        dialogs: dict[int, tuple[int, str]] = {}
        try:
            listing = self.command("wmctrl", "-lx")
        except RuntimeError:
            # A file dialog can close while wmctrl is still querying its properties.
            time.sleep(0.05)
            listing = self.command("wmctrl", "-lx")
        for row in listing.decode("utf-8", "replace").splitlines():
            fields = row.split(None, 4)
            if len(fields) < 4:
                continue
            wid = int(fields[0], 16)
            title = fields[4][:160] if len(fields) > 4 else ""
            app_class = fields[2].lower()
            if "editor" in allowed and app_class.split(".")[-1] == "mousepad":
                windows[wid] = title
            elif "writer" in allowed and app_class == "libreoffice.libreoffice-writer":
                writer_windows.add(wid)
                windows[wid] = title
            elif "writer" in allowed and app_class == "soffice.soffice":
                try:
                    props = self.command(
                        "xprop",
                        "-id",
                        fields[0],
                        "WM_TRANSIENT_FOR",
                        "_NET_WM_WINDOW_TYPE",
                    )
                except RuntimeError:
                    continue  # A transient window can disappear during enumeration.
                parent = re.search(
                    rb"WM_TRANSIENT_FOR\(WINDOW\): window id # (0x[0-9a-fA-F]+)", props
                )
                if parent and b"_NET_WM_WINDOW_TYPE_DIALOG" in props:
                    dialogs[wid] = (int(parent[1], 16), title)
        # LibreOffice shares a dialog class across components. Follow ownership back to Writer.
        for wid, (parent, title) in dialogs.items():
            visited = {wid}
            while parent in dialogs and parent not in visited:
                visited.add(parent)
                parent = dialogs[parent][0]
            if parent in writer_windows:
                windows[wid] = title
        return windows

    def _launch_command(
        self, application: DesktopApp, resources: ExitStack
    ) -> list[str]:
        sandbox = self.sandbox()
        if application == "editor":
            return [*sandbox, "--", "/usr/bin/mousepad", "--disable-server"]

        # Pin the private X server until Writer is ready. Only the controller holds this fd.
        pid = int(Path(f"/tmp/.X{self.policy.display}-lock").read_text())
        proc_fd = os.open(f"/proc/{pid}", os.O_DIRECTORY | os.O_NOFOLLOW)
        _ = resources.callback(os.close, proc_fd)
        proc = Path(f"/proc/{os.getpid()}/fd/{proc_fd}")
        argv = (proc / "cmdline").read_bytes().split(b"\0")
        interfaces = {
            row.split(":")[0].strip()
            for row in (proc / "net/dev").read_text().splitlines()[2:]
        }
        if (
            proc.stat().st_uid != os.getuid()
            or (proc / "exe").resolve() != Path("/usr/bin/Xvfb").resolve()
            or argv[1:2] != [self.env["DISPLAY"].encode()]
            or (b"-auth", os.fsencode(self.env["XAUTHORITY"])) not in pairwise(argv)
            or (proc / "ns/net").stat().st_ino
            == Path("/proc/self/ns/net").stat().st_ino
            or interfaces != {"lo"}
        ):
            raise ValueError("Writer requires the configured private Xvfb desktop")
        return [
            "/usr/bin/nsenter",
            f"--user={proc}/ns/user",
            f"--net={proc}/ns/net",
            "--preserve-credentials",
            "--",
            *sandbox,
            "--share-net",
            "--",
            "dbus-run-session",
            "--",
            "/usr/bin/libreoffice",
            "-env:UserInstallation=file:///tmp/worker-writer",
            "--norestore",
            "--writer",
        ]

    def _open_application(self, application: DesktopApp) -> None:
        if application not in self.applications:
            raise ValueError("Application is not enabled for this desktop binding")
        with ExitStack() as resources:
            windows = self.windows(application)
            if windows:
                _ = self.command("wmctrl", "-ia", hex(next(iter(windows))))
            else:
                self.apps = [app for app in self.apps if app.poll() is None]
                self.apps.append(
                    subprocess.Popen(
                        self._launch_command(application, resources),
                        cwd=self.env["HOME"],
                        env=self.env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                )
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                windows = self.windows(application)
                if (
                    windows
                    and int(self.command("xdotool", "getactivewindow")) in windows
                ):
                    return
                time.sleep(0.05)
            raise RuntimeError("Requested application did not gain focus")

    def active(self) -> int:
        active = int(self.command("xdotool", "getactivewindow"))
        if active not in self.windows():
            raise ValueError("Focus is outside an allowed application")
        return active

    def point(self, x: int, y: int) -> int:
        width, height = self.size()
        if x >= width or y >= height:
            raise ValueError("Coordinates exceed this display")
        _ = self.command("xdotool", "mousemove", str(x), str(y))
        location = self.command("xdotool", "getmouselocation", "--shell")
        found = re.search(rb"^WINDOW=(\d+)$", location, re.MULTILINE)
        if found is None:
            raise ValueError("Pointer window unavailable")
        pointer = int(found[1])
        allowed = self.windows()
        if pointer in allowed:
            return pointer
        # With a reparenting WM, X reports the containing frame.
        tree = self.command("xwininfo", "-id", str(pointer), "-children")
        children = {
            int(m[1], 16)
            for m in re.finditer(rb"^\s+(0x[0-9a-f]+)\s", tree, re.MULTILINE)
        }
        clients = children.intersection(allowed)
        if len(clients) != 1:
            raise ValueError("Pointer is outside an allowed window")
        client = clients.pop()
        geometry = self.command("xwininfo", "-id", str(client))
        values = {
            m[1]: int(m[2])
            for m in re.finditer(
                rb"(Absolute upper-left X|Absolute upper-left Y|Width|Height):\s*(-?\d+)",
                geometry,
            )
        }
        left, top = values[b"Absolute upper-left X"], values[b"Absolute upper-left Y"]
        if not (
            left <= x < left + values[b"Width"] and top <= y < top + values[b"Height"]
        ):
            raise ValueError("Pointer is outside the allowed application content")
        return client

    def paste(self, text: str) -> None:
        # A single UTF-8 selection avoids rapid X keymap changes dropping CJK characters.
        with tempfile.TemporaryFile() as source:
            _ = source.write(text.encode())
            _ = source.seek(0)
            with subprocess.Popen(
                ["xclip", "-quiet", "-selection", "clipboard", "-in"],
                env=self.env,
                stdin=source,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ) as clipboard:
                try:
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline and clipboard.poll() is None:
                        try:
                            if (
                                self.command("xclip", "-selection", "clipboard", "-out")
                                == text.encode()
                            ):
                                break
                        except RuntimeError:
                            pass
                        time.sleep(0.02)
                    else:
                        raise RuntimeError("Clipboard unavailable")
                    _ = self.active()
                    _ = self.command("xdotool", "key", "--clearmodifiers", "ctrl+v")
                    time.sleep(0.2)
                finally:
                    clipboard.terminate()

    def perform(self, name: str, arguments: Document) -> bytes | str:
        args = TOOLS[name].model_validate(arguments)
        if name == "screenshot":
            _ = self.size()
            image = self.command("import", "-window", "root", "-depth", "8", "png:-")
            if (
                not image.startswith(b"\x89PNG\r\n\x1a\n")
                or len(image) > 8 * 1024 * 1024
            ):
                raise ValueError("Screenshot exceeded the PNG limit")
            return image
        if name == "get_screen_size":
            width, height = self.size()
            return f"{width}x{height}"
        if name == "list_windows":
            return "\n".join(f"{key} {title}" for key, title in self.windows().items())
        if isinstance(args, Application):
            self._open_application(args.application)
        elif isinstance(args, Drag):
            destination = self.point(args.to_x, args.to_y)
            if self.point(args.x, args.y) != destination:
                raise ValueError("Drag requires one allowed window")
            try:
                _ = self.command(
                    "xdotool",
                    "mousedown",
                    "1",
                    "mousemove",
                    str(args.to_x),
                    str(args.to_y),
                )
            finally:
                _ = self.command("xdotool", "mouseup", "1")
        elif isinstance(args, Point):
            _ = self.point(args.x, args.y)
            if name != "move_mouse":
                _ = self.command(
                    "xdotool",
                    "click",
                    "--repeat",
                    "2" if name == "double_click" else "1",
                    "3" if name == "right_click" else "1",
                )
        elif isinstance(args, Text):
            _ = self.active()
            if any(ord(ch) < 32 and ch not in "\n\t" for ch in args.text):
                raise ValueError("Unsupported control character")
            self.paste(args.text)
        elif isinstance(args, Key):
            active = self.active()
            if args.key in (
                "ctrl+o",
                "ctrl+l",
                "ctrl+s",
                "ctrl+shift+s",
                "ctrl+q",
            ) and active not in self.windows("writer"):
                raise ValueError("Document shortcuts require an enabled Writer window")
            _ = self.command("xdotool", "key", "--clearmodifiers", args.key)
        elif isinstance(args, Scroll):
            pos = (
                self.command("xdotool", "getmouselocation", "--shell")
                .decode()
                .splitlines()
            )
            values = dict(line.split("=", 1) for line in pos)
            _ = self.point(int(values["X"]), int(values["Y"]))
            _ = self.command(
                "xdotool",
                "click",
                "--repeat",
                str(args.steps),
                "4" if args.direction == "up" else "5",
            )
        return "OK"
