"""Offline execution and controller-side receipts for a pinned Cargo integration test."""

import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

try:
    from typing_extensions import TypedDict
except ImportError:  # Standalone checks can use the system Python.
    from typing import TypedDict

from core.documents import document, load_document
from tools.linux_runtime import isolated_command
from workers._process import CommandOutput, capture_command


class CargoReceipt(TypedDict):
    passed: list[str]
    failed: list[str]
    ignored: list[str]


def target_name(test: Path) -> str:
    if test.parent != Path("tests") or not re.fullmatch(
        r"[A-Za-z0-9_][A-Za-z0-9_-]*\.rs", test.name
    ):
        raise ValueError("Expected a Cargo integration target at tests/<name>.rs")
    return test.stem


def validate_inputs(
    inputs: Mapping[str, str], sources: Sequence[Path], test: Path
) -> None:
    _ = target_name(test)
    if not {"Cargo.toml", "Cargo.lock", test.as_posix()}.issubset(inputs) or not sources:
        raise ValueError(
            "A Cargo regression needs pinned Cargo.toml, Cargo.lock, the original test target and editable sources"
        )
    if any(src.parts[:1] != ("src",) or src.suffix != ".rs" for src in sources):
        raise ValueError("Only admitted Rust sources under src/ are editable")
    for name, sha in inputs.items():
        path = Path(name)
        if (
            path.is_absolute()
            or path.as_posix() != name
            or not path.parts
            or any(part.startswith(".") for part in path.parts)
            or path in sources
            or not re.fullmatch("[a-f0-9]{64}", sha)
        ):
            raise ValueError("Invalid or overlapping pinned Cargo input")


def run_cargo(
    workspace: Path, home: Path, logs: Path, test: Path, timeout: float
) -> CommandOutput:
    # Resolve the installed toolchain outside the project to avoid project toolchain overrides.
    rustup = Path.home() / ".cargo/bin/rustup"
    args = isolated_command(home, cwd="/work")
    path = "/usr/bin:/bin"
    if rustup.is_file():
        exe = Path(
            subprocess.check_output(
                [str(rustup), "which", "cargo"], cwd="/", text=True, timeout=10
            ).strip()
        )
        toolchain = exe.resolve(strict=True).parents[1]
        args.extend(["--ro-bind", str(toolchain), "/opt/rust"])
        path = "/opt/rust/bin:" + path
    elif not Path("/usr/bin/cargo").is_file():
        raise ValueError("Install the Rust toolchain for the deployment user")
    registry = (
        Path(os.environ.get("CARGO_HOME", str(Path.home() / ".cargo"))) / "registry"
    )
    for kind in ("index", "cache", "src"):
        for source in sorted((registry / kind).glob("index.crates.io-*")):
            if source.is_dir() and source.resolve() == source:
                args.extend(
                    [
                        "--ro-bind",
                        str(source),
                        "/cargo/registry/" + kind + "/" + source.name,
                    ]
                )
    args.extend(
        [
            "--ro-bind",
            str(workspace),
            "/work",
            "--dir",
            "/cargo",
            "--setenv",
            "CARGO_HOME",
            "/cargo",
            "--setenv",
            "PATH",
            path,
            "--setenv",
            "CARGO_TARGET_DIR",
            "/home/desktop/target",
            "--setenv",
            "CARGO_INCREMENTAL",
            "0",
            "--setenv",
            "CARGO_PROFILE_TEST_DEBUG",
            "0",
            "--setenv",
            "CARGO_BUILD_JOBS",
            "4",
            "--",
            "cargo",
            "test",
            "--frozen",
            "--test",
            target_name(test),
            "--message-format=json-render-diagnostics",
            "--",
            "--test-threads=1",
        ]
    )
    return capture_command(
        args,
        "",
        workspace,
        logs,
        worker_home=home,
        worker_path="/usr/bin:/bin",
        timeout=timeout,
        stdout_name="stdout.log",
    )


def cargo_receipt(output: CommandOutput, test: Path) -> CargoReceipt | None:
    """Require Cargo's build record, the named harness and its complete case totals."""
    artifact = built = False
    cases: CargoReceipt = {"passed": [], "failed": [], "ignored": []}
    seen: set[str] = set()
    expected = None
    summary = None
    with output.stdout_path.open(encoding="utf-8", errors="replace") as stream:
        for raw in stream:
            line = raw.rstrip()
            if not built:
                if not line.startswith("{"):
                    continue
                try:
                    msg = load_document(line)
                except ValueError:
                    continue
                if msg.get("reason") == "compiler-artifact":
                    target = document(msg["target"])
                    if (
                        target.get("name") == target_name(test)
                        and target.get("kind") == ["test"]
                        and target.get("src_path") == "/work/" + str(test)
                        and isinstance(msg.get("executable"), str)
                    ):
                        artifact = True
                elif msg.get("reason") == "build-finished":
                    built = artifact and msg.get("success") is True
                continue
            if expected is None:
                if start := re.fullmatch(r"running (\d+) tests?", line):
                    expected = int(start[1])
                continue
            if summary is not None and line:
                return None
            if match := re.fullmatch(
                r"test (\S+) \.\.\. (ok|FAILED|ignored)(?:, .*)?", line
            ):
                name, state = match.groups()
                if name in seen:
                    return None
                seen.add(name)
                if state == "ok":
                    cases["passed"].append(name)
                elif state == "FAILED":
                    cases["failed"].append(name)
                else:
                    cases["ignored"].append(name)
            if result := re.fullmatch(
                r"test result: (ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored; 0 measured; 0 filtered out; finished in .+",
                line,
            ):
                summary = (result[1], int(result[2]), int(result[3]), int(result[4]))
    failed = bool(cases["failed"])
    if (
        not built
        or expected != len(seen)
        or not (cases["passed"] or failed)
        or output.returncode != (101 if failed else 0)
        or summary
        != (
            "FAILED" if failed else "ok",
            len(cases["passed"]),
            len(cases["failed"]),
            len(cases["ignored"]),
        )
    ):
        return None
    return cases
