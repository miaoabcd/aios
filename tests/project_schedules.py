"""Project schedules across time changes, admission, access withdrawal and both user interfaces."""

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import cast
from unittest.mock import patch

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from pydantic import TypeAdapter

from api.main import application
from core.agent_registry import Registry, WorkerBlocked
from core.control import Access, Control, Identity, membership_access
from core.controller_config import BrowserBinding, BrowserProbe
from core.documents import Document, document, load_document, string_field
from core.editorial_choices import (
    MixedPitch,
    MixedPitches,
    Pitch,
    SourcedPitch,
    SourcedPitches,
    WeeklyPitches,
    bindings,
    choose,
    series_key,
    work_next,
)
from core.emergency import epoch, mark_stopped
from core.locks import ResourceBusy
from core.pitch_research import (
    Findings,
    Lead,
    pinned_materials,
    research_config,
    research_result,
    verified_events,
)
from core.project_budget import ProjectLimits
from core.project_management import Change, Changes, edit_project
from core.project_models import ProjectModels
from core.project_overview import project_overview
from core.project_products import (
    EditorialTeam,
    PinnedSkill,
    ProjectProduct,
    ProjectProducts,
    RequiredPolish,
)
from core.project_schedules import (
    DailySchedule,
    PitchResearch,
    fire_due,
    fire_due_batches,
    schedule,
    schedules,
    set_topic,
    topic_schedules,
)
from core.project_skills import Package
from core.project_workers import ProjectWorkers
from core.resources import reserve_resources, use_resource
from core.team_policy import TeamRequest, digest
from core.tool_receipts import record
from tests.control_runtime import ManagementFixture
from tests.dashboard_runtime import serve
from tests.dispatch_runtime import message
from tests.gui import chrome_executable
from tests.team_runtime import CollaborationFixture
from tools.dispatch import dispatch_indexes, plan_next
from tools.local_tasks import Arguments, execute
from tools.operations import quarantine_restored_work
from tools.telegram_bot import Bot, BotRateLimited, Gateway
from tools.telegram_schedules import schedule_command
from workers._process import CommandOutput
from workers.reply import WorkerReply


def stamp(instant: str) -> int:
    return int(datetime.fromisoformat(instant + "+00:00").timestamp())


def daily(clock: str = "09:00", zone: str = "Asia/Shanghai") -> DailySchedule:
    return DailySchedule(
        local_time=clock,
        timezone=zone,
        task=TeamRequest(objective="Prepare a daily report"),
    )


