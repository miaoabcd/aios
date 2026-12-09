"""Reproduce a regression, verify a candidate patch, then request an independent review."""

import difflib
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Literal

try:
    from typing_extensions import TypedDict
except ImportError:  # The standalone worker pipeline also runs with the Python 3.10 standard library.
    from typing import TypedDict

from core.project_skills import worker_instruction
from tools.linux_runtime import isolated_command
from workers._process import CommandOutput, capture_command
from workers.claude import run_claude, run_claude_review
from workers.codex import run_codex, run_codex_review
from workers.mcp import StdioTool
from workers.reply import WorkerReply
from workers.session import NativeSession, turn_workspace

from .cargo_regression import (
    CargoReceipt,
    cargo_receipt,
    run_cargo,
    target_name,
    validate_inputs,
)
from .verification import running_verifier

Role = Literal["engineer", "reviewer"]
WorkerFailureReason = Literal["not_registered", "invalid_engine", "role_not_allowed", "home_unavailable", "cli_unavailable"]


class WorkerUnavailable(ValueError):
    def __init__(self, reason: WorkerFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason: WorkerFailureReason = reason


class TestRecord(TypedDict):
    exit_code: int
    stdout: str
    stderr: str


class HashCheck(TypedDict):
    declared: str
    computed: dict[str, str]
    matched: bool


class WorkerAssignment(TypedDict):
    id: str
    engine: str


class _ReviewInput(TypedDict):
    workers: dict[str, WorkerAssignment]
    task: str
    patch: str
    patch_sha256: str
    baseline_test: dict[str, str]
    test_file: str
    files: dict[str, str]
    before: TestRecord
    after: TestRecord


class CargoEvidence(TypedDict):
    inputs: dict[str, str]
    command: list[str]
    before: CargoReceipt
    after: CargoReceipt


class ReviewInput(_ReviewInput, total=False):
    cargo: CargoEvidence


class ReviewEvidence(ReviewInput):
    controller_sha256_checks: dict[str, HashCheck]


@dataclass(frozen=True)
class LocalWorker:
    """A trusted local instance and the roles its isolated runtime supports."""

    engine: Literal["codex", "claude"]
    home: Path
    roles: frozenset[Role]
    model: str | None = None
    effort: str | None = None


def select_worker(
    role: Role, name: str, registry: Mapping[str, LocalWorker], worker_path: str,
) -> LocalWorker:
    worker = registry.get(name)
    label = f"{role} worker {name!r}"
    if worker is None:
        raise WorkerUnavailable("not_registered", f"{label} is not registered")
    if worker.engine not in ("codex", "claude"):
        raise WorkerUnavailable("invalid_engine", f"{label} uses unsupported engine {worker.engine!r}")
    if name in ("codex", "claude") and worker.engine != name:
        raise WorkerUnavailable("invalid_engine", f"{label} must use the {name!r} engine")
    if role not in worker.roles:
        raise WorkerUnavailable("role_not_allowed", f"{label} is not configured for this role")
    if not worker.home.is_dir() or not os.access(worker.home, os.R_OK | os.X_OK):
        raise WorkerUnavailable("home_unavailable", f"{label} has no accessible HOME directory")
    if shutil.which(worker.engine, path=worker_path) is None:
        raise WorkerUnavailable("cli_unavailable", f"{label} has no {worker.engine!r} executable on the configured PATH")
    return worker


@dataclass(frozen=True)
class LocalFixResult:
    status: Literal["baseline_failed_to_reproduce", "implementation_failed", "tests_failed", "verifier_error",
                    "verification_failed", "ready_for_review", "review_failed", "review_received"]
    run_dir: Path
    before: CommandOutput
    patch_path: Path | None = None
    after: CommandOutput | None = None
    review: WorkerReply | None = None
    error: str | None = None


def _write_files(directory: Path, files: dict[Path, bytes]) -> None:
    for name, contents in files.items():
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        _ = target.write_bytes(contents)


def read_regular_file(directory: Path, name: Path) -> bytes:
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


def frozen_cargo_inputs(project: Path, inputs: Mapping[str, str], sources: Sequence[Path], test: Path) -> dict[Path, bytes]:
    if not inputs:
        return {}
    validate_inputs(inputs, sources, test)
    result: dict[Path, bytes] = {}
    for name, expected in inputs.items():
        path = Path(name)
        data = read_regular_file(project, path)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"Cargo verification input changed: {name}")
        result[path] = data
    return result


