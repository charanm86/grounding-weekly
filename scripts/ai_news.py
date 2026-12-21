"""Daily AI News ingest from a fixed list of public sources, with ELI5 and Web IQ impact tags.

RSS sources use the same bounded, robots-respecting client as the grounding collector. YouTube
channels are read from their public /videos and /watch pages, which YouTube's robots.txt allows.
Its feed and caption endpoints are disallowed, so transcripts are only attempted through URLs the
publisher's robots policy permits; otherwise the video description is summarized instead.
Paper-digest sources split each weekly "top papers" edition into one item per numbered paper.
"""

from __future__ import annotations

import argparse
import copy
import html
import http.client
import json
import re
import sys
import urllib.error
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts import build
from scripts.check_public import problems
from scripts.collector import (
    CONTENT, MAX_ENTRIES, MAX_FEED_BYTES, UTC, CollectionError, FeedTreeBuilder, PublicClient, RobotsDenied,
    canonical_url, iso, parse_date, parse_feed, plain_text, safe_url, story_id, title_key,
)

ROOT = build.ROOT
IST = timezone(timedelta(hours=5, minutes=30))
APPROVED_SOURCES = {
    "https://freshweights.com/",
    "https://ruben.substack.com/",
    "https://feedough.co/archive",
    "https://www.youtube.com/@TwoMinutePapers/videos",
    "https://www.youtube.com/@NoPriorsPodcast",
    "https://www.linkedin.com/pulse/top-ai-papers-week-dair-ai-mxqve/",
}
ADAPTERS = {"rss", "youtube", "paper-digest"}
WINDOW_DAYS = 14
MAX_NEW_PER_SOURCE = 8
MAX_STORED = 600
MAX_DIGESTS = 26
HIGHLIGHTS = 6
SUMMARY_CHARS = 280
TRANSCRIPT_CHARS = 4000

URL_TEXT = re.compile(r"https?://\S+|www\.\S+", re.I)
EMAIL_TEXT = re.compile(r"\S+@\S+\.\S+")
PROMO_LINE = re.compile(
    r"\b(?:sponsor\w*|patreon|subscribe|check out|sign up|discount|promo code|merch|follow (?:us|me)|"
    r"twitter|instagram|linkedin|tiktok|newsletter|support (?:us|the show)|thank (?:you|our)|supporters)\b", re.I,
)
CHAPTER_LINE = re.compile(r"^\(?\d{1,2}:\d{2}")
NO_DESCRIPTION = "The video page has no written summary beyond links; open it for the details."

