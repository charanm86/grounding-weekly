"""Daily AI-news ingest for fixed sources with ELI5 and Web IQ impact tagging."""

from __future__ import annotations

import argparse
import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts import build
from scripts.collector import (
    CollectionError,
    PublicClient,
    UTC,
    canonical_url,
    iso,
    parse_date,
    parse_feed,
    safe_url,
    story_id,
    title_key,
)

ROOT = build.ROOT
AI_STATE_PATH = ROOT / "data" / "ai_state.json"
AI_SOURCES_PATH = ROOT / "config" / "ai_sources.json"
WEBIQ_OVERRIDES_PATH = ROOT / "config" / "webiq_overrides.json"
IST = timezone(timedelta(hours=5, minutes=30))
MAX_ITEMS = 800
WEEKLY_HIGHLIGHTS = 6
APPROVED_SOURCE_URLS = {
    "https://freshweights.com/",
    "https://ruben.substack.com/",
    "https://feedough.co/archive",
    "https://www.youtube.com/@TwoMinutePapers/videos",
    "https://www.youtube.com/@NoPriorsPodcast",
}
WEBIQ_RULES = [
    ("search", "Improves how Web IQ systems discover external information."),
    ("ground", "Directly affects grounding quality for web-backed answers."),
    ("retriev", "Changes retrieval behavior used by Web IQ experiences."),
    ("crawl", "Affects freshness or breadth of crawlable web signals."),
    ("browser", "Influences browser-driven collection or task execution."),
    ("mcp", "Impacts connector/tool interoperability for Web IQ workflows."),
    ("agent", "Changes how agentic workflows can gather and act on web data."),
    ("citation", "Affects evidence quality and traceability in Web IQ output."),
    ("monitor", "Improves always-on monitoring of web signals for Web IQ."),
    ("extract", "Changes extraction quality for web-to-structured pipelines."),
]


def load_sources() -> list[dict]:
    sources = build.read_json(AI_SOURCES_PATH)
    if not isinstance(sources, list) or not sources:
        raise build.BuildError("AI source catalog is empty.")
    ids = set()
    for source in sources:
        if source["id"] in ids:
            raise build.BuildError("Duplicate AI source identifiers.")
        ids.add(source["id"])
        if safe_url(source["originUrl"]) not in APPROVED_SOURCE_URLS:
            raise build.BuildError(f"AI source is outside the approved list: {source['originUrl']}")
        if not safe_url(source["feed"]).startswith("https://"):
            raise build.BuildError("AI source feeds must use HTTPS.")
    return sources


def load_state() -> dict:
    if not AI_STATE_PATH.exists():
        return {
            "schemaVersion": 1,
            "lastUpdated": None,
            "lastDigestAt": None,
            "items": [],
            "digests": [],
            "lastRun": {"checkedAt": None, "successCount": 0, "failureCount": 0, "coverage": []},
        }
    state = build.read_json(AI_STATE_PATH)
    if state.get("schemaVersion") != 1:
        raise build.BuildError("Unsupported AI state schema.")
    state.setdefault("items", [])
    state.setdefault("digests", [])
    state.setdefault("lastRun", {"checkedAt": None, "successCount": 0, "failureCount": 0, "coverage": []})
    return state


def load_overrides() -> dict:
    overrides = build.read_json(WEBIQ_OVERRIDES_PATH)
    if not isinstance(overrides, dict):
        raise build.BuildError("Web IQ overrides must be a JSON object.")
    overrides.setdefault("force_flag", [])
    overrides.setdefault("force_unflag", [])
    if not isinstance(overrides["force_flag"], list) or not isinstance(overrides["force_unflag"], list):
        raise build.BuildError("force_flag and force_unflag must be arrays.")
    return overrides


def parse_video_id(url: str) -> str | None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.hostname in {"www.youtube.com", "youtube.com", "m.youtube.com"}:
        query = urllib.parse.parse_qs(parsed.query)
        if query.get("v"):
            return query["v"][0]
    if parsed.hostname == "youtu.be":
        return parsed.path.strip("/") or None
    return None


def fetch_transcript(video_id: str) -> tuple[str | None, str | None]:
    for language in ("en", "en-US", ""):
        params = {"v": video_id}
        if language:
            params["lang"] = language
        url = "https://www.youtube.com/api/timedtext?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers={"User-Agent": "GroundingWeekly/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                body = response.read(1024 * 512)
        except (OSError, urllib.error.HTTPError):
            continue
        if not body.strip():
            continue
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            continue
        snippets = []
        for text in root.findall(".//text"):
            if text.text:
                snippets.append(html.unescape(text.text))
            if len(" ".join(snippets)) >= 1200:
                break
        transcript = " ".join(" ".join(snippets).split())
        if transcript:
            return transcript[:3000], language or None
    return None, None


