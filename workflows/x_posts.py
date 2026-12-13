"""Per-post checks for an opt-in, source-linked X publication."""

import re
from urllib.parse import urlsplit

from pydantic import TypeAdapter
from twitter_text import extract_urls, parse_tweet

from core.documents import Document, string_field
from core.project_permissions import https_origin


def source_issue(text: str, sources: str, limit: int) -> str | None:
    post = text.replace("\r\n", "\n").removesuffix("\n")
    body, _, link = post.rpartition("\n\n")
    if not body or body != body.strip() or not re.fullmatch(r"https://[^\s\\]+", link):
        return "End the post with one blank line followed by one bare HTTPS source URL."
    try:
        _ = https_origin("https://" + urlsplit(link).netloc)
    except ValueError:
        return "Use a public HTTPS source without credentials."
    if len(link) > 4096 or extract_urls(link) != [link]:
        return "Use one complete HTTPS URL without extra punctuation or markup."
    if link not in extract_urls(sources):
        return "The exact post URL must appear in this item's verified sources."
    if len(body) > 10000 or extract_urls(body) or re.search(r"https?://", body, re.IGNORECASE):
        return "Write a short body without any embedded links."
    counted = parse_tweet(body)
    if not counted.valid or counted.weightedLength > limit:
        return f"Shorten or correct the body ({counted.weightedLength} weighted characters, limit {limit})."
    complete = parse_tweet(post)
    if not complete.valid or complete.weightedLength != counted.weightedLength + 25:
        return "Ensure X recognizes the final link as one URL after a blank line."
    return None


def enforce_sources(review: Document, drafts: dict[str, str], limit: int) -> Document:
    """Downgrade only false passes before freezing the validated review for retries."""
    posts = TypeAdapter(list[Document]).validate_python(review["posts"])
    corrections: list[str] = []
    for post in posts:
        filename = string_field(post, "filename")
        if post.get("verdict") != "pass" or filename not in drafts:
            continue
        issue = source_issue(drafts[filename], string_field(post, "sources"), limit)
        if issue:
            post.update(verdict="revise", reason=issue)
            corrections.append(f"{filename}: {issue}")
    if not corrections:
        return review
    return {**review, "posts": posts, "verdict": "revise", "text": "\n".join(corrections)}