def run_regression(files: dict[Path, bytes], test_file: Path, run_dir: Path, timeout: float,
                   cargo_files: Mapping[Path, bytes], *, read_only: bool = False,
                   ) -> tuple[CommandOutput, bool, CargoReceipt | None]:
    with tempfile.TemporaryDirectory(dir=run_dir) as temp:
        root = Path(temp)
        workspace = root / "workspace"
        home = root / "home"
        home.mkdir()
        _write_files(workspace, {**files, **cargo_files})
        if cargo_files:
            output = run_cargo(workspace, home, run_dir, test_file, timeout)
            cases = cargo_receipt(output, test_file)
            return output, cases is not None, cases
        # Use the control interpreter, an empty HOME and the original unittest module.
        runner = Path(__file__).with_name("_run_regression.py")
        receipt = home / "test-result"
        output = capture_command(
            isolated_command(home, cwd="/work")
            + [
                "--ro-bind" if read_only else "--bind",
                str(workspace),
                "/work",
                "--ro-bind",
                str(runner.resolve()),
                "/run/regression.py",
                "--",
                "/usr/bin/python3",
                "-I",
                "-B",
                "/run/regression.py",
                str(test_file),
                "/home/desktop/test-result",
            ],
            "",
            workspace,
            run_dir,
            worker_home=home,
            worker_path="/usr/bin:/bin",
            timeout=timeout,
            stdout_name="stdout.log",
        )
        completed = receipt.is_file() and receipt.read_bytes() == str(output.returncode).encode()
        return output, completed, None


def _test_record(output: CommandOutput, cases: CargoReceipt | None) -> TestRecord:
    stdout = output.stdout_path.read_text(encoding="utf-8", errors="replace")
    stderr = output.stderr_path.read_text(encoding="utf-8", errors="replace")
    record: TestRecord = {"exit_code": output.returncode, "stdout": stdout, "stderr": stderr}
    if cases is not None:
        # Cargo emits one machine record per dependency. Preserve the full logs on disk.
        record["stdout"] = stdout[stdout.rfind("\nrunning "):].lstrip()
        record["stderr"] = stderr[-6000:]
    return record

def _checked_sha256(artifact: str, declared: str, **sources: bytes) -> HashCheck:
    computed = {}
    for source, data in sources.items():
        digest = hashlib.sha256(data).hexdigest()
        if digest != declared:
            raise ValueError(f"{artifact}: SHA-256 mismatch for {source} (expected {declared}, got {digest})")
        computed[source] = digest
    return {"declared": declared, "computed": computed, "matched": True}


def request_review(reader: LocalWorker, materials: str, run_dir: Path, worker_path: str,
                    timeout: float, session: NativeSession | None = None) -> WorkerReply:
    run_review = run_claude_review if reader.engine == "claude" else run_codex_review
    return run_review(
        materials, run_dir, worker_home=reader.home, worker_path=worker_path,
        timeout=timeout, session=session, model=reader.model, effort=reader.effort,
    )


