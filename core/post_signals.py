"""Optional project-provided public attention records. Never substitute these for factual sources."""

import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import AwareDatetime, Field, TypeAdapter

from core.attachments import open_attachment
from core.documents import Document, string_field
from core.project_permissions import https_origin
from core.team_policy import PolicyModel


class Signal(PolicyModel):
    url: str = Field(max_length=1024, pattern=r"^https://[^\s\\]+$")
    published_at: AwareDatetime
    observed_at: AwareDatetime
    title: str = Field(min_length=1, max_length=320)
    signal: str = Field(min_length=1, max_length=500)
    reactions: str = Field(default="", max_length=600)


def load_signals(root: Path | None, now: datetime) -> list[Document]:
    if not root:
        return []
    limit = 128 * 1024
    try:
        with open_attachment(root, "post-signals.json", single_link=True) as stream:
            info = os.fstat(stream.fileno())
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                return []
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            return []
        entries = TypeAdapter(list[Signal]).validate_json(raw)
        valid: dict[str, Document] = {}
        for item in entries[:60]:
            _ = https_origin("https://" + urlsplit(item.url).netloc)
            if (
                now - timedelta(hours=24)
                <= item.published_at
                <= item.observed_at
                <= now
            ):
                valid[item.url] = item.model_dump(mode="json", exclude_defaults=True)
        return list(valid.values())
    except (OSError, ValueError, OverflowError):
        return []


def counted(posts: list[Document], urls: set[str]) -> set[str]:
    """Credit at most one approved post per exact attention link."""
    matched: set[str] = set()
    for p in posts:
        if p.get("verdict") == "pass":
            links = [
                match[1]
                for match in re.finditer(
                    r"(?im)^Attention:[ \t]*(https://\S+)[ \t]*\r?$",
                    string_field(p, "sources"),
                )
            ]
            if len(links) == 1 and links[0] in urls:
                matched.add(links[0])
    return matched


def coverage(posts: list[Document], urls: set[str], minimum: int) -> str:
    n = len(counted(posts, urls))
    status = f"指定来源已通过 {n}/{minimum} 篇（实际数/最低要求）"
    return (
        status
        if n >= minimum
        else status + f"，仍缺 {minimum - n} 篇。请核对采集与审核记录。"
    )


def revise_missing(
    review: Document, urls: set[str], minimum: int, *, preserve_approved: bool = False
) -> Document:
    """On the first review only, return the minimum slots needed to try unused signals."""
    posts = TypeAdapter(list[Document]).validate_python(review["posts"])
    used = counted(posts, urls)
    gap = min(minimum, len(urls)) - len(used)
    if gap <= 0:
        return review
    seen: set[str] = set()
    available: list[Document] = []
    for p in posts:
        links = counted([p], urls)
        if links - seen:
            seen.update(links)
        elif not preserve_approved or p["verdict"] == "revise":
            available.append(p)
    if not available:
        return review
    reason = (
        "Source mix shortfall. For this returned slot use an unused relevant project_signals item "
        "and a separate verified fact. You may replace this story. If no suitable item exists, "
        "retain the verified story and disclose the shortfall. Never invent evidence."
    )
    if used:
        reason += (
            " Already credited, do not duplicate: " + ", ".join(sorted(used))[:650]
        )
    for post in sorted(available, key=lambda p: p["verdict"] == "pass")[:gap]:
        prior = str(post["reason"]) if post["verdict"] == "revise" else ""
        post.update(verdict="revise", repair="author", reason=(reason + " " + prior).strip()[:1500])
    return {**review, "posts": posts, "verdict": "revise", "text": reason}