# (pattern, analogy, benefit) - the first match explains the item to a five-year-old. Titles are
# matched before summaries so an incidental word in a long description does not pick the analogy.
ELI5_RULES = (
    (r"\b(?:computer[- ]use|browser (?:use|agents?)|desktop|clicks?)\b",
     "a helper that uses a computer for you, clicking and typing the way a person would",
     "You say what you want done on screen, and it does the clicking for you."),
    (r"\b(?:web search|search (?:engines?|apis?|results)|ai search|grounding|grounded|retriev\w*|citations?|answer engines?)\b",
     "a very fast librarian who finds the right web pages and shows where each answer came from",
     "Answers come with sources, so you can check that they are true."),
    (r"\b(?:voice|speech|audio|transcri\w*|tts|text-to-speech)\b",
     "teaching a computer to listen and talk back like a person",
     "You can simply speak to it instead of typing."),
    (r"\b(?:images?|videos?|photos?|drawings?|3d|animat\w*|text-to-(?:image|video))\b",
     "a robot artist that makes pictures or videos from your words",
     "You describe what you want and get it without needing to draw."),
    (r"\b(?:robots?|robotics|embodied|world models?)\b",
     "giving a robot a brain so it can learn to move and handle things",
     "Robots can learn new jobs by watching instead of being programmed step by step."),
    (r"\b(?:cod(?:e|es|ing|er)|developers?|terminal|programm\w*|ide|github)\b",
     "a helper that writes and fixes the instructions computers follow",
     "Programmers spend less time typing and more time deciding what to build."),
    (r"\b(?:memory|remember\w*|context windows?)\b",
     "giving an AI a notebook so it remembers what happened before",
     "You do not have to repeat yourself every time you start again."),
    (r"\b(?:secur\w*|privacy|safety|attacks?|jailbreak\w*)\b",
     "a lock and alarm system that keeps AI tools from doing unsafe things",
     "It helps people trust AI helpers with real work."),
    (r"\b(?:agents?|agentic|assistants?|automat\w*|workflows?|coworkers?)\b",
     "a digital helper you hand a job to, which then works through the steps on its own",
     "You can hand off busywork instead of doing every step yourself."),
    (r"^prompt\b|\b(?:prompting|prompt engineering|prompts? to|guide|tutorial|how to|step[- ]by[- ]step|tips?|commands?)\b",
     "a step-by-step recipe for getting better results from AI tools",
     "Follow the steps and the AI does a better job for you."),
    (r"\b(?:models?|llms?|weights|parameters|benchmarks?|reasoning)\b",
     "a new 'brain' that computers use to understand and write things",
     "Apps built on it can become smarter, faster or cheaper."),
    (r"\b(?:papers?|research\w*|study|scientists?|simulat\w*|physics)\b",
     "scientists showing off a new trick they taught computers",
     "Today's lab experiment often becomes tomorrow's everyday feature."),
)
ELI5_RULES = tuple((re.compile(pattern, re.I), analogy, benefit) for pattern, analogy, benefit in ELI5_RULES)
ELI5_SOURCE_DEFAULTS = {
    "no-priors": ("listening in while people who build AI talk about what is coming next",
                  "It is a shortcut to what experts think will matter soon."),
    "two-minute-papers": ("scientists showing off a new trick they taught computers",
                          "Today's lab experiment often becomes tomorrow's everyday feature."),
    "dair-ai-papers": ("scientists showing off a new trick they taught computers",
                       "Today's lab experiment often becomes tomorrow's everyday feature."),
}
ELI5_DEFAULT = ("a new AI tool or idea that helps people get things done faster",
                "It is one more way AI is becoming part of everyday work.")

# Web IQ impact rubric: (label, pattern, one-line why it matters). Word boundaries keep
# "research" from matching "search" and "background" from matching "ground".
WEBIQ_RULES = tuple((label, re.compile(pattern, re.I), why) for label, pattern, why in (
    ("web search", r"\b(?:web[- ]search|search (?:apis?|engines?|index(?:es)?|results)|ai search|answer engines?|searchgpt|chatgpt search)\b",
     "Changes or competes with the web search that grounds AI answers."),
    ("grounding", r"\bground(?:ing|ed)\b",
     "Directly affects how AI answers are grounded in fresh web evidence."),
    ("deep research", r"\b(?:deep[- ]research|research agents?)\b",
     "Deep-research agents are among the heaviest consumers of web grounding."),
    ("browser / computer use", r"\b(?:browser[- ](?:use|agents?|automation)|computer[- ]use|web browsing|browse the web|web agents?)\b",
     "Agents acting on live web pages are both a new consumer and a competitor of web-grounding APIs."),
    ("retrieval", r"\b(?:retriev\w*|rag|rerank\w*|vector search|embeddings?)\b",
     "Retrieval quality sets the ceiling for grounded-answer quality."),
    ("crawling / indexing", r"\b(?:crawl\w*|web index\w*|indexing)\b",
     "Affects the web coverage and freshness that grounding depends on."),
    ("citations / trust", r"\b(?:citations?|source attribution|answer attribution|fact[- ]check\w*|hallucinat\w*)\b",
     "Raises the bar for evidence, citations and answer trustworthiness."),
    ("web data extraction", r"\b(?:scrap(?:e|er|ers|ing)|web data|structured data|web extraction)\b",
     "Changes how web content is turned into agent-ready data."),
    ("tool protocols", r"\b(?:mcp|model context protocol|tool[- ]calling|function calling)\b",
     "Changes how agents plug into search and data tools, including grounding APIs."),
    ("search providers", r"\b(?:perplexity|tavily|exa\.ai|brave search|bing|google search|you\.com|linkup)\b",
     "Competitive signal from a search or grounding provider."),
))
WEBIQ_AGENT = re.compile(r"\b(?:agents?|agentic)\b", re.I)
WEBIQ_WEB = re.compile(r"\b(?:web|internet|online|real[- ]time|live data|news|websites?)\b", re.I)
WEBIQ_AGENT_WHY = "Agents that use live web information increase demand for reliable grounding."