class ScheduleTests(ManagementFixture):
    def test_delivery_does_not_serialize_completed_episodes(self):
        from core.editorial_choices import previous_unsettled
        key = "independent-issues"
        _ = self.db.editorial_ballots.insert_one({"_id":key,"series_key":key,"run_id":key,"day":"2027-01-01","state":"submitted"})
        self.addCleanup(self.db.editorial_ballots.delete_one, {"_id":key})
        _ = self.db.workflow_runs.insert_one({"_id":key,"queue":{"state":"running"}})
        self.addCleanup(self.db.workflow_runs.delete_one, {"_id":key})
        self.assertTrue(previous_unsettled(self.db,key,"2027-01-02"))
        for state in ("retry","blocked","needs_permission","disconnected","no_documents"):
            _ = self.db.workflow_runs.update_one({"_id":key},{"$set":{"queue":{"state":"done","outcome":"completed"},
                                                                "drive_delivery":{"state":state}}})
            self.assertFalse(previous_unsettled(self.db,key,"2027-01-02"))

    def test_neon_checker_requires_linked_posts_and_disposable_browser(self):
        ctl = self.control()
        agent = ctl.policy.agents["worker"]
        ctl.policy.agents["neon"] = agent.model_copy(update={"engine": "gemini", "models": frozenset(),
                                                               "roles": frozenset({"researcher"})})
        browser = BrowserBinding(root=self.root / "profiles", chrome=chrome_executable(), origin="https://example.org")
        ctl.cfg.project_tools["p"] = {"browser:p": browser}
        ctl.policy.agents["writer"] = agent.model_copy(update={"roles": frozenset({"operator"})})
        staff = EditorialTeam(writer="writer", fact_checker="neon", review_each_post=True, post_character_limit=250)
        product = ProjectProduct(names=("posts",), files=("post.md", "sources.md"), browser="browser:p",
                                 instructions="Write posts", editorial=staff)
        self.addCleanup(self.db.project_briefs.delete_one, {"_id": ProjectWorkers.key("p", ctl.context("p").project)})
        with self.assertRaises(ValueError):
            _ = ctl.products("p", ProjectProducts(products=(product,)))
        linked = staff.model_copy(update={"post_format":"x_with_source"})
        catalog = ProjectProducts(products=(product.model_copy(update={"editorial":linked}),))
        self.assertEqual(ctl.products("p", catalog), catalog)
        ctl.cfg.project_tools["p"]["browser:p"] = browser.model_copy(update={"persistent":True})
        with self.assertRaises(ValueError):
            _ = ctl.products("p", catalog)

    def test_rewrite_worker_must_be_available_for_text_review(self):
        ctl = self.control()
        worker = ctl.policy.agents["worker"]
        ctl.policy.agents["writer"] = worker.model_copy(update={"roles": frozenset({"operator"})})
        ctl.policy.agents["checker"] = worker.model_copy(update={"roles": frozenset({"operator", "researcher"})})
        ctl.cfg.project_tools["p"] = {"browser:p": BrowserBinding(
            root=self.root / "profiles", chrome=chrome_executable(), origin="https://example.org")}
        product = ProjectProduct(names=("posts",), files=("post.md", "sources.md"), browser="browser:p",
            instructions="Write posts", editorial=EditorialTeam(writer="writer", fact_checker="checker",
                review_each_post=True, required_polish=RequiredPolish(skill="style", sha256="1"*64, rewrite_worker="copydesk")))
        catalog = ProjectProducts(products=(product,))
        self.addCleanup(self.db.project_briefs.delete_one, {"_id": ProjectWorkers.key("p", ctl.context("p").project)})
        with self.assertRaisesRegex(ValueError, "copydesk"):
            _ = ctl.products("p", catalog)
        ctl.policy.agents["copydesk"] = worker.model_copy(update={"roles": frozenset({"reviewer"})})
        self.assertEqual(ctl.products("p", catalog), catalog)

    def test_pitch_sources_need_recent_independent_evidence_and_browser_visits(self):
        start = datetime.fromisoformat("2026-03-01T06:00:00+00:00")
        end = datetime.fromisoformat("2026-03-08T06:00:00+00:00")
        audit = self.root / "research.jsonl"
        lead = Lead(event="Launch", event_at=start.isoformat(), source="https://example.org/launch",
                    signal="Regional ranking", signal_at="2026-03-08", signal_url="https://example.com/list",
                    dilemma="Which product to buy")
        record(audit, "research_url", lead.source.encode())
        with self.assertRaises(ValueError):
            _ = verified_events(Findings(events=[lead]), audit, "browser:p", start, end)
        record(audit, "browser_snapshot", b"results")
        self.assertFalse(verified_events(Findings(events=[lead]), audit, "browser:p", start, end))
        record(audit, "research_url", lead.signal_url.encode())
        for edit in ({"event_at": "2026-03-01"}, {"event_at": "2026-03-08T06:00:01Z"},
                     {"event_at": "2026-03-06 UTC", "signal_at": "2026-03-05T23:00:00Z"},
                     {"event_at": "2026-03-06T11:00:00Z", "signal_at": "2026-03-06T10:00:00Z"},
                     {"signal_at": "2025-01-01"}, {"signal_at": "not-a-date"},
                     {"source": lead.signal_url}, {"signal_url": "https://example.com/missing"}):
            self.assertFalse(verified_events(Findings(events=[lead.model_copy(update=edit)]), audit, "browser:p", start, end))
        self.assertEqual(verified_events(Findings(events=[lead, lead]), audit, "browser:p", start, end), [lead])
        declined: list[Document] = [{"event": " launch "}, {"source": lead.source + "?tracking=1"}]
        for skipped in declined:
            self.assertFalse(verified_events(Findings(events=[lead]), audit, "browser:p", start, end, skipped=[skipped]))
        event = lead.model_copy(update={"event_at": "2026-03-02 UTC"})
        data = Findings(events=[event]).model_dump_json()
        output = CommandOutput(0, self.root / "out", self.root / "err")
        for reply in (WorkerReply(output, "completed", data), WorkerReply(output, "review_received", data)):
            self.assertEqual(research_result(reply, audit, "browser:p", start, end, 1, 5), [event.model_dump()])
            with self.assertRaisesRegex(ValueError, "Insufficient"):
                _ = research_result(reply, audit, "browser:p", start, end, 2, 5)
        malformed = json.dumps({"events": [{"event": "missing evidence"}, event.model_dump()]})
        reply = WorkerReply(output, "completed", malformed)
        self.assertEqual(research_result(reply, audit, "browser:p", start, end, 1, 5), [event.model_dump()])
        with self.assertRaisesRegex(ValueError, "did not complete"):
            _ = research_result(WorkerReply(output, "incomplete", data), audit, "browser:p", start, end, 1, 5)

    def test_default_research_keeps_normal_execution_pool(self):
        owner = self.control()
        key = ProjectWorkers.key("p", owner.context("p").project)
        product = ProjectProduct(names=("article",), instructions="Write an article", files=("article.md",),
                                 browser="browser:p", editorial=EditorialTeam(writer="worker", fact_checker="checker"))
        _ = self.db.project_briefs.insert_one({"_id": key, "products": [product.model_dump(mode="json")]})
        self.addCleanup(self.db.project_briefs.delete_one, {"_id": key})
        self.addCleanup(self.db.project_schedules.delete_many, {"workspace": key})
        self.addCleanup(self.db.editorial_ballots.delete_many, {"workspace": key})
        spec = DailySchedule(weekdays=(3,), local_time="12:00", timezone="UTC", weekly_selection=True, product="article",
                             topic="Industry", task=TeamRequest(objective="Investigate", deliverable_kind="files"),
                             pitch_research=PitchResearch(days=7, pool_size=10, skill="events", sha256="a" * 64))
        _ = schedule(owner, "p", "default", spec)
        _ = self.db.project_schedules.update_one({"workspace": key}, {"$set": {"next_at": 1}})
        args = (self.db, owner.cfg, owner.policy, Access(tokens={"x" * 64: owner.actor}))
        self.assertTrue(fire_due(*args))
        self.assertTrue(work_next(*args))
        self.assertIn("常规执行名额", choose(owner, "p", "/pitches", "default"))
        with patch("core.editorial_choices.collect", return_value={"events": []}) as collect:
            self.assertFalse(work_next(*args, research=True, dedicated=True))
            self.assertTrue(work_next(*args, research=True))
            collect.assert_called_once()

    def test_dedicated_browser_separates_grants_but_keeps_permissions(self):
        cfg = self.control().cfg
        key = "browser:p"
        binding = BrowserBinding(root=self.root / "browser", chrome=chrome_executable(), origin="https://example.org")
        cfg = cfg.model_copy(update={"project_tools": {"p": {key: binding}}})
        scoped = research_config(cfg, "p")
        main = "local-" + "a" * 64
        extra = "local-" + "b" * 64
        self.assertEqual(scoped.permission_root("p"), cfg.permission_root("p"))
        args = scoped.tool_servers()["p"][key].args
        self.assertEqual(args[args.index("--resource-root") + 1], str(scoped.resource_root))
        self.assertEqual(args[args.index("--permission-root") + 1], str(cfg.permission_root("p")))
        with (reserve_resources(cfg.resource_root, [key], main),
              reserve_resources(scoped.resource_root, [key], extra),
              use_resource(cfg.resource_root, key, main) as first,
              use_resource(scoped.resource_root, key, extra) as second):
            first()
            second()
            with self.assertRaises(ResourceBusy), reserve_resources(scoped.resource_root, [key], main):
                self.fail("Duplicate research grant")
            with self.assertRaises(FileNotFoundError), use_resource(scoped.resource_root, key, main):
                self.fail("Wrong browser grant")

    def test_mixed_pitch_evidence_is_bounded_pinned_and_distinct(self):
        card = {"key": "card", "title": "Field report", "method": "Compare samples",
                "problem": "Measurement", "evidence": "Logged data", "limit": "Local only"}
        path = "references/ballot.json"
        self.assertEqual(pinned_materials({"files": ["SKILL.md"]}), [])
        for refs in ({}, {path: json.dumps([card, card])}, {path: "[{}]"}):
            with self.assertRaises(ValueError):
                _ = pinned_materials({"files": [path], "references": refs})
        cards = pinned_materials({"files": [path], "references": {path: json.dumps([card])}})
        lead = Lead(event="News", event_at="2026-01-01", signal="Attention", signal_at="2026-01-02",
                    source="https://example.com/a", signal_url="https://example.org/rank", dilemma="Cost")
        def choice(event: int | None, key: str | None) -> MixedPitch:
            return MixedPitch(series="weekly", title="Title", angle="Angle", subject="Subject", event_id=event, material_key=key)
        web, local = choice(1, None), choice(None, "card")
        pair = MixedPitches(choices=[web, local])
        result = bindings({"choice_evidence": pair.bind([lead], cards)})
        self.assertEqual(result[0].lead, lead)
        self.assertIsNone(result[0].material)
        self.assertIsNone(result[1].lead)
        self.assertEqual(result[1].material, cards[0])
        for bad in (web, choice(None, None), choice(2, None), choice(None, "unknown"), choice(1, "card")):
            with self.assertRaises(ValueError):
                _ = MixedPitches(choices=[web, bad]).bind([lead], cards)
        with self.assertRaises(ValueError):
            _ = MixedPitches(choices=[local, local]).bind([], cards)
        hybrid = MixedPitches(choices=[web, choice(2, "card")]).bind([lead, lead.model_copy(update={"event": "Other"})], cards)
        self.assertEqual(bindings({"choice_evidence": hybrid})[1].material, cards[0])

    def test_research_precedes_ballot_and_only_selected_evidence_reaches_author(self):
        owner = self.control()
        key = ProjectWorkers.key("p", owner.context("p").project)
        access = Access(tokens={"x" * 64: owner.actor})
        product = ProjectProduct(names=("article",), instructions="Write a reviewed article", files=("article.md", "sources.md"),
                                 browser="browser:alpha", editorial=EditorialTeam(writer="writer", fact_checker="checker"))
        _ = self.db.project_briefs.insert_one({"_id": key, "products": [product.model_dump(mode="json")]})
        self.addCleanup(self.db.project_briefs.delete_one, {"_id": key})
        self.addCleanup(self.db.project_schedules.delete_many, {"workspace": key})
        self.addCleanup(self.db.editorial_ballots.delete_many, {"workspace": key})
        spec = DailySchedule(weekdays=(3,), local_time="12:00", timezone="UTC", weekly_selection=True, product="article",
                             topic="Industry", task=TeamRequest(objective="Investigate", deliverable_kind="files"),
                             pitch_research=PitchResearch(days=7, pool_size=10, skill="events", sha256="a" * 64))
        for change in ({"weekly_selection": False}, {"task": {**spec.task.model_dump(), "data_class": "internal"}},
                       {"pitch_research": {"days": 7, "pool_size": 2, "skill": "events", "sha256": "a" * 64}}):
            with self.assertRaises(ValueError):
                _ = DailySchedule.model_validate({**spec.model_dump(), **change})
        assert spec.pitch_research is not None
        for name in ("writer", "unknown"):
            with self.assertRaises(ValueError):
                _ = schedule(owner, "p", "news", spec.model_copy(update={
                    "pitch_research": spec.pitch_research.model_copy(update={"worker": name})}))
        _ = schedule(owner, "p", "news", spec.model_copy(update={
            "pitch_research": spec.pitch_research.model_copy(update={"worker": "worker"})}))
        _ = self.db.project_schedules.update_one({"workspace": key}, {"$set": {"next_at": 1}})
        args = (self.db, owner.cfg, owner.policy, access)
        self.assertTrue(fire_due(*args))
        today = datetime.fromtimestamp(time.time() - 3600, tz=timezone.utc).isoformat(timespec="seconds")
        events = [Lead(event=f"News {i}", event_at=today, signal="Attention", signal_at=today,
                       source=f"https://example.com/{i}", signal_url="https://example.org/rank", dilemma="Cost of living")
                  for i in range(1, 5)]
        def ideas(*ids: int) -> SourcedPitches:
            return SourcedPitches(choices=[SourcedPitch(series="news", title=f"Title {i}", subject="News",
                                                       angle="Question", event_id=i) for i in ids])

        for bad in (ideas(1, 2, 5), ideas(1, 1, 2)):
            with self.assertRaises(ValueError):
                _ = bad.bind(events)
        with (patch("core.editorial_choices.collect", return_value={"events": [e.model_dump() for e in events]}) as collect,
              patch("core.model_manager.ModelManager.decide", side_effect=[ideas(1, 2, 5), ideas(4, 3, 1)]) as planner):
            self.assertTrue(work_next(*args))
            self.assertFalse(work_next(*args))
            self.assertFalse(work_next(*args, research=True))
            with patch("core.editorial_choices.collect", side_effect=ResourceBusy):
                self.assertFalse(work_next(*args, research=True, dedicated=True))
            _ = self.db.editorial_ballots.update_one({"workspace": key}, {"$set": {"next": 0}})
            self.assertTrue(work_next(*args, research=True, dedicated=True))
            self.assertFalse(work_next(*args, research=True))
            planner.assert_not_called()
            self.assertTrue(work_next(*args))
            self.assertNotIn("reference", self.db.editorial_ballots.find_one({"workspace": key}) or {})
            _ = self.db.editorial_ballots.update_one({"workspace": key}, {"$set": {"next": 0}})
            self.assertTrue(work_next(*args))
            collect.assert_called_once()
            self.assertIn("News 4", str(cast(Document, planner.call_args.args[2])["events"]))
        board = self.db.editorial_ballots.find_one({"workspace": key}) or {}
        self.assertEqual(board["state"], "ready")
        self.assertNotIn("run_id", board)
        ref = string_field(board, "reference")
        self.assertIn("换一批", choose(owner, "p", "/pitches", "refresh " + ref))
        self.assertNotIn("research", self.db.editorial_ballots.find_one({"workspace": key}) or {})
        fresh = [e.model_copy(update={"event": f"New event {i}", "source": f"https://example.net/{i}"})
                 for i, e in enumerate(events, 1)]
        replacement = SourcedPitches(choices=[
            SourcedPitch(series="news", title=f"Fresh {i}", subject="Current", angle="Cost", event_id=i + 1) for i in (1, 2, 3)])
        with (patch("core.editorial_choices.collect", return_value={"events": [e.model_dump() for e in fresh]}) as again,
              patch("core.model_manager.ModelManager.decide", return_value=replacement)):
            self.assertFalse(work_next(*args))
            self.assertFalse(work_next(*args, research=True))
            self.assertIn("独立调研", choose(owner, "p", "/pitches", "news"))
            self.assertTrue(work_next(*args, research=True, dedicated=True))
            self.assertFalse(work_next(*args, research=True, dedicated=True))
            self.assertIn("News 4", str(again.call_args))
            self.assertEqual(again.call_args.kwargs["saved"], 1)
            cached = document((self.db.editorial_ballots.find_one({"workspace": key}) or {})["research"])
            self.assertIn(events[1].model_dump(), TypeAdapter(list[Document]).validate_python(cached["events"]))
            self.assertTrue(work_next(*args))
        board = self.db.editorial_ballots.find_one({"workspace": key}) or {}
        self.assertNotEqual(board["reference"], ref)
        self.assertIn("Title 4", choose(owner, "p", "/pitches", "news 1"))
        _ = choose(owner, "p", "/pick", string_field(board, "reference") + " 2")
        self.assertTrue(work_next(*args))
        sent = self.db.editorial_ballots.find_one({"workspace": key}) or {}
        intake = self.db.team_requests.find_one({"_id": sent["run_id"]}) or {}
        self.addCleanup(self.db.team_requests.delete_one, {"_id": sent["run_id"]})
        self.assertEqual(document(intake["series_episode"])["research"], fresh[1].model_dump())
        self.assertNotIn("News 4", str(intake))

    def test_weekly_accumulation_failure_retry_and_history(self):
        member, _, _ = self.member()
        owner = self.control()
        key = ProjectWorkers.key("p", owner.context("p").project)
        access = Access(tokens={"x" * 64: owner.actor}, telegram={
            "90": owner.actor, "91": member.actor, "92": Identity(principal="outsider"),
            "93": Identity(principal="svc", service=True, projects=frozenset({"p"})),
        }, bot_id=82297)
        args = (self.db, owner.cfg, owner.policy, access)
        gateway = Gateway(*args, Bot("fixture", "http://127.0.0.1"))
        self.addCleanup(self.db.project_schedules.delete_many, {"workspace": key})
        self.addCleanup(self.db.editorial_ballots.delete_many, {"workspace": key})
        product = ProjectProduct(names=("news",), instructions="Write a reviewed article", files=("article.md", "sources.md"),
                                 browser="browser:alpha", editorial=EditorialTeam(writer="writer", fact_checker="checker"))
        _ = self.db.project_briefs.insert_one({"_id": key, "products": [product.model_dump(mode="json")]})
        self.addCleanup(self.db.project_briefs.delete_one, {"_id": key})
        spec = DailySchedule(weekdays=(1,), local_time="12:00", timezone="Australia/Sydney", weekly_selection=True,
                             product="news", topic="Earning", task=TeamRequest(objective="Investigate", deliverable_kind="files"),
                             pitch_research=PitchResearch(days=7, pool_size=12, worker="worker", skill="events", sha256="a" * 64))
        _ = schedule(owner, "p", "longform-2", spec)
        _ = self.db.project_schedules.update_one({"workspace": key}, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(*args))
        self.assertTrue(work_next(*args))
        scope: Document = {"workspace": key, "series": "longform-2"}
        def board() -> Document:
            return self.db.editorial_ballots.find_one(scope) or {}

        today = datetime.fromtimestamp(time.time() - 3600, tz=timezone.utc).isoformat(timespec="seconds")
        def event(i: int) -> Document:
            return Lead(event=f"News {i}", source=f"https://source.org/story/{i}", event_at=today,
                        signal="Reaction", signal_url="https://forum.org/thread", signal_at=today, dilemma="Choice").model_dump()

        def research(*items: Document) -> None:
            _ = self.db.editorial_ballots.update_one(scope, {"$set": {"next": 0}})
            with patch("core.editorial_choices.collect", return_value={"events": list(items)}):
                self.assertTrue(work_next(*args, research=True, dedicated=True))

        def propose(i: int) -> str:
            ideas = SourcedPitches(choices=[
                SourcedPitch(series="longform-2", title=f"Story {i + n}", subject="News", angle="Decision", event_id=n+1)
                for n in range(3)])
            with patch("core.model_manager.ModelManager.decide", return_value=ideas):
                self.assertTrue(work_next(*args))
            return string_field(board(), "reference")

        for _ in range(3):
            _ = self.db.editorial_ballots.update_one(scope, {"$set": {"next": 0}})
            with patch("core.editorial_choices.collect", side_effect=ValueError("internal detail")):
                self.assertTrue(work_next(*args, research=True, dedicated=True))
        with patch.object(gateway.bot, "call", return_value={"message_id": 40}) as send:
            gateway.send_weekly_pitches()
            gateway.send_weekly_pitches()
            self.assertEqual(send.call_count, 2)
            self.assertIn("调研", str(send.call_args))
            self.assertNotIn("internal detail", str(send.call_args))
        self.assertIn("重新安排", choose(member, "p", "/pitches", "retry 2"))
        research(event(1), event(2), {**event(20), "event_at": "2000-01-01"})
        self.assertTrue(board()["research_pending"])
        self.assertIn("2 / 3", choose(member, "p", "/pitches", "2"))
        research({**event(1), "event": "Renamed", "source": "https://source.org/story/1?utm_source=again"},
                 {**event(4), "event": " NEWS   2 "}, event(3))
        self.assertEqual(document(board()["research"])["events"], [event(1), event(2), event(3)])
        refs = [propose(1)]
        for start in (4, 7):
            self.assertIn("换一批", choose(member, "p", "/pitches", "refresh " + refs[-1]))
            research(*(event(i) for i in range(start, start + 3)))
            refs.append(propose(start))
        self.assertEqual(len(set(refs)), 3)
        for i in range(1, 4):
            text = choose(member, "p", "/pitches", f"2 {i}")
            self.assertIn(f"Story {i * 3}", text)
            self.assertIn(f"/pick {refs[i - 1]} 2", text)
        self.assertIn("9", choose(owner, "p", "/pitches", "2"))
        self.assertIn("失效", choose(member, "p", "/pitches", "refresh " + refs[0]))
        with patch.object(gateway.bot, "call", return_value={"message_id": 44}) as send:
            gateway.send_weekly_pitches()
            self.assertEqual(send.call_count, 2)
            self.assertIn(f"pick/{refs[1]}/view", str(send.call_args))
            callback: Document = {"id": "page", "from": {"id": 91, "is_bot": False},
                "message": {"message_id": 44, "chat": {"type": "private", "id": 91}, "from": {"id": 82297}},
                "data": f"pick/{refs[1]}/view"}
            send.reset_mock()
            gateway.message({"callback_query": callback})
            self.assertEqual(send.call_count, 2)
            self.assertIn("Story 4", str(send.call_args_list[0]))
            for ref in (refs[0], refs[2]):
                self.assertIn(f"pick/{ref}/view", str(send.call_args_list[0]))
            self.assertNotIn("/refresh", str(send.call_args_list[0]))
            self.assertEqual(board()["state"], "ready")
            send.reset_mock()
            gateway.message({"callback_query": {**callback, "id": "no-access", "from": {"id": 92, "is_bot": False},
                             "message": {"message_id": 44, "chat": {"type": "private", "id": 92}, "from": {"id": 82297}}}})
            self.assertNotIn("Story 4", str(send.call_args_list))
            self.assertEqual(board()["state"], "ready")
        self.assertIn("换一批", choose(member, "p", "/pitches", "refresh " + refs[-1]))
        for _ in range(3):
            research(event(10))
        self.assertEqual(board()["state"], "failed")
        with patch.object(gateway.bot, "call", return_value={"message_id": 54}) as send:
            gateway.send_weekly_pitches()
            gateway.send_weekly_pitches()
            gateway.send_refresh_receipt()
            self.assertEqual(send.call_count, 2)
            self.assertIn("调研", str(send.call_args))
            self.assertIn("/pitches retry longform-2", str(send.call_args))
            self.assertIn("1 / 3", str(send.call_args))
        self.assertIn("Story 2", choose(owner, "p", "/pitches", "2 1"))
        self.assertIn("重新安排", choose(owner, "p", "/pitches", "retry 2"))
        research(event(11), event(12))
        self.assertEqual(document(board()["research"])["events"], [event(10), event(11), event(12)])
        with patch.object(gateway.bot, "call", return_value={"message_id": 56}) as send:
            gateway.message({"callback_query": {**callback, "id": "select", "data": f"pick/{refs[0]}/2"}})
            self.assertIn("Story 2", str(send.call_args))
            gateway.send_weekly_pitches(selection_receipt=True)
            self.assertIn("第 1 批", str(send.call_args))
            self.assertIn("Story 2", str(send.call_args))
        self.assertEqual(board()["state"], "selected")
        self.assertTrue(work_next(*args))
        sent = board()
        intake = self.db.team_requests.find_one({"_id": sent["run_id"]}) or {}
        self.addCleanup(self.db.team_requests.delete_one, {"_id": sent["run_id"]})
        self.assertEqual(document(intake["series_episode"])["research"], event(2))
        self.assertFalse(work_next(*args))
        _ = choose(owner, "p", "/pick", refs[2] + " 2")
        self.assertEqual(board()["run_id"], sent["run_id"])
        self.assertEqual(board()["picked_by"], member.actor.principal)

    def test_product_folders_can_surround_the_date_and_are_both_validated(self):
        product = ProjectProduct(names=("brief",), files=("brief.md",), instructions="Write a report",
                                 delivery_parent="Features", delivery_subfolder="Guides")
        for field in ("delivery_parent", "delivery_subfolder"):
            for invalid in ("退稿", "Bad ", "界" * 90, "../outside"):
                with self.assertRaises(ValueError):
                    _ = ProjectProduct.model_validate({**product.model_dump(), field: invalid})

    def test_catalog_freezes_products_and_excludes_questions(self):
        ctl = self.control()
        member, _, _ = self.member()
        product = ProjectProduct(names=("短帖", "short post"), files=("post.md", "sources.md"),
                                 instructions="Write an English draft with supporting sources.", delivery_subfolder="Library", stage_skills={})
        catalog = ProjectProducts(products=(product,))
        _ = ctl.products("p", catalog)
        key = ProjectWorkers.key("p", ctl.context("p").project)
        self.addCleanup(self.db.project_briefs.delete_one, {"_id": key})
        self.assertEqual(member.products("p"), catalog)
        self.assertEqual(ProjectProducts.load(self.db, "another-workspace").products, ())
        with self.assertRaises(PermissionError):
            _ = member.products("p", ProjectProducts())
        for text in ("请写一篇关于电网的短帖", "draft a short post about energy", "draft a short post about how grids work", "写一篇短帖，谈谈今天的热点"):
            self.assertEqual(catalog.match(TeamRequest(objective=text)), product)
        for text in ("我之前的短帖在哪里？", "写短帖有哪些要求？", "写一篇短帖，不要上传", "写一段介绍项目短帖的说明",
                     "draft a short post in chat only", "explain how to write a short post"):
            self.assertIsNone(catalog.match(TeamRequest(objective=text)))
        task = TeamRequest(objective="写一篇短帖，谈谈今天的热点")
        self.assertIsNone(catalog.match(TeamRequest(objective=task.objective, deliverable_kind="none")))
        team = member.team("p", "catalog-commission")
        saved = team.intent(task)
        self.assertEqual(saved.deliverable_kind, "files")
        self.assertEqual((self.db.team_requests.find_one(team.scope) or {})["delivery_subfolder"], "Library")
        self.assertIn("sources.md", saved.objective)
        with self.assertRaisesRegex(ValueError, "已登记"):
            _ = member.team("p", "off-catalog").intent(TeamRequest(objective="Save the chat as a report", deliverable_kind="report"))
        scheduled = TeamRequest(objective="Perform this configured routine", deliverable_kind="files")
        with self.assertRaisesRegex(ValueError, "已登记"):
            _ = member.team("p", "unbound-plan").intent(scheduled, schedule_workspace=key)
        bound = member.team("p", "bound-plan")
        self.assertEqual(bound.intent(scheduled, schedule_workspace=key, schedule_product="短帖"), scheduled)
        self.assertEqual((self.db.team_requests.find_one(bound.scope) or {})["product_files"], list(product.files))
        _ = ctl.products("p", ProjectProducts())
        self.assertEqual((self.db.team_requests.find_one(team.scope) or {})["editorial_stage_skills"], {})
        self.assertEqual(team.intent(task), saved)
        self.assertEqual(team.intent(saved), saved)
        self.assertEqual((self.db.team_requests.find_one(team.scope) or {})["product_files"], list(product.files))
        self.assertEqual(member.team("p", "another-commission").intent(task).deliverable_kind, "none")

    def test_plain_chat_commissions_registered_product_and_project_questions_stay_in_chat(self):
        ctl = self.control()
        member, access, _ = self.member()
        access = access.model_copy(update={"bot_id": 63517})
        item = ProjectProduct(names=("短帖",), instructions="Draft one post.", files=("post.md",))
        _ = ctl.products("p", ProjectProducts(products=(item,)))
        self.addCleanup(self.db.project_briefs.delete_one, {"_id": ProjectWorkers.key("p", ctl.context("p").project)})
        bot = Bot("fixture", "http://127.0.0.1")
        gateway = Gateway(self.db, ctl.cfg, ctl.policy, access, bot)
        replies: list[str] = []

        def send(method: str, fields: Document) -> Document:
            if method == "sendMessage":
                replies.append(string_field(fields, "text"))
            return {"message_id": 213}

        scope = member.scope("p")
        before = self.db.team_requests.count_documents(scope)
        with patch.object(bot, "call", side_effect=send):
            gateway.message(message(91, 1, "/use p"))
            gateway.message(message(91, 2, "项目交付品有哪些？"))
            self.assertIn("短帖（post.md）", replies[-1])
            self.assertEqual(self.db.team_requests.count_documents(scope), before)
            gateway.message(message(91, 3, "写一篇短帖，谈谈储能"))
            self.assertIn("本次交付品：短帖", replies[-1])
            row = self.db.team_requests.find_one({**scope, "project_product": "短帖"})
            assert row is not None
            self.assertEqual(document(row["input"])["deliverable_kind"], "files")
            self.assertEqual(row["product_files"], ["post.md"])
            gateway.message(message(91, 4, "写短帖，只在聊天里回复"))
            self.assertNotIn("本次交付品", replies[-1])
            self.assertEqual(self.db.team_requests.count_documents({**scope, "project_product": "短帖"}), 1)

    def test_shared_management_uses_callers_scope_and_preserves_creator(self):
        member, access, _ = self.member()
        owner = self.control()
        other = Control(self.db, owner.cfg, owner.policy, Identity(principal="other-admin", admin=True, projects=frozenset({"p"})))
        original = schedule(owner, "p", "morning-shared", daily())
        self.addCleanup(self.db.project_schedules.delete_many, {"principal_id": owner.actor.principal, "name": "morning-shared"})
        with self.assertRaises(ValueError):
            _ = schedule(other, "p", "morning-shared", shared=True)
        _ = schedule(owner, "p", "morning-shared", caption="Daily public summary")
        self.assertEqual([r["name"] for r in schedules(other, "p", shared=True)[0]], ["morning-shared"])
        with self.assertRaises(PermissionError):
            _ = schedule(member, "p", "morning-shared", "pause", shared=True)
        with self.assertRaises(ValueError):
            _ = schedule(other, "p", "morning-shared", "pause", shared=True, revision=string_field(original, "revision"))
        key = ProjectWorkers.key("p", other.context("p").project)
        access = access.model_copy(update={"bot_id": 52317, "telegram": {"91": other.actor, "92": member.actor}})
        bot = Bot("fixture", "http://127.0.0.1")
        gateway = Gateway(self.db, owner.cfg, owner.policy, access, bot)
        with patch.object(bot, "call", return_value={"message_id": 3}), patch("core.model_manager.ModelManager.decide",
                return_value=Changes(changes=[Change(field="time", value="07:45")])) as model:
            gateway.message(message(91, 1, "/use p"))
            gateway.message(message(91, 2, "/manage schedule morning-shared 改到七点四十五"))
            self.assertTrue(gateway.manage_next())
            self.assertFalse(gateway.manage_next())
            model.assert_called_once()
            gateway.message(message(92, 1, "/use p"))
            gateway.message(message(92, 2, "/manage schedule morning-shared 改到九点"))
            self.assertFalse(gateway.manage_next())
            model.assert_called_once()
        self.assertEqual(DailySchedule.model_validate(schedule(owner, "p", "morning-shared")["spec"]), daily("07:45"))
        self.assertEqual(schedules(other, "p")[0], [])
        _ = schedule(owner, "p", "morning-shared", caption="")
        with self.assertRaises(ValueError):
            _ = schedule(other, "p", "morning-shared", "pause", shared=True)
        with patch("core.model_manager.ModelManager.decide", return_value=Changes(changes=[Change(field="effort", value="medium")])):
            _ = edit_project(other, "p", "worker worker 改为 medium", "manage-test", workspace=key, started=epoch())
        self.addCleanup(self.db.project_workers.delete_one, {"_id": key})
        self.assertEqual(ProjectWorkers.load(self.db, "p", other.context("p").project).effort_for("worker"), "medium")
        with self.assertRaises(PermissionError):
            _ = edit_project(other, "p", "worker worker 改为 low", "other-binding", workspace="other", started=epoch())

    def test_overview_exposes_shared_schedule_metadata_without_private_templates(self):
        member, _, _ = self.member()
        owner = self.control()
        private = daily()
        _ = schedule(owner, "p", "personal-summary", private)
        _ = schedule(owner, "p", "longform-1", private.model_copy(update={"topic": "Editorial brief"}))
        self.addCleanup(self.db.project_schedules.delete_many, {"workspace": ProjectWorkers.key("p", owner.context("p").project)})
        context = member.context("p")
        public = project_overview(self.db, context, member.policy, model_grade="public")
        shared = TypeAdapter(list[Document]).validate_python(public["schedules"])
        self.assertEqual([r["name"] for r in shared], ["longform-1"])
        self.assertNotIn("topic", shared[0])
        self.assertNotIn("description", shared[0])
        local = TypeAdapter(list[Document]).validate_python(project_overview(self.db, context, member.policy)["schedules"])
        self.assertEqual(local[0]["topic"], "Editorial brief")
        self.assertNotIn("description", local[0])

    def test_members_share_only_the_project_topic_brief(self):
        member, access, _ = self.member()
        owner = self.control()
        access = access.model_copy(update={"bot_id": 35642, "telegram": {"91": member.actor, "92": owner.actor}})
        dispatch_indexes(self.db)
        blank = DailySchedule(local_time="12:00", timezone="Australia/Sydney", weekdays=(2, 5),
                              task=TeamRequest(objective="Owner-only editorial instructions"), topic="")
        name = "longform-1"
        original = schedule(owner, "p", name, blank)
        self.addCleanup(self.db.project_schedules.delete_many, {"principal_id":owner.actor.principal, "name":name})
        bot = Bot("fixture", "http://127.0.0.1")
        gateway = Gateway(self.db, member.cfg, member.policy, access, bot)
        replies: list[str] = []

        def send(_method: str, fields: Document) -> Document:
            replies.append(string_field(fields, "text"))
            return {"message_id": 210}

        with patch.object(bot, "call", side_effect=send):
            gateway.message(message(91, 1, "/use p"))
            gateway.message(message(91, 2, "/topics"))
            self.assertIn(name, replies[-1])
            self.assertNotIn("Owner-only", replies[-1])
            self.assertNotIn("task", document(topic_schedules(member, "p")[0]["spec"]))
            self.assertEqual(schedules(member, "p")[0], [])
            with self.assertRaises(ValueError):
                _ = schedule(member, "p", name, "delete")
            gateway.message(message(92, 1, "/use p"))
            gateway.message(message(92, 2, "/topic 1"))
            gateway.message(message(91, 3, "/topic 1"))
            gateway.message(message(91, 4, "Coastal transport"))
            self.assertIn("已保存主题", replies[-1])
            gateway.message(message(92, 3, "An edit with an old revision"))
            self.assertIn("计划已变更", replies[-1])
            changed = schedule(owner, "p", name)
            self.assertTrue(changed["enabled"])
            self.assertEqual(changed["spec"], {**document(original["spec"]), "topic": "Coastal transport"})
            self.assertEqual(schedules(member, "p")[0], [])
            scoped = {"principal_id": owner.actor.principal, "project_id": "p", "name": name}
            _ = self.db.project_schedules.update_one(scoped, {"$set": {"pending_at": changed["next_at"]}})
            with self.assertRaisesRegex(ValueError, "正在登记"):
                _ = set_topic(member, "p", name, "Overdue topic", revision=string_field(changed, "revision"))
            _ = self.db.project_schedules.update_one(scoped, {"$unset": {"pending_at": ""}})
            with patch("core.project_schedules.time.time", return_value=changed["next_at"]):
                revised = set_topic(member, "p", name, "Overdue topic", revision=string_field(changed, "revision"))
                self.assertEqual(revised["next_at"], changed["next_at"])
                self.assertTrue(fire_due(self.db, owner.cfg, owner.policy, access))
                self.assertFalse(fire_due(self.db, owner.cfg, owner.policy, access))
            last = document(schedule(owner, "p", name)["last"])
            intake = self.db.team_requests.find_one({"_id": last["run_id"]})
            assert intake is not None
            self.assertEqual(intake["principal_id"], owner.actor.principal)
            self.assertIn("Overdue topic", string_field(document(intake["input"]), "objective"))
            gateway.message(message(91, 5, "/topic clear 1"))
            self.assertEqual(schedule(owner, "p", name)["paused_reason"], "awaiting_topic")
            _ = schedule(owner, "p", name, "pause")
            gateway.message(message(91, 6, "/topic 1 Keep the manual pause"))
            self.assertIsNone(schedule(owner, "p", name)["next_at"])
            gateway.message(message(91, 7, "/topic 1"))
            revision = string_field(schedule(owner, "p", name), "revision")
            _ = owner.assign("p", member.actor.principal, False, access)
            self.assertNotIn("topic_edit", self.db.bot_preferences.find_one({"_id": "35642/91"}) or {})
            with self.assertRaises(PermissionError):
                _ = set_topic(member, "p", name, "No longer assigned", revision=revision)
            gateway.message(message(91, 8, "No longer assigned"))
            self.assertEqual(schedule(owner, "p", name)["revision"], revision)
            other_binding = member.cfg.projects["p"].model_copy(update={"project": self.root / "separate"})
            other_cfg = member.cfg.model_copy(update={"projects": {"p": other_binding}})
            other = Control(self.db, other_cfg, member.policy, owner.actor)
            self.assertEqual(topic_schedules(other, "p"), [])
            with self.assertRaisesRegex(ValueError, "主题位"):
                _ = set_topic(other, "p", name, "Another workspace", revision=revision)

    def test_project_controls_shared_series_names_and_selection_without_a_designer(self):
        admin = self.control()
        package = Package.read(b"---\nname: topics\ndescription: Choose topics\n---\nCompare alternatives.", archive=False)
        _ = admin.install_skill("p", package)
        pin = PinnedSkill(skill=package.name, sha256=package.checksum())
        product = ProjectProduct(names=("brief",), instructions="Compile a bibliography", files=("bibliography.md",),
                                 delivery_subfolder="Research", pitch_skill=pin)
        catalog = ProjectProducts(topic_series=("library",), products=(product,))
        _ = admin.products("p", catalog)
        key = ProjectWorkers.key("p", admin.context("p").project)
        self.addCleanup(self.db.project_briefs.delete_one, {"_id": key})
        self.addCleanup(self.db.project_schedules.delete_many, {"workspace": key})
        plan = DailySchedule(weekdays=(2,), local_time="09:00", timezone="UTC", weekly_selection=True,
                             candidate_count=4, candidate_language="French", product="brief", topic="Reading",
                             task=TeamRequest(objective="Compile a bibliography", deliverable_kind="files"))
        with self.assertRaisesRegex(ValueError, "主题位"):
            _ = schedule(admin, "p", "other", plan)
        row = schedule(admin, "p", "library", plan)
        self.assertEqual(document(row["spec"])["candidate_count"], 4)
        self.assertEqual(admin.products("p", ProjectProducts(products=(product,))).topic_series, ("library",))
        with self.assertRaisesRegex(ValueError, "existing topic"):
            _ = admin.products("p", ProjectProducts(topic_series=(), products=(product,)))
        self.assertIsNone(admin.products("p", ProjectProducts(topic_series=None, products=(product,))).topic_series)
        _ = schedule(admin, "p", "another-series", plan)
        self.assertEqual(len(topic_schedules(admin, "p")), 2)
        access = Access(tokens={"x" * 64: admin.actor})
        self.addCleanup(self.db.editorial_ballots.delete_many, {"workspace": key})
        _ = self.db.project_schedules.update_one({"workspace": key, "name": "library"}, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(self.db, admin.cfg, admin.policy, access))
        choices = WeeklyPitches(choices=[Pitch(series="library", title=f"Lecture {i}", subject="Books", angle="Bibliography")
                                         for i in range(1, 5)])
        with patch("core.model_manager.ModelManager.decide", return_value=choices) as decide:
            self.assertTrue(work_next(self.db, admin.cfg, admin.policy, access))
            brief = cast(list[Document], decide.call_args.args[2]["series"])[0]
            self.assertEqual(brief["pitch_skill"], {**pin.model_dump(), "instructions": package.files["SKILL.md"].decode()})
        board = self.db.editorial_ballots.find_one({"workspace": key, "series": "library"}) or {}
        self.assertIn("Lecture 4", choose(admin, "p", "/pitches", "library"))
        _ = choose(admin, "p", "/pick", string_field(board, "reference") + " 4")
        self.assertTrue(work_next(self.db, admin.cfg, admin.policy, access))
        intake = self.db.team_requests.find_one({"project_id": "p", "project_product": "brief", "series_episode.selected.series": "library"}) or {}
        self.assertEqual(intake["delivery_subfolder"], "Research")
        self.assertIn("Lecture 4", string_field(document(intake["input"]), "objective"))
        self.addCleanup(self.db.team_requests.delete_one, {"_id": intake["_id"]})


    def test_weekly_topic_slots_through_telegram_and_scheduled_intake(self):
        ctl, access, _ = self.member()
        access = access.model_copy(update={"bot_id": 35641})
        dispatch_indexes(self.db)
        bot = Bot("fixture", "http://127.0.0.1")
        gateway = Gateway(self.db, ctl.cfg, ctl.policy, access, bot)
        replies: list[str] = []

        def send(_method: str, fields: Document) -> Document:
            replies.append(string_field(fields, "text"))
            return {"message_id": 210}

        blank = DailySchedule(local_time="12:00", timezone="Australia/Sydney", weekdays=(2, 5),
                              task=TeamRequest(objective="Write an English article"), topic="")
        tuesday, friday = stamp("2026-12-08 01:00"), stamp("2026-12-11 01:00")
        self.assertEqual(blank.occurrence(friday, future=True), stamp("2026-12-15 01:00"))
        self.assertEqual(blank.occurrence(stamp("2026-12-14 23:00"), future=False), friday)
        self.assertEqual(blank.occurrence(stamp("2027-07-04 00:00"), future=True), stamp("2027-07-06 02:00"))
        for invalid in ([], [2, 2], [8], [True]):
            with self.assertRaises(ValueError):
                _ = DailySchedule.model_validate({**blank.model_dump(), "weekdays": invalid})
        with patch.object(bot, "call", side_effect=send), patch("core.project_schedules.time.time", return_value=tuesday-1):
            for slot in range(1, 4):
                row = schedule(ctl, "p", f"longform-{slot}", blank)
                self.assertFalse(row["enabled"])
                self.assertIsNone(row["next_at"])
            with self.assertRaisesRegex(ValueError, "其他计划所有者"):
                _ = schedule(self.control(), "p", "longform-1", blank)
            fourth = schedule(ctl, "p", "research-digest", blank)
            self.assertFalse(fourth["enabled"])
            gateway.message(message(91, 1, "/use p"))
            gateway.message(message(91, 2, "/topics"))
            self.assertEqual(replies[-1].count("待设置主题"), 4)
            gateway.message(message(91, 3, "/topic 1"))
            gateway.message(message(91, 4, "Compare city night trains across Europe"))
            self.assertIn("已保存主题", replies[-1])
            gateway.message(message(91, 4, "Compare city night trains across Europe"))
            gateway.message(message(91, 5, "/topic 2 海上风电成本"))
            gateway.message(message(91, 6, "/topic 3"))
            gateway.message(message(91, 7, "/topic cancel"))
            self.assertFalse(schedule(ctl, "p", "longform-3")["enabled"])
            self.assertEqual(self.db.team_requests.count_documents({"principal_id": ctl.actor.principal}), 0)
        with patch("core.project_schedules.time.time", return_value=tuesday):
            self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
            self.assertFalse(fire_due(self.db, ctl.cfg, ctl.policy, access))
            for slot, brief in [(1, "Compare city night trains across Europe"), (2, "海上风电成本")]:
                row = schedule(ctl, "p", f"longform-{slot}")
                self.assertEqual(row["next_at"], friday)
                last = document(row["last"])
                intake = self.db.team_requests.find_one({"_id": last["run_id"]})
                assert intake is not None
                self.assertIn(brief, string_field(document(intake["input"]), "objective"))
                self.assertEqual(intake["schedule_day"], "2026-12-08")
        with patch.object(bot, "call", side_effect=send), patch("core.project_schedules.time.time", return_value=friday-1):
            gateway.message(message(91, 8, "/topic 3 Hydrogen storage"))
        with patch("core.project_schedules.time.time", return_value=friday):
            self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
            self.assertFalse(fire_due(self.db, ctl.cfg, ctl.policy, access))
            self.assertEqual(self.db.team_requests.count_documents({"principal_id": ctl.actor.principal, "schedule_day": "2026-12-11"}), 3)
        with patch.object(bot, "call", side_effect=send):
            gateway.message(message(91, 9, "/topic clear 2"))
            self.assertIsNone(schedule(ctl, "p", "longform-2")["next_at"])
            gateway.message(message(91, 10, "/topic 1"))
            _ = schedule(ctl, "p", "longform-1", "pause")
            gateway.message(message(91, 11, "A stale topic change"))
            self.assertIn("计划已变更", replies[-1])
            self.assertEqual(document(schedule(ctl, "p", "longform-1")["spec"])["topic"], "Compare city night trains across Europe")
            gateway.message(message(91, 12, "/schedule weekly books 2,5 12:00 Australia/Sydney 阅读新闻"))
            self.assertIn("周二、周五", replies[-1])

    def test_busy_browser_defers_scheduled_probe_until_release(self):
        ctl = self.control()
        key = "browser:p"
        browser = BrowserBinding(root=self.root / "browser", chrome=chrome_executable(),
                                 origin="https://example.org", schedule_probe=BrowserProbe(origin="https://example.org", title="Example"))
        cfg = ctl.cfg.model_copy(update={"project_tools": {"p": {key: browser}}})
        ctl = Control(self.db, cfg, ctl.policy, ctl.actor)
        access = Access(tokens={}, bot_id=803, telegram={"711": ctl.actor})
        task = TeamRequest(objective="Read a public page", resources=(key,), assignments={"operator": "worker"})
        spec = DailySchedule(local_time="07:00", timezone="Australia/Sydney", task=task)
        _ = schedule(ctl, "p", "busy-browser", spec)
        self.addCleanup(self.db.project_schedules.delete_one, {"name": "busy-browser"})
        _ = self.db.project_schedules.update_one({"name": "busy-browser"}, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(self.db, cfg, ctl.policy, access))
        run = string_field(document(schedule(ctl, "p", "busy-browser")["last"]), "run_id")
        self.addCleanup(self.db.team_requests.delete_one, {"_id": run})
        other = "local-" + "a" * 64

        def observe(*_args: object, **_kwargs: object) -> Document:
            # A scheduler cannot take the browser between the check and child startup.
            with self.assertRaises(ResourceBusy), reserve_resources(cfg.resource_root, [key], other):
                self.fail("The probe lost its browser")
            with use_resource(cfg.resource_root, key, None):
                return {"health": "ready"}

        with (patch.object(Registry, "verified", return_value=False),
              patch.object(Registry, "probe", side_effect=observe) as probe,
              patch.object(Control, "submit", return_value={"status": "queued"}) as submit):
            with reserve_resources(cfg.resource_root, [key], other):
                for _ in range(4):
                    _ = self.db.team_requests.update_one({"_id": run}, {"$set": {"planning.next": 0}})
                    self.assertTrue(plan_next(self.db, cfg, ctl.policy, access))
                    probe.assert_not_called()
                    self.assertFalse(plan_next(self.db, cfg, ctl.policy, access))
                    row = self.db.team_requests.find_one({"_id": run}) or {}
                    plan = document(row["planning"])
                    self.assertEqual((plan["state"], plan["attempts"], plan["waiting_for"]), ("queued", 0, "browser"))
                    self.assertEqual(row["status"], "received")
                submit.assert_not_called()
            _ = self.db.team_requests.update_one({"_id": run}, {"$set": {"planning.next": 0}})
            self.assertTrue(plan_next(self.db, cfg, ctl.policy, access))
            self.assertFalse(plan_next(self.db, cfg, ctl.policy, access))
            submit.assert_called_once()
            probe.assert_called_once()
            plan = document((self.db.team_requests.find_one({"_id": run}) or {})["planning"])
            self.assertNotIn("waiting_for", plan)
            self.assertEqual((plan["state"], plan["attempts"]), ("finished", 1))

    def test_public_browser_refreshes_expired_scheduled_worker(self):
        ctl = self.control()
        key = "browser:p"
        browser = BrowserBinding(root=self.root / "browser", chrome=chrome_executable(),
                                 origin="https://example.org", schedule_probe=BrowserProbe(origin="https://example.org", title="Example"))
        cfg = ctl.cfg.model_copy(update={"project_tools": {"p": {key: browser}}})
        ctl = Control(self.db, cfg, ctl.policy, ctl.actor)
        task = TeamRequest(objective="Read a public page", resources=(key,), assignments={"operator":"worker"})
        with (patch.object(Registry, "verified", return_value=True),
              patch.object(Registry, "resource_verified", return_value=False) as fresh,
              patch.object(Registry, "probe", return_value={"health":"ready"}) as probe):
            ctl.refresh_browser_workers("p", "scheduled-probe", task)
            probe.assert_called_once()
            fresh.return_value = True
            ctl.refresh_browser_workers("p", "scheduled-probe", task)
            probe.assert_called_once()
            fresh.return_value = False
            probe.return_value = {"health":"unavailable"}
            with self.assertRaises(WorkerBlocked):
                ctl.refresh_browser_workers("p", "scheduled-probe", task)

    def member(self) -> tuple[Control, Access, str]:
        ctl = self.control()
        actor = Identity(principal=self.root.name, projects=frozenset({"p"}))
        token = "schedule-test-member-" + self.root.name * 2
        access = Access(
            tokens={hashlib.sha256(token.encode()).hexdigest(): actor},
            telegram={"91": actor},
            bot_id=931,
        )
        self.addCleanup(
            self.db.project_schedules.delete_many, {"principal_id": actor.principal}
        )
        return Control(self.db, ctl.cfg, ctl.policy, actor), access, token

    def test_refresh_weekly_candidates_is_shared_and_bound_to_one_batch(self):
        member, _, _ = self.member()
        owner = self.control()
        key = ProjectWorkers.key("p", owner.context("p").project)
        access = Access(tokens={"x" * 64: owner.actor}, telegram={"90": owner.actor, "91": member.actor}, bot_id=82214)
        args = (self.db, owner.cfg, owner.policy, access)
        self.addCleanup(self.db.project_schedules.delete_many, {"workspace": key})
        self.addCleanup(self.db.editorial_ballots.delete_many, {"workspace": key})
        product = ProjectProduct(names=("brief",), instructions="Write a report", files=("report.md",))
        _ = owner.products("p", ProjectProducts(products=(product,)))
        self.addCleanup(self.db.project_briefs.delete_one, {"_id": key})
        plan = DailySchedule(weekdays=(3,), local_time="12:00", timezone="UTC", weekly_selection=True, topic="Science",
                             product="brief", task=TeamRequest(objective="Write a report", deliverable_kind="files"))
        _ = schedule(owner, "p", "science", plan)
        _ = self.db.project_schedules.update_one({"workspace": key}, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(*args))

        def board() -> Document:
            return self.db.editorial_ballots.find_one({"workspace": key, "series": "science"}) or {}

        def ideas(start: int) -> WeeklyPitches:
            return WeeklyPitches(choices=[Pitch(series="science", title=f"Topic {i}", subject=f"Person {i}", angle=f"Test {i}")
                                          for i in range(start, start + 3)])

        with patch("core.model_manager.ModelManager.decide", return_value=ideas(1)):
            self.assertTrue(work_next(*args))
        original = board()
        ref = string_field(original, "reference")
        self.assertIn("/pitches refresh " + ref, choose(member, "p", "/pitches", "science"))
        gateway = Gateway(*args, Bot("fixture", "http://127.0.0.1"))
        callback: Document = {"id": "refresh", "from": {"id": 91, "is_bot": False},
            "message": {"message_id": 5, "chat": {"type": "private", "id": 91}, "from": {"id": 82214}}, "data": f"pick/{ref}/refresh"}
        with patch.object(gateway.bot, "call", return_value={"message_id": 5}) as send:
            gateway.send_weekly_pitches()
            self.assertEqual(send.call_count, 2)
            payload = cast(Document, send.call_args.args[1])
            buttons = cast(list[list[Document]], document(payload["reply_markup"])["inline_keyboard"])
            self.assertEqual(buttons[1], [{"text": "都不满意，换一批", "callback_data": callback["data"]}])
            gateway.message({"callback_query": callback})
            self.assertIn("换一批", str(send.call_args))
            gateway.message({"callback_query": callback})
            send.reset_mock()
            send.side_effect = BotRateLimited(1)
            gateway.send_replies()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], "sendMessage")
            pending = self.db.bot_commands.find_one({"bot_id": 82214, "chat": 91, "send_after": {"$exists": True}}) or {}
            source = string_field(pending, "_id")
        self.assertEqual(board()["state"], "queued")
        self.assertEqual(board()["expires"], original["expires"])
        self.assertEqual(board()["refresh_callback"], source)
        for field in ("choices", "reference", "choice", "notify_at", "selection_notify_at", "run_id"):
            self.assertNotIn(field, board())
        self.assertIn("Topic 2", choose(owner, "p", "/pitches", "science 1"))
        with patch("core.model_manager.ModelManager.decide", side_effect=[ideas(3), ideas(4)]) as planner:
            self.assertTrue(work_next(*args))
            self.assertIn("Topic 3", str(cast(Document, planner.call_args.args[2])))
            self.assertEqual(board()["state"], "queued")
            _ = self.db.editorial_ballots.update_one({"_id": original["_id"]}, {"$set": {"next": 0}})
            self.assertTrue(work_next(*args))
        new = string_field(board(), "reference")
        self.assertNotEqual(new, ref)
        # A fast planner must not discard the private acknowledgement, even after a 429.
        _ = self.db.bot_commands.update_one({"_id": source}, {"$set": {"send_after": 0}})
        _ = self.db.bot_deliveries.update_one({"_id": gateway.delivery_id(source)}, {"$set": {"retry_at": 0}})
        with patch.object(gateway.bot, "call", return_value={"message_id": 7}) as send:
            gateway.send_replies()
            gateway.send_replies()
            gateway.send_refresh_receipt()
            send.assert_called_once()
            self.assertIn("换一批请求已受理", str(send.call_args))
            self.assertIn("/pitches science", str(send.call_args))
            self.assertEqual(cast(Document, send.call_args.args[1])["chat_id"], 91)
            stale = {**callback, "id": "old-button"}
            send.side_effect = ValueError("popup expired")
            gateway.message({"callback_query": stale})
            send.reset_mock()
            send.side_effect = None
            gateway.send_replies()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], "sendMessage")
            self.assertIn("失效", str(send.call_args))
            self.assertIn("未换题", str(send.call_args))
            self.assertEqual(board()["reference"], new)
        self.assertIn("失效", choose(member, "p", "/pitches", "refresh " + ref))
        self.assertEqual(board()["refresh_count"], 1)
        with patch.object(gateway.bot, "call", return_value={"message_id": 6}) as send:
            gateway.send_weekly_pitches()
            gateway.send_weekly_pitches()
            self.assertEqual(send.call_count, 2)
            self.assertIn("Topic 6", str(send.call_args))
        with ThreadPoolExecutor(max_workers=2) as pool:
            pick = pool.submit(choose, owner, "p", "/pick", new + " 1")
            refresh = pool.submit(choose, member, "p", "/pitches", "refresh " + new)
            _ = pick.result(), refresh.result()
        result = board()
        if result["state"] == "selected":
            self.assertEqual(result["choice"], 1)
            self.assertIn("已选", choose(member, "p", "/pitches", "refresh " + new))
        else:
            self.assertEqual(result["state"], "queued")
            self.assertNotIn("choice", result)
            self.assertNotIn("selection_notify_at", result)

    def test_refresh_button_reports_closed_ballot_and_rechecks_access(self):
        member, _, _ = self.member()
        owner = self.control()
        key = ProjectWorkers.key("p", owner.context("p").project)
        access = Access(tokens={}, telegram={"91": member.actor}, bot_id=82215)
        gateway = Gateway(self.db, owner.cfg, owner.policy, access, Bot("fixture", "http://127.0.0.1"))
        ref = "2026-12-23-" + "b" * 20
        row: Document = {"_id": "closed-week", "project": "p", "workspace": key, "series": "science",
                         "schedule_instance": "week", "state": "submitted", "reference": ref, "expires": 4102444800}
        _ = self.db.editorial_ballots.insert_one(row)
        self.addCleanup(self.db.editorial_ballots.delete_one, {"_id": "closed-week"})
        callback: Document = {"id": "closed", "from": {"id": 91, "is_bot": False},
            "message": {"message_id": 9, "chat": {"type": "private", "id": 91}, "from": {"id": 82215}}, "data": f"pick/{ref}/refresh"}
        with patch.object(gateway.bot, "call", return_value={"message_id": 10}) as send:
            gateway.message({"callback_query": callback})
            gateway.message({"callback_query": callback})
            send.reset_mock()
            gateway.send_replies()
            send.assert_called_once()
            self.assertIn("已选定，未换题", str(send.call_args))
            gateway.message({"callback_query": {**callback, "id": "revoked"}})
            send.reset_mock()
            limited = Access(tokens={}, telegram={"91": Identity(principal=member.actor.principal)}, bot_id=82215)
            Gateway(self.db, owner.cfg, owner.policy, limited, gateway.bot).send_replies()
            send.assert_not_called()
        self.assertEqual(self.db.editorial_ballots.find_one({"_id": "closed-week"}), row)

    def test_refresh_replay_recovers_before_private_receipt_was_saved(self):
        owner = self.control()
        access = Access(tokens={}, telegram={"90": owner.actor}, bot_id=82216)
        gateway = Gateway(self.db, owner.cfg, owner.policy, access, Bot("fixture", "http://127.0.0.1"))
        ref = "2026-12-23-" + "c" * 20
        source = "refresh/" + digest([82216, 90, ref, "recover"])
        row: Document = {"_id": "new-week", "project": "p", "workspace": ProjectWorkers.key("p", owner.context("p").project),
                         "series": "science", "state": "ready", "expires": time.time() + 3600, "refresh_count": 1,
                         "refresh_actor": owner.actor.principal, "refresh_callback": source}
        _ = self.db.editorial_ballots.insert_one(row)
        self.addCleanup(self.db.editorial_ballots.delete_one, {"_id": "new-week"})
        with patch.object(gateway.bot, "call", return_value={"message_id": 11}) as send:
            _ = gateway.refresh_button(owner, 90, {"message_id": 10}, ref, "recover")
            gateway.send_replies()
            send.assert_called_once()
            self.assertIn("换一批请求已受理", str(send.call_args))
        self.assertEqual(self.db.editorial_ballots.find_one({"_id": "new-week"}), row)

    def test_refresh_after_topic_change_does_not_forward_obsolete_evidence(self):
        owner = self.control()
        key = ProjectWorkers.key("p", owner.context("p").project)
        access = Access(tokens={"x" * 64: owner.actor})
        product = ProjectProduct(names=("brief",), instructions="Write a report", files=("report.md",))
        _ = owner.products("p", ProjectProducts(products=(product,)))
        self.addCleanup(self.db.project_briefs.delete_one, {"_id": key})
        self.addCleanup(self.db.project_schedules.delete_many, {"workspace": key})
        self.addCleanup(self.db.editorial_ballots.delete_many, {"workspace": key})
        plan = DailySchedule(weekdays=(3,), local_time="12:00", timezone="UTC", weekly_selection=True, topic="Books",
                             product="brief", task=TeamRequest(objective="Write a report", deliverable_kind="files"))
        _ = schedule(owner, "p", "books", plan)
        _ = self.db.project_schedules.update_one({"workspace": key}, {"$set": {"next_at": 1}})
        args = (self.db, owner.cfg, owner.policy, access)
        self.assertTrue(fire_due(*args))
        old = Lead(event="Obsolete event", event_at="2026-01-01", signal="Traffic", signal_at="2026-01-02",
                   source="https://example.org/story", signal_url="https://example.org/chart", dilemma="Read more")
        _ = self.db.editorial_ballots.update_one({"workspace": key}, {"$set": {
            "skipped": [{"title": "Book 1"}], "skipped_snapshot": "old", "research": {"snapshot": "old"},
            "choice_evidence": [old.model_dump(), old.model_dump()]}})
        choices = WeeklyPitches(choices=[Pitch(series="books", title=f"Book {i}", subject="Books", angle="Review")
                                         for i in range(1, 4)])
        with patch("core.model_manager.ModelManager.decide", return_value=choices) as decide:
            self.assertTrue(work_next(*args))
            self.assertNotIn("Obsolete event", str(decide.call_args))
        board = self.db.editorial_ballots.find_one({"workspace": key}) or {}
        self.assertEqual(board["state"], "ready")
        self.assertIn("换一批", choose(owner, "p", "/pitches", "refresh " + string_field(board, "reference")))
        fresh = self.db.editorial_ballots.find_one({"workspace": key}) or {}
        self.assertNotIn("Obsolete event", str(fresh))
        _ = self.db.project_schedules.update_one({"workspace": key}, {"$set": {"spec.topic": "Sport"}})
        old_ref = string_field(board, "reference")
        self.assertIn("设置已变更", choose(owner, "p", "/pick", old_ref + " 1"))
        self.assertNotIn("Book 1", choose(owner, "p", "/pitches", "books 1"))
        self.assertIn("失效", choose(owner, "p", "/pick", old_ref + " 1"))

    def test_each_weekly_series_waits_for_its_own_choice_and_continues_its_delivered_issues(self):
        member, _, _ = self.member()
        owner = self.control()
        key = ProjectWorkers.key("p", owner.context("p").project)
        other_member = Identity(principal="second-member", projects=frozenset({"p"}))
        owner.cfg.article_review_limits[key] = 6
        outsider = Identity(principal="unassigned-member")
        access = Access(tokens={"x" * 64: owner.actor}, telegram={"90": owner.actor, "91": member.actor, "92": other_member,
                        "93": outsider, "94": Identity(principal="robot", service=True, projects=frozenset({"p"}))}, bot_id=82214)
        product = ProjectProduct(names=("article",), instructions="Write a reviewed article", files=("article.md", "sources.md"),
                                 browser="browser:alpha", editorial=EditorialTeam(writer="writer", fact_checker="checker", designer="artist", review_rounds=6))
        _ = self.db.project_briefs.insert_one({"_id": key, "products": [product.model_dump(mode="json")]})
        self.addCleanup(self.db.project_briefs.delete_one, {"_id": key})
        self.addCleanup(self.db.project_schedules.delete_many, {"workspace": key})
        self.addCleanup(self.db.editorial_ballots.delete_many, {"workspace": key})
        spec = DailySchedule(weekdays=(3,), local_time="12:00", timezone="Australia/Sydney", weekly_selection=True, product="article",
                             topic="Philosophy", candidate_count=4, candidate_language="French", issue_label="Numéro", task=TeamRequest(objective="Write the series", deliverable_kind="files"))
        for i in (1, 2, 3):
            _ = schedule(owner, "p", "longform-" + str(i), spec.model_copy(update={"topic": spec.topic if i == 1 else "Series " + str(i)}))
        _ = self.db.project_schedules.update_many({"workspace": key}, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(self.db, owner.cfg, owner.policy, access))
        self.assertEqual(self.db.editorial_ballots.count_documents({"workspace": key}), 3)
        self.assertFalse(fire_due(self.db, owner.cfg, owner.policy, access))
        self.assertIsNone(self.db.team_requests.find_one({"binding.project": str(owner.context("p").project)}))
        plan = self.db.project_schedules.find_one({"name": "longform-1", "workspace": key}) or {}
        entry: Document = {"number": 1, "pitch_title": "First idea", "pitch_key": "first idea", "title": "First article",
                           "subject": "Attention", "angle": "Prior argument", "ending": "Consider authorship next."}
        _ = self.db.workflow_runs.insert_one({"_id": key, "series_episode": {"key": series_key(plan), "number": 1},
            "queue": {"state": "done", "outcome": "completed"}, "drive_delivery": {"state": "uploaded"}, "report": {"series_entry": entry}})
        self.addCleanup(self.db.workflow_runs.delete_one, {"_id": key})
        for outcome, delivery in (("changes_required", "uploaded"), ("completed", "retry")):
            extra = key + outcome
            _ = self.db.workflow_runs.insert_one({"_id": extra, "series_episode": {"key": series_key(plan), "number": 9},
                "queue": {"state": "done", "outcome": outcome}, "drive_delivery": {"state": delivery},
                "report": {"series_entry": {**entry, "number": 9, "angle": "Unreleased argument"}}})
            self.addCleanup(self.db.workflow_runs.delete_one, {"_id": extra})
        def pitches(_run: str, _grade: str, prompt: Document, _schema: object) -> WeeklyPitches:
            briefs = cast(list[Document], prompt["series"])
            self.assertEqual(len(briefs), 1)
            series = string_field(briefs[0], "series")
            self.assertEqual("Prior argument" in str(briefs), series == "longform-1")
            self.assertNotIn("Unreleased argument", str(briefs))
            self.assertIn("exactly 4", string_field(prompt, "operation"))
            self.assertIn("French", string_field(prompt, "operation"))
            return WeeklyPitches(choices=[Pitch(series=series, title=f"Idea {i} ({series})", subject=f"Person {i}",
                                                angle=f"Question {i}") for i in (1, 2, 3, 4)])

        with patch("core.model_manager.ModelManager.decide", side_effect=pitches):
            for _ in range(3):
                self.assertTrue(work_next(self.db, owner.cfg, owner.policy, access))
            self.assertFalse(work_next(self.db, owner.cfg, owner.policy, access))

        def ballot(n: int) -> Document:
            return self.db.editorial_ballots.find_one({"workspace": key, "series": f"longform-{n}"}) or {}

        board = ballot(1)
        self.assertEqual(board["state"], "ready")
        ref = string_field(board, "reference")
        self.assertIn("候选中的编号", choose(member, "p", "/pick", ref + " 5"))
        overview = choose(member, "p", "/pitches", "")
        refs = {string_field(ballot(n), "reference") for n in (1, 2, 3)}
        self.assertEqual(len(refs), 3)
        for n in (1, 2, 3):
            self.assertIn(f"/pitches longform-{n}", overview)
            detail = choose(member, "p", "/pitches", str(n))
            self.assertEqual(detail.count("/pick "), 4)
            self.assertIn("/pick " + string_field(ballot(n), "reference") + " 3", detail)
        self.assertIn("/pitches retry longform-2", choose(member, "p", "/pitches", "retry"))
        gateway = Gateway(self.db, owner.cfg, owner.policy, access, Bot("fixture", "http://127.0.0.1"))
        received: list[tuple[int, str]] = []
        def send_board(method: str, payload: Document) -> Document:
            self.assertEqual(method, "sendMessage")
            chat = int(str(payload["chat_id"]))
            body = string_field(payload, "text")
            buttons = cast(list[list[Document]], document(payload["reply_markup"])["inline_keyboard"])[0]
            data = [string_field(button, "callback_data") for button in buttons]
            reference = data[0].split("/")[1]
            self.assertEqual(data, [f"pick/{reference}/{n}" for n in (1, 2, 3, 4)])
            self.assertEqual(body.count("/pick " + reference), 4)
            if chat == 92 and reference == ref:
                raise BotRateLimited(10)
            received.append((chat, reference))
            return {"message_id": 5}
        with patch.object(gateway.bot, "call", side_effect=send_board):
            for _ in range(4):
                gateway.send_weekly_pitches()
        expected = {(chat, reference) for chat in (90, 91, 92) for reference in refs}
        self.assertCountEqual(received, expected - {(92, ref)})
        with self.assertRaises(PermissionError):
            _ = choose(gateway.control(93), "p", "/pick", ref + " 2")
        with patch("core.editorial_choices.time.time", return_value=float(str(board["expires"])) + 1):
            self.assertIn("失效", choose(member, "p", "/pick", ref + " 2"))
        self.assertIn("失效", choose(member, "p", "/pick", "old 1"))
        with patch.object(gateway.bot, "call", return_value=True) as acknowledge:
            gateway.message({"callback_query": {"id": "chosen", "from": {"id": 91, "is_bot": False},
                "message": {"chat": {"type": "private", "id": 91}, "from": {"id": 82214}}, "data": "pick/" + ref + "/4"}})
            acknowledge.assert_called_once()
            self.assertEqual(ballot(1)["choice"], 4)
        self.assertIn("Idea 4", choose(member, "p", "/pick", ref + " 1"))
        self.assertIn("Idea 4", choose(owner, "p", "/pick", ref + " 2"))
        self.assertTrue(work_next(self.db, owner.cfg, owner.policy, access))
        self.assertFalse(work_next(self.db, owner.cfg, owner.policy, access))
        sent = ballot(1)
        self.assertEqual(sent["state"], "submitted")
        intake = self.db.team_requests.find_one({"_id": sent["run_id"]}) or {}
        self.addCleanup(self.db.team_requests.delete_one, {"_id": sent["run_id"]})
        # A rate-limited member still gets all three ideas and the accepted decision after intake.
        delayed = gateway.delivery_id(f"pitches/{ref}/92")
        _ = self.db.bot_deliveries.update_one({"_id": delayed}, {"$set": {"retry_at": 0}})
        _ = self.db.editorial_ballots.update_one({"_id": sent["_id"]}, {"$set": {"notify_at": 0}})
        with patch.object(gateway.bot, "call", return_value={"message_id": 6}) as late:
            gateway.send_weekly_pitches()
            gateway.send_weekly_pitches()
            late.assert_called_once()
            payload = cast(Document, late.call_args.args[1])
            self.assertEqual(payload["chat_id"], 92)
            self.assertNotIn("reply_markup", payload)
            for i in (1, 2, 3):
                self.assertIn(f"Idea {i}", string_field(payload, "text"))
            self.assertIn("（已选）", string_field(payload, "text"))
        # The choice is also a standalone receipt for every eligible chat, including the picker.
        receipts: list[int] = []
        def send_receipt(method: str, payload: Document) -> Document:
            self.assertEqual(method, "sendMessage")
            self.assertNotIn("reply_markup", payload)
            self.assertIn("选题已确认", string_field(payload, "text"))
            self.assertIn("第 4 题：《Idea 4 (longform-1)》", string_field(payload, "text"))
            chat = int(str(payload["chat_id"]))
            if chat == 92:
                raise BotRateLimited(10)
            receipts.append(chat)
            return {"message_id": 7}
        with patch.object(gateway.bot, "call", side_effect=send_receipt):
            gateway.refresh()
        self.assertCountEqual(receipts, [90, 91])
        receipt_id = gateway.delivery_id(f"pick-receipt/{ref}/92")
        _ = self.db.bot_deliveries.update_one({"_id": receipt_id}, {"$set": {"retry_at": 0}})
        _ = self.db.editorial_ballots.update_one({"_id": sent["_id"]}, {"$set": {"selection_notify_at": 0}})
        with patch("tools.telegram_bot.time.time", return_value=float(str(board["expires"])) + 1), patch.object(
            gateway.bot, "call", return_value={"message_id": 8}
        ) as delivery:
            gateway.send_weekly_pitches(selection_receipt=True)
            delivery.assert_called_once()
            self.assertEqual(cast(Document, delivery.call_args.args[1])["chat_id"], 92)
        self.assertIn("Idea 4", choose(owner, "p", "/pick", ref + " 3"))
        self.assertNotIn("selection_notify_at", ballot(1))
        self.assertEqual(self.db.bot_deliveries.count_documents({"_id": {"$in": [
            gateway.delivery_id(f"pick-receipt/{ref}/{chat}") for chat in (90, 91, 92, 93, 94)]}, "status": "SENT"}), 3)
        self.assertEqual(intake["principal_id"], owner.actor.principal)
        self.assertEqual(intake["article_review_rounds"], 6)
        episode = document(intake["series_episode"])
        self.assertEqual(episode["number"], 10)  # Issue 9 is complete but still uploading.
        self.assertEqual(episode["issue_label"], "Numéro")
        self.assertEqual(episode["previous"], [entry])
        self.assertEqual(document(episode["selected"])["title"], "Idea 4 (longform-1)")
        self.assertIn("Idea 4", string_field(document(intake["input"]), "objective"))
        # A selection in one series leaves the other two free to commission their own issue.
        self.assertEqual([ballot(n)["state"] for n in (1, 2, 3)], ["submitted", "ready", "ready"])
        for n in (2, 3):
            reference = string_field(ballot(n), "reference")
            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = [pool.submit(choose, actor, "p", "/pick", f"{reference} {choice}")
                           for actor, choice in ((member, 1), (owner, n))]
                chosen = [future.result() for future in replies]
            self.assertEqual(chosen[0], chosen[1])
            self.assertIn(f"Idea {ballot(n)['choice']}", chosen[0])
            self.assertTrue(work_next(self.db, owner.cfg, owner.policy, access))
            saved = ballot(n)
            self.assertEqual(saved["state"], "submitted")
            self.assertEqual(document(saved["episode"])["number"], 1)
            self.addCleanup(self.db.team_requests.delete_one, {"_id": saved["run_id"]})
        self.assertEqual(len({string_field(ballot(n), "run_id") for n in (1, 2, 3)}), 3)
        _ = self.db.project_schedules.update_many({"workspace": key}, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(self.db, owner.cfg, owner.policy, access))
        self.assertEqual(self.db.editorial_ballots.count_documents({"workspace": key}), 3)
        self.assertFalse(work_next(self.db, owner.cfg, owner.policy, access))
        old_key = series_key(plan)
        _ = set_topic(member, "p", "longform-1", "Refine the angle", revision=string_field(schedule(owner, "p", "longform-1"), "revision"))
        self.assertEqual(series_key(self.db.project_schedules.find_one({"_id": plan["_id"]}) or {}), old_key)
        _ = set_topic(member, "p", "longform-1", "", revision=string_field(schedule(owner, "p", "longform-1"), "revision"))
        self.assertNotEqual(series_key(self.db.project_schedules.find_one({"_id": plan["_id"]}) or {}), old_key)

    def test_retired_zone_pauses_only_its_plan_and_can_be_repaired(self):
        ctl, access, _ = self.member()
        for name in ("stale", "healthy"):
            _ = schedule(ctl, "p", name, daily())
        rows = self.db.project_schedules
        _ = rows.update_one(
            {"name": "stale"},
            {
                "$set": {
                    "spec.timezone": "Retired/Example",
                    "next_at": 1,
                }
            },
        )
        _ = rows.update_one({"name": "healthy"}, {"$set": {"next_at": 2}})
        self.assertIn("healthy", schedule_command(ctl, "p", "/schedules", ""))
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
        stale = schedule(ctl, "p", "stale")
        self.assertEqual(
            (stale["enabled"], stale["next_at"], stale["paused_reason"]),
            (False, None, "invalid_schedule"),
        )
        self.assertEqual(
            document(schedule(ctl, "p", "healthy")["last"])["status"], "submitted"
        )
        self.assertFalse(fire_due(self.db, ctl.cfg, ctl.policy, access))
        self.assertIn(
            "Retired/Example", schedule_command(ctl, "p", "/schedule", "show stale")
        )
        with self.assertRaisesRegex(ValueError, "修正配置"):
            _ = schedule(ctl, "p", "stale", "resume")
        self.assertFalse(schedule(ctl, "p", "stale", daily(zone="UTC"))["enabled"])
        self.assertTrue(schedule(ctl, "p", "stale", "resume")["enabled"])

    def test_locked_oldest_batch_does_not_starve_another_project(self):
        ctl, access, _ = self.member()
        admin = self.control()
        access = Access(tokens=access.tokens, telegram={"92": admin.actor})
        _ = admin.create("other")
        self.addCleanup(self.db.project_schedules.delete_many, {"project_id": "other"})
        for i in range(16):
            _ = schedule(ctl, "p", f"locked-{i}", daily())
        _ = schedule(admin, "other", "available", daily())
        _ = self.db.project_schedules.update_many(
            {"project_id": "p"}, {"$set": {"next_at": 1}}
        )
        _ = self.db.project_schedules.update_one(
            {"project_id": "other"}, {"$set": {"next_at": 2}}
        )
        with membership_access(ctl.actor.principal, "p"):
            batches = fire_due_batches(self.db, ctl.cfg, ctl.policy, access)
            self.assertFalse(next(batches))
            self.assertTrue(next(batches))
            self.assertEqual(
                document(schedule(admin, "other", "available")["last"])["status"],
                "submitted",
            )
            self.assertIsNone(next(batches, None))
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
        self.assertEqual(
            self.db.team_requests.count_documents(
                {"principal_id": ctl.actor.principal}
            ),
            16,
        )

    def test_scan_continues_across_identical_deadlines(self):
        ctl, access, _ = self.member()
        for i in range(19):
            _ = schedule(ctl, "p", f"tie-{i}", daily())
        scope = {"principal_id": ctl.actor.principal}
        _ = self.db.project_schedules.update_many(scope, {"$set": {"next_at": 1}})
        batches = fire_due_batches(self.db, ctl.cfg, ctl.policy, access)
        self.assertTrue(next(batches))
        self.assertEqual(self.db.team_requests.count_documents(scope), 16)
        self.assertTrue(next(batches))
        self.assertEqual(self.db.team_requests.count_documents(scope), 19)
        self.assertIsNone(next(batches, None))

    def test_local_dates_and_dst(self):
        spec = daily("02:30", "America/New_York")
        self.assertEqual(
            spec.occurrence(stamp("2026-03-08 00:00"), future=True),
            stamp("2026-03-09 06:30"),
        )
        fold = daily("01:30", "America/New_York")
        self.assertEqual(
            fold.occurrence(stamp("2026-11-01 00:00"), future=True),
            stamp("2026-11-01 05:30"),
        )
        self.assertEqual(
            fold.occurrence(stamp("2026-11-01 05:30"), future=True),
            stamp("2026-11-02 06:30"),
        )
        self.assertEqual(
            fold.occurrence(stamp("2026-11-01 06:31"), future=False),
            stamp("2026-11-01 05:30"),
        )
        for clock, zone in (("24:00", "UTC"), ("9:00", "UTC"), ("09:00", "../bad")):
            with self.assertRaises(ValueError):
                _ = daily(clock, zone)

    def test_stable_occurrence_and_deferred_planning(self):
        ctl, access, _ = self.member()
        dispatch_indexes(self.db)
        monday = stamp("2026-11-02 01:00")
        thursday = stamp("2026-11-05 05:00")
        with patch("core.project_schedules.time.time", return_value=monday - 2):
            self.assertEqual(schedule(ctl, "p", "report", daily())["next_at"], monday)
            self.assertFalse(fire_due(self.db, ctl.cfg, ctl.policy, access))
        with patch("core.project_schedules.time.time", return_value=thursday):
            with ThreadPoolExecutor(max_workers=2) as pool:
                fires = [
                    pool.submit(fire_due, self.db, ctl.cfg, ctl.policy, access)
                    for _ in range(2)
                ]
                results = [job.result() for job in fires]
            self.assertEqual(results.count(True), 1)
            last = document(schedule(ctl, "p", "report")["last"])
            self.assertEqual(last["day"], "2026-11-05")
            run = string_field(last, "run_id")
            intake = self.db.team_requests.find_one({"_id": run}, {"schedule_day": 1})
            self.assertEqual((intake or {}).get("schedule_day"), last["day"])
            self.assertEqual(ctl.task("p", run, "status")["status"], "received")
            # Replay the crash boundary between durable intake and the schedule receipt across midnight.
            _ = self.db.project_schedules.update_one(
                {"principal_id": ctl.actor.principal},
                {"$set": {"next_at": monday, "pending_at": last["scheduled_at"]}},
            )
        with patch("core.project_schedules.time.time", return_value=thursday + 86400):
            self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
            self.assertEqual(schedule(ctl, "p", "report")["last"], last)
            self.assertEqual(
                self.db.team_requests.count_documents(
                    {"principal_id": ctl.actor.principal}
                ),
                1,
            )
            self.assertTrue(plan_next(self.db, ctl.cfg, ctl.policy, access))
            self.assertEqual(ctl.task("p", run, "status")["status"], "waiting_worker")
            self.assertFalse(plan_next(self.db, ctl.cfg, ctl.policy, access))

    def test_scope_policy_stop_revocation_and_restore(self):
        ctl, access, _ = self.member()
        other = self.control()
        _ = schedule(ctl, "p", "report", daily())
        self.assertEqual(schedules(other, "p")[0], [])
        with self.assertRaises(ValueError):
            _ = schedule(other, "p", "report", "pause")
        with self.assertRaises(PermissionError):
            _ = schedules(ctl, "unassigned")
        service = Control(
            self.db,
            ctl.cfg,
            ctl.policy,
            Identity(principal=ctl.actor.principal, service=True),
        )
        with self.assertRaises(PermissionError):
            _ = schedule(service, "p", "report")
        query = {"principal_id": ctl.actor.principal}
        _ = self.db.project_schedules.update_one(query, {"$set": {"next_at": 1}})
        mark_stopped()
        self.assertFalse(fire_due(self.db, ctl.cfg, ctl.policy, access))
        (self.root / "state" / "STOPPED").unlink()
        key = ProjectWorkers.key("p", ctl.context("p").project)
        self.addCleanup(self.db.project_models.delete_one, {"_id": key})
        ProjectModels(profiles=None, data_classes=frozenset()).save(
            self.db, key, ctl.policy
        )
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
        self.assertEqual(
            document(schedule(ctl, "p", "report")["last"])["status"], "policy_denied"
        )
        self.assertEqual(self.db.team_requests.count_documents(query), 0)
        _ = other.assign("p", ctl.actor.principal, False, access)
        self.assertEqual(
            (self.db.project_schedules.find_one(query) or {})["paused_reason"],
            "access_revoked",
        )
        _ = other.assign("p", ctl.actor.principal, True, access)
        self.assertFalse(schedule(ctl, "p", "report")["enabled"])
        _ = schedule(ctl, "p", "report", "resume")
        quarantine_restored_work(self.db)
        self.assertEqual(schedule(ctl, "p", "report")["paused_reason"], "restored")
        self.assertFalse(fire_due(self.db, ctl.cfg, ctl.policy, access))

    def test_budget_and_removed_login_are_checked_at_dispatch(self):
        ctl, access, _ = self.member()
        admin = self.control()
        query = {"principal_id": ctl.actor.principal}
        _ = schedule(ctl, "p", "report", daily())
        _ = admin.limits("p", ProjectLimits(daily_events=0))
        _ = self.db.project_schedules.update_one(query, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
        refusal = document(schedule(ctl, "p", "report")["last"])
        self.assertEqual(
            (refusal["status"], refusal["limit"]), ("budget_denied", "daily_events")
        )
        _ = admin.limits("p", ProjectLimits())
        _ = self.db.project_schedules.update_one(query, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
        run = string_field(document(schedule(ctl, "p", "report")["last"]), "run_id")
        removed = Access(tokens={"admin": admin.actor})
        self.assertTrue(plan_next(self.db, ctl.cfg, ctl.policy, removed))
        self.assertEqual(ctl.task("p", run, "status")["status"], "cancelled")
        _ = self.db.project_schedules.update_one(query, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, removed))
        row = schedule(ctl, "p", "report")
        self.assertFalse(row["enabled"])
        self.assertEqual(row["paused_reason"], "access_revoked")

    def test_api_telegram_and_pagination(self):
        ctl, access, token = self.member()
        app = application(self.db, ctl.cfg, ctl.policy, access)
        bot = Bot("fixture", "http://127.0.0.1")
        gateway = Gateway(self.db, ctl.cfg, ctl.policy, access, bot)
        replies: list[str] = []

        def send(_method: str, fields: Document) -> Document:
            replies.append(string_field(fields, "text"))
            return {"message_id": 210}

        with (
            patch.object(bot, "call", side_effect=send),
            TestClient(app, headers={"Authorization": "Bearer " + token}) as client,
        ):
            gateway.message(message(91, 1, "/use p"))
            gateway.message(
                message(91, 2, "/schedule daily morning 09:00 Asia/Shanghai 每日摘要")
            )
            self.assertIn("morning", replies[-1])
            base = "/projects/p/schedules"
            self.assertEqual(
                client.get(base + "/morning").json()["spec"]["task"]["data_class"],
                "public",
            )
            gateway.message(message(91, 3, "/schedule show morning"))
            self.assertIn("每日摘要", replies[-1])
            self.assertEqual(
                client.post(base + "/morning/pause").json()["enabled"], False
            )
            self.assertEqual(
                client.put(
                    base + "/morning", json=daily().model_dump(mode="json")
                ).json()["enabled"],
                False,
            )
            gateway.message(message(91, 4, "/schedule resume morning"))
            self.assertTrue(schedule(ctl, "p", "morning")["enabled"])
            for i in range(12):
                _ = schedule(ctl, "p", f"other-{i:02d}", daily())
            gateway.message(message(91, 5, "/schedules"))
            first, cursor = schedules(ctl, "p")
            self.assertEqual(len(first), 10)
            assert cursor is not None
            self.assertIn("/schedules " + cursor, replies[-1])
            remainder = client.get(base, params={"after": cursor})
            items = TypeAdapter(list[Document]).validate_python(
                load_document(remainder.content)["items"]
            )
            self.assertEqual(len(items), 3)
            self.assertEqual(client.get("/projects/other/schedules").status_code, 403)
            version = schedule(ctl, "p", "morning")["revision"]
            self.assertTrue(client.delete(base + "/morning").json()["deleted"])
            stale = client.put(
                base + "/morning",
                params={"revision": str(version)},
                json=daily().model_dump(mode="json"),
            )
            self.assertEqual(stale.status_code, 409)
            self.assertNotEqual(client.get(base + "/morning").status_code, 200)

    def test_console_member_can_manage_daily_task(self):
        ctl, access, token = self.member()
        package = Package.read(b"---\nname: current-events\ndescription: Check sources\n---\nResearch.", archive=False)
        _ = ctl.install_skill("p", package)
        with (
            serve(application(self.db, ctl.cfg, ctl.policy, access)) as url,
            sync_playwright() as pw,
        ):
            browser = pw.chromium.launch(executable_path=str(chrome_executable()))
            try:
                page = browser.new_page()
                _ = page.goto(url)
                page.get_by_label("访问令牌").fill(token)
                page.get_by_role("button", name="登录", exact=True).click()
                page.get_by_role("button", name="定时任务", exact=True).click()
                page.get_by_label("共享主题计划").check()
                page.get_by_label("每周先由成员选题").check()
                _ = page.get_by_label("选题前调研技能").select_option("current-events/" + package.checksum())
                expect(page.get_by_label("回溯天数")).to_have_value("7")
                page.get_by_label("调研目标事件数").fill("6")
                page.get_by_label("共享主题计划").uncheck()
                expect(page.get_by_label("回溯天数")).to_have_count(0)
                page.get_by_label("计划名称").fill("morning-report")
                page.get_by_label("时区").fill("Asia/Shanghai")
                page.get_by_label("任务说明").fill("本日变更摘要")
                page.get_by_role("button", name="创建", exact=True).click()
                row = page.get_by_role("listitem").filter(has_text="morning-report")
                expect(row).to_contain_text("下次提交")
                row.get_by_role("button", name="暂停").click()
                expect(row).to_contain_text("已暂停")
                row.get_by_role("button", name="编辑").click()
                page.get_by_label("提交时间").fill("16:00")
                for day in ("周一", "周三", "周四", "周六", "周日"):
                    page.get_by_role("checkbox", name=day).uncheck()
                page.get_by_role("button", name="保存", exact=True).click()
                expect(row).to_contain_text("16:00")
                expect(row).to_contain_text("周二、周五")
                row.get_by_role("button", name="恢复").click()
                expect(row).to_contain_text("下次提交")
                _ = self.db.project_schedules.update_one(
                    {"principal_id": ctl.actor.principal, "name": "morning-report"},
                    {"$set": {"spec.timezone": "Retired/Example", "next_at": 1}},
                )
                self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
                expect(row).to_contain_text("配置已失效", timeout=15000)
                row.get_by_role("button", name="编辑").click()
                page.get_by_label("时区").fill("UTC")
                page.get_by_role("button", name="保存", exact=True).click()
                expect(row).to_contain_text("UTC")
                row.get_by_role("button", name="恢复").click()
                expect(row).to_contain_text("下次提交")
            finally:
                browser.close()


class ScheduledWorkerTests(CollaborationFixture):
    def test_due_plan_reaches_worker_and_verified_result(self):
        policy = self.policy()
        _ = self.setup_team(policy, "probe")
        policy_file = self.root / "scheduled-policy.json"
        _ = policy_file.write_text(policy.model_dump_json())
        cfg = self.cfg.model_copy(update={"team_policy": policy_file})
        actor = Identity(principal=cfg.principal_id, projects=frozenset({"p"}))
        access = Access(tokens={}, telegram={"91": actor})
        ctl = Control(self.db, cfg, policy, actor)
        task = TeamRequest(
            objective="Summarize the supplied evidence",
            mode="single",
            single_role="researcher",
        )
        _ = schedule(
            ctl,
            "p",
            "briefing",
            DailySchedule(local_time="09:00", timezone="UTC", task=task),
        )
        _ = self.db.project_schedules.update_one(
            {"principal_id": actor.principal}, {"$set": {"next_at": 1}}
        )
        self.assertTrue(fire_due(self.db, cfg, policy, access))
        run = string_field(document(schedule(ctl, "p", "briefing")["last"]), "run_id")
        self.assertTrue(plan_next(self.db, cfg, policy, access))
        self.assertEqual(
            execute(self.db, cfg, Arguments(action="work", project="p", once=True)),
            {"run_id": run, "status": "completed"},
        )
        result = ctl.task("p", run, "result")
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["worker_results"])