def run_local_fix(
    prompt: str, project: Path, log_root: Path, *, source_files: Sequence[Path],
    test_file: Path, worker_path: str, codex_home: Path | None = None, claude_home: Path | None = None,
    timeout: float = 1800, engineer: str = "codex", reviewer: str = "claude",
    workers: Mapping[str, LocalWorker] | None = None,
    defer_review: bool = False, engineer_session: NativeSession | None = None,
    engineer_tools: Mapping[str, StdioTool] | None = None,
    before_engineer: Callable[[], None] | None = None,
    cargo_inputs: Mapping[str, str] | None = None,
) -> LocalFixResult:
    """Run a local fix against selected UTF-8 files inside a pre-isolated runtime.

    File names are relative to project. The engineer edits a disposable copy. The delivered
    patch covers only the named sources. The caller decides whether to accept it.
    Select registered worker IDs per call. Unavailable selections raise ValueError
    before the baseline starts. The trusted registry can restrict roles per instance.
    With defer_review, hand the verified artifacts to a separate review stage.
    Worker CLI errors propagate. A controller-side verifier fault raises VerifierError.
    """
    if any(not Path(entry).is_absolute() for entry in worker_path.split(os.pathsep)):
        raise ValueError("Worker PATH entries must be absolute")
    registry = dict(workers or {})
    roles: frozenset[Role] = frozenset({"engineer", "reviewer"})
    if codex_home is not None:
        _ = registry.setdefault("codex", LocalWorker("codex", codex_home, roles))
    if claude_home is not None:
        _ = registry.setdefault("claude", LocalWorker("claude", claude_home, roles))
    writer = select_worker("engineer", engineer, registry, worker_path)
    reader = select_worker("reviewer", reviewer, registry, worker_path)
    assignments: dict[str, WorkerAssignment] = {"engineer": {"id": engineer, "engine": writer.engine},
                   "reviewer": {"id": reviewer, "engine": reader.engine}}
    project = project.resolve(strict=True)
    names = [*source_files, test_file]
    if not source_files or len(names) != len(set(names)):
        raise ValueError("Provide distinct source files and one original test")
    if any(name.is_absolute() or ".." in name.parts for name in names):
        raise ValueError("File names must be relative to the project")
    original = {name: read_regular_file(project, name) for name in names}
    baseline_test = original[test_file]
    for contents in original.values():
        _ = contents.decode("utf-8")
    log_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="local-fix-", dir=log_root.resolve()))
    _ = (run_dir / "workers.json").write_text(json.dumps(assignments, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
    with running_verifier(run_dir):
        pinned = frozen_cargo_inputs(project, cargo_inputs or {}, source_files, test_file)
        if pinned and pinned[test_file] != baseline_test:
            raise ValueError("The original Cargo test changed while capturing its inputs")
        before, completed, baseline_cases = run_regression(original, test_file, run_dir, timeout, pinned)
    if not completed:
        return LocalFixResult("verifier_error", run_dir, before, error="Missing or invalid baseline verifier receipt")
    if before.returncode != (101 if pinned else 1):
        return LocalFixResult("baseline_failed_to_reproduce", run_dir, before,
                              error=f"No confirmed regression assertion failure (exit {before.returncode})")

    if before_engineer is not None:
        before_engineer()
    with turn_workspace(engineer_session, root=run_dir) as workspace:
        test_modules = {name: data for name, data in pinned.items() if name.parts[0] == "tests"}
        _write_files(workspace, {**original, **test_modules})
        instruction = (f"{prompt}{worker_instruction()}\n\nEditable sources: {', '.join(map(str, source_files))}."
                       f" Keep the original test {test_file} unchanged.")
        if writer.engine == "codex":
            turn = run_codex(
                instruction, workspace, run_dir, worker_home=writer.home, worker_path=worker_path,
                timeout=timeout, session=engineer_session, servers=engineer_tools, model=writer.model, effort=writer.effort,
            ).parse_turn()
        else:
            turn = run_claude(
                instruction, workspace, run_dir, worker_home=writer.home, worker_path=worker_path,
                timeout=timeout, session=engineer_session, servers=engineer_tools, model=writer.model, effort=writer.effort,
            )
        if turn.status != "completed":
            return LocalFixResult("implementation_failed", run_dir, before, error=turn.error)
        try:
            candidate = {name: read_regular_file(workspace, name) for name in names}
            if candidate[test_file] != baseline_test:
                raise ValueError(f"The original test was changed: {test_file}")
            if any(read_regular_file(workspace, name) != data for name, data in test_modules.items()):
                raise ValueError("An original Cargo test module was changed")
            for contents in candidate.values():
                _ = contents.decode("utf-8")
        except (OSError, ValueError, RuntimeError) as exc:
            return LocalFixResult("implementation_failed", run_dir, before, error=str(exc))

    patch = b"".join(_patch(name, original[name], candidate[name]) for name in source_files)
    if not patch:
        return LocalFixResult("implementation_failed", run_dir, before, error="No source changes")
    patch_path = run_dir / "fix.patch"
    with running_verifier(run_dir):
        _ = patch_path.write_bytes(patch)
        after, completed, retest_cases = run_regression(candidate, test_file, run_dir, timeout, pinned)
        if baseline_cases and retest_cases:
            completed = (
                set(baseline_cases["passed"] + baseline_cases["failed"]) == set(retest_cases["passed"] + retest_cases["failed"])
                and set(baseline_cases["ignored"]) == set(retest_cases["ignored"])
            )
        if not completed:
            return LocalFixResult("verifier_error", run_dir, before, patch_path, after,
                                  error="Missing or invalid retest verifier receipt")
        if after.returncode != 0:
            return LocalFixResult("tests_failed", run_dir, before, patch_path, after,
                                  error=f"No confirmed passing result from the original test (exit {after.returncode})")

        evidence: ReviewEvidence = {
            "controller_sha256_checks": {},
            "workers": assignments,
            "task": prompt, "patch": patch.decode(), "patch_sha256": hashlib.sha256(patch).hexdigest(),
            "baseline_test": {"content": baseline_test.decode("utf-8"),
                              "sha256": hashlib.sha256(baseline_test).hexdigest()},
            "test_file": str(test_file), "files": {str(k): v.decode() for k, v in candidate.items()},
            "before": _test_record(before, baseline_cases), "after": _test_record(after, retest_cases),
        }
        if cargo_inputs and baseline_cases and retest_cases:
            evidence["cargo"] = {
                "inputs": dict(cargo_inputs), "command": ["cargo", "test", "--frozen", "--test", target_name(test_file)],
                "before": baseline_cases, "after": retest_cases,
            }
            evidence["files"].update({str(name): data.decode() for name, data in test_modules.items()})
        try:
            evidence["controller_sha256_checks"] = {
                "patch": _checked_sha256(
                    "patch", evidence["patch_sha256"], saved_file=read_regular_file(run_dir, Path("fix.patch")),
                    review_text_utf8=evidence["patch"].encode("utf-8"),
                ),
                "baseline_test": _checked_sha256(
                    "baseline_test", evidence["baseline_test"]["sha256"],
                    baseline_text_utf8=evidence["baseline_test"]["content"].encode("utf-8"),
                    retest_text_utf8=evidence["files"][evidence["test_file"]].encode("utf-8"),
                ),
            }
        except (OSError, ValueError) as exc:
            return LocalFixResult("verification_failed", run_dir, before, patch_path, after, error=str(exc))
        materials = json.dumps(evidence, ensure_ascii=False, indent=2)
        _ = (run_dir / "review-input.json").write_text(materials, encoding="utf-8")
    if defer_review:
        return LocalFixResult("ready_for_review", run_dir, before, patch_path, after)
    review = request_review(reader, materials, run_dir, worker_path, timeout)
    status = "review_received" if review.status == "review_received" else "review_failed"
    return LocalFixResult(status, run_dir, before, patch_path, after, review, review.error)