def read_json(root: Path, name: str):
    return build.read_json(root.joinpath(*name.split("/")))


def load_sources(root: Path = ROOT) -> list[dict]:
    sources = read_json(root, "config/ai_sources.json")
    build.require(isinstance(sources, list) and bool(sources), "The AI source catalog is empty.")
    ids = [source["id"] for source in sources]
    build.require(len(ids) == len(set(ids)), "Duplicate AI source identifiers.")
    for source in sources:
        build.require(bool(re.fullmatch(r"[a-z0-9-]+", source["id"])), "Invalid AI source identifier.")
        for key in ("name", "kind"):
            build.require(isinstance(source.get(key), str) and bool(source[key]), f"AI source missing {key}.")
        build.require(safe_url(source["originUrl"]) in APPROVED_SOURCES, f"AI source is not on the approved list: {source['originUrl']}")
        build.require(source.get("adapter") in ADAPTERS, "Unknown AI source adapter.")
        target = source["listUrl"] if source["adapter"] == "youtube" else source["feed"]
        build.require(safe_url(target).startswith("https://"), "AI source fetch URLs must use HTTPS.")
        if source["adapter"] == "paper-digest":
            build.require(isinstance(source.get("editionTitle"), str) and bool(source["editionTitle"]), "Paper-digest sources need an editionTitle.")
        cap = source.get("maxNewPerRun", MAX_NEW_PER_SOURCE)
        build.require(isinstance(cap, int) and 1 <= cap <= 20, "maxNewPerRun must be between 1 and 20.")
    return sources


def load_overrides(root: Path = ROOT) -> dict:
    overrides = read_json(root, "config/webiq_overrides.json")
    build.require(isinstance(overrides, dict), "Web IQ overrides must be a JSON object.")
    for key in ("force_flag", "force_unflag"):
        rules = overrides.setdefault(key, [])
        build.require(isinstance(rules, list), f"{key} must be a list.")
        for rule in rules:
            build.require(isinstance(rule, dict) and (rule.get("url") or rule.get("titleContains")), f"Each {key} rule needs url or titleContains.")
            build.require(isinstance(rule.get("reason"), str) and bool(rule["reason"]), f"Each {key} rule needs a reason.")
    return overrides


def load_state(root: Path = ROOT) -> dict:
    state = read_json(root, build.AI_STATE)
    build.validate_ai_state(state)
    return state


def summarize(text: str, limit: int = SUMMARY_CHARS) -> str:
    text = " ".join(plain_text(text).split())
    if text.endswith("...") and len(text) <= limit:
        # A publisher excerpt cut mid-sentence; keep only its complete sentences.
        complete = re.match(r"(.{40,}[.!?])\s", text)
        return complete.group(1) if complete else text
    if len(text) <= limit:
        return text
    kept = ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if len(kept) + len(sentence) + 1 > limit:
            break
        kept = (kept + " " + sentence).strip()
    if kept:
        return kept
    cut = text[:limit - 3]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:") + "..."


def boilerplate_line(line: str) -> bool:
    return bool(
        URL_TEXT.search(line) or EMAIL_TEXT.search(line) or PROMO_LINE.search(line) or CHAPTER_LINE.match(line)
        or line.endswith(":")  # introduces a link on the next line
        or (not line[0].isalnum() and line[0] not in "\"'(\u201c\u2018")  # emoji or bullet markers
        or (line.count(",") >= 4 and not re.search(r"[.!?]", line[:-1]))  # supporter/name lists
        or not re.search(r"[A-Za-z]{3}", line)
    )


def clean_description(text: str) -> str:
    """Drop links, link intros, sponsor reads, supporter lists and chapter markers from a video description."""
    lines = (line.strip() for line in (text or "").splitlines())
    return " ".join(" ".join(line for line in lines if line and not boilerplate_line(line)).split())


