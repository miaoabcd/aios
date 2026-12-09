"""Read native provider settings only from the mounted worker profile."""

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import cast


def request_home(level: str) -> str:
    """Gemini reads user settings from GEMINI_CLI_HOME/.gemini inside the sandbox."""
    home = Path(tempfile.mkdtemp(prefix="gemini-turn-"))
    directory = home / ".gemini"
    directory.mkdir(mode=0o700)
    source = Path.home() / ".gemini"
    settings: dict[str, object] = {}
    if source.is_dir():
        for path in source.iterdir():
            if path.name == "settings.json":
                # Gemini accepts JSON settings with line and block comments.
                raw = re.sub(r'("(?:\\.|[^"\\])*")|//[^\r\n]*|/\*[\s\S]*?\*/',
                             lambda match: match[1] or " ", path.read_text())
                settings = cast(dict[str, object], json.loads(raw))
            else:
                (directory / path.name).symlink_to(path)
    configs = cast(dict[str, object], settings.setdefault("modelConfigs", {}))
    overrides = cast(list[object], configs.setdefault("customOverrides", []))
    overrides.append({
        "match": {"isChatModel": True},
        "modelConfig": {"generateContentConfig": {"thinkingConfig": {"thinkingLevel": level.upper()}}},
    })
    _ = (directory / "settings.json").write_text(json.dumps(settings))
    return str(home)


def main() -> None:
    origin, effort, *command = sys.argv[1:]
    token = Path.home() / ".gemini" / "api-key"
    if token.exists():
        if token.is_symlink() or not token.is_file() or token.stat().st_mode & 0o077:
            raise ValueError("Gemini api-key must be a private regular file")
        os.environ["GEMINI_API_KEY"] = token.read_text().strip()
    if origin:
        os.environ["GOOGLE_GEMINI_BASE_URL"] = origin
    if effort:
        os.environ["GEMINI_CLI_HOME"] = request_home(effort)
    os.execv(command[0], command)


if __name__ == "__main__":
    main()
