"""Fetch a bounded public GitHub skill or a private Telegram Bot API attachment."""

import re
import time
from typing import Annotated
from urllib.parse import quote, unquote, urlsplit

import httpx
from pydantic import BaseModel, Field

from core.project_skills import Package, SkillError, check_path, check_size


class TreeEntry(BaseModel):
    path: str
    type: str
    mode: str
    size: Annotated[int, Field(ge=0)] = 0


class GitTree(BaseModel):
    truncated: bool
    tree: list[TreeEntry]


def download(url: str, limit: int, *, accept: str = "*/*") -> bytes:
    try:
        with (
            httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client,
            client.stream("GET", url, headers={"Accept": accept}) as response,
        ):
            if (
                response.status_code in (403, 429)
                and response.headers.get("x-ratelimit-remaining") == "0"
            ):
                raise SkillError("GitHub 匿名访问额度已用完，请稍后再试或上传技能包。")
            if response.status_code != 200:
                raise SkillError("无法下载文件，请检查地址及文件是否可访问。")
            result = bytearray()
            deadline = time.monotonic() + 45
            for chunk in response.iter_bytes(chunk_size=65536):
                if len(result) + len(chunk) > limit or time.monotonic() > deadline:
                    raise SkillError("下载超时或文件过大。")
                result.extend(chunk)
            return bytes(result)
    except httpx.HTTPError:
        raise SkillError("文件下载失败，请稍后重试。") from None


def github_package(url: str) -> Package:
    loc = urlsplit(url)
    parts = [unquote(part) for part in loc.path.strip("/").split("/")]
    if (
        loc.scheme != "https"
        or loc.netloc != "github.com"
        or len(parts) < 2
        or not all(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", p) for p in parts[:2])
    ):
        raise SkillError("请提供公开 GitHub 仓库、技能目录或 SKILL.md 的 HTTPS 地址。")
    owner, repo = parts[:2]
    ref, folder = "HEAD", []
    if len(parts) > 2:
        if (
            len(parts) < 4
            or parts[2] not in {"tree", "blob"}
            or not re.fullmatch(r"[A-Za-z0-9_./-]+", parts[3])
            or any(p in ("", ".", "..") for p in parts[3].split("/"))
        ):
            raise SkillError("GitHub 地址需要指向仓库或明确的技能目录。")
        ref, folder = parts[3], parts[4:]
        if any(p in ("", ".", "..") or "/" in p or "\\" in p for p in folder):
            raise SkillError("无效的 GitHub 目录。")
        if parts[2] == "blob":
            if not folder or folder[-1] != "SKILL.md":
                raise SkillError("GitHub 文件地址须指向 SKILL.md。")
            folder = folder[:-1]
    repo_path = owner + "/" + repo.removesuffix(".git")
    api = "https://api.github.com/repos/" + repo_path
    commit = (
        download(
            api + "/commits/" + quote(ref, safe=""),
            128,
            accept="application/vnd.github.sha",
        )
        .decode("ascii")
        .strip()
    )
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise SkillError("GitHub 未返回有效的提交。")
    subpath = "/".join(quote(part, safe="") for part in folder)
    tree_url = api + "/git/trees/" + commit + (":" + subpath if subpath else "")
    tree = GitTree.model_validate_json(
        download(tree_url + "?recursive=1", 2 * 1024 * 1024)
    )
    if tree.truncated or not any(e.path == "SKILL.md" for e in tree.tree):
        raise SkillError("请选择直接包含 SKILL.md 的 GitHub 目录。")
    blobs = [e for e in tree.tree if e.type != "tree"]
    check_size(len(blobs), sum(e.size for e in blobs))
    for e in blobs:
        check_path(e.path)
        if e.type != "blob" or e.mode not in ("100644", "100755"):
            raise SkillError("GitHub 技能目录中只能包含普通文件。")
    raw = (
        "https://raw.githubusercontent.com/"
        + repo_path
        + "/"
        + commit
        + "/"
        + (subpath + "/" if subpath else "")
    )
    files: dict[str, bytes] = {}
    deadline = time.monotonic() + 90
    for e in blobs:
        if time.monotonic() > deadline:
            raise SkillError("下载超时，请上传 ZIP 技能包。")
        files[e.path] = download(raw + quote(e.path), e.size)
        if len(files[e.path]) != e.size:
            raise SkillError("GitHub 文件大小与提交记录不符。")
    package = Package.from_files(
        files, frozenset(e.path for e in blobs if e.mode == "100755")
    )
    package.source = (
        "https://github.com/"
        + repo_path
        + "/tree/"
        + commit
        + ("/" + subpath if subpath else "")
    )
    return package
