"""Per-post checks for an opt-in, source-linked X publication."""

import asyncio
import hashlib
import re
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from exceptiongroup import ExceptionGroup
from mcp import McpError
from pydantic import TypeAdapter
from pymongo.database import Database
from twitter_text import extract_urls, parse_tweet

from core.attachments import attachment_bytes
from core.cancellation import cancellation_check
from core.documents import Document, document, is_string_list, string_field
from core.project_permissions import https_origin
from core.project_products import source_note
from core.research_reader import POST_SLOTS, PostHistory, post_listing, read_pages
from core.team_policy import PolicyModel
from core.tool_receipts import observations
from workers.mcp import StdioTool
from workflows.plans import RequestContext


def delivered_post_history(db: Database[Document], ctx: RequestContext) -> list[Document]:
    """Read only seven prior scheduled IDs, never scan the workspace or other users' work."""
    match = re.fullmatch(r"(daily-[0-9a-f]{32}-)(\d{4}-\d{2}-\d{2})", ctx.request_id)
    if not match:
        return []
    scope = {"project_id":ctx.project_id, "principal_id":ctx.principal_id}
    current = db.team_requests.find_one({**scope, "_id":ctx.run_id, "schedule_day":match[2]}, {"project_product":1})
    if not current or not current.get("project_product"):
        return []
    day = date.fromisoformat(match[2])
    requests = [match[1] + (day-timedelta(days=n)).isoformat() for n in range(1,8)]
    days = {ctx.model_copy(update={"request_id":req}).run_id: req[-10:] for req in requests}
    ids = [string_field(row,"_id") for row in db.team_requests.find(
        {**scope, "_id":{"$in":list(days)}, "project_product":current["project_product"]}, {"schedule_day":1}
    ) if row.get("schedule_day") == days[string_field(row,"_id")]]
    rows = db.workflow_runs.find({
        **scope, "_id":{"$in":ids}, "kind":"team", "queue_binding.project":str(ctx.project),
        "queue_binding.artifact_root":str(ctx.artifact_root), "team_request.data_class":"public",
        "queue.state":"done", "queue.outcome":"completed",
        "drive_delivery.review_each_post":True, "drive_delivery.state":"uploaded",
    }, {"drive_delivery.files":1, "drive_delivery.workspace_files":1, "selected_posts.events":1,
        "post_signals.url":1, "request_id":1}).sort("request_id",-1)
    history: list[Document] = []
    for row in rows:
        delivery = document(row["drive_delivery"])
        files = TypeAdapter(list[Document]).validate_python(delivery.get("files", []))
        # The index sits with approved posts. Rejections are in a different folder.
        approved = next((f.get("folder") for f in files if f.get("slot") == "sources"), None)
        events = TypeAdapter(list[Document]).validate_python(document(row.get("selected_posts", {})).get("events", []))
        signals = {s["url"] for s in TypeAdapter(list[Document]).validate_python(row.get("post_signals", []))}
        copies = delivery.get("workspace_files", [])
        paths = {Path(p).name:p for p in copies} if is_string_list(copies) else {}
        for item in files:
            slot = str(item.get("slot"))
            if not approved or item.get("folder") != approved or not re.fullmatch(r"[0-9]{2}", slot):
                continue
            name = string_field(item,"name")
            index = int(slot)-1
            lead = events[index] if 0 <= index < len(events) else {}
            entry: Document = {"day":days[string_field(row,"_id")], "event":lead.get("event",Path(name).stem[3:].replace("-"," ")),
                               "source":lead.get("source")}
            if lead.get("signal_url") in signals:
                entry["signal_url"] = lead["signal_url"]
            # Authors can improve on the scout's citation. Trust a local copy only if
            # its bytes still match the Drive receipt, including for legacy editions.
            if name in paths:
                try:
                    data = attachment_bytes(ctx.project, paths[name], 120_000)
                    if data.strip() and hashlib.sha256(data).hexdigest() == item.get("sha256"):
                        link = data.decode().strip().splitlines()[-1]
                        if link.startswith("https://") and extract_urls(link) == [link]:
                            entry["link"] = link
                except (OSError, ValueError):
                    pass
            history.append(entry)
    return history


