"""Locate a deployment user's native login without reading credential contents."""

import os
import time
from pathlib import Path


def login_path(engine: str) -> Path:
    if engine == "codex":
        directory, basename = os.environ.get("CODEX_HOME"), "auth.json"
    elif engine == "claude":
        directory, basename = os.environ.get("CLAUDE_CONFIG_DIR"), ".credentials.json"
    else:
        raise ValueError("Unknown native login format")
    root = Path(directory) if directory else Path.home() / ("." + engine)
    if not root.is_absolute():
        raise ValueError("Expected an absolute native CLI configuration directory")
    return root / basename


def private_login(path: Path) -> bool:
    return (
        path.is_file()
        and path.resolve() == path
        and path.stat().st_uid == os.getuid()
        and not path.stat().st_mode & 0o077
    )


class WorkerLoginRequired(ValueError):
    """The native client rejected the login before executing any work."""

    def __init__(self, engine: str):
        self.engine: str = engine
        super().__init__(f"{engine} login required")

    def alert(self) -> dict[str, object]:
        return {"engine": self.engine, "id": time.time_ns(), "next": 0}
