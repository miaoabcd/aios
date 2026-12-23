"""Recognise generated runtime content only when preparing a managed project's backup."""

import base64
import csv
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from core.attachments import open_attachment, stream_sha256

_CACHE_NAMES = {".ruff_cache", ".pytest_cache", ".mypy_cache", "pip", "uv"}
_TAG = b"Signature: 8a477f597d28d172789f06886806bc55"
_PYTHON = re.compile(r"python(?:[23](?:\.\d+)?)?t?")


def _regular(path: Path) -> bool:
    return not path.is_symlink() and path.is_file()


def _folder(path: Path) -> bool:
    return not path.is_symlink() and path.is_dir()


def _generated_cache(path: Path) -> bool:
    if path.name == "__pycache__":
        return all(p.suffix == ".pyc" and _regular(p) for p in path.iterdir())
    if path.name not in _CACHE_NAMES or (path.name in {"pip", "uv"} and path.parent.name != ".cache"):
        return False
    if not _regular(path / "CACHEDIR.TAG"):
        return False
    with open_attachment(path, "CACHEDIR.TAG") as stream:
        return stream.read(len(_TAG)) == _TAG


def _installed_wheels(site: Path) -> list[str]:
    """Keep the whole site if local installs, untracked files or links might be lost."""
    known: dict[str, str] = {}
    versions: list[str] = []
    for info in site.glob("*.dist-info"):
        if not _folder(info) or not _regular(info / "RECORD") or (info / "direct_url.json").exists():
            return []
        versions.append(info.name.removesuffix(".dist-info"))
        try:
            with (info / "RECORD").open(encoding="utf-8", newline="") as stream:
                for row in csv.reader(stream):
                    if len(row) != 3:
                        return []
                    if row[0] == info.name + "/RECORD":
                        known[row[0]] = ""
                    elif re.fullmatch(r"sha256=[A-Za-z0-9_-]{43}", row[1]):
                        known[row[0]] = row[1].removeprefix("sha256=")
        except (csv.Error, UnicodeError):
            return []
    if not versions:
        return []
    for item in site.rglob("*"):
        mode = item.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            return []
        if item.parent.name == "__pycache__" and item.suffix == ".pyc":
            continue
        relative = item.relative_to(site).as_posix()
        if relative in {"_virtualenv.py", "_virtualenv.pth"}:
            continue
        expected = known.get(relative)
        if expected is None:
            return []
        if expected:
            with open_attachment(site, relative) as stream:
                actual = base64.urlsafe_b64encode(bytes.fromhex(stream_sha256(stream))).decode().rstrip("=")
            if actual != expected:
                return []
    return sorted(versions)


@dataclass
class RuntimeFiles:
    directories: set[str] = field(default_factory=set)
    interpreters: dict[str, str] = field(default_factory=dict)
    distributions: dict[str, list[str]] = field(default_factory=dict)

    def discover(self, root: Path, name: str, explicit: frozenset[str]) -> None:
        """Never infer exclusions for deliveries, Git internals, artifacts or external sources."""
        def visit(path: Path, key: str) -> None:
            if key in explicit:
                return
            if _generated_cache(path):
                self.directories.add(key)
                return
            if _regular(path / "pyvenv.cfg"):
                self._environment(path, key)
            for entry in os.scandir(path):
                if entry.name in {".git", "交付"} or not entry.is_dir(follow_symlinks=False):
                    continue
                child = key + "/" + entry.name
                if child not in self.directories:
                    visit(Path(entry.path), child)

        for folder in ("settings", "workspace"):
            path = root / folder
            if _folder(path):
                visit(path, name + "/" + folder)

    def _environment(self, env: Path, key: str) -> None:
        scripts = env / "bin"
        lib = env / "lib"
        if not _folder(scripts) or not _folder(lib):
            return
        with open_attachment(env, "pyvenv.cfg") as stream:
            config = stream.read(16385)
        if len(config) > 16384:
            return
        home = re.search(r"(?m)^home\s*=\s*(/.+)$", config.decode("utf-8", "replace"))
        if not home or not re.search(rb"(?im)^include-system-site-packages\s*=\s*(true|false)\s*$", config):
            return
        sites = [d / "site-packages" for d in lib.iterdir() if re.fullmatch(r"python3\.\d+t?", d.name)
                 and _folder(d) and _folder(d / "site-packages")]
        if not sites or not (scripts / "python").is_file():
            return
        for entry in scripts.iterdir():
            if not entry.is_symlink() or not _PYTHON.fullmatch(entry.name):
                continue
            target = os.readlink(entry)
            resolved = entry.resolve()
            if (resolved.parent == Path(home[1].strip()).resolve() and _PYTHON.fullmatch(resolved.name)
                    and resolved.is_file() and os.access(resolved, os.X_OK)):
                self.interpreters[key + "/bin/" + entry.name] = target
        for site in sites:
            if versions := _installed_wheels(site):
                path = key + "/" + site.relative_to(env).as_posix()
                self.distributions[path] = versions
                self.directories.add(path)
