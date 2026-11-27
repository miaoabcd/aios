"""Reproduce a Python regression, verify a candidate patch, then request a review."""

import difflib
import hashlib
import json
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Literal

from workers._process import CommandOutput, capture_command
from workers.claude import ClaudeReview, run_claude_review
from workers.codex import run_codex


@dataclass(frozen=True)
class LocalFixResult:
    status: Literal["baseline_failed_to_reproduce", "implementation_failed", "tests_failed",
                    "review_failed", "review_received"]
    run_dir: Path
    before: CommandOutput
    patch_path: Path | None = None
    after: CommandOutput | None = None
    review: ClaudeReview | None = None
    error: str | None = None


def _write_files(directory: Path, files: dict[Path, bytes]) -> None:
    for name, contents in files.items():
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents)


def _read_file(directory: Path, name: Path) -> bytes:
    path = directory / name
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError(f"Expected a regular file at {name}")
    return path.read_bytes()


def _patch(name: Path, before: bytes, after: bytes) -> bytes:
    # GNU patch expects this marker when the final line has no newline.
    lines = difflib.diff_bytes(
        difflib.unified_diff, BytesIO(before).readlines(), BytesIO(after).readlines(),
        f"a/{name}".encode(), f"b/{name}".encode(),
    )
    return b"".join(
        line if line.endswith(b"\n") else line + b"\n\\ No newline at end of file\n"
        for line in lines
    )


def _run_tests(files: dict[Path, bytes], test_file: Path, run_dir: Path,
               timeout: float) -> tuple[CommandOutput, bool]:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        workspace = root / "workspace"
        home = root / "home"
        home.mkdir()
        _write_files(workspace, files)
        # Use the control interpreter, an empty HOME and the original unittest module.
        runner = Path(__file__).with_name("_run_regression.py")
        receipt = root / "test-result"
        output = capture_command(
            [sys.executable, "-I", "-B", str(runner.resolve()), str(test_file), str(receipt)], "",
            workspace, run_dir, worker_home=home, worker_path="/usr/bin:/bin",
            timeout=timeout, stdout_name="stdout.log",
        )
        completed = receipt.is_file() and receipt.read_bytes() == str(output.returncode).encode()
        return output, completed


def _test_record(output: CommandOutput) -> dict:
    return {"exit_code": output.returncode,
            "stdout": output.stdout_path.read_text(encoding="utf-8", errors="replace"),
            "stderr": output.stderr_path.read_text(encoding="utf-8", errors="replace")}


def run_local_fix(
    prompt: str, project: Path, log_root: Path, *, source_files: Sequence[Path],
    test_file: Path, codex_home: Path, claude_home: Path, worker_path: str,
    timeout: float = 1800,
) -> LocalFixResult:
    """Run a local fix against selected UTF-8 files inside a pre-isolated runtime.

    File names are relative to project. Codex edits a disposable copy. The delivered
    patch covers only the named sources. The caller decides whether to accept it.
    CLI invocation errors and timeouts propagate as they do in the worker adapters.
    """
    project = project.resolve(strict=True)
    names = [*source_files, test_file]
    if not source_files or len(names) != len(set(names)):
        raise ValueError("Provide distinct source files and one original test")
    if any(name.is_absolute() or ".." in name.parts for name in names):
        raise ValueError("File names must be relative to the project")
    original = {name: _read_file(project, name) for name in names}
    for contents in original.values():
        contents.decode("utf-8")
    log_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="local-fix-", dir=log_root.resolve()))
    before, completed = _run_tests(original, test_file, run_dir, timeout)
    if not completed or before.returncode != 1:
        return LocalFixResult("baseline_failed_to_reproduce", run_dir, before,
                              error=f"No confirmed regression assertion failure (exit {before.returncode})")

    with tempfile.TemporaryDirectory(prefix="codex-workspace-") as temp:
        workspace = Path(temp).resolve()
        _write_files(workspace, original)
        instruction = (f"{prompt}\n\nEditable sources: {', '.join(map(str, source_files))}."
                       f" Keep the original test {test_file} unchanged.")
        turn = run_codex(instruction, workspace, run_dir, worker_home=codex_home,
                         worker_path=worker_path, timeout=timeout).parse_turn()
        if turn.status != "completed":
            return LocalFixResult("implementation_failed", run_dir, before, error=turn.error)
        try:
            if _read_file(workspace, test_file) != original[test_file]:
                raise ValueError(f"The original test was changed: {test_file}")
            candidate = {name: _read_file(workspace, name) for name in source_files}
            for contents in candidate.values():
                contents.decode("utf-8")
        except (OSError, ValueError, RuntimeError) as exc:
            return LocalFixResult("implementation_failed", run_dir, before, error=str(exc))

    patch = b"".join(_patch(name, original[name], candidate[name]) for name in source_files)
    if not patch:
        return LocalFixResult("implementation_failed", run_dir, before, error="No source changes")
    patch_path = run_dir / "fix.patch"
    patch_path.write_bytes(patch)
    candidate[test_file] = original[test_file]
    after, completed = _run_tests(candidate, test_file, run_dir, timeout)
    if not completed or after.returncode != 0:
        return LocalFixResult("tests_failed", run_dir, before, patch_path, after,
                              error=f"No confirmed passing result from the original test (exit {after.returncode})")

    evidence = {
        "task": prompt, "patch": patch.decode(), "patch_sha256": hashlib.sha256(patch).hexdigest(),
        "test_file": str(test_file), "files": {str(k): v.decode() for k, v in candidate.items()},
        "before": _test_record(before), "after": _test_record(after),
    }
    materials = json.dumps(evidence, ensure_ascii=False, indent=2)
    (run_dir / "review-input.json").write_text(materials, encoding="utf-8")
    review = run_claude_review(materials, run_dir, worker_home=claude_home, worker_path=worker_path,
                               timeout=timeout)
    status = "review_received" if review.status == "review_received" else "review_failed"
    return LocalFixResult(status, run_dir, before, patch_path, after, review, review.error)
