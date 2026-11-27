"""Verify a local run's saved evidence against the controller's execution ledger."""

import hashlib
import json
from pathlib import Path

from .pipeline import _read_file


class RecoveryError(RuntimeError):
    """The controller lacks sufficient evidence to continue this execution."""


def _verified_file(run_dir: Path, name: str, expected: str) -> bytes:
    path = Path(name)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != name:
        raise RecoveryError("Invalid artifact path")
    try:
        data = _read_file(run_dir, path)
    except (OSError, ValueError, RuntimeError) as exc:
        raise RecoveryError(f"unreadable artifact {name}") from exc
    if hashlib.sha256(data).hexdigest() != expected:
        raise RecoveryError(f"changed artifact {name}")
    return data


def verified_review_input(root: Path, saved: dict) -> tuple[Path, str, dict]:
    name = saved["run_dir"]
    if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name:
        raise RecoveryError("Invalid artifact directory")
    run_dir = root / name
    hashes = saved["artifacts"]
    required = {"review-input.json", "fix.patch", "workers.json"}
    if not isinstance(hashes, dict) or not required.issubset(hashes):
        raise RecoveryError("Missing verified preparation artifacts")
    # Each of the two test invocations saves its stdout and stderr together.
    logs = {Path(key) for key in hashes.keys() - required}
    attempts = {p.parent for p in logs}
    if (len(attempts) != 2 or any(len(p.parts) != 1 for p in attempts)
            or logs != {p / stream for p in attempts for stream in ("stdout.log", "stderr.log")}):
        raise RecoveryError("Missing verified test logs")
    materials = _verified_file(run_dir, "review-input.json", hashes["review-input.json"]).decode("utf-8")
    evidence = json.loads(materials)
    for key in hashes.keys() - {"review-input.json"}:
        _verified_file(run_dir, key, hashes[key])
    if (not isinstance(evidence, dict) or not isinstance(evidence.get("patch"), str)
            or hashes["fix.patch"] != evidence.get("patch_sha256")
            or hashlib.sha256(evidence["patch"].encode("utf-8")).hexdigest() != hashes["fix.patch"]):
        raise RecoveryError("saved fix.patch does not match review input patch_sha256")
    return run_dir, materials, evidence


def verified_task_result(root: Path, prepare: dict, review: dict) -> dict:
    run_dir, _, evidence = verified_review_input(root, prepare)
    if review["input_sha256"] != prepare["artifacts"]["review-input.json"]:
        raise RecoveryError("Review refers to different preparation evidence")
    ref = review["review_ref"]
    _verified_file(run_dir, ref, review["stdout_sha256"])
    text_ref = Path(ref).with_name("review.txt").as_posix()
    opinion = _verified_file(run_dir, text_ref, review["text_sha256"]).decode("utf-8")
    reviewer = evidence["workers"]["reviewer"]
    return {"patch": evidence["patch"], "patch_sha256": evidence["patch_sha256"],
            "tests": {"file": evidence["test_file"], "before_exit_code": evidence["before"]["exit_code"],
                      "after_exit_code": evidence["after"]["exit_code"]},
            "review": {"worker_id": reviewer["id"], "engine": reviewer["engine"], "text": opinion}}