def subject(title: str) -> str:
    head = re.split(r"\s+[|\u2013\u2014-]\s+|:\s", title, maxsplit=1)[0].strip().rstrip(".!?")
    return head if len(head) <= 80 else head[:77].rsplit(" ", 1)[0] + "..."


def eli5(source: dict, title: str, summary_text: str, transcript_used: bool) -> str:
    analogy, benefit = next(
        ((analogy, benefit) for text in (title, summary_text) for pattern, analogy, benefit in ELI5_RULES if pattern.search(text)),
        ELI5_SOURCE_DEFAULTS.get(source["id"], ELI5_DEFAULT),
    )
    note = " (Based on the video transcript.)" if transcript_used else ""
    return f'Imagine {analogy}: that is the idea behind "{subject(title)}". {benefit}{note}'


def override_matches(rule: dict, url: str, title: str) -> bool:
    if rule.get("url"):
        try:
            return canonical_url(rule["url"]) == url
        except CollectionError:
            return False
    return rule["titleContains"].casefold() in title.casefold()


def webiq_impact(item: dict, overrides: dict) -> dict:
    url = canonical_url(item["url"])
    for rule in overrides.get("force_unflag", []):
        if override_matches(rule, url, item["title"]):
            return {"flagged": False, "matchedKeywords": [], "whyItMatters": "",
                    "rationale": "Manual override (force_unflag): " + rule["reason"], "override": "force_unflag"}
    for rule in overrides.get("force_flag", []):
        if override_matches(rule, url, item["title"]):
            return {"flagged": True, "matchedKeywords": [], "whyItMatters": rule["reason"],
                    "rationale": "Manual override (force_flag).", "override": "force_flag"}
    text = f"{item['title']} {item['summary']}"
    matched, why = [], ""
    for _, pattern, rationale in WEBIQ_RULES:
        match = pattern.search(text)
        if match:
            matched.append(match.group().lower())
            why = why or rationale
    if not matched:
        agent, web = WEBIQ_AGENT.search(text), WEBIQ_WEB.search(text)
        if agent and web:
            matched, why = [agent.group().lower(), web.group().lower()], WEBIQ_AGENT_WHY
    return {
        "flagged": bool(matched),
        "matchedKeywords": sorted(set(matched)),
        "whyItMatters": why,
        "rationale": ("Matched Web IQ keywords: " + ", ".join(sorted(set(matched))) + ".") if matched else "No Web IQ keyword matched.",
    }


# --- YouTube page adapter -------------------------------------------------------------------

def embedded_object(page: str, marker: str) -> dict:
    index = page.find(marker)
    start = page.find("{", index) if index >= 0 else -1
    if start < 0:
        raise CollectionError("YouTube page did not include its data block (possible consent or bot check).")
    try:
        value, _ = json.JSONDecoder().raw_decode(page, start)
    except json.JSONDecodeError as error:
        raise CollectionError("YouTube page data could not be parsed.") from error
    if not isinstance(value, dict):
        raise CollectionError("YouTube page data has an unexpected shape.")
    return value


def walk(node):
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            yield current
            stack.extend(reversed(list(current.values())))
        elif isinstance(current, list):
            stack.extend(reversed(current))


