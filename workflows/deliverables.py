"""Freeze just the documents declared by the final producing stage."""

import base64
import hashlib
import shutil
import tempfile
from io import BytesIO
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import AliasChoices, Field, TypeAdapter

from core.attachments import attachment_bytes, file_sha256, open_attachment
from core.documents import (
    Document,
    document,
    load_document,
    string_field,
)
from core.team_policy import DeliverableKind, PolicyModel
from workers.mcp import StdioTool
from workflows.verification import RecoveryError


class OutputFile(PolicyModel):
    name: str = Field(validation_alias=AliasChoices("name", "filename"), min_length=1, max_length=180)
    source: str
    content: str = Field(default="", max_length=1024 * 1024)


class Delivery(PolicyModel):
    kind: Literal["files", "report", "none", "missing"]
    documents: list[OutputFile] = Field(default_factory=list, max_length=32)
    report_markdown: str | None = Field(default=None, max_length=1024 * 1024)


def producing_stage(mode: object, role: str, stage: str) -> bool:
    if mode == "editorial":
        # A dedicated rewrite worker records the polished draft under the reviewer role.
        if role == "reviewer":
            return stage.startswith("draft-polished-") and stage.removeprefix("draft-polished-").isdecimal()
        return role == "operator" and stage.startswith("draft-")
    if mode == "study":
        return stage.startswith("report-")
    if mode == "single":
        return True
    if mode in ("parallel", "debate"):
        return role == "researcher"
    return role in ("engineer", "operator")


def valid_name(name: str) -> str:
    if (
        not name
        or name.startswith(".")
        or "/" in name
        or "\\" in name
        or any(not character.isprintable() for character in name)
        or len(name.encode()) > 255
    ):
        raise ValueError("Expected a visible document basename")
    return name


def output_folders(
    root: Path, tools: dict[str, StdioTool]
) -> tuple[dict[str, Path], dict[str, str]]:
    folders: dict[str, Path] = {}
    visible: dict[str, str] = {}
    for key, tool in tools.items():
        suffix = "AIOS-output-" + uuid4().hex
        if "tools.computer_use.server" in tool.args and key.startswith("desktop-"):
            home = (
                Path(tool.args[tool.args.index("--root") + 1])
                / ("display-" + key.removeprefix("desktop-"))
                / "home"
            )
            if home.resolve(strict=True) != home:
                raise ValueError("Invalid desktop home")
            path = home / suffix
            visible[key] = "/home/desktop/" + suffix
        elif "tools.browser.server" in tool.args and key.startswith("browser-"):
            path = root / suffix
            tools[key] = StdioTool(
                tool.command, (*tool.args, "--output-dir", str(path)), tool.env
            )
            visible[key] = "/work"
        else:
            continue
        path.mkdir(mode=0o700)
        folders[key] = path
    return folders, visible


def freeze(
    root: Path,
    stage: str,
    delivery: Delivery,
    sources: dict[str, Path],
    verified: dict[str, dict[str, str]] | None = None,
) -> list[Path]:
    if bool(delivery.documents) != (delivery.kind == "files"):
        raise ValueError("File delivery requires an explicit, nonempty document list")
    result: list[Path] = []
    for item in delivery.documents:
        name = valid_name(item.name)
        folder = root / "deliverables" / stage
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest = folder / name
        if dest in result:
            raise ValueError("Duplicate final document name")
        if item.source in sources and not item.content:
            source = open_attachment(sources[item.source], name, single_link=True)
        elif item.source in ("utf8", "base64"):
            data = (
                item.content.encode()
                if item.source == "utf8"
                else base64.b64decode(item.content, validate=True)
            )
            source = BytesIO(data)
        else:
            raise ValueError("Unknown document source")
        with source as original, dest.open("xb") as stream:
            shutil.copyfileobj(original, stream, 1024 * 1024)
        if (
            verified is not None
            and item.source in verified
            and file_sha256(dest) != verified[item.source].get(name)
        ):
            raise RecoveryError("Upstream document differs from its verified receipt")
        result.append(dest)
    return result


def final_documents(root: Path, result: Document, requested: DeliverableKind) -> dict[str, tuple[Path, str]]:
    if result.get("status") != "completed":
        raise RecoveryError("Expected a successfully completed task")
    proofs = TypeAdapter(list[Document]).validate_python(result["worker_results"])
    selected = next((proof for proof in reversed(proofs) if "delivery_kind" in proof
                     and producing_stage(result.get("mode"), string_field(proof, "role"), string_field(proof, "task_id"))), None)
    if selected is None:
        raise RecoveryError("Missing final document declaration")
    stage = string_field(selected, "task_id")
    if result.get("mode") == "editorial" and result.get("reviewed_draft") != stage:
        raise RecoveryError("Selected editorial files lack a matching review")
    # Re-read the declaration covered by the same stage hash as its frozen files.
    hashes = document(selected["hashes"])
    filename = stage + ".json"
    raw = attachment_bytes(root, filename, 40 * 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != hashes.get(filename):
        raise RecoveryError("Final declaration differs from its receipt")
    answer = load_document(raw)
    delivery = Delivery.model_validate(answer["delivery"])
    if selected["delivery_kind"] != delivery.kind:
        raise RecoveryError("Final declaration differs from the worker answer")
    if delivery.kind == "missing":
        raise RecoveryError("Requested document was not produced")
    if requested == "none":
        return {}
    if delivery.kind != requested:
        raise RecoveryError("Worker output does not match the requested project deliverable")
    if delivery.kind == "report":
        summary = delivery.report_markdown
        if not summary or not summary.strip():
            raise RecoveryError("Missing standalone project report")
        name = string_field(result, "run_id") + ".md"
        folder = root / "deliverables" / "final"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        body = summary.encode()
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
            _ = tmp.write(body)
        _ = Path(tmp.name).replace(folder / name)
        return {name: (folder / name, hashlib.sha256(body).hexdigest())}
    files: dict[str, tuple[Path, str]] = {}
    for item in delivery.documents:
        key = f"deliverables/{stage}/{valid_name(item.name)}"
        path = root / key
        # Collaboration.result has just verified this regular file against the stage ledger.
        files[item.name] = (path, string_field(hashes, key))
    if not files:
        raise RecoveryError("Missing declared files")
    if result.get("mode") == "editorial":
        for name, item in document(result.get("editorial_artwork", {})).items():
            asset = document(item)
            if valid_name(name) in files:
                raise RecoveryError("Editorial image name collides with a draft")
            files[name] = (root / string_field(asset, "path"), string_field(asset, "sha256"))
    return files
