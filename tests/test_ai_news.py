import copy
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from scripts import ai_news, build, collector

NOW = datetime(2026, 12, 15, 4, 0, tzinfo=collector.UTC)  # Tuesday 09:30 IST
SOURCES = ai_news.load_sources()
NO_OVERRIDES = {"force_flag": [], "force_unflag": []}


def source(source_id):
    return next(item for item in SOURCES if item["id"] == source_id)


def entry(title, url, published=NOW - timedelta(days=1), excerpt="A public summary."):
    return {"title": title, "rawUrl": url, "rawDate": collector.iso(published), "excerpt": excerpt}


def health(item, status="ok"):
    return {"sourceId": item["id"], "sourceName": item["name"], "checkedAt": collector.iso(NOW), "status": status,
            "entries": 0, "added": 0, "rejected": {}, "message": "Synthetic result."}


def results(entries=None, statuses=None):
    entries, statuses = entries or {}, statuses or {}
    return [(entries.get(item["id"], []), health(item, statuses.get(item["id"], "ok"))) for item in SOURCES]


def empty_state():
    return {"schemaVersion": 1, "lastUpdated": None, "items": [], "digests": [],
            "lastRun": {"checkedAt": None, "successCount": 0, "failureCount": 0, "coverage": []}}


def tagged(title, summary=""):
    return ai_news.webiq_impact({"title": title, "summary": summary, "url": "https://example.org/a"}, NO_OVERRIDES)


class SourceAndRubricTests(unittest.TestCase):
    def test_only_approved_sources_can_be_configured(self):
        self.assertEqual({item["originUrl"] for item in SOURCES}, ai_news.APPROVED_SOURCES)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(build.ROOT / "config", root / "config")
            catalog = json.loads((root / "config" / "ai_sources.json").read_text(encoding="utf-8"))
            catalog.append(dict(catalog[0], id="extra", originUrl="https://example.org/"))
            (root / "config" / "ai_sources.json").write_text(json.dumps(catalog), encoding="utf-8")
            with self.assertRaisesRegex(build.BuildError, "approved list"):
                ai_news.load_sources(root)

    def test_webiq_rubric_uses_word_boundaries_and_explains_flags(self):
        flagged = tagged("New web search API for agents", "Grounded answers with citations.")
        self.assertTrue(flagged["flagged"])
        self.assertIn("web search", flagged["matchedKeywords"])
        self.assertTrue(flagged["whyItMatters"])
        for title in ("New research on protein folding", "Background removal for photos", "Coding agent gets faster",
                      "Mind attribution in language models"):
            with self.subTest(title=title):
                self.assertFalse(tagged(title)["flagged"])
        live = tagged("An agent that watches the news", "")
        self.assertTrue(live["flagged"])
        self.assertEqual(live["whyItMatters"], ai_news.WEBIQ_AGENT_WHY)

    def test_manual_overrides_flag_unflag_and_unflag_wins(self):
        overrides = {
            "force_flag": [{"url": "https://example.org/a?utm_source=x", "reason": "Competes with our API."},
                           {"titleContains": "both", "reason": "flag"}],
            "force_unflag": [{"titleContains": "WEB SEARCH", "reason": "Marketing only."},
                             {"titleContains": "both", "reason": "unflag"}],
        }
        item = {"title": "A cooking show", "summary": "", "url": "https://example.org/a"}
        forced = ai_news.webiq_impact(item, overrides)
        self.assertEqual((forced["flagged"], forced["whyItMatters"]), (True, "Competes with our API."))
        unforced = ai_news.webiq_impact(dict(item, title="Web search sale", url="https://example.org/b"), overrides)
        self.assertFalse(unforced["flagged"])
        self.assertIn("Marketing only.", unforced["rationale"])
        self.assertFalse(ai_news.webiq_impact(dict(item, title="both rules", url="https://example.org/c"), overrides)["flagged"])

    def test_eli5_uses_an_analogy_and_source_default(self):
        text = ai_news.eli5(source("freshweights"), "Hush: computer use for agents", "Drives desktop apps.", False)
        self.assertIn("clicking and typing", text)
        self.assertIn('"Hush"', text)
        title_first = ai_news.eli5(source("freshweights"), "Omega: multi-agent teams", "Drawing fresh attention for video.", False)
        self.assertIn("digital helper", title_first)
        podcast = ai_news.eli5(source("no-priors"), "Jensen on the next decade", "A conversation.", False)
        self.assertIn("people who build AI", podcast)
        self.assertIn("transcript", ai_news.eli5(source("no-priors"), "Episode", "Talk.", True))
        paper = ai_news.eli5(source("dair-ai-papers"), "PS-Harness", "Optimizers rely on search algorithms and samples per prompt.", False)
        self.assertIn("scientists", paper)

    def test_summary_drops_a_trailing_partial_sentence(self):
        excerpt = "An open framework for long-running agent teams with durable workflows. Why it ma..."
        self.assertEqual(ai_news.summarize(excerpt), "An open framework for long-running agent teams with durable workflows.")