def summarize(text: str, limit: int = 220) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    clipped = compact[: limit - 3]
    if " " in clipped:
        clipped = clipped.rsplit(" ", 1)[0]
    return clipped.rstrip(" ,;:") + "..."


def eli5(title: str, summary_text: str, transcript_used: bool) -> str:
    source = summarize(summary_text, 170).lower()
    source = source[:1].upper() + source[1:] if source else "It helps people do a task faster."
    prefix = "ELI5 (from transcript):" if transcript_used else "ELI5:"
    return f"{prefix} {title} means {source}"


def apply_overrides(url: str, title: str, overrides: dict) -> tuple[str | None, str | None]:
    lower_title = title.lower()
    for item in overrides.get("force_unflag", []):
        if not isinstance(item, dict):
            continue
        if item.get("url") == url or (item.get("titleContains") and item["titleContains"].lower() in lower_title):
            return "force_unflag", item.get("reason", "Manually unflagged.")
    for item in overrides.get("force_flag", []):
        if not isinstance(item, dict):
            continue
        if item.get("url") == url or (item.get("titleContains") and item["titleContains"].lower() in lower_title):
            return "force_flag", item.get("reason", "Manually flagged.")
    return None, None


def webiq_impact(url: str, title: str, summary_text: str, overrides: dict) -> dict:
    override, reason = apply_overrides(url, title, overrides)
    if override == "force_unflag":
        return {
            "flagged": False,
            "badge": "Not Web IQ impact",
            "matchedKeywords": [],
            "whyItMatters": reason,
            "rationale": "Manual override",
        }
    if override == "force_flag":
        return {
            "flagged": True,
            "badge": "Web IQ impact",
            "matchedKeywords": ["manual override"],
            "whyItMatters": reason,
            "rationale": "Manual override",
        }
    text = (title + " " + summary_text).lower()
    matched, rationale = [], None
    for keyword, message in WEBIQ_RULES:
        if keyword in text:
            matched.append(keyword)
            rationale = rationale or message
    flagged = bool(matched)
    return {
        "flagged": flagged,
        "badge": "Web IQ impact" if flagged else "General AI update",
        "matchedKeywords": matched,
        "whyItMatters": rationale or "No direct Web IQ pipeline impact was detected.",
        "rationale": "keyword+rationale",
    }


def normalize_entry(source: dict, entry: dict, overrides: dict, now: datetime) -> tuple[dict | None, str]:
    if not entry.get("title") or not entry.get("rawUrl"):
        return None, "missingFields"
    published = parse_date(entry.get("rawDate"))
    if published is None:
        return None, "invalidDate"
    if published > now + timedelta(hours=2):
        return None, "futureDate"
    try:
        url = canonical_url(entry["rawUrl"], source["originUrl"])
    except CollectionError:
        return None, "invalidUrl"
    video_id = parse_video_id(url)
    transcript_text, transcript_lang = (None, None)
    if video_id and source["kind"] == "YouTube":
        transcript_text, transcript_lang = fetch_transcript(video_id)
    summary_text = transcript_text or entry.get("excerpt") or entry["title"]
    short_summary = summarize(summary_text, 220)
    item = {
        "id": story_id(url + "|" + source["id"]),
        "sourceId": source["id"],
        "sourceName": source["name"],
        "sourceKind": source["kind"],
        "sourceUrl": source["originUrl"],
        "url": url,
        "canonicalUrl": url,
        "publishedAt": iso(published),
        "title": entry["title"][:300],
        "summary": short_summary,
        "eli5": eli5(entry["title"][:300], summary_text, bool(transcript_text)),
        "transcript": {
            "attempted": bool(video_id and source["kind"] == "YouTube"),
            "available": bool(transcript_text),
            "language": transcript_lang,
        },
    }
    item["webIqImpact"] = webiq_impact(item["url"], item["title"], item["summary"], overrides)
    return item, ""


