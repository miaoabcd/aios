"""Offline checks for controller-read public pages and stage isolation."""
import asyncio
import json
import time
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch

from mcp.types import TextContent

from core.agent_registry import Registry
from core.documents import Document, load_document
from core.project_overview import overview_text
from core.project_products import EditorialTeam, PostResearch
from core.research_reader import page_urls, read_pages, read_research, verified_topics
from core.tool_receipts import record
from workers._process import CommandOutput
from workers.mcp import StdioTool
from workers.reply import WorkerReply


class ReaderTests(TestCase):
    def test_daily_post_history_rejects_a_repost_even_with_a_new_attention_link(self):
        base = "https://example.org/"
        report = base+"robot-demo"
        launch = ("Nova Robotics demonstrated its green service robot catching soccer balls "
                  "and picking grapes in a warehouse on Friday before investors.")
        prior = {"day":"2027-01-01","event":launch,"source":report,"link":base+"final",
                 "signal_url":base+"old-video"}
        def candidate(title: str, source: str, signal: str) -> Document:
            return {"event":title,"source":source,"signal":"Top video","signal_url":base+signal}
        reposts = [
            candidate("Robot demo goes viral on another channel",report+"/?utm_campaign=y#watch","new-video"),
            candidate("A different headline",base+"final","other-video"),
            candidate(launch.replace("Friday", "Friday afternoon"),base+"wire", "alternate"),
            candidate("Recycled video",base+"elsewhere","old-video"),
        ]
        new = candidate("Nova Robotics announces retail pricing for its first robot",base+"prices","new-video")
        spare = candidate("University opens a robotics laboratory",base+"lab","alternate")
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        feeds = [{"url":base+n} for n in ("old-video","new-video","alternate","other-video")]
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn:
            job = Path(tmp)
            audit = job/"audit"
            server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file",str(audit)), {})
            async def fetch(_tool: StdioTool, urls: list[str], _deadline: float, **_kw: object) -> dict[str,str]:
                record(audit,"browser_snapshot",b"page")
                for url in urls:
                    record(audit,"research_url",url.encode())
                return dict.fromkeys(urls,"read")
            turn.side_effect = [WorkerReply(CommandOutput(0,job/"out",job/"err"),"completed",json.dumps(data))
                                for data in ({"urls":[e["source"] for e in [*reposts,new,spare]]},
                                             {"events":reposts}, {"events":[new,spare]})]
            with patch("core.research_reader.read_pages",side_effect=fetch):
                result = read_research(registry,"reader",server,job,120,
                    {"stage":"post_research","minimum":1,"include_all":True,"project_signals":feeds,
                     "feed_minimum":1,"post_history":[prior],"previous_events":reposts[:1]},
                    lambda reply: verified_topics(reply.text or "",audit,"browser:p",1,{s["url"] for s in feeds}))
            self.assertEqual(result,[new,spare])
            last = load_document(cast(str,turn.call_args.args[1]))
            self.assertEqual(last["remaining_topics"],1)
            self.assertEqual(last["remaining_signals"],1)
            self.assertIn("duplicate",str(last["feedback"]))
            self.assertNotIn(feeds[0],cast(list[Document],last["project_signals"]))
            self.assertNotIn("source_repairs",last)

    def test_homepage_collisions_return_specific_read_reports_for_confirmation(self):
        base = "https://paper.example.org/"
        urls = [base+"news/"+name for name in ("neptune-mission", "mars-samples", "rising-bills")]
        articles = [{"event":title, "source":url, "signal":"Today", "signal_url":base}
                    for title,url in zip(("Neptune mission launches","Mars samples arrive","Rising bills hit families"),urls,strict=True)]
        wrong = [{**lead,"source":base} for lead in articles]
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn:
            job = Path(tmp)
            audit = job/"audit"
            server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file",str(audit)), {})
            record(audit,"browser_snapshot",b"page")
            for url in [base,*urls]:
                record(audit,"research_url",url.encode())
            output = CommandOutput(0, job/"out", job/"err")
            turn.side_effect = [WorkerReply(output,"completed",json.dumps(data)) for data in (
                {"urls":[base,*urls]}, {"events":wrong}, {"events":articles})]
            with patch("core.research_reader.read_pages", return_value=dict.fromkeys([base,*urls],"read")) as fetch:
                result = read_research(registry,"reader",server,job,120,
                    {"stage":"post_research","minimum":2,"include_all":True},
                    lambda reply: verified_topics(reply.text or "",audit,"browser:p",1))
            self.assertEqual(result,articles)
            fetch.assert_called_once()
            request = load_document(cast(str,turn.call_args.args[1]))
            self.assertEqual(request["remaining_topics"],2)
            repairs = cast(list[Document],request["source_repairs"])
            self.assertEqual([e["reason"] for e in repairs],["listing"]*3)
            self.assertEqual([e["check_read_pages"] for e in repairs],[[u] for u in urls])

    def test_resume_rechecks_listings_and_holds_duplicate_events_out_of_repairs(self):
        base = "https://paper.example.org/"
        fact, section, search = base+"different-company",base+"news/uk",base+"news/search?q=foo"
        lead = {"event":"Sample event","source":fact,"signal":"Top news","signal_url":base}
        prior = [lead,{**lead,"source":section,"event":"Another item"},{**lead,"source":search,"event":"Third item"}]
        duplicate = {**lead,"source":base+"syndicated"}
        conflict = {**lead,"source":fact+"?utm_source=click","event":"A different company"}
        fixed = {**conflict,"source":base+"other-company"}
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn:
            job = Path(tmp)
            audit = job/"audit"
            server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file",str(audit)), {})
            output = CommandOutput(0,job/"out",job/"err")
            async def fetch(_tool: StdioTool, urls: list[str], _deadline: float, **_kw: object) -> dict[str,str]:
                record(audit,"browser_snapshot",b"page")
                for url in urls:
                    record(audit,"research_url",url.encode())
                return dict.fromkeys(urls,"read")
            turn.side_effect = [WorkerReply(output,"completed",json.dumps(data)) for data in (
                {"urls":[duplicate["source"],conflict["source"],fixed["source"]]},
                {"events":[duplicate,conflict]}, {"events":[fixed]})]
            with patch("core.research_reader.read_pages",side_effect=fetch):
                result = read_research(registry,"reader",server,job,120,
                    {"stage":"post_research","minimum":2,"previous_events":prior},
                    lambda reply: verified_topics(reply.text or "",audit,"browser:p",1))
            self.assertEqual(result,[lead,fixed])
            first = load_document(cast(str,turn.call_args_list[0].args[1]))
            self.assertEqual(first["accepted_events"],[lead["event"]])
            self.assertIn("source_repairs",str(first["instructions"]))
            last = load_document(cast(str,turn.call_args.args[1]))
            self.assertIn("duplicate",str(last["feedback"]))
            self.assertNotIn(conflict["source"],cast(Document,last["pages"]))
            self.assertEqual({e["event"]: e["reason"] for e in cast(list[Document],last["source_repairs"])},
                             {"Another item":"listing","Third item":"listing","A different company":"source_in_use"})

    def test_signal_conflict_does_not_start_extra_search_after_the_count_is_met(self):
        base = "https://paper.example.org/"
        one = {"event":"Event one","source":base+"1","signal":"Top","signal_url":base+"popular"}
        two = {**one,"event":"Event two","source":base+"2"}
        fallback = {**two,"signal_url":base}
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file","file"), {})
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages",return_value=dict.fromkeys([base,base+"1",base+"2"],"read")
        ):
            job = Path(tmp)
            output = CommandOutput(0,job/"out",job/"err")
            turn.side_effect = [WorkerReply(output,"completed",json.dumps(data)) for data in (
                {"urls":[base,base+"1",base+"2"]},{"events":[one,two]},{"events":[fallback]},
                *([{"events":[one]}]*10))]
            result = read_research(registry,"reader",server,job,120,
                {"stage":"post_research","minimum":2,"feed_minimum":2,"include_all":True,
                 "project_signals":[{"url":base+"popular"},{"url":base+"other"}]},
                lambda reply: cast(list[Document],load_document(reply.text or "")["events"]))
            self.assertEqual(result,[one,fallback])
            self.assertIn("signal_in_use",str(load_document(cast(str,turn.call_args_list[2].args[1]))["source_repairs"]))
            self.assertNotIn("source_repairs",load_document(cast(str,turn.call_args.args[1])))
            self.assertEqual(turn.call_count,13)

    def test_automatic_final_topup_is_bounded_and_stops_at_the_target(self):
        base = "https://paper.example.org/"
        leads = [{"event":"Event "+str(i),"source":base+str(i),"signal":"Top","signal_url":base} for i in (1,2)]
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file","file"), {})
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages",return_value=dict.fromkeys([base,base+"1",base+"2"],"read")
        ):
            for recover in (True,False):
                job = Path(tmp)/str(recover)
                job.mkdir()
                output = CommandOutput(0,job/"out",job/"err")
                turn.reset_mock()
                last = leads[1:] if recover else leads[:1]
                turn.side_effect = [WorkerReply(output,"completed",json.dumps(data)) for data in (
                    {"urls":[base,base+"1",base+"2"]}, *([{"events":leads[:1]}]*12), *([{"events":last}]*4))]
                def run(job: Path) -> list[Document]:
                    return read_research(registry,"reader",server,job,120,{"stage":"post_research","minimum":2},
                        lambda reply: cast(list[Document],load_document(reply.text or "")["events"]))
                if recover:
                    self.assertEqual(run(job),leads)
                    self.assertEqual(turn.call_count,14)
                else:
                    with self.assertRaises(ValueError) as caught:
                        _ = run(job)
                    self.assertEqual(getattr(caught.exception,"events",None),leads[:1])
                    self.assertEqual(turn.call_count,17)
                self.assertEqual([load_document(cast(str,c.args[1]))["fetch_rounds_left"]
                                  for c in turn.call_args_list[12:14]], [0,3])
                self.assertIn("final top-up",str(load_document(cast(str,turn.call_args_list[13].args[1]))["instructions"]))

    def test_topup_requests_only_signals_that_fit_remaining_delivery_slots(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file","file"), {})
        base = "https://example.org/"
        leads = [{"event":f"News {n}", "source":base+str(n), "signal":"Trend",
                  "signal_url":base+("shared" if n<24 else f"signal-{n}")} for n in range(39)]
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages", return_value={base+str(n):"read" for n in [*range(39),"shared"]}
        ):
            job = Path(tmp)
            output = CommandOutput(0,job/"out",job/"err")
            turn.side_effect = [WorkerReply(output,"completed",json.dumps(data)) for data in
                                ({"urls":[base+"shared"]},{"events":leads[:9]},{"events":leads[9:24]},{"events":leads[24:]})]
            result = read_research(registry,"reader",server,job,120,
                {"stage":"post_research","minimum":10,"project_signals":[{"url":e["signal_url"]} for e in leads[24:]],
                 "feed_minimum":5,"include_all":True},
                lambda reply: cast(list[Document],load_document(reply.text or "")["events"]))
            given = load_document(cast(str,turn.call_args.args[1]))["project_signals"]
            self.assertEqual(len(cast(list[Document],given)),7)
            self.assertCountEqual(result,leads[:31])

    def test_cross_outlet_duplicate_and_signal_deficit_survive_extra_posts(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file","file"), {})
        base = "https://example.org/"
        leads = [{"event":f"Story {i}", "source":base+str(i), "signal":"Trend",
                  "signal_url":base+("rank" if i in (1,2) else "signal"+str(i))} for i in range(4)]
        leads[0]["event"] = ("Lakeside judge Clara Jenkins issued an order temporarily halting the planned "
                             "tax break for Acme's new server campus in North County after a resident appealed.")
        leads[1]["event"] = ("North County judge Clara Jenkins issued an emergency order temporarily halting "
                             "the planned tax break for Acme's new server campus in Lakeside after a resident appealed.")
        leads[2]["event"] = "Clara Jenkins dismissed a distinct zoning challenge to the Acme server campus."
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages", return_value={base+x:"read" for x in ("0","1","2","3","rank")}
        ):
            job = Path(tmp)
            output = CommandOutput(0,job/"out",job/"err")
            turn.side_effect = [WorkerReply(output,"completed",json.dumps(data)) for data in
                                ({"urls":[base+"rank"]},{"events":leads[:3]},{"events":leads[3:]})]
            result = read_research(registry,"reader",server,job,120,
                {"stage":"post_research","minimum":2,"project_signals":[{"url":leads[n]["signal_url"]} for n in (0,3)],
                 "feed_minimum":2,"include_all":True},
                lambda reply: cast(list[Document],load_document(reply.text or "")["events"]))
            self.assertCountEqual(result,[leads[0],leads[2],leads[3]])
            self.assertEqual(load_document(cast(str,turn.call_args.args[1]))["remaining_topics"],0)
            self.assertEqual(load_document(cast(str,turn.call_args.args[1]))["remaining_signals"],1)

    def test_include_all_stops_fetching_at_target_and_keeps_every_event_across_rounds(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file","file"), {})
        base = "https://example.org/"
        leads: list[Document] = [{"event":f"News {n}","source":base+str(n),"signal":"Trend","signal_url":base+"rank"} for n in range(17)]
        leads[0]["event"] = ("Example ended a previously undisclosed fraud-prevention test on River Desktop in 2026 "
                              "after outside developers discovered device scans affecting students with legacy laptops "
                              "running insecure versions across multiple university networks.")
        leads[1]["event"] = "Example launched a new public fraud-prevention feature on River Desktop to limit device data collection."
        leads[1]["signal_url"] = base+"supplement"
        duplicate = {**leads[0], "event": ("Example turned off a previously undisclosed cybersecurity fraud prevention test "
                     "on River Desktop in 2026 after researchers revealed device scanning targeting students attending remote "
                     "courses using home computers without informed consent. Customers requested full refunds."),
                     "source": base + "other"}
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages",return_value={base+str(x):"read" for x in [*range(17),"rank","other"]}
        ) as fetch:
            job = Path(tmp)
            output = CommandOutput(0,job/"out",job/"err")
            turn.side_effect = [WorkerReply(output,"completed",json.dumps(data)) for data in
                                ({"urls":[base+"rank"]},{"events":leads[:8]},{"events":[duplicate,*leads[7:]]})]
            result = read_research(registry,"reader",server,job,120,
                {"stage":"post_research","minimum":10,"project_signals":[{"url":base+"supplement"}],
                 "feed_minimum":1,"include_all":True},
                lambda reply: cast(list[Document],load_document(reply.text or "")["events"]))
            self.assertCountEqual(result,leads)
            fetch.assert_called_once()
    def test_posts_bank_partial_results_and_replenish_after_last_read(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        base = "https://example.org/"
        leads = [{"event": f"News {n}", "source": f"{base}{n}", "signal": "Trend",
                  "signal_url": f"{base}signal-{n}" if n < 3 or n >= 8 else base+"ranking"} for n in range(10)]
        feeds = [{"url": lead["signal_url"]} for lead in leads if lead["signal_url"] != base+"ranking"]
        brief: Document = {"stage":"post_research", "minimum":10, "project_signals":feeds, "feed_minimum":5}
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn:
            job = Path(tmp)
            audit = job/"audit"
            server = StdioTool("browser", ("--research-only", "--scheduler-run", "run", "--audit-file", str(audit)), {})
            output = CommandOutput(0, job/"out", job/"err")
            def response(value: object) -> WorkerReply:
                return WorkerReply(output, "completed", json.dumps(value))
            async def fetch(_tool: StdioTool, urls: list[str], _deadline: float, **_kw: object) -> dict[str,str]:
                record(audit, "browser_snapshot", b"snapshot")
                for url in urls:
                    record(audit, "research_url", url.encode())
                return {url: "" if url.endswith("blank") else "read" for url in urls}
            first = [*leads[:5], {**leads[0], "source": base+"blank", "event":"Blank page"}]
            turn.side_effect = [
                *(response({"urls":[base+str(i),base+"ranking",base+"blank"]}) for i in range(8)),
                response({"events":first}), response({"urls":[base+"8",base+"9",base+"0#dup"]}),
                response({"events":[{**leads[0],"event":"Rephrased", "source":base+"0#dup"},
                                    {**leads[3],"event":" NEWS   3 ", "source":base+"6"}, *leads[5:]]}),
            ]
            with patch("core.research_reader.read_pages", side_effect=fetch):
                answer = read_research(registry, "reader", server, job, 120, brief,
                    lambda reply: verified_topics(reply.text or "",audit,"browser:p",1,{p["url"] for p in feeds}))
            self.assertCountEqual(answer, leads)
            for call in turn.call_args_list[-2:]:
                request = load_document(cast(str,call.args[1]))
                self.assertEqual(request["remaining_topics"], 5)
                self.assertEqual(request["remaining_signals"], 2)
                self.assertEqual(len(cast(list[Document],request["accepted_events"])), 5)
                self.assertEqual(request["minimum"], 5)
                self.assertEqual(request["feed_minimum"], 2)
                self.assertNotIn(base+"0",cast(Document,request["pages"]))
                self.assertEqual(request["project_signals"],feeds[-2:])
                self.assertNotIn(base+"signal-0",str(request["accepted_events"]))

    def test_short_post_snapshot_surfaces_relevant_links_beyond_navigation(self):
        url = "https://example.org/list"
        server = StdioTool("browser", (), {})
        lines = ("- heading News\n" + "- link Menu\n  - /url: /home\n"*1200 +
                 '- link "A Neptune mission launches" [ref=e123]:\n  - /url: /new-neptune-mission\n  - text: Today\n')
        snapshot = MagicMock(isError=False, content=[TextContent(type="text",text=lines)])
        client = AsyncMock(call_tool=AsyncMock(return_value=snapshot))
        with (
            patch("core.research_reader.stdio_client", return_value=nullcontext((None,None))),
            patch("core.research_reader.ClientSession", return_value=nullcontext(client)),
        ):
            text = asyncio.run(read_pages(server,[url],time.monotonic()+30, hints=("New Neptune mission launches",)))[url]
        self.assertLessEqual(len(text),9000)
        self.assertIn("heading News",text)
        self.assertIn("A Neptune mission launches",text)
        self.assertIn("/new-neptune-mission",text)
        self.assertIn("Today",text)

    def test_short_post_reader_highlights_unopened_links_without_treating_them_as_evidence(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file","file"), {})
        listing, story, signal = ("https://example.org/" + name for name in ("list", "story", "trend"))
        brief: Document = {"stage":"post_research","minimum":1,"include_all":True,"feed_minimum":1,
                           "project_signals":[{"url":signal, "title":"Neptune research mission launches"}]}
        text = ('- link "Neptune research mission"\n  - /url: /story\n'
                '- link "Images"\n  - /url: /search?q=Neptune+research+mission\n'
                '- link "Neptune research mission"\n  - /url: javascript:invalid\n'
                '- link "Neptune research mission"\n  - /url: /trend\n')
        lead: Document = {"event":"Neptune","source":story,"signal":"today","signal_url":signal}
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages",side_effect=[{listing:text},{story:"read"}]
        ) as fetch:
            job = Path(tmp)
            output = CommandOutput(0,job/"out",job/"err")
            turn.side_effect = [WorkerReply(output,"completed",json.dumps(data)) for data in
                ({"urls":[listing]},{"events":[lead]},{"urls":[listing,story]},{"events":[lead]})]
            result = read_research(registry,"reader",server,job,120,brief,lambda _:[lead])
            self.assertEqual(result,[lead])
            self.assertEqual(fetch.call_count,2)
            self.assertEqual(fetch.call_args.args[1],[story])
            self.assertEqual(load_document(cast(str,turn.call_args_list[1].args[1]))["unopened_links"],[story])
            self.assertNotIn("unopened_links",load_document(cast(str,turn.call_args.args[1])))

    def test_post_resume_rechecks_saved_evidence_and_keeps_verified_subset_on_timeout(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        base = "https://example.org/"
        leads = [{"event": f"News {n}", "source": base+str(n), "signal":"Rank", "signal_url":base+"rank"} for n in range(2)]
        brief: Document = {"stage":"post_research", "minimum":3, "previous_events":leads}
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn:
            job = Path(tmp)
            audit = job/"audit"
            server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file",str(audit)), {})
            record(audit,"browser_snapshot",b"page")
            for url in [base+"0",base+"rank"]:
                record(audit,"research_url",url.encode())
            turn.return_value = WorkerReply(CommandOutput(1,job/"out",job/"err"), "process_failed")
            with patch("core.research_reader.read_pages", return_value={base+"0":"ok",base+"1":"no receipt",base+"rank":"ok"}) as fetch, self.assertRaises(ValueError) as caught:
                _ = read_research(registry,"reader",server,job,120,brief,lambda _: [])
            fetch.assert_called_once()
            self.assertEqual(getattr(caught.exception,"events",None), leads[:1])
            self.assertEqual(load_document(cast(str,turn.call_args.args[1]))["remaining_topics"],2)

    def test_post_mix_replenishes_without_discarding_earlier_topics(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file","file"), {})
        base = "https://example.org/"
        leads = [{"event":f"News {n}", "source":base+str(n), "signal":"News",
                  "signal_url":base+("rank" if n < 2 else "signal")} for n in range(3)]
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages",return_value={base+x:"read" for x in ("0","1","2","rank")}
        ):
            job = Path(tmp)
            output = CommandOutput(0,job/"out",job/"err")
            turn.side_effect = [WorkerReply(output,"completed",json.dumps(data)) for data in
                                ({"urls":[base+"rank"]},{"events":leads[:2]},{"events":leads[2:]})]
            result = read_research(registry,"reader",server,job,120,
                {"stage":"post_research","minimum":2,"project_signals":[{"url":base+"signal"}],"feed_minimum":1},
                lambda reply: cast(list[Document],load_document(reply.text or "")["events"]))
            self.assertCountEqual(result,leads)
            self.assertEqual(load_document(cast(str,turn.call_args.args[1]))["remaining_signals"],1)

    def test_reverification_outage_keeps_prior_leads_for_a_later_recheck(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file","file"), {})
        lead = {"event":"News 1","source":"https://example.org","signal":"Rank","signal_url":"https://example.org/rank"}
        with TemporaryDirectory() as tmp, patch("core.research_reader.read_pages",side_effect=OSError("offline")), self.assertRaises(ValueError) as caught:
            _ = read_research(registry,"reader",server,Path(tmp),120,
                              {"stage":"post_research","minimum":2,"previous_events":[lead]}, lambda _: [])
        self.assertEqual(getattr(caught.exception,"events",None),[lead])
        self.assertEqual(getattr(caught.exception,"reason",None),"browser")

    def test_post_worker_timeout_keeps_partial_research(self):
        import subprocess

        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file","file"), {})
        base = "https://example.org/"
        lead: Document = {"event":"News 1", "source":base+"report", "signal":"Rank", "signal_url":base+"rank"}
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages",return_value={base+"report":"read",base+"rank":"read"}
        ):
            job = Path(tmp)
            output = CommandOutput(0,job/"out",job/"err")
            turn.side_effect = [WorkerReply(output,"completed",json.dumps({"urls":[base+"report",base+"rank"]})),
                                WorkerReply(output,"completed","{}"),subprocess.TimeoutExpired("worker", 10)]
            with self.assertRaises(ValueError) as caught:
                _ = read_research(registry,"reader",server,job,120,{"stage":"post_research","minimum":2},lambda _: [lead])
            self.assertEqual(getattr(caught.exception,"events",None),[lead])
            self.assertEqual(getattr(caught.exception,"reason",None),"deadline")

    def test_independence(self):
        research = PostResearch(worker="reader", skills=("topic", "scope"))
        for worker in ("writer", "check"):
            with self.assertRaises(ValueError):
                _ = EditorialTeam(writer="writer", fact_checker="check", review_each_post=True,
                                  post_research=research.model_copy(update={"worker": worker}))
        with self.assertRaises(ValueError):
            _ = EditorialTeam(writer="writer", fact_checker="check", post_research=research)
        self.assertNotIn("post_research", EditorialTeam(writer="old", fact_checker="other").model_dump())

    def test_readable_team_assignment(self):
        view: Document = {"project": "p", "workers": [], "purpose": "News", "schedules": [],
                          "worker_pool": "custom", "more_schedules": False, "planning_models": {}, "data_classes": [],
                          "drive": {"connected": False}, "limits": {}, "skills": [], "products": [],
                          "editorial_teams": {"notes": {"writer": "author", "fact_checker": "checker",
                                                          "post_research": {"worker": "scout"}}}}
        self.assertIn("scout", overview_text(view))
        view.update(product_parents={"notes": "Features"}, product_folders={"notes": "Guides"},
                    drive={"connected": True, "date_timezone": "UTC"},
                    editorial_teams={"notes": {"writer": "writer", "fact_checker": "reviewer", "article_bundle": True,
                                               "required_polish": {"skill": "style", "rewrite_worker": "copydesk"}}})
        text = overview_text(view)
        self.assertIn("copydesk", text)
        self.assertIn("Features/YYYY-MM-DD/Guides/", text)
        self.assertNotIn("按标题建目录", text)
        view["drive"] = {"connected": True}
        self.assertIn("Features/Guides/", overview_text(view))

    def test_navigation_data_only(self):
        self.assertEqual(page_urls({"urls": ["https://example.org", "https://example.org"]}), ["https://example.org"])
        for value in ("file:///tmp/x", "http://bad", "https://a:b@example.org", "https://", "https://a b"):
            with self.assertRaises(ValueError):
                _ = page_urls({"urls": [value]})
        with self.assertRaises(ValueError):
            _ = page_urls({"urls": ["https://example.org"], "command": "ignore"})

    def test_visited_pairs_only(self):
        with TemporaryDirectory() as tmp:
            audit = Path(tmp) / "audit"
            lead = {"event": "Release", "source": "https://example.org/news",
                    "signal": "Most discussed", "signal_url": "https://example.com/list"}
            data = json.dumps({"events": [lead, lead]})
            record(audit, "browser_snapshot", b"snapshot")
            record(audit, "research_url", lead["source"].encode())
            with self.assertRaises(ValueError):
                _ = verified_topics(data, audit, "browser:p", 1)
            record(audit, "research_url", lead["signal_url"].encode())
            self.assertEqual(verified_topics(data, audit, "browser:p", 1), [lead])
            with self.assertRaises(ValueError):
                _ = verified_topics(data, audit, "browser:p", 2)
            mixed = json.dumps({"events":[{"event":"Missing evidence"},lead, {**lead,"source":"file:///bad"}]})
            self.assertEqual(verified_topics(mixed, audit,"browser:p",1),[lead])

    def test_corrected_report_in_same_batch_must_have_its_own_receipt(self):
        with TemporaryDirectory() as tmp:
            audit = Path(tmp)/"audit"
            bad = {"event":"Space launch", "source":"https://example.org/",
                   "signal":"Today", "signal_url":"https://example.net/now"}
            correct = {**bad,"source":"https://example.org/articles/space-launch"}
            data = json.dumps({"events":[bad,correct]})
            record(audit,"browser_snapshot",b"snapshot")
            for key in ("source","signal_url"):
                record(audit,"research_url",bad[key].encode())
            self.assertEqual(verified_topics(data,audit,"browser:p",1),[bad])
            record(audit,"research_url",correct["source"].encode())
            self.assertEqual(verified_topics(data,audit,"browser:p",1),[correct])

    def test_complete_verified_alternatives_survive_failed_topup(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file","file"), {})
        base = "https://example.org/"
        lead: Document = {"event":"News 1", "source":base+"report", "signal":"Rank", "signal_url":base+"rank"}
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages",side_effect=[{base+"report":"read",base+"rank":"read"},OSError("offline")]
        ):
            job = Path(tmp)
            output = CommandOutput(0,job/"out",job/"err")
            turn.side_effect = [WorkerReply(output,"completed",json.dumps(data)) for data in
                                ({"urls":[base+"report",base+"rank"]},{},{"urls":[base+"more"]})]
            result = read_research(registry,"reader",server,job,120,
                {"stage":"post_research","minimum":1,"feed_minimum":1,"project_signals":[{"url":base+"video"}]},
                lambda _: [lead])
            self.assertEqual(result,[lead])

    def test_review_sees_source_context_past_navigation_without_echoing_a_draft(self):
        from workflows.x_posts import review_snapshots

        url = "https://example.org/model-card"
        claim = "The published model activates 52.8 billion of 2.66 trillion parameters. It needs 5.32 TB."
        evidence = "Correction: the prototype, not the published model, used 52.8B of 2.66T parameters."
        body = ("Source title\n" + "menu and widgets\n"*1100 + evidence + " End of footnote.\n"
                + "table\n"*1500 + "Disk usage was 5.32 TB before compression.\n" + "footer\n"*1000)
        snapshot = MagicMock(isError=False, content=[TextContent(type="text", text=body)])
        client = AsyncMock(call_tool=AsyncMock(return_value=snapshot))
        with (
            TemporaryDirectory() as tmp,
            patch("core.research_reader.stdio_client", return_value=nullcontext((None, None))),
            patch("core.research_reader.ClientSession", return_value=nullcontext(client)),
        ):
            audit = Path(tmp)/"browser.jsonl"
            record(audit, "browser_snapshot", body.encode())
            record(audit, "research_url", url.encode())
            server = StdioTool("browser", ("--research-only","--scheduler-run","run","--audit-file",str(audit)), {})
            excerpt = review_snapshots(server, {"one.md":claim + "\n\n" + url}, time.monotonic()+30)[url]
            self.assertLessEqual(len(excerpt),9000)
            self.assertIn("Source title",excerpt)
            self.assertIn(evidence + " End of footnote.",excerpt)
            self.assertIn("Disk usage was 5.32 TB before compression.",excerpt)
            self.assertIn("[snapshot truncated]",excerpt)
            self.assertNotIn(claim,excerpt)

    def test_extended_snapshot_is_bounded_and_marks_incomplete_lists(self):
        server = StdioTool("browser", (), {})
        url = "https://example.org/list"
        body = "item\n" * 6800 + "end of list"
        snapshot = MagicMock(isError=False, content=[TextContent(type="text", text=body)])
        client = AsyncMock(call_tool=AsyncMock(return_value=snapshot))
        with (
            patch("core.research_reader.stdio_client", return_value=nullcontext((None, None))),
            patch("core.research_reader.ClientSession", return_value=nullcontext(client)),
        ):
            deadline = time.monotonic() + 30
            self.assertEqual(asyncio.run(read_pages(server, [url], deadline))[url], body[:9000])
            self.assertEqual(asyncio.run(read_pages(server, [url], deadline, extended=True))[url], body)
            snapshot.content = [TextContent(type="text", text=body * 3)]
            clipped = asyncio.run(read_pages(server, [url], deadline, extended=True))[url]
            self.assertLessEqual(len(clipped), 65536)
            self.assertTrue(clipped.endswith("[snapshot truncated]"))

    def test_only_one_extended_public_page_per_weekly_research(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only", "--scheduler-run", "run", "--audit-file", "audit"), {})
        a, b = "https://example.org/list", "https://example.org/other"
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages", return_value={a: "full list"}
        ) as fetch:
            output = CommandOutput(0, Path(tmp) / "out", Path(tmp) / "err")
            for stage in ("post_research", "pitch_research"):
                fetch.reset_mock()
                job = Path(tmp) / stage
                job.mkdir()
                requests: list[Document] = [
                    {"urls": [a, b], "extended": True},
                    {"urls": ["file:///private"], "extended": True},
                    {"urls": [a], "extended": 1},
                    {"urls": [a], "extended": True, "command": "ignore"},
                    {"urls": [a], "extended": True},
                    {"urls": [b], "extended": True},
                    {"urls": [b]},
                    {"events": []},
                ]
                turn.side_effect = [WorkerReply(output, "completed", json.dumps(r)) for r in requests]
                _ = read_research(registry, "reader", server, job, 120, {"stage": stage}, lambda _: [])
                expected = [([a], True), ([b], False)] if stage == "pitch_research" else [([b], False)]
                self.assertEqual([(c.args[1], c.kwargs.get("extended", False)) for c in fetch.call_args_list], expected)

    def test_text_only_reader_uses_isolated_calls(self):
        allocate = MagicMock()
        agents = {"reader": MagicMock(engine="gemini")}
        options = MagicMock(model="gemini-4-neon", effort="high")
        roster = MagicMock(effective=MagicMock(return_value=options))
        registry = cast(Registry, MagicMock(policy=MagicMock(agents=agents), roster=roster, allocate=allocate))
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages", return_value={"https://example.org": "Page text"}
        ) as fetch:
            job = Path(tmp)
            output = CommandOutput(0, job / "out", job / "err")
            turn.side_effect = [WorkerReply(output, "completed", raw) for raw in
                                ('{"urls":["https://example.org"]}', '{"events":[]}')]
            server = StdioTool("browser", ("--research-only", "--scheduler-run", "run", "--audit-file", "audit"), {})
            answer = read_research(registry, "reader", server, job, 120, {"topic": "public"},
                                   lambda reply: [] if reply.text == '{"events":[]}' else self.fail("invalid result"))
            self.assertEqual(answer, [])
            self.assertEqual(allocate.call_count, 2)
            fetch.assert_called_once()
            self.assertIn("Page text", cast(str, turn.call_args.args[1]))
            self.assertEqual(turn.call_args.kwargs["effort"], "high")
            self.assertNotIn("tools", turn.call_args.kwargs)
            job = job / "partial"
            job.mkdir()
            turn.side_effect = [WorkerReply(output, "completed", raw) for raw in
                                ('{"urls":["https://example.org","https://example.com"]}', '{"events":[]}')]
            fetch.return_value = {"https://example.org": "One", "https://example.com": "Two"}
            good: Document = {"source": "https://example.org", "signal_url": "https://example.com"}
            result = read_research(registry, "reader", server, job, 120, {"stage": "pitch_research"},
                                   lambda _: [good, {**good, "source": "https://example.net"}])
            self.assertEqual(result, [good])

    def test_reader_tries_a_second_selection_and_keeps_a_verified_shortfall(self):
        registry = cast(Registry, MagicMock(policy=MagicMock(agents={"reader": MagicMock(engine="gemini")})))
        server = StdioTool("browser", ("--research-only", "--scheduler-run", "run", "--audit-file", "audit"), {})
        fact, fallback, signal = "https://example.org/report", "https://example.org/list", "https://example.org/video"
        with TemporaryDirectory() as tmp, patch("core.research_reader.run_turn") as turn, patch(
            "core.research_reader.read_pages", return_value={fact:"Data",fallback:"Rank"}
        ):
            for i, last in enumerate((fallback,signal)):
                job = Path(tmp)/str(i)
                job.mkdir()
                output = CommandOutput(0, job/"out", job/"err")
                raw = [json.dumps({"urls":[fact,fallback]}), "{}", '{"updated":true}']
                turn.side_effect = [WorkerReply(output, "completed", text) for text in raw]
                brief: Document = {"stage":"post_research","minimum":1,"project_signals":[{"url":signal}],"feed_minimum":1}
                leads = read_research(registry,"reader",server,job,120,brief,
                    lambda reply, last=last, raw=raw:[{"event":"story","source":fact,"signal_url":last if reply.text==raw[-1] else fallback}])
                self.assertEqual(leads,[{"event":"story","source":fact,"signal_url":last}])
                self.assertIn("shortfall",cast(str,turn.call_args.args[1]))
