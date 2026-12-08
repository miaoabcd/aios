"""Verify a local run's saved evidence against the controller's execution ledger."""

import hashlib
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from core.attachments import open_attachment, stream_sha256
from core.documents import Document, is_document, string_field

from .pipeline import ReviewInput
from .verification import RecoveryError

__all__ = ["RecoveryError", "verified_review_input", "verified_task_result"]

_REVIEW_INPUT = TypeAdapter(ReviewInput)
MAX_REVIEW_BYTES = 40 * 1024 * 1024


@contextmanager
def _reading_evidence() -> Generator[None, None, None]:
    try:
        yield
    except (KeyError, TypeError, ValueError) as exc:
        raise RecoveryError("Invalid stored evidence") from exc


def _verified_file(
    run_dir: Path, name: str, expected: str, *, read: bool = False
) -> bytes:
    try:
        with open_attachment(run_dir, name) as stream:
            if read:
                size = os.fstat(stream.fileno()).st_size
                if size > MAX_REVIEW_BYTES:
                    raise ValueError("Review material exceeds 40 MiB")
                data = stream.read(size + 1)
                if len(data) != size:
                    raise ValueError("Review material changed during verification")
                actual = hashlib.sha256(data).hexdigest()
            else:
                actual = stream_sha256(stream)
                data = b""
    except (OSError, ValueError, RuntimeError) as exc:
        raise RecoveryError(f"unreadable artifact {name}") from exc
    if actual != expected:
        raise RecoveryError(f"changed artifact {name}")
    return data


@_reading_evidence()
def verified_review_input(root: Path, saved: Document) -> tuple[Path, str, ReviewInput]:
    name = saved["run_dir"]
    if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name:
        raise RecoveryError("Invalid artifact directory")
    run_dir = root / name
    hashes = saved["artifacts"]
    required = {"review-input.json", "fix.patch", "workers.json"}
    if not is_document(hashes) or not required.issubset(hashes):
        raise RecoveryError("Missing verified preparation artifacts")
    # Each of the two test invocations saves its stdout and stderr together.
    logs = {Path(key) for key in hashes.keys() - required}
    attempts = {p.parent for p in logs}
    if (len(attempts) != 2 or any(len(p.parts) != 1 for p in attempts)
            or logs != {p / stream for p in attempts for stream in ("stdout.log", "stderr.log")}):
        raise RecoveryError("Missing verified test logs")
    materials = _verified_file(run_dir, "review-input.json", string_field(hashes, "review-input.json"), read=True).decode("utf-8")
    try:
        evidence = _REVIEW_INPUT.validate_json(materials, strict=True)
    except ValidationError as exc:
        raise RecoveryError("Invalid saved review input") from exc
    for key in hashes.keys() - {"review-input.json"}:
        _ = _verified_file(run_dir, key, string_field(hashes, key))
    if (hashes["fix.patch"] != evidence["patch_sha256"]
            or hashlib.sha256(evidence["patch"].encode("utf-8")).hexdigest() != hashes["fix.patch"]):
        raise RecoveryError("saved fix.patch does not match review input patch_sha256")
    return run_dir, materials, evidence


@_reading_evidence()
def verified_task_result(root: Path, prepare: Document, review: Document) -> Document:
    run_dir, materials, evidence = verified_review_input(root, prepare)
    if review["input_sha256"] != hashlib.sha256(materials.encode()).hexdigest():
        raise RecoveryError("Review refers to different preparation evidence")
    ref = string_field(review, "review_ref")
    _ = _verified_file(run_dir, ref, string_field(review, "stdout_sha256"))
    text_ref = Path(ref).with_name("review.txt").as_posix()
    opinion = _verified_file(run_dir, text_ref, string_field(review, "text_sha256"), read=True).decode("utf-8")
    reviewer = evidence["workers"]["reviewer"]
    tests: Document = {"file": evidence["test_file"], "before_exit_code": evidence["before"]["exit_code"],
                       "after_exit_code": evidence["after"]["exit_code"]}
    if cargo := evidence.get("cargo"):
        tests.update(command=cargo["command"], lock_sha256=cargo["inputs"]["Cargo.lock"],
                     before=cargo["before"], after=cargo["after"])
    return {"patch": evidence["patch"], "patch_sha256": evidence["patch_sha256"],
            "tests": tests,
            "review": {"worker_id": reviewer["id"], "engine": reviewer["engine"], "text": opinion}}
