"""Install or invoke the XFCE preferred browser from inside the desktop sandbox."""

import re
import shutil
import socket
import sys
from pathlib import Path

SOCKET_NAME = ".aios-web-browser.sock"


def install() -> None:
    home = Path.home()
    helper_dir = home / ".local/share/xfce4/helpers"
    helper_dir.mkdir(parents=True, exist_ok=True)
    client = helper_dir / "aios-browser.py"
    _ = shutil.copyfile(__file__, client)
    command = f"/usr/bin/python3 -I {client}"
    _ = (helper_dir / "aios-browser.desktop").write_text(
        f"""[Desktop Entry]
Type=X-XFCE-Helper
Name=Project Chromium
Icon=web-browser
X-XFCE-Category=WebBrowser
X-XFCE-Commands={command};
X-XFCE-CommandsWithParameter={command} "%s";
"""
    )
    rc = home / ".config/xfce4/helpers.rc"
    rc.parent.mkdir(parents=True, exist_ok=True)
    settings = rc.read_text() if rc.exists() else ""
    settings = re.sub(r"(?m)^WebBrowser\s*=.*(?:\n|$)", "", settings)
    _ = rc.write_text(settings.rstrip("\n") + "\nWebBrowser=aios-browser\n")


def open_browser(url: str) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
        peer.settimeout(25)
        peer.connect(str(Path.home() / SOCKET_NAME))
        peer.sendall(url.encode() or b"\n")
        if peer.recv(8) != b"ok":
            raise SystemExit("Project browser could not open this page")


if __name__ == "__main__":
    if sys.argv[1:] == ["--install"]:
        install()
    else:
        open_browser(sys.argv[1] if len(sys.argv) == 2 else "")