class PartialPosts(PolicyModel):
    """Unreviewed, read-only first-turn work. Reuse only on an exact lead match."""
    slots: list[str]
    events: list[Document]
    bodies: dict[str, str]
    notes: str
    minimum: int
    excluded: tuple[str, ...] = ()

    def retained_events(self) -> list[Document]:
        return [e for n,e in zip(self.slots,self.events,strict=True) if n not in self.excluded]

    def missing(self) -> list[str]:
        return [n for n in self.slots if n not in self.bodies]

    def arrange(self, slots: list[str], events: list[Document]) -> tuple[list[Document], dict[str,str]]:
        # A recheck can invalidate a page, change the order, or shrink an oversized batch.
        # Keep surviving drafts at their old indices when possible. Never transfer a
        # previous draft to a different event, even if it occupied the same filename.
        unused = events.copy()
        ordered: dict[str, Document] = {}
        bodies: dict[str, str] = {}
        for name, lead in zip(self.slots,self.events,strict=True):
            if name in slots and name in self.bodies and lead in unused:
                ordered[name] = lead
                bodies[name] = self.bodies[name]
                unused.remove(lead)
        for name in slots:
            if name in ordered:
                continue
            lead = unused.pop(0)
            ordered[name] = lead
            if lead in self.events:
                old_name = self.slots[self.events.index(lead)]
                if old_name in self.bodies:
                    bodies[name] = self.bodies[old_name]
        return [ordered[n] for n in slots], bodies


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
    if post_listing(link):
        return "Replace the homepage, section or search link with the exact verified report URL."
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


class ReviewUnavailable(RuntimeError):
    """A missing transport receipt is not evidence against the manuscript."""


def review_snapshots(server: StdioTool, drafts: dict[str, str], deadline: float) -> dict[str, str]:
    """Open this revision's public citations independently of the author and scout."""
    if (not {"--research-only", "--scheduler-run", "--audit-file"}.issubset(server.args)
            or {"--display", "--persistent"}.intersection(server.args)):
        raise ValueError("Text review requires an audited disposable browser")
    links: dict[str, str] = {}
    for name, text in drafts.items():
        if source_note(name):
            continue
        link = text.strip().splitlines()[-1] if text.strip() else ""
        if link.startswith("https://") and len(link) <= 4096 and extract_urls(link) == [link]:
            links[link] = links.get(link, "") + text.rsplit(link, 1)[0]
    # A malformed draft may lack a final URL. Read its source note for repair advice.
    if not links:
        for name, text in drafts.items():
            if source_note(name):
                links.update(dict.fromkeys((u for u in extract_urls(text) if u.startswith("https://")), ""))
    urls: list[str] = []
    for url in links:
        try:
            _ = https_origin("https://" + urlsplit(url).netloc)
        except ValueError:
            continue
        if len(url) <= 4096:
            urls.append(url)
    if not urls:
        return {}
    requested = urls[:POST_SLOTS]
    for _ in range(2):
        if check := cancellation_check.get():
            check()
        if time.monotonic() >= deadline:
            raise ReviewUnavailable
        try:
            pages = asyncio.run(read_pages(server, requested, deadline, review_bodies=links))
        except (ExceptionGroup, OSError, McpError):
            if check := cancellation_check.get():
                check()
            continue
        # read_pages records a key even when a particular site refuses navigation.
        if set(requested) <= pages.keys() and time.monotonic() < deadline:
            break
    else:
        raise ReviewUnavailable
    audit = Path(server.args[server.args.index("--audit-file")+1])
    if not any(pages.values()):
        return {}
    visited = {entry["sha256"] for entry in observations(audit, "browser:review") if entry["operation"] == "research_url"}
    return {u: text for u, text in pages.items() if text.strip() and hashlib.sha256(u.encode()).hexdigest() in visited}


def enforce_sources(review: Document, drafts: dict[str, str], limit: int, *, verified: set[str] | None = None,
                    history: PostHistory | None = None) -> Document:
    """Downgrade only false passes before freezing the validated review for retries."""
    posts = TypeAdapter(list[Document]).validate_python(review["posts"])
    corrections: list[str] = []
    for post in posts:
        filename = string_field(post, "filename")
        if (post.get("verdict") != "pass" and post.get("repair") != "language") or filename not in drafts:
            continue
        issue = source_issue(drafts[filename], string_field(post, "sources"), limit)
        if not issue and history and history.used(drafts[filename].strip().splitlines()[-1]):
            issue = "This link was used in a previous edition. Verify the assigned new development with a distinct dated report."
        if not issue and verified is not None and drafts[filename].strip().splitlines()[-1] not in verified:
            issue = "The independent browser could not read this source. Supply a verifiable public citation."
        if issue:
            post.update(verdict="revise", reason=issue, repair="author")
            corrections.append(f"{filename}: {issue}")
    if not corrections:
        return review
    return {**review, "posts": posts, "verdict": "revise", "text": "\n".join(corrections)}
