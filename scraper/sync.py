#!/usr/bin/env python3
"""Sync the newest N stories into docs/data/ as static JSON for the PWA.

Pipeline
  1. walk the product sitemaps newest-first until N stories are collected
  2. fetch only pages whose lastmod changed (resumable via build/state.json)
  3. build a slug -> category map from the category archive listings
  4. write docs/data/index.json + docs/data/s/<story>.json, pruning outside the window

Usage
  python scraper/sync.py                 # full sync (default window 150)
  python scraper/sync.py --window 60
  python scraper/sync.py --no-categories
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nil  # noqa: E402
import scrape  # noqa: E402
from scrape import (BUILD, RAW, fetch, log, load_state,  # noqa: E402
                    product_sitemap_count, product_sitemap_url)

ROOT = os.path.dirname(BUILD)
DOCS = os.path.join(ROOT, "docs")
DATA = os.path.join(DOCS, "data")
STORE = os.path.join(DATA, "s")

# fetch this many extra stories so the quality gates can drop a few spam/manual
# pages without shrinking the window the user asked for
OVERFETCH = 15
CATEGORIES = ["news", "sport", "funny", "nature", "history",
              "interesting", "information", "exercises"]


# --------------------------------------------------------------------------- #
# 1. discover the newest stories
# --------------------------------------------------------------------------- #
def story_id_of(url: str) -> str:
    return re.sub(r"-level-\d/?$", "", url.rstrip("/").split("/products/")[-1])


def collect_newest(story_window: int):
    """Return ([(url, lastmod)], {url: image}) for every level page of the newest
    story_window stories.

    Sitemap chunks are numbered oldest -> newest and, inside a chunk, entries run
    oldest -> newest, so walking chunks downwards and reversing each one gives a
    newest-first stream.  The three levels of one story are NOT adjacent in that
    stream, so the window is chosen on distinct story ids first and every page of
    a selected story is then taken -- otherwise a story can arrive half-fetched.
    """
    target = int(story_window * 1.5)          # headroom so no story is cut off
    uniq: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    seen_stories: list[str] = []
    images: dict[str, str] = {}

    # sitemap chunks are numbered oldest -> newest; products-sitemap.xml is the oldest
    for idx in range(product_sitemap_count(), 0, -1):
        url = product_sitemap_url(idx)
        xml = fetch(url)
        if not xml:
            log(f"  !! could not fetch {url}")
            continue
        order: list[tuple[str, str]] = []
        for e in re.findall(r"<url>(.*?)</url>", xml, re.S):
            m = re.search(r"<loc>(.*?)</loc>", e)
            if not m:
                continue
            u = m.group(1).strip()
            if "/products/" not in u or not re.search(r"-level-\d/?$", u):
                continue
            lm = re.search(r"<lastmod>(.*?)</lastmod>", e)
            order.append((u, lm.group(1).strip() if lm else ""))
            im = re.search(r"<image:loc>(.*?)</image:loc>", e)
            if im:
                images.setdefault(u, im.group(1).strip())
        order.reverse()                        # newest first inside the chunk
        for u, lm in order:
            if u in seen_urls:
                continue
            seen_urls.add(u)
            uniq.append((u, lm))
            sid = story_id_of(u)
            if sid not in seen_stories:
                seen_stories.append(sid)
        log(f"  chunk {idx}: {len(order)} pages, {len(seen_stories)} distinct stories so far")
        if len(seen_stories) >= target:
            break

    picked = seen_stories[:story_window]
    keep = set(picked)
    sel = [(u, lm) for u, lm in uniq if story_id_of(u) in keep]
    by_story: dict[str, set[int]] = {}
    for u, _ in sel:
        m = re.search(r"-level-(\d)/?$", u)
        if m:
            by_story.setdefault(story_id_of(u), set()).add(int(m.group(1)))
    thin = {s: sorted(lv) for s, lv in by_story.items() if len(lv) < 3}
    if thin:
        log(f"  note: {len(thin)} stories have fewer than 3 levels: "
            f"{list(thin.items())[:6]}")
    return sel, images


# --------------------------------------------------------------------------- #
# 2. fetch pages
# --------------------------------------------------------------------------- #
def raw_path(url: str) -> str:
    slug = url.rstrip("/").split("/products/")[-1]
    return os.path.join(RAW, slug.replace("/", "_") + ".json")


def fetch_one(url: str, lastmod: str, state: dict) -> str:
    dst = raw_path(url)
    if os.path.exists(dst):
        try:
            with open(dst, encoding="utf-8") as fh:
                old = json.load(fh)
                if old.get("_lastmod") == lastmod and not old.get("_audio_pending"):
                    return "skip"
        except Exception:
            pass
    html = fetch(url)
    if html is None:
        return "fail"
    try:
        rec = nil.parse_page(url, html)
    except Exception as e:  # noqa: BLE001
        log("  parse error", url, e)
        return "fail"
    if not rec["paragraphs"] or not rec["title"]:
        # the site answers unknown product URLs with a 200 redirect to the homepage,
        # so a missing article title/body means "not a product page", not "empty story"
        log("  !! not a product page (soft 404?):", url)
        return "empty"
    rec["_lastmod"] = lastmod
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rec, fh, ensure_ascii=False)
    os.replace(tmp, dst)
    return "ok"


# The site shows GitHub's runners a human-verification page instead of a story,
# but not its RSS feed, which is meant for programs and carries the full text of
# all three levels. Paged, so a run that missed a few days can still catch up.
FEED = "https://www.newsinlevels.com/feed/?post_type=product"
MAX_FEED_PAGES = 30


def _write_raw(url: str, rec: dict, lastmod: str):
    dst = raw_path(url)
    rec["_lastmod"] = lastmod
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rec, fh, ensure_ascii=False)
    os.replace(tmp, dst)


def audio_pending(url: str) -> bool:
    try:
        with open(raw_path(url), encoding="utf-8") as fh:
            return bool(json.load(fh).get("_audio_pending"))
    except (OSError, ValueError):
        return False


def fetch_from_feed(todo, images: dict, tracks: dict, retry=frozenset()):
    """Build the raw records for ``todo`` from the RSS feed instead of the pages.

    Returns ({url: "ok" | "empty" | "no-audio" | "not-in-feed"}, {story_id: category}).

    About one story in five is an old one re-posted with its old recording, which
    has long dropped out of the 500-item SoundCloud feed. Such a page is written
    without audio and flagged _audio_pending: the text goes out now, and every
    later run tries again (a --source pages run on an unchallenged network fills
    it in).
    """
    result: dict[str, str] = {}
    cats: dict[str, str] = {}
    # a page already published without audio needs no feed request: its title is on
    # disk, and the podcast feed is the only place its audio could turn up
    for u, lm in todo:
        if u not in retry:
            continue
        with open(raw_path(u), encoding="utf-8") as fh:
            rec = json.load(fh)
        track = tracks.get(nil.norm_title(rec.get("title")))
        if track:
            rec["audio"] = {"type": "soundcloud", "track": track, "secret": None}
            rec.pop("_audio_pending", None)
            _write_raw(u, rec, lm)
        result[u] = "ok" if track else "no-audio"
    want = {u.rstrip("/"): (u, lm) for u, lm in todo if u not in retry}
    for page in range(1, MAX_FEED_PAGES + 1):
        if not want:
            break
        xml = fetch(FEED if page == 1 else f"{FEED}&paged={page}", tries=2)
        items = nil.feed_stories(xml) if xml else []
        if not items:
            break
        for it in items:
            if it["category"] and it["category"].lower() in CATEGORIES:
                cats.setdefault(story_id_of(it["url"]), it["category"].lower())
            hit = want.pop(it["url"].rstrip("/"), None)
            if not hit:
                continue
            u, lm = hit
            audio = None
            track = tracks.get(nil.norm_title(it["title"]))
            if track:
                audio = {"type": "soundcloud", "track": track, "secret": None}
            elif os.path.exists(raw_path(u)):
                # an edited page keeps the audio it already had
                with open(raw_path(u), encoding="utf-8") as fh:
                    audio = json.load(fh).get("audio")
            rec = nil.parse_feed_item(it, audio, images.get(u))
            if not rec["paragraphs"] or not rec["title"]:
                result[u] = "empty"
                continue
            if not audio:
                rec["_audio_pending"] = True
            _write_raw(u, rec, lm)
            result[u] = "ok" if audio else "no-audio"
    for u, _lm in want.values():
        result[u] = "not-in-feed"
    return result, cats


# --------------------------------------------------------------------------- #
# 3. categories
# --------------------------------------------------------------------------- #
CAT_MAP = os.path.join(BUILD, "categories.json")


def _listing_items(html: str):
    """[(story_slug, 'YYYY-MM-DD')] from one category archive page."""
    out = []
    for blk in re.findall(r'<div class="news-block">(.*?)(?=<div class="news-block">|</div>\s*</div>\s*</div>)',
                          html, re.S):
        m = re.search(r'<h3><a href="([^"]+/products/[^"]+)"', blk)
        d = re.search(r'<div class="news-excerpt">\s*<p>(\d{2})-(\d{2})-(\d{4})', blk)
        if not (m and d):
            continue
        out.append((story_id_of(m.group(1)), f"{d.group(3)}-{d.group(2)}-{d.group(1)}"))
    return out


def crawl_categories(before_date: str, workers: int = 8) -> dict:
    """Map story slug -> category by walking each archive newest-first.

    Stops as soon as a page runs past ``before_date`` (the oldest date in our
    window), so a daily run reads ~50 pages instead of the whole archive.
    """
    mapping: dict[str, str] = {}

    def walk(cat: str):
        got = {}
        for page in range(1, 65):
            url = (f"https://www.newsinlevels.com/category/{cat}/" if page == 1
                   else f"https://www.newsinlevels.com/category/{cat}/page/{page}/")
            html = fetch(url, tries=2)
            if not html:
                break
            items = _listing_items(html)
            if not items:
                break
            for slug, d in items:
                got.setdefault(slug, (cat, d))
            if min(d for _, d in items) < before_date:
                break
        return got

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for got in ex.map(walk, CATEGORIES):
            for slug, (cat, _d) in got.items():
                mapping.setdefault(slug, cat)
    log(f"  categories: {len(mapping)} slugs mapped")
    return mapping


# --------------------------------------------------------------------------- #
# 4. durations from the SoundCloud podcast feed (free, covers ~167 stories)
# --------------------------------------------------------------------------- #
def podcast_feed():
    """({track: seconds}, {normalised title: track}) from the SoundCloud podcast feed."""
    xml = fetch("https://feeds.soundcloud.com/users/soundcloud:users:1060338772/sounds.rss")
    if not xml:
        return {}, {}
    durations, tracks = {}, {}
    for it in re.findall(r"<item>(.*?)</item>", xml, re.S):
        enc = re.search(r'<enclosure[^>]*url="[^"]*?/stream/(\d+)-', it)
        if not enc:
            continue
        title = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", it, re.S)
        if title:
            tracks.setdefault(nil.norm_title(title.group(1)), enc.group(1))
        dur = re.search(r"<itunes:duration>(.*?)</itunes:duration>", it)
        if not dur:
            continue
        parts = [int(p) for p in dur.group(1).split(":") if p.strip().isdigit()]
        secs = 0
        for p in parts:
            secs = secs * 60 + p
        durations[enc.group(1)] = secs
    return durations, tracks


# --------------------------------------------------------------------------- #
# 5. build the static data
# --------------------------------------------------------------------------- #
def title_without_level(title: str, level: int) -> str:
    if not title:
        return ""
    for dash in ("–", "—", "-"):
        suffix = f" {dash} level {level}"
        if title.endswith(suffix):
            return title[: -len(suffix)].strip()
    return re.sub(r"\s*[-–—]\s*level\s*\d\s*$", "", title, flags=re.I).strip()


# pages that exist under /products/ but are not news stories
NON_NEWS_SLUGS = {"how-to-use-news-in-levels"}


def looks_non_english(title: str) -> bool:
    """Guard against injected spam: real stories have Latin-script titles.

    The site has been hit by SEO injection (a Turkish article about shrinking
    PDFs showed up under /products/), so anything whose letters are mostly
    outside Latin ranges is dropped rather than shipped into the reader.
    """
    letters = [c for c in (title or "") if c.isalpha()]
    if len(letters) < 4:
        return True
    outside_latin = sum(1 for c in letters if ord(c) > 0x024F)   # past Latin Extended-B
    return outside_latin / len(letters) > 0.20


def level_has_audio(rec: dict) -> bool:
    return bool((rec.get("audio") or {}).get("track"))


def prepare_stories(story_records: dict, categories: dict, durations: dict, window: int):
    """Pure: apply the quality gates and cut the window. Writes nothing."""
    stories, payloads, dropped = [], {}, []
    for sid, levels in story_records.items():
        base = levels.get(1) or next(iter(levels.values()))
        title = title_without_level(base.get("title"), base.get("level") or 1)

        # --- quality gates -------------------------------------------------
        if sid in NON_NEWS_SLUGS:
            dropped.append((sid, "not a news page"))
            continue
        if looks_non_english(title):
            dropped.append((sid, "title is not Latin-script (spam?)"))
            continue
        if (not any(level_has_audio(r) for r in levels.values())
                and not any(r.get("_audio_pending") for r in levels.values())):
            dropped.append((sid, "no audio on any level"))
            continue

        entry = {
            "id": sid,
            "title": title,
            "date": base.get("date"),
            "cat": categories.get(sid),
            "img": base.get("image"),
            "lv": sorted(levels),
            "noaud": sorted(lv for lv, r in levels.items() if not level_has_audio(r)),
            "dur": {},
        }
        for lv, rec in levels.items():
            tr = (rec.get("audio") or {}).get("track")
            if tr and tr in durations:
                entry["dur"][str(lv)] = durations[tr]
        stories.append(entry)
        payloads[sid] = {
            "id": entry["id"],
            "title": entry["title"],
            "date": entry["date"],
            "cat": entry["cat"],
            "img": entry["img"],
            "levels": {
                str(lv): {
                    "url": rec.get("url"),
                    "paragraphs": rec.get("paragraphs") or [],
                    "words": rec.get("words") or [],
                    "audio": rec.get("audio"),
                } for lv, rec in levels.items()
            },
        }

    stories.sort(key=lambda s: (s["date"] or "", s["id"]), reverse=True)
    stories = stories[:window]
    return stories, payloads, dropped


def check_publishable(stories, story_records, window) -> list:
    """Refuse obviously broken syncs *before* anything is written."""
    problems = []
    if len(stories) < max(10, int(window * 0.6)):
        problems.append(f"only {len(stories)} of ~{window} stories built")
    dated = [r[1]["date"] for r in story_records.values()
             if (r.get(1) or {}).get("date")]
    if not dated:
        problems.append("no story carries a date")
    else:
        newest = max(dated)
        age = (time.time() - time.mktime(time.strptime(newest, "%Y-%m-%d"))) / 86400
        if age > 21:
            problems.append(f"newest story is {age:.0f} days old ({newest})")
    return problems


def write_data(stories, payloads, window):
    os.makedirs(STORE, exist_ok=True)
    for f in os.listdir(STORE):
        if f.endswith(".json"):
            os.remove(os.path.join(STORE, f))
    for s in stories:
        with open(os.path.join(STORE, f"{s['id']}.json"), "w", encoding="utf-8") as fh:
            json.dump(payloads[s["id"]], fh, ensure_ascii=False)
    index = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "count": len(stories),
        "window": window,
        "categories": CATEGORIES,
        "stories": stories,
    }
    with open(os.path.join(DATA, "index.json"), "w", encoding="utf-8") as fh:
        json.dump(index, fh, ensure_ascii=False, separators=(",", ":"))
    return index


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--window", type=int, default=150)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--no-categories", action="store_true")
    ap.add_argument("--no-prune-raw", action="store_true")
    ap.add_argument("--source", choices=("pages", "feed"), default="pages",
                    help="where story text comes from: the pages themselves, or the "
                         "RSS feed (for networks the site challenges, like CI)")
    args = ap.parse_args()

    os.makedirs(RAW, exist_ok=True)
    failed_txt = os.path.join(BUILD, "failed.txt")
    if os.path.exists(failed_txt):            # never report a previous run's failures
        os.remove(failed_txt)
    state = load_state()

    log(f"==> discovering newest {args.window} stories (+{OVERFETCH} headroom for filtering)")
    urls, images = collect_newest(args.window + OVERFETCH)
    story_slugs = {re.sub(r"-level-\d/?$", "", u.rstrip("/").split("/products/")[-1])
                   for u, _ in urls}
    log(f"==> {len(urls)} pages for {len(story_slugs)} stories")

    todo = [(u, lm) for u, lm in urls if state.get(u) != lm or not os.path.exists(raw_path(u))]
    # pages published without audio: retrying them is not a failure if it fails again
    queued = {u for u, _ in todo}
    retry = {u for u, _ in urls if u not in queued and audio_pending(u)}
    todo += [(u, lm) for u, lm in urls if u in retry]
    log(f"==> {len(todo)} pages need fetching ({len(retry)} retried for audio)")
    log("==> fetching podcast feed")
    durations, tracks = podcast_feed()
    log(f"==> {len(durations)} track durations, {len(tracks)} titles known")
    counts = {"ok": 0, "skip": 0, "fail": 0, "empty": 0}
    failed = []
    feed_cats: dict[str, str] = {}
    if todo and args.source == "feed":
        t0 = time.time()
        result, feed_cats = fetch_from_feed(todo, images, tracks, retry)
        for u, lm in todo:
            r = result[u]
            if r in ("ok", "no-audio"):
                counts[r] = counts.get(r, 0) + 1
                state[u] = lm
            elif u in retry:
                counts["retry-missed"] = counts.get("retry-missed", 0) + 1
            elif r == "empty":
                counts["empty"] += 1
                failed.append(u)
            else:
                counts[r] = counts.get(r, 0) + 1
                failed.append(u)
        log(f"==> built from the feed in {time.time()-t0:.0f}s {counts}")
    elif todo:
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            for (u, lm), r in zip(todo, ex.map(lambda a: fetch_one(*a, state), todo)):
                counts[r] += 1
                # "empty" is a page listed in the sitemap that parsed to nothing: in
                # practice a markup change on the site, which is exactly how every new
                # story went missing in Nov 2026 while the runs stayed green
                if r in ("fail", "empty") and u not in retry:
                    failed.append(u)
                else:
                    state[u] = lm
        log(f"==> fetched in {time.time()-t0:.0f}s {counts}")
    with open(os.path.join(BUILD, "state.json"), "w", encoding="utf-8") as fh:
        json.dump(state, fh)

    # group raw records by story
    story_records: dict[str, dict[int, dict]] = {}
    for u, _ in urls:
        p = raw_path(u)
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8") as fh:
            rec = json.load(fh)
        sid, lv = rec["story_id"], rec["level"]
        if sid and lv:
            story_records.setdefault(sid, {})[lv] = rec
    log(f"==> {len(story_records)} stories parsed from disk")

    before = min((r.get("date") or "9999") for lv in story_records.values() for r in lv.values())
    categories = {}
    if not args.no_categories and os.path.exists(CAT_MAP):
        with open(CAT_MAP, encoding="utf-8") as fh:
            categories = json.load(fh)
    if not args.no_categories:
        log(f"==> crawling category archives (window starts {before})")
        fresh = crawl_categories(before)
        categories.update(fresh)
    for sid, cat in feed_cats.items():     # the archives are challenged in CI too
        categories.setdefault(sid, cat)
    if not args.no_categories:
        with open(CAT_MAP, "w", encoding="utf-8") as fh:
            json.dump(categories, fh)
    log(f"==> {sum(1 for s in story_records if s in categories)}/{len(story_records)} stories have a category")

    # --- decide what to publish BEFORE touching docs/ -----------------------
    stories, payloads, dropped = prepare_stories(
        story_records, categories, durations, args.window)
    if dropped:
        log(f"==> dropped {len(dropped)} non-story pages:")
        for sid, why in dropped[:10]:
            log(f"      - {sid[:60]} ({why})")

    problems = check_publishable(stories, story_records, args.window)
    if problems:
        log("!! ABORT — refusing to publish, docs/ left untouched:")
        for p in problems:
            log("     -", p)
        sys.exit(2)

    idx = write_data(stories, payloads, args.window)
    size = sum(os.path.getsize(os.path.join(STORE, f)) for f in os.listdir(STORE))
    log(f"==> wrote {idx['count']} stories, data/s = {size/1024:.0f} KB, "
        f"index.json = {os.path.getsize(os.path.join(DATA,'index.json'))/1024:.0f} KB")
    newest = max(r[1]["date"] for r in story_records.values()
                 if (r.get(1) or {}).get("date"))
    log(f"==> ok: {idx['count']} stories, newest {newest}")

    # The data above is still published -- a stale list beats an empty one -- but a
    # run that could not fetch pages must not look like a healthy one. The workflow
    # turns a non-empty build/failed.txt into a failed run.
    if failed:
        with open(failed_txt, "w", encoding="utf-8") as fh:
            fh.write("\n".join(failed))
        log(f"==> {len(failed)} failures -> build/failed.txt")
        gated = sum(1 for u in failed if u in scrape.GATED)
        if gated:
            log(f"::error::{gated} pages were answered with the site's human-verification "
                "page (X-Nil-Gate)")
        if counts["empty"]:
            log(f"::error::{counts['empty']} pages fetched but parsed without a title or body (or without a known end-of-story marker) "
                "-- has the site's markup changed? (nil.parse_page)")
        if counts.get("not-in-feed"):
            log(f"::error::{counts['not-in-feed']} pages were not found within "
                f"{MAX_FEED_PAGES} pages of the RSS feed")
        other = len(failed) - gated - counts["empty"] - counts.get("not-in-feed", 0)
        if other > 0:
            log(f"::error::{other} pages could not be fetched")
    pending = sorted({story_id_of(u) for u, _ in urls if audio_pending(u)})
    if pending:
        log(f"::warning::{len(pending)} stories published without audio for now "
            f"(re-posted, recording older than the SoundCloud feed): {', '.join(pending[:8])}")
    if idx["count"] < args.window:
        log(f"::warning::only {idx['count']} of {args.window} stories in the window")


if __name__ == "__main__":
    main()
