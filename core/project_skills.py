"""Project-owned skill packages and the read-only snapshot for one worker dispatch."""

import hashlib
import io
import json
import os
import re
import stat
import tempfile
import zipfile
import zlib
from collections.abc import Collection, Generator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import cast

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode

from core.attachments import open_attachment
from core.documents import Document, load_document
from core.identifiers import SKILL_NAME_PATTERN
from core.project_workers import ProjectWorkers

GLOBAL = Path(__file__).resolve().parents[1] / "skills"
MOUNT = "/opt/project-skills"
MAX_PACKAGE = 8 * 1024 * 1024
MAX_GUIDE = 64 * 1024
MAX_FILES = 256
_NO_EXECUTABLES: frozenset[str] = frozenset()
NAME = re.compile(SKILL_NAME_PATTERN)


class SkillError(ValueError):
    """A validation message safe to display to the installer."""


def valid_name(name: str) -> bool:
    return len(name) <= 64 and NAME.fullmatch(name) is not None


def global_names() -> list[str]:
    return sorted(p.parent.name for p in GLOBAL.glob("*/SKILL.md"))


def _metadata(data: bytes) -> tuple[str, str]:
    if len(data) > MAX_GUIDE:
        raise SkillError("SKILL.md 最大为 64 KiB。")
    try:
        text = data.decode("utf-8-sig").replace("\r\n", "\n")
        first, separator, rest = text.partition("\n")
        boundary = re.search(r"^---[ \t]*$", rest, re.MULTILINE)
        if (
            first.strip() != "---"
            or not separator
            or not boundary
            or not rest[boundary.end() :].strip()
        ):
            raise SkillError("SKILL.md 需要 YAML 文件头和正文。")
        node = yaml.BaseLoader(rest[: boundary.start()]).get_single_node()
    except (UnicodeError, yaml.YAMLError, RecursionError) as exc:
        raise SkillError("SKILL.md 需要有效的 UTF-8 和 YAML 文件头。") from exc
    header: dict[str, str] = {}
    if isinstance(node, MappingNode):
        for key, value in cast(list[tuple[Node, Node]], node.value):
            field = cast(str, key.value) if isinstance(key, ScalarNode) else ""
            if field in ("name", "description"):
                if field in header or not isinstance(value, ScalarNode):
                    raise SkillError("请填写唯一的 name 和 description。")
                header[field] = cast(str, value.value).strip()
    name, description = header.get("name", ""), header.get("description", "")
    if not valid_name(name) or not 1 <= len(description) <= 1024:
        raise SkillError(
            "name 需要 1–64 位小写字母、数字或分隔连字符，description 需要 1–1024 个字符。"
        )
    if name in global_names():
        raise SkillError("该名称属于全局技能，请使用其他名称。")
    return name, description


@dataclass
class Package:
    name: str
    description: str
    files: dict[str, bytes]
    executables: frozenset[str] = _NO_EXECUTABLES
    source: str = "upload"

    def checksum(self) -> str:
        digest = hashlib.sha256()
        for path, data in sorted(self.files.items()):
            digest.update(
                path.encode()
                + b"\x00"
                + bytes([path in self.executables])
                + hashlib.sha256(data).digest()
            )
        return digest.hexdigest()

    @classmethod
    def read(cls, data: bytes, *, archive: bool) -> "Package":
        if archive:
            return _unpack(data)
        return cls.from_files({"SKILL.md": data})

    @classmethod
    def from_files(
        cls, files: dict[str, bytes], executables: frozenset[str] = _NO_EXECUTABLES
    ) -> "Package":
        if "SKILL.md" not in files:
            raise SkillError("所选目录需要包含 SKILL.md。")
        for name in files:
            check_path(name)
        if any(
            str(parent) in files
            for name in files
            for parent in PurePosixPath(name).parents
        ):
            raise SkillError("技能包内的目录与文件同名。")
        check_size(len(files), sum(map(len, files.values())))
        name, description = _metadata(files["SKILL.md"])
        return cls(name, description, files, executables)