class YouTubeAdapterTests(unittest.TestCase):
    def test_channel_page_lists_videos_from_both_renderer_shapes(self):
        data = {"contents": [
            {"richItemRenderer": {"content": {"videoRenderer": {"videoId": "abcdefghijk", "title": {"runs": [{"text": "First"}]}}}}},
            {"lockupViewModel": {"contentId": "ABCDEFGHIJK", "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
                                 "metadata": {"lockupMetadataViewModel": {"title": {"content": "Second"}}}}},
            {"lockupViewModel": {"contentId": "PLAYLIST123", "contentType": "LOCKUP_CONTENT_TYPE_PLAYLIST"}},
            {"videoRenderer": {"videoId": "abcdefghijk", "title": {"simpleText": "Duplicate"}}},
        ]}
        page = "<script>var ytInitialData = " + json.dumps(data) + ";</script>"
        self.assertEqual(ai_news.channel_videos(page), [
            {"videoId": "abcdefghijk", "title": "First"}, {"videoId": "ABCDEFGHIJK", "title": "Second"},
        ])
        with self.assertRaises(collector.CollectionError):
            ai_news.channel_videos("<html>Before you continue</html>")

    def test_watch_page_details_and_clean_description(self):
        player = {
            "videoDetails": {"title": "A paper", "shortDescription": (
                "Check out our sponsor: https://sponsor.example\nAgents learn to browse websites.\n"
                "\U0001f4dd The paper is available here:\nAdam Bridges, B Shang, Carlos Galarza, Christian Ahlin, Eric Tyson\n"
                "00:00 Intro\nContact: someone" + "@" + "example.org\nThey book flights on their own.")},
            "microformat": {"playerMicroformatRenderer": {"publishDate": "2026-12-14T08:00:00-08:00"}},
            "captions": {"playerCaptionsTracklistRenderer": {"captionTracks": [
                {"baseUrl": "https://www.youtube.com/api/timedtext?v=abcdefghijk&lang=en", "languageCode": "en"}]}},
        }
        details = ai_news.watch_details("var ytInitialPlayerResponse = " + json.dumps(player) + ";var x = 1;")
        self.assertEqual(details["rawDate"], "2026-12-14T08:00:00-08:00")
        self.assertEqual(len(details["captions"]), 1)
        self.assertEqual(ai_news.clean_description(details["description"]),
                         "Agents learn to browse websites. They book flights on their own.")

    def test_transcript_attempt_respects_robots_and_uses_permitted_captions(self):
        client = collector.PublicClient()
        captions = [{"url": "https://www.youtube.com/api/timedtext?v=abcdefghijk", "language": "en"}]
        with patch.object(client, "request", side_effect=collector.RobotsDenied("Disallowed")):
            self.assertEqual(ai_news.attempt_transcript(client, captions)["status"], "blocked")
        with patch.object(client, "request", return_value=b"<transcript><text>Hello &amp; welcome.</text></transcript>"):
            result = ai_news.attempt_transcript(client, captions)
        self.assertEqual((result["status"], result["text"]), ("used", "Hello & welcome."))
        self.assertEqual(ai_news.attempt_transcript(client, [])["status"], "no-captions")


def paper_section(number, name, intro, link=True):
    figure = f'<div class="captioned-image-container"><figure><img src="https://substackcdn.com/{number}.png" alt="{name}"></figure></div>'
    links = (f'<p><a href="https://academy.dair.ai/papers/{number}?x=1&amp;y=2" rel="">Paper</a> | '
             f'<a href="https://x.com/dair_ai/status/{number}">Tweet</a></p>') if link else ""
    return (f"<h2>{number}. {name}</h2>{figure}<p>{intro}</p>"
            "<ul><li><p><strong>Why it matters:</strong> A detail.</p></li></ul>" + links)


def paper_feed(*posts):
    items = "".join(
        f"<item><title>{title}</title><link>https://nlp.elvissaravia.com/p/{index}</link>"
        f"<pubDate>{collector.iso(NOW - timedelta(days=1))}</pubDate><description>Short teaser.</description>"
        f"<content:encoded><![CDATA[{body}]]></content:encoded></item>"
        for index, (title, body) in enumerate(posts)
    )
    return ('<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>'
            + items + "</channel></rss>").encode()


INTRO = "Researchers show that web search agents with a retrieval budget write grounded answers with fewer citations missing."


