import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from scripts import ai_news
from scripts.collector import UTC, iso


class AiNewsTests(unittest.TestCase):
    def test_sources_are_limited_to_approved_list(self):
        sources = ai_news.load_sources()
        self.assertEqual(len(sources), 5)
        self.assertEqual({source["originUrl"] for source in sources}, ai_news.APPROVED_SOURCE_URLS)

    def test_webiq_overrides_apply_force_flag_and_unflag(self):
        overrides = {
            "force_flag": [{"url": "https://example.org/a", "reason": "force on"}],
            "force_unflag": [{"titleContains": "funding", "reason": "force off"}],
        }
        forced = ai_news.webiq_impact("https://example.org/a", "Anything", "summary", overrides)
        self.assertTrue(forced["flagged"])
        self.assertEqual(forced["whyItMatters"], "force on")
        unforced = ai_news.webiq_impact("https://example.org/b", "Funding round update", "summary", overrides)
        self.assertFalse(unforced["flagged"])
        self.assertEqual(unforced["whyItMatters"], "force off")

    def test_merge_items_dedupes_on_url_and_title(self):
        existing = [{
            "canonicalUrl": "https://example.org/1",
            "title": "Alpha release",
            "publishedAt": iso(datetime(2026, 12, 1, tzinfo=UTC)),
        }]
        fresh = [
            {"canonicalUrl": "https://example.org/1", "title": "Another title", "publishedAt": iso(datetime(2026, 12, 2, tzinfo=UTC))},
            {"canonicalUrl": "https://example.org/2", "title": "Alpha release", "publishedAt": iso(datetime(2026, 12, 2, tzinfo=UTC))},
            {"canonicalUrl": "https://example.org/3", "title": "Beta release", "publishedAt": iso(datetime(2026, 12, 3, tzinfo=UTC))},
        ]
        merged = ai_news.merge_items(existing, fresh)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["canonicalUrl"], "https://example.org/3")

    def test_build_weekly_digest_counts_webiq_items(self):
        now = datetime(2026, 12, 10, 12, tzinfo=UTC)
        items = [
            {
                "title": "One",
                "sourceName": "S1",
                "url": "https://example.org/1",
                "eli5": "ELI5",
                "publishedAt": iso(now - timedelta(days=1)),
                "webIqImpact": {"flagged": True},
            },
            {
                "title": "Two",
                "sourceName": "S2",
                "url": "https://example.org/2",
                "eli5": "ELI5",
                "publishedAt": iso(now - timedelta(days=10)),
                "webIqImpact": {"flagged": False},
            },
        ]
        digest = ai_news.build_weekly_digest(items, now)
        self.assertEqual(digest["totalItems"], 1)
        self.assertEqual(digest["webIqImpactCount"], 1)

    def test_normalize_entry_uses_youtube_transcript_when_available(self):
        source = {
            "id": "yt",
            "name": "YT",
            "kind": "YouTube",
            "originUrl": "https://www.youtube.com/@sample/videos",
        }
        entry = {
            "title": "Video title",
            "rawUrl": "https://www.youtube.com/watch?v=abc123",
            "rawDate": "2026-12-10T00:00:00Z",
            "excerpt": "fallback excerpt",
        }
        with patch.object(ai_news, "fetch_transcript", return_value=("full transcript summary", "en")):
            item, reason = ai_news.normalize_entry(source, entry, {"force_flag": [], "force_unflag": []}, datetime(2026, 12, 10, 12, tzinfo=UTC))
        self.assertEqual(reason, "")
        self.assertTrue(item["transcript"]["available"])
        self.assertIn("from transcript", item["eli5"])


if __name__ == "__main__":
    unittest.main()