def text_of(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if "simpleText" in value:
            return str(value["simpleText"])
        if isinstance(value.get("runs"), list):
            return "".join(str(run.get("text", "")) for run in value["runs"] if isinstance(run, dict))
        if "content" in value:
            return str(value["content"])
    return ""


def channel_videos(page: str) -> list[dict]:
    """Return videos newest-first from a channel /videos page."""
    videos, seen = [], set()
    for node in walk(embedded_object(page, "ytInitialData = ")):
        video_id, title = None, ""
        if isinstance(node.get("videoRenderer"), dict):
            renderer = node["videoRenderer"]
            video_id, title = renderer.get("videoId"), text_of(renderer.get("title"))
        elif isinstance(node.get("lockupViewModel"), dict):
            lockup = node["lockupViewModel"]
            if lockup.get("contentType", "LOCKUP_CONTENT_TYPE_VIDEO") == "LOCKUP_CONTENT_TYPE_VIDEO":
                video_id = lockup.get("contentId")
                metadata = (lockup.get("metadata") or {}).get("lockupMetadataViewModel") or {}
                title = text_of(metadata.get("title"))
        if isinstance(video_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) and title and video_id not in seen:
            seen.add(video_id)
            videos.append({"videoId": video_id, "title": plain_text(title)[:300]})
    return videos


def watch_details(page: str) -> dict:
    player = embedded_object(page, "ytInitialPlayerResponse = ")
    details = player.get("videoDetails") or {}
    micro = (player.get("microformat") or {}).get("playerMicroformatRenderer") or {}
    raw_date = micro.get("publishDate") or micro.get("uploadDate") or ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
        raw_date += "T00:00:00+00:00"
    tracks = ((player.get("captions") or {}).get("playerCaptionsTracklistRenderer") or {}).get("captionTracks") or []
    return {
        "title": plain_text(str(details.get("title", "")))[:300],
        "description": str(details.get("shortDescription", "")),
        "rawDate": raw_date,
        "captions": [
            {"url": track["baseUrl"], "language": track.get("languageCode")}
            for track in tracks if isinstance(track, dict) and isinstance(track.get("baseUrl"), str)
        ],
    }


def transcript_text(raw: bytes) -> str:
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", raw, re.I):
        return ""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return ""
    parts = [plain_text("".join(node.itertext())) for node in root.iter() if node.tag in {"text", "p"}]
    return " ".join(" ".join(parts).split())[:TRANSCRIPT_CHARS]


def attempt_transcript(client: PublicClient, captions: list[dict]) -> dict:
    if not captions:
        return {"status": "no-captions", "language": None, "text": ""}
    track = next((track for track in captions if (track["language"] or "").startswith("en")), captions[0])
    try:
        raw = client.request(safe_url(track["url"]), 1024 * 1024)
    except RobotsDenied:
        return {"status": "blocked", "language": track["language"], "text": ""}
    except (OSError, http.client.HTTPException, CollectionError, ValueError):
        return {"status": "failed", "language": track["language"], "text": ""}
    text = transcript_text(raw)
    return {"status": "used" if text else "failed", "language": track["language"], "text": text}


def collect_youtube(source: dict, client: PublicClient, known: set[str], start: datetime) -> tuple[list[dict], int, list[str]]:
    videos = channel_videos(client.request(source["listUrl"], MAX_FEED_BYTES).decode("utf-8", "replace"))
    if not videos:
        raise CollectionError("Channel page listed no videos (possible consent or bot check).")
    entries, notes, lookups = [], [], 0
    for video in videos:
        url = canonical_url("https://www.youtube.com/watch?v=" + video["videoId"])
        if url in known:
            continue
        if len(entries) >= MAX_NEW_PER_SOURCE or lookups >= MAX_NEW_PER_SOURCE + 2:
            break
        lookups += 1
        try:
            details = watch_details(client.request(url, MAX_FEED_BYTES).decode("utf-8", "replace"))
        except (OSError, http.client.HTTPException, CollectionError, ValueError) as error:
            notes.append(f"Stopped after a video page failed ({type(error).__name__}).")
            break
        published = parse_date(details["rawDate"])
        if published is not None and published < start:
            break
        entries.append({
            "title": details["title"] or video["title"],
            "rawUrl": url,
            "rawDate": details["rawDate"],
            "excerpt": clean_description(details["description"]),
            "transcript": attempt_transcript(client, details["captions"]),
        })
    return entries, len(videos), notes


# --- Weekly paper-digest adapter ------------------------------------------------------------

HEADING = re.compile(r"<h([1-4])\b[^>]*>(.*?)</h\1>", re.S | re.I)
NUMBERED = re.compile(r"^\s*(\d{1,2})[.)]\s+(\S.*)$")
PAPER_LINK = re.compile(r'<a\b[^>]*\bhref="([^"]+)"[^>]*>\s*Paper\s*</a>', re.I)
PARAGRAPH = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S | re.I)
INTRO_MIN_CHARS = 40