class PaperDigestTests(unittest.TestCase):
    def test_numbered_papers_become_entries_and_other_posts_are_ignored(self):
        body = (paper_section(1, "Search Budget", INTRO) + "<h2>Message from the Editor</h2><p>Try our new course on agents and tools.</p>"
                + paper_section(2, "Linkless", "A second paper intro that is long enough to be used.", link=False))
        raw = paper_feed(("\U0001f916 AI Agents Weekly: news", paper_section(1, "Not a paper", INTRO)),
                         ("\U0001f947Top AI Papers of the Week", body))
        entries, editions = ai_news.paper_entries(raw, source("dair-ai-papers"))
        self.assertEqual(editions, 1)
        self.assertEqual([item["title"] for item in entries], ["Search Budget", "Linkless"])
        self.assertEqual(entries[0]["rawUrl"], "https://academy.dair.ai/papers/1?x=1&y=2")
        self.assertEqual(entries[0]["excerpt"], INTRO)
        self.assertEqual(entries[1]["rawUrl"], "")
        with self.assertRaises(collector.CollectionError):
            ai_news.paper_entries(b'<!DOCTYPE rss [<!ENTITY a "x">]><rss/>', source("dair-ai-papers"))

    def test_papers_are_tagged_and_a_full_edition_fits_one_run(self):
        papers = "".join(paper_section(number, f"Paper {number}", INTRO if number == 1 else f"Intro paragraph number {number} about model training.")
                         for number in range(1, 11))
        entries, _ = ai_news.paper_entries(paper_feed(("Top AI Papers of the Week", papers)), source("dair-ai-papers"))
        self.assertEqual(len(entries), 10)
        self.assertGreater(source("dair-ai-papers")["maxNewPerRun"], ai_news.MAX_NEW_PER_SOURCE)
        state = ai_news.assemble(empty_state(), SOURCES, results({"dair-ai-papers": entries}), NOW, NO_OVERRIDES)
        coverage = {item["sourceId"]: item for item in state["lastRun"]["coverage"]}
        self.assertEqual(coverage["dair-ai-papers"]["added"], 10)
        first = next(item for item in state["items"] if item["title"] == "Paper 1")
        self.assertEqual((first["sourceKind"], first["url"]), ("Research digest", "https://academy.dair.ai/papers/1?x=1&y=2"))
        self.assertTrue(first["webIqImpact"]["flagged"])
        self.assertIn("Imagine", first["eli5"])

    def test_layout_change_is_reported_as_a_failure(self):
        raw = paper_feed(("Top AI Papers of the Week", "<p>An edition without numbered headings.</p>"))
        with patch.object(ai_news.PublicClient, "request", return_value=raw):
            entries, status = ai_news.collect_source(source("dair-ai-papers"), set(), NOW)
        self.assertEqual((entries, status["status"]), ([], "failed"))
        self.assertIn("layout may have changed", status["message"])
        with patch.object(ai_news.PublicClient, "request", return_value=paper_feed(("Other post", "<p>Text.</p>"))):
            entries, status = ai_news.collect_source(source("dair-ai-papers"), set(), NOW)
        self.assertEqual((entries, status["status"]), ([], "ok"))
        self.assertIn("LinkedIn", status["message"])