def check_path(name: str) -> None:
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or str(path) != name
        or ".." in path.parts
        or "\\" in name
        or any(ord(c) < 32 for c in name)
        or len(name.encode()) > 512
        or any(len(p.encode()) > 255 for p in path.parts)
    ):
        raise SkillError("技能包中含有无效路径。")


def check_size(count: int, size: int) -> None:
    if count > MAX_FILES or size > MAX_PACKAGE:
        raise SkillError("一个技能最多包含 256 个文件，解压后最大 8 MiB。")


def _unpack(data: bytes) -> Package:
    files: dict[str, bytes] = {}
    executables: set[str] = set()
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as bundle:
            entries = bundle.infolist()
            if not entries:
                raise SkillError("技能包为空。")
            prefix = ""
            if "SKILL.md" not in bundle.namelist():
                roots = {i.filename.split("/", 1)[0] for i in entries}
                if len(roots) == 1 and roots.isdisjoint({"", ".", ".."}):
                    prefix = roots.pop() + "/"
            for item in entries:
                if not item.filename.startswith(prefix) or item.is_dir():
                    continue
                name = item.filename[len(prefix) :]
                check_path(name)
                if (
                    name in files
                    or item.orig_filename != item.filename
                    or item.compress_type
                    not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or item.flag_bits & 1
                    or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)
                ):
                    raise SkillError("技能包中含有无效路径、重复文件或链接。")
                total += item.file_size
                check_size(len(files) + 1, total)
                with bundle.open(item) as stream:
                    files[name] = b"".join(iter(lambda: stream.read(65536), b""))
                if item.create_system == 3 and (item.external_attr >> 16) & 0o111:
                    executables.add(name)
    except (
        zipfile.BadZipFile,
        zlib.error,
        NotImplementedError,
        OSError,
        EOFError,
    ) as exc:
        raise SkillError("无法读取 ZIP 技能包。") from exc
    return Package.from_files(files, frozenset(executables))


@dataclass
class WorkerSkills:
    directory: Path
    guides: Document
    checksums: dict[str, str]


active_skills: ContextVar[WorkerSkills | None] = ContextVar(
    "project_worker_skills", default=None
)


def worker_instruction() -> str:
    skills = active_skills.get()
    return (
        "\nProject worker skills: " + json.dumps(skills.guides, ensure_ascii=False)
        if skills
        else ""
    )


@contextmanager
def _open_package(path: Path) -> Generator[zipfile.ZipFile, None, None]:
    with (
        open_attachment(path.parent, path.name, single_link=True) as stream,
        zipfile.ZipFile(stream) as bundle,
    ):
        yield bundle


