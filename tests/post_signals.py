"""Offline opt-in source feed and final post accounting."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest import TestCase

from core.documents import Document
from core.post_signals import coverage, load_signals, revise_missing
from core.project_products import PostResearch
from core.research_reader import verified_topics
from core.tool_receipts import record
from tools.telegram_text import readable

NOW = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
URL = "https://video.example.org/post/a"
FACT = "https://lab.example.com/news"
ENTRY: Document = {
    "url": URL,
    "published_at": (NOW - timedelta(hours=2)).isoformat(),
    "observed_at": NOW.isoformat(),
    "title": "Test",
    "signal": "2,000 views",
}


class PostSignals(TestCase):
    def test_partial_author_gap_notice_reports_saved_drafts_and_recovery(self):
        text = readable("/status", {"status":"paused", "run_id":"edition", "research_gap":{
            "step":"draft-1", "reason":"缺稿或重复选题", "attempt":2, "accepted":10, "minimum":10, "preserved":10,
            "signals":4, "feed_minimum":5, "missing":["short-post-10.md"]}})
        for part in ("缺稿", "10 篇初稿", "short-post-10.md", "4/5", "未上传", "/resume edition"):
            self.assertIn(part,text)
        self.assertNotIn("尚未写作",text)

    def test_isolated_and_fresh(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "post-signals.json"
            self.assertEqual(load_signals(root, NOW), [])
            bad: list[Document] = [
                {"published_at": (NOW - timedelta(hours=25)).isoformat()},
                {"observed_at": (NOW + timedelta(hours=1)).isoformat()},
                {"url": "http://internal.test"},
                {"url": "https://u:p@invalid.test"},
                {"url": "https://127.0.0.1/test"},
                {"key": "test"},
                {"observed_at": "no date"},
            ]
            for patch in bad:
                _ = path.write_text(json.dumps([{**ENTRY, **patch}]))
                self.assertEqual(load_signals(root, NOW), [])
            _ = path.write_text(json.dumps([ENTRY, ENTRY]))
            items = load_signals(root, NOW)
            self.assertEqual([x["url"] for x in items], [URL])
            self.assertEqual(load_signals(root, NOW + timedelta(days=1)), [])
            _ = path.rename(root / "other")
            path.symlink_to(root / "other")
            self.assertEqual(load_signals(root, NOW), [])

    def test_signal_only_never_replaces_browser_fact(self):
        with TemporaryDirectory() as tmp:
            audit = Path(tmp) / "audit"
            lead = {
                "event": "An event",
                "source": FACT,
                "signal": "View count",
                "signal_url": URL,
            }
            raw = json.dumps({"events": [lead]})
            record(audit, "browser_snapshot", b"reading")
            with self.assertRaises(ValueError):
                _ = verified_topics(raw, audit, "browser:test", 1, {URL})
            record(audit, "research_url", FACT.encode())
            self.assertEqual(
                verified_topics(raw, audit, "browser:test", 1, {URL}), [lead]
            )
            with self.assertRaises(ValueError):
                _ = verified_topics(raw, audit, "browser:test", 1)

    def test_count_only_distinct_approved_exact_signal_links(self):
        entry: Document = {
            "filename": "a.md",
            "title": "Story",
            "slot": "01",
            "verdict": "pass",
            "sources": f"Attention: {URL}\nFact: {FACT}",
        }
        posts: list[Document] = [
            entry,
            {**entry, "filename": "b.md"},
            {**entry, "sources": f"Fact: {URL}"},
            {**entry, "sources": "Attention: " + URL + "2"},
            {**entry, "sources": "Attention: " + URL + "3", "verdict": "revise"},
        ]
        message = coverage(posts, {URL, URL + "3"}, 2)
        self.assertIn("1/2", message)
        self.assertIn("缺", message)
        self.assertIn(
            message,
            readable("/result", {"post_reviews": [entry], "source_coverage": message}),
        )
        review: Document = {"verdict": "pass", "posts": posts[:3], "text": "OK"}
        corrected = revise_missing(review, {URL, URL + "3"}, 2)
        self.assertEqual(corrected["verdict"], "revise")
        self.assertEqual([x["verdict"] for x in posts[:3]], ["pass"] * 3)
        self.assertEqual(revise_missing(review, {URL}, 2), review)

    def test_include_all_preserves_passes_when_source_mix_is_short(self):
        approved: Document = {"verdict":"pass","sources":FACT,"reason":"verified"}
        review: Document = {"verdict":"pass","posts":[approved],"text":"OK"}
        self.assertEqual(revise_missing(review, {URL}, 1, preserve_approved=True), review)
        mixed: Document = {**review,"verdict":"revise","posts":[approved,{**approved,"verdict":"revise"}]}
        result = revise_missing(mixed,{URL,URL+"2"},2,preserve_approved=True)
        self.assertEqual(result["verdict"],"revise")
        items = cast(list[Document],result["posts"])
        self.assertIn("Source mix shortfall",str(items[1]["reason"]))
        self.assertEqual(items[0],approved)

    def test_opt_in(self):
        self.assertNotIn(
            "feed_minimum", PostResearch(worker="scout", skills=("guide",)).model_dump()
        )
        self.assertEqual(
            PostResearch(
                worker="scout", skills=("guide",), feed_minimum=5
            ).feed_minimum,
            5,
        )