def rss_items(raw: bytes) -> list[ET.Element]:
    """RSS 2.0 items with full content, under the same XML safety rules as the grounding collector."""
    if len(raw) > MAX_FEED_BYTES:
        raise CollectionError("Feed exceeds the byte limit.")
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", raw, re.I):
        raise CollectionError("DTD/entity declarations are not accepted.")
    try:
        root = ET.fromstring(raw, parser=ET.XMLParser(target=FeedTreeBuilder()))
    except (ET.ParseError, LookupError) as error:
        raise CollectionError("Response is not a valid RSS document.") from error
    if root.tag != "rss" or root.find("channel") is None:
        raise CollectionError("Response is not an RSS 2.0 feed.")
    items = root.findall("channel/item")
    if len(items) > MAX_ENTRIES:
        raise CollectionError(f"Feed exceeds {MAX_ENTRIES} entries.")
    return items


def paper_entries(raw: bytes, source: dict) -> tuple[list[dict], int]:
    """Split each matching weekly edition into one entry per numbered paper section."""
    entries, editions = [], 0
    for node in rss_items(raw):
        if source["editionTitle"].casefold() not in plain_text(node.findtext("title") or "").casefold():
            continue
        editions += 1
        body = node.findtext(CONTENT + "encoded") or ""
        headings = list(HEADING.finditer(body))
        for index, heading in enumerate(headings):
            numbered = NUMBERED.match(plain_text(heading.group(2)))
            if not numbered:
                continue  # e.g. "Message from the Editor"
            end = headings[index + 1].start() if index + 1 < len(headings) else len(body)
            section = body[heading.end():end]
            link = PAPER_LINK.search(section)
            intro = next((text for text in map(plain_text, PARAGRAPH.findall(section)) if len(text) >= INTRO_MIN_CHARS), "")
            entries.append({
                "title": numbered.group(2)[:300],
                "rawUrl": html.unescape(link.group(1)) if link else "",
                "rawDate": (node.findtext("pubDate") or "").strip(),
                "excerpt": intro,
            })
    return entries, editions


# --- Collection and assembly ----------------------------------------------------------------

def collect_source(source: dict, known: set[str], now: datetime) -> tuple[list[dict], dict]:
    health = {
        "sourceId": source["id"], "sourceName": source["name"], "checkedAt": iso(now),
        "status": "failed", "entries": 0, "added": 0, "rejected": {}, "message": "",
    }
    client = PublicClient()
    try:
        if source["adapter"] == "youtube":
            entries, examined, notes = collect_youtube(source, client, known, now - timedelta(days=WINDOW_DAYS))
            if notes and not entries:
                raise CollectionError(" ".join(notes))
            message = "Public channel and video pages read; transcripts attempted where robots.txt permits."
            if notes:
                message += " " + " ".join(notes)
        elif source["adapter"] == "paper-digest":
            entries, editions = paper_entries(client.request(source["feed"], MAX_FEED_BYTES), source)
            if editions and not entries:
                raise CollectionError("Matching editions had no numbered paper sections; the publisher layout may have changed.")
            examined = len(entries)
            message = (f"Public feed retrieved; {editions} \"{source['editionTitle']}\" editions split into papers."
                       if editions else f"Public feed retrieved; no \"{source['editionTitle']}\" editions in the feed.")
        else:
            entries = parse_feed(client.request(source["feed"], MAX_FEED_BYTES), {"id": source["id"], "feed": source["feed"]})
            examined, message = len(entries), "Public feed retrieved and parsed."
        if source.get("note"):
            message += " " + source["note"]
    except RobotsDenied as error:
        health.update(status="blocked", message=str(error))
        return [], health
    except urllib.error.HTTPError as error:
        health["message"] = f"Source returned HTTP {error.code}; no access-control workaround attempted."
        return [], health
    except Exception as error:  # One broken source must not stop the others.
        health["message"] = f"{type(error).__name__}: {str(error)[:180]}"
        return [], health
    health.update(status="ok", entries=examined, message=message)
    return entries, health