def collect_ai_source(source: dict, overrides: dict, now: datetime) -> tuple[list[dict], dict]:
    health = {
        "sourceId": source["id"],
        "checkedAt": iso(now),
        "status": "failed",
        "entries": 0,
        "eligible": 0,
        "selected": 0,
        "rejected": {},
        "message": "",
    }
    client = PublicClient()
    try:
        raw = client.request(source["feed"], 4 * 1024 * 1024)
        feed_source = {"id": source["id"], "feed": source["feed"], "url": source["originUrl"]}
        entries = parse_feed(raw, feed_source)
    except urllib.error.HTTPError as error:
        health["message"] = f"Feed returned HTTP {error.code}."
        return [], health
    except (CollectionError, OSError, ValueError) as error:
        health["message"] = f"{type(error).__name__}: {str(error)[:180]}"
        return [], health
    rejected = Counter()
    items = []
    for entry in entries:
        item, reason = normalize_entry(source, entry, overrides, now)
        if item is None:
            rejected[reason] += 1
            continue
        items.append(item)
    items.sort(key=lambda item: (item["publishedAt"], item["url"]), reverse=True)
    health["status"] = "ok"
    health["entries"] = len(entries)
    health["eligible"] = len(items)
    health["selected"] = len(items)
    health["rejected"] = dict(rejected)
    health["message"] = "Public feed retrieved and normalized."
    return items, health


def merge_items(existing: list[dict], fresh: list[dict]) -> list[dict]:
    seen_urls = {item["canonicalUrl"] for item in existing}
    seen_titles = {title_key(item["title"]) for item in existing}
    merged = list(existing)
    for item in fresh:
        key = title_key(item["title"])
        if item["canonicalUrl"] in seen_urls or key in seen_titles:
            continue
        seen_urls.add(item["canonicalUrl"])
        seen_titles.add(key)
        merged.append(item)
    merged.sort(key=lambda item: (item["publishedAt"], item["canonicalUrl"]), reverse=True)
    return merged[:MAX_ITEMS]


def build_weekly_digest(items: list[dict], now: datetime) -> dict:
    cutoff = now - timedelta(days=7)
    weekly = [item for item in items if parse_date(item["publishedAt"]) and parse_date(item["publishedAt"]) >= cutoff]
    weekly.sort(key=lambda item: item["publishedAt"], reverse=True)
    by_source = Counter(item["sourceName"] for item in weekly)
    webiq_items = [item for item in weekly if item["webIqImpact"]["flagged"]]
    highlights = [
        {
            "title": item["title"],
            "source": item["sourceName"],
            "url": item["url"],
            "eli5": item["eli5"],
            "webIqImpact": item["webIqImpact"],
        }
        for item in weekly[:WEEKLY_HIGHLIGHTS]
    ]
    week_id = now.astimezone(IST).date().isoformat()
    return {
        "id": week_id,
        "generatedAt": iso(now),
        "windowStart": iso(cutoff),
        "windowEnd": iso(now),
        "totalItems": len(weekly),
        "webIqImpactCount": len(webiq_items),
        "bySource": dict(by_source),
        "highlights": highlights,
        "summary": (
            f"{len(weekly)} AI items in the last 7 days; "
            f"{len(webiq_items)} were flagged as Web IQ impact."
        ),
    }


def refresh_ai(root: Path = ROOT) -> dict:
    with build.workspace_lock(root):
        now = datetime.now(UTC)
        sources = load_sources()
        state = load_state()
        overrides = load_overrides()
        coverage, collected = [], []
        for source in sources:
            items, health = collect_ai_source(source, overrides, now)
            coverage.append(health)
            collected.extend(items)
        success_count = sum(1 for health in coverage if health["status"] == "ok")
        if success_count == 0:
            raise CollectionError("Zero successful AI collectors. Existing AI content was preserved.")
        state["items"] = merge_items(state.get("items", []), collected)
        digest = build_weekly_digest(state["items"], now)
        state["digests"] = [digest] + [item for item in state.get("digests", []) if item.get("id") != digest["id"]]
        state["digests"] = state["digests"][:26]
        state["lastUpdated"] = iso(now)
        state["lastDigestAt"] = digest["generatedAt"]
        state["lastRun"] = {
            "checkedAt": iso(now),
            "successCount": success_count,
            "failureCount": len(coverage) - success_count,
            "coverage": coverage,
        }
        build.atomic_write(AI_STATE_PATH, (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        settings, grounding_sources = build.configuration(root)
        grounding_state = build.read_json(root / "data" / "state.json")
        page = build.render(grounding_state, settings, grounding_sources, root)
        build.publish_files(grounding_state, page, root)
        print(
            f"Saved AI state: {len(state['items'])} total items, {digest['totalItems']} in latest weekly window, "
            f"{digest['webIqImpactCount']} Web IQ-impact items."
        )
        return state


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Validate AI state shape and source configuration only.")
    args = parser.parse_args()
    try:
        if args.check:
            load_sources()
            load_overrides()
            load_state()
            print("AI pipeline configuration is valid.")
            return 0
        refresh_ai()
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"AI refresh failed: {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