class AssemblyTests(unittest.TestCase):
    def test_window_dedupe_cap_privacy_and_transcript_summary(self):
        fresh = [entry(f"Launch {number}", f"https://freshweights.com/launch/{number}", NOW - timedelta(hours=number))
                 for number in range(ai_news.MAX_NEW_PER_SOURCE + 2)]
        fresh += [
            entry("Old launch", "https://freshweights.com/launch/old", NOW - timedelta(days=20)),
            entry("Future launch", "https://freshweights.com/launch/future", NOW + timedelta(days=2)),
            entry("LAUNCH 0!", "https://freshweights.com/launch/duplicate-title"),
            entry("Contact launch", "https://freshweights.com/launch/contact", excerpt="Write to team" + "@" + "example.org"),
        ]
        video = dict(entry("Video", "https://www.youtube.com/watch?v=abcdefghijk", excerpt="From the description."),
                     transcript={"status": "used", "language": "en", "text": "From the transcript."})
        links_only = dict(entry("Links only", "https://www.youtube.com/watch?v=bcdefghijkl", excerpt=""),
                          transcript={"status": "blocked", "language": "en", "text": ""})
        state = ai_news.assemble(empty_state(), SOURCES, results({"freshweights": fresh, "no-priors": [video, links_only]}), NOW, NO_OVERRIDES)
        coverage = {item["sourceId"]: item for item in state["lastRun"]["coverage"]}
        self.assertEqual(coverage["freshweights"]["added"], ai_news.MAX_NEW_PER_SOURCE)
        self.assertEqual(coverage["freshweights"]["rejected"],
                         {"alreadyStored": 1, "futureDate": 1, "outsideWindow": 1, "privacyGuard": 1, "sourceCap": 2})
        stored = {item["url"]: item for item in state["items"]}
        self.assertIn("https://freshweights.com/launch/0", stored)
        self.assertNotIn("https://freshweights.com/launch/9", stored)
        youtube = stored["https://www.youtube.com/watch?v=abcdefghijk"]
        self.assertEqual((youtube["summary"], youtube["transcript"]["status"]), ("From the transcript.", "used"))
        blocked = stored["https://www.youtube.com/watch?v=bcdefghijkl"]
        self.assertEqual((blocked["summary"], blocked["transcript"]["status"]), (ai_news.NO_DESCRIPTION, "blocked"))
        self.assertTrue(all(item["eli5"] for item in state["items"]))
        build.validate_ai_state(state)

    def test_failed_sources_keep_previous_items_and_zero_success_fails(self):
        first = ai_news.assemble(empty_state(), SOURCES, results({"feedough": [entry("Post", "https://feedough.co/p/post")]}), NOW, NO_OVERRIDES)
        failed = {item["id"]: "failed" for item in SOURCES if item["id"] != "freshweights"}
        second = ai_news.assemble(first, SOURCES, results(statuses=failed), NOW + timedelta(days=1), NO_OVERRIDES)
        self.assertEqual([item["url"] for item in second["items"]], ["https://feedough.co/p/post"])
        self.assertEqual(second["lastRun"]["failureCount"], len(SOURCES) - 1)
        with self.assertRaisesRegex(collector.CollectionError, "Zero successful"):
            ai_news.assemble(first, SOURCES, results(statuses={item["id"]: "failed" for item in SOURCES}), NOW, NO_OVERRIDES)

    def test_weekly_digests_cover_this_and_last_week_with_web_iq_first(self):
        records = [
            entry("Cooking robots", "https://freshweights.com/launch/a", NOW - timedelta(hours=1)),
            entry("A web search API", "https://freshweights.com/launch/b", NOW - timedelta(hours=2)),
            entry("Last week's model", "https://freshweights.com/launch/c", NOW - timedelta(days=4)),
        ]
        state = ai_news.assemble(empty_state(), SOURCES, results({"freshweights": records}), NOW, NO_OVERRIDES)
        this_week, last_week = state["digests"][:2]
        self.assertEqual((this_week["id"], this_week["complete"], this_week["totalItems"]), ("2026-W51", False, 2))
        self.assertEqual(this_week["webIqImpactCount"], 1)
        self.assertEqual(this_week["highlights"][0]["title"], "A web search API")
        self.assertEqual((last_week["id"], last_week["complete"], last_week["totalItems"]), ("2026-W50", True, 1))
        rebuilt = ai_news.rebuild(state, NO_OVERRIDES, NOW + timedelta(days=7))
        self.assertEqual([digest["id"] for digest in rebuilt["digests"]], ["2026-W52", "2026-W51", "2026-W50"])


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in ("config", "web", "data"):
            shutil.copytree(build.ROOT / name, self.root / name)
        (self.root / build.AI_STATE).write_text(json.dumps(empty_state()), encoding="utf-8")
        quiet = patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)

    def test_refresh_writes_ai_state_and_reader_together(self):
        def fake(item, known, now):
            entries = [entry("Grounding with web search", "https://freshweights.com/launch/x")] if item["id"] == "freshweights" else []
            return entries, health(item)
        state = ai_news.refresh_ai(self.root, fake, lambda: NOW)
        self.assertEqual(len(state["items"]), 1)
        saved = json.loads((self.root / build.AI_STATE).read_text(encoding="utf-8"))
        self.assertEqual(saved, state)
        page = (self.root / "site" / "index.html").read_text(encoding="utf-8")
        settings, sources = build.configuration(self.root)
        self.assertEqual(page, build.render(build.read_json(self.root / "data" / "state.json"), settings, sources, self.root))
        self.assertIn("Grounding with web search", page)

    def test_zero_success_leaves_files_untouched(self):
        before = {name: (self.root / name).read_bytes() for name in ("data/state.json", build.AI_STATE)}
        with self.assertRaises(collector.CollectionError):
            ai_news.refresh_ai(self.root, lambda item, known, now: ([], health(item, "failed")), lambda: NOW)
        for name, content in before.items():
            self.assertEqual((self.root / name).read_bytes(), content)
        self.assertFalse((self.root / ".refresh.lock").exists())


if __name__ == "__main__":
    unittest.main()
