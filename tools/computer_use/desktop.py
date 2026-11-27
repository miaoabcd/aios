"""Bounded X11 actions for an already isolated, controller-owned desktop."""

import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.documents import Document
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
    ]


class Scroll(Empty):
    direction: Literal["up", "down"]
    steps: Annotated[int, Field(ge=1, le=20)] = 1


class Application(Empty):
    application: Literal["editor"]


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
    def __init__(self, policy: Policy):
        self.policy: Policy = policy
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
        return isolated_command(
            Path(self.env["HOME"]),
            display=self.policy.display,
            authority=Path(self.env["XAUTHORITY"]),
        )

    def size(self) -> tuple[int, int]:
        width, height = map(int, self.command("xdotool", "getdisplaygeometry").split())
        if not (
            1 <= width <= 4096 and 1 <= height <= 2160 and width * height <= 4096 * 2160
        ):
            raise ValueError("Unsupported screen dimensions")
        return width, height

    def windows(self) -> dict[int, str]:
        windows: dict[int, str] = {}
        for row in (
            self.command("wmctrl", "-lx").decode("utf-8", "replace").splitlines()
        ):
            fields = row.split(None, 4)
            if len(fields) >= 4 and fields[2].lower().split(".")[-1] == "mousepad":
                windows[int(fields[0], 16)] = fields[4][:160] if len(fields) > 4 else ""
        return windows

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
            self.apps = [app for app in self.apps if app.poll() is None]
            windows = self.windows()
            if windows:
                _ = self.command("wmctrl", "-ia", hex(next(iter(windows))))
            elif not self.apps:
                self.apps.append(
                    subprocess.Popen(
                        [
                            *self.sandbox(),
                            "--",
                            "/usr/bin/mousepad",
                            "--disable-server",
                        ],
                        cwd=self.env["HOME"],
                        env=self.env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                )
            deadline = time.monotonic() + 5
            while not self.windows() and time.monotonic() < deadline:
                time.sleep(0.05)
            _ = self.active()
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
            _ = self.active()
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
