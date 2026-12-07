"""A controller-bound native CLI conversation and its stable working directory."""

import shutil
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from core.documents import load_document, string_field
from core.locks import locked


@dataclass(frozen=True)
class NativeSession:
    directory: Path
    previous: str | None
    publish: Callable[[str], None]

    def completed(self, output: Path, engine: str) -> None:
        if engine == "codex":
            with output.open("rb") as stream:
                matches = {
                    string_field(event, "thread_id")
                    for line in stream
                    if line.strip()
                    if (event := load_document(line)).get("type") == "thread.started"
                }
            if len(matches) != 1:
                raise ValueError("Missing or conflicting Codex thread identity")
            received = matches.pop()
        else:
            received = string_field(load_document(output.read_bytes()), "session_id")
        session_id = str(UUID(received))
        if self.previous is not None and session_id != self.previous:
            raise ValueError("Worker returned a different session identity")
        self.publish(session_id)


@contextmanager
def turn_workspace(session: NativeSession | None, *, root: Path | None = None) -> Generator[Path, None, None]:
    if session is None:
        with tempfile.TemporaryDirectory(dir=root, prefix="worker-turn-") as temp:
            yield Path(temp).resolve()
        return
    session.directory.mkdir(mode=0o700, exist_ok=True, parents=True)
    workspace = session.directory / "workspace"
    with locked(session.directory / "writer.lock", wait=False):
        if workspace.exists():
            # Keep evidence of an interrupted turn while giving the new turn clean inputs.
            _ = workspace.rename(session.directory / ("interrupted-" + uuid4().hex))
        workspace.mkdir(mode=0o700)
        try:
            yield workspace
        finally:
            shutil.rmtree(workspace)