class ProjectSkills:
    def __init__(self, project: str, workspace: Path, artifacts: Path | None):
        if artifacts is None:
            raise ValueError("Missing project artifact root")
        self.root: Path = (
            artifacts / ".project-skills" / ProjectWorkers.key(project, workspace)
        )

    def _packages(self, selected: Collection[str] | None = None) -> Generator[tuple[str, zipfile.ZipFile], None, None]:
        if self.root.resolve() != self.root:
            raise ValueError("Invalid project skill directory")
        for path in sorted(self.root.glob("*.zip")):
            if selected is not None and path.stem not in selected:
                continue
            try:
                with _open_package(path) as bundle:
                    yield path.stem, bundle
            except FileNotFoundError:
                # Removal can race the directory listing.
                continue

    def installed(self) -> list[Document]:
        return [load_document(bundle.comment) for _, bundle in self._packages()]

    def install(self, package: Package, actor: str) -> Document:
        # Control serializes membership changes and catalog writes before entering here.
        existing_rows = self.installed()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        dest = self.root / (package.name + ".zip")
        checksum = package.checksum()
        if dest.exists():
            with _open_package(dest) as existing:
                row = load_document(existing.comment)
            if row["sha256"] == checksum:
                return row
            raise SkillError("项目中已有同名技能，请先卸载旧版本。")
        size = sum(map(len, package.files.values()))
        if sum(
            int(str(r["size"])) for r in existing_rows
        ) + size > 32 * 1024 * 1024 or (
            sum(int(str(r["guide_size"])) for r in existing_rows)
            + len(package.files["SKILL.md"])
            > 256 * 1024
        ):
            raise SkillError("项目技能总大小超过 32 MiB 或技能说明合计超过 256 KiB。")
        info: Document = {
            "name": package.name,
            "description": package.description,
            "installed_by": actor,
            "source": package.source,
            "sha256": checksum,
            "size": size,
            "guide_size": len(package.files["SKILL.md"]),
        }
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as tmp:
            temp = Path(tmp.name)
        try:
            with zipfile.ZipFile(temp, "w") as bundle:
                for name, contents in package.files.items():
                    item = zipfile.ZipInfo(name)
                    item.external_attr = (
                        0o100700 if name in package.executables else 0o100600
                    ) << 16
                    bundle.writestr(item, contents)
                bundle.comment = json.dumps(info, ensure_ascii=False).encode()
            os.replace(temp, dest)
        finally:
            temp.unlink(missing_ok=True)
        return info

    def remove(self, name: str, actor: str, admin: bool) -> None:
        if not valid_name(name) or self.root.resolve() != self.root:
            raise SkillError("无效的项目技能名称。")
        path = self.root / (name + ".zip")
        try:
            with _open_package(path) as bundle:
                if not admin and load_document(bundle.comment)["installed_by"] != actor:
                    raise PermissionError(
                        "Only the installer or superuser can remove this skill"
                    )
        except FileNotFoundError:
            return
        path.unlink()

    @contextmanager
    def require(self, name: str, sha256: str) -> Generator[WorkerSkills, None, None]:
        # Check the actual mounted snapshot, even if the catalog changed after admission.
        with self.activate([name], required={name:sha256}):
            snapshot = active_skills.get()
            assert snapshot
            yield snapshot

    @contextmanager
    def activate(self, selected: Collection[str] | None = None, *, required: dict[str, str] | None = None) -> Generator[None, None, None]:
        with ExitStack() as stack:
            snapshot: WorkerSkills | None = None
            reference_budget = 65536
            for name, bundle in self._packages(selected):
                if snapshot is None:
                    directory = stack.enter_context(
                        tempfile.TemporaryDirectory(prefix="worker-skills-")
                    )
                    snapshot = WorkerSkills(Path(directory), {}, {})
                root = snapshot.directory / name
                references: dict[str, str] = {}
                files: dict[str, bytes] = {}
                executable: set[str] = set()
                for item in bundle.infolist():
                    target = root / item.filename
                    if target.resolve() != target or not target.is_relative_to(root):
                        raise ValueError("Invalid stored skill path")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    data = bundle.read(item)
                    files[item.filename] = data
                    _ = target.write_bytes(data)
                    if (item.external_attr >> 16) & 0o111:
                        executable.add(item.filename)
                        target.chmod(0o700)
                    if (
                        item.filename.startswith("references/")
                        and target.suffix.lower()
                        in {".md", ".txt", ".csv", ".json", ".yaml", ".yml"}
                        and len(data) <= reference_budget
                    ):
                        try:
                            references[item.filename] = data.decode("utf-8")
                        except UnicodeDecodeError:
                            continue
                        reference_budget -= len(data)
                package = Package.from_files(files, frozenset(executable))
                if package.name != name:
                    raise SkillError("项目技能包名称不匹配。")
                snapshot.checksums[name] = package.checksum()
                snapshot.guides[name] = {
                    "instructions": (root / "SKILL.md").read_text(encoding="utf-8-sig"),
                    "directory": MOUNT + "/" + name,
                    "files": bundle.namelist(),
                    "references": references,
                }
            for name, version in (required or {}).items():
                if not snapshot or name not in snapshot.checksums:
                    raise SkillError(f"缺少必需的项目技能 {name}。")
                if snapshot.checksums[name] != version:
                    raise SkillError(f"项目技能 {name} 与指定版本不符。")
            token = active_skills.set(snapshot)
            try:
                yield
            finally:
                active_skills.reset(token)