def normalize(source: dict, entry: dict, start: datetime, now: datetime) -> tuple[dict | None, str]:
    title = plain_text(entry.get("title") or "")[:300]
    if not title or not entry.get("rawUrl"):
        return None, "missingFields"
    published = parse_date(entry.get("rawDate"))
    if published is None:
        return None, "invalidDate"
    if published > now + timedelta(hours=1):
        return None, "futureDate"
    if published < start:
        return None, "outsideWindow"
    try:
        url = canonical_url(entry["rawUrl"], source.get("feed") or source["originUrl"])
    except CollectionError:
        return None, "invalidUrl"
    transcript = entry.get("transcript") or {"status": "not-applicable", "language": None, "text": ""}
    used = transcript["status"] == "used" and bool(transcript.get("text"))
    basis = summarize(transcript["text"] if used else (entry.get("excerpt") or ""))
    summary_text = basis or (NO_DESCRIPTION if source["adapter"] == "youtube" else title)
    item = {
        "id": story_id(url),
        "sourceId": source["id"],
        "sourceName": source["name"],
        "sourceKind": source["kind"],
        "url": url,
        "publishedAt": iso(published),
        "addedAt": iso(now),
        "title": title,
        "summary": summary_text,
        "eli5": eli5(source, title, basis, used),
        "transcript": {"status": transcript["status"], "language": transcript.get("language")},
    }
    if problems(build.AI_STATE, " ".join((title, summary_text, url))):
        return None, "privacyGuard"
    return item, ""


def week_start(moment: datetime) -> datetime:
    local = moment.astimezone(IST)
    return (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def build_digest(items: list[dict], start: datetime, now: datetime) -> dict:
    end = start + timedelta(days=7)
    weekly = sorted(
        (item for item in items if start <= parse_date(item["publishedAt"]) < end),
        key=lambda item: (item["publishedAt"], item["url"]), reverse=True,
    )
    flagged = [item for item in weekly if item["webIqImpact"]["flagged"]]
    ordered = flagged + [item for item in weekly if not item["webIqImpact"]["flagged"]]
    year, week, _ = start.isocalendar()
    complete = now >= end
    sources = Counter(item["sourceName"] for item in weekly)
    return {
        "id": f"{year}-W{week:02d}",
        "label": f"Week of {start.day} {start:%B %Y}",
        "complete": complete,
        "generatedAt": iso(now),
        "windowStart": iso(start),
        "windowEnd": iso(end),
        "totalItems": len(weekly),
        "webIqImpactCount": len(flagged),
        "bySource": dict(sorted(sources.items())),
        "summary": (
            f"{len(weekly)} AI items from {len(sources)} sources{'' if complete else ' so far'}; "
            f"{len(flagged)} flagged for Web IQ impact."
        ),
        "highlights": [
            {
                "title": item["title"], "sourceName": item["sourceName"], "url": item["url"],
                "eli5": item["eli5"], "webIq": item["webIqImpact"]["flagged"],
                "whyItMatters": item["webIqImpact"]["whyItMatters"],
            }
            for item in ordered[:HIGHLIGHTS]
        ],
    }


def rebuild(state: dict, overrides: dict, now: datetime) -> dict:
    """Re-apply the Web IQ rubric/overrides and refresh this week's and last week's digests."""
    state = copy.deepcopy(state)
    for item in state["items"]:
        item["webIqImpact"] = webiq_impact(item, overrides)
    current = week_start(now)
    fresh = [build_digest(state["items"], start, now) for start in (current, current - timedelta(days=7))]
    fresh_ids = {digest["id"] for digest in fresh}
    kept = [digest for digest in state["digests"] if digest["id"] not in fresh_ids]
    state["digests"] = sorted(fresh + kept, key=lambda digest: digest["windowStart"], reverse=True)[:MAX_DIGESTS]
    build.validate_ai_state(state)
    return state


def assemble(previous: dict, sources: list[dict], results: list[tuple[list[dict], dict]], now: datetime, overrides: dict) -> dict:
    build.require(len(results) == len(sources), "AI collector results are incomplete.")
    coverage = [copy.deepcopy(health) for _, health in results]
    successes = sum(health["status"] == "ok" for health in coverage)
    if not successes:
        raise CollectionError("Zero successful AI sources. The previous AI News content and site have not been replaced.")
    start = now - timedelta(days=WINDOW_DAYS)
    seen_urls = {canonical_url(item["url"]) for item in previous["items"]}
    seen_titles = {title_key(item["title"]) for item in previous["items"]}
    added = []
    for source, (entries, _), health in zip(sources, results, coverage):
        build.require(health["sourceId"] == source["id"], "AI source health is associated with the wrong source.")
        if health["status"] != "ok":
            continue
        rejected, candidates = Counter(), []
        for entry in entries:
            item, reason = normalize(source, entry, start, now)
            if item is None:
                rejected[reason] += 1
            elif item["url"] in seen_urls or title_key(item["title"]) in seen_titles:
                rejected["alreadyStored"] += 1
            else:
                seen_urls.add(item["url"])
                seen_titles.add(title_key(item["title"]))
                candidates.append(item)
        candidates.sort(key=lambda item: (item["publishedAt"], item["url"]), reverse=True)
        cap = source.get("maxNewPerRun", MAX_NEW_PER_SOURCE)
        if len(candidates) > cap:
            rejected["sourceCap"] += len(candidates) - cap
        added.extend(candidates[:cap])
        health["added"] = min(len(candidates), cap)
        health["rejected"] = dict(sorted(rejected.items()))
    state = copy.deepcopy(previous)
    state["items"] = sorted(added + state["items"], key=lambda item: (item["publishedAt"], item["url"]), reverse=True)[:MAX_STORED]
    state["lastUpdated"] = iso(now)
    state["lastRun"] = {"checkedAt": iso(now), "successCount": successes, "failureCount": len(coverage) - successes, "coverage": coverage}
    return rebuild(state, overrides, now)


def publish(root: Path, ai_state: dict) -> None:
    settings, grounding_sources = build.configuration(root)
    grounding = build.read_json(root / "data" / "state.json")
    page = build.render(grounding, settings, grounding_sources, root, ai_state=ai_state)
    build.publish_files(grounding, page, root, ai_state=ai_state)


def refresh_ai(root: Path = ROOT, collect_fn=collect_source, clock=lambda: datetime.now(UTC)) -> dict:
    with build.workspace_lock(root):
        sources, overrides, previous = load_sources(root), load_overrides(root), load_state(root)
        now = clock()
        known = {canonical_url(item["url"]) for item in previous["items"]}
        with ThreadPoolExecutor(max_workers=len(sources)) as pool:
            results = list(pool.map(lambda source: collect_fn(source, known, now), sources))
        for _, health in results:
            print(f"{health['sourceId']}: {health['status']} - {health['entries']} entries. {health['message']}")
        state = assemble(previous, sources, results, now, overrides)
        publish(root, state)
        run, digest = state["lastRun"], state["digests"][0]
        print(
            f"Saved AI News: {sum(h['added'] for h in run['coverage'])} new items; {len(state['items'])} stored; "
            f"{run['successCount']}/{len(sources)} sources succeeded. {digest['label']}: {digest['summary']}"
        )
        if run["failureCount"]:
            print("PARTIAL AI COVERAGE: earlier items from failed sources were kept.", file=sys.stderr)
        return state


def digest_only(root: Path = ROOT, clock=lambda: datetime.now(UTC)) -> dict:
    with build.workspace_lock(root):
        state = rebuild(load_state(root), load_overrides(root), clock())
        publish(root, state)
        print(f"Rebuilt Web IQ tags and digests from {len(state['items'])} stored AI items.")
        return state


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Validate AI sources, overrides and saved state; no network or writes.")
    mode.add_argument("--digest-only", action="store_true", help="Re-tag and rebuild weekly digests from stored items; no network.")
    args = parser.parse_args()
    try:
        if args.check:
            load_sources()
            load_overrides()
            load_state()
            print("AI News configuration and saved state are valid.")
        elif args.digest_only:
            digest_only()
        else:
            refresh_ai()
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"AI News refresh failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
