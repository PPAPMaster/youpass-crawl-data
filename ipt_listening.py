"""Resumable IELTS Prediction Test Listening collector for an account you can access.

Run beside your YouPass scripts. Requires `pip install playwright` and Chrome.
Stores account-specific browser state locally and excludes it from Git.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import random
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parent
BASE = "https://ieltspredictiontest.com"
LIST = BASE + "/ielts-practice-library/listening"
PROFILE = ROOT / "ipt_browser_profile"
DATABASE = ROOT / "ipt_listening.sqlite3"
OUTPUT = ROOT / "ipt_listening_data"
SLUG = re.compile(r"^/ielts-practice-library/([a-z0-9][a-z0-9-]*)$")
STOP_CODES = {401, 403, 429}


def log(*items):
    print(time.strftime("%H:%M:%S"), *items, flush=True)


def open_database(path):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS exercises (
        slug TEXT PRIMARY KEY, detail_url TEXT NOT NULL, title TEXT NOT NULL,
        listing_page INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
        updated REAL NOT NULL DEFAULT 0, question_count INTEGER DEFAULT 0,
        audio_file TEXT DEFAULT ''
    )""")
    db.commit()
    return db


def progress(db):
    return dict(db.execute("SELECT state,count(*) FROM exercises GROUP BY state"))


def atomic_bytes(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(payload)
    tmp.replace(path)


def quiz_from_props(props, expected_slug):
    """Select quiz data without saving the viewer, attempt ID, or account data."""
    post = props.get("post") if isinstance(props, dict) else None
    if not isinstance(post, dict) or post.get("slug") != expected_slug:
        raise ValueError("Quiz slug mismatch or missing page data")
    if post.get("hasAccess") is not True:
        raise PermissionError("Quiz is unavailable to this account")
    fields = post.get("quizFields") or {}
    if "listening" not in [str(x).lower() for x in fields.get("skill") or []]:
        raise ValueError("Quiz is not marked as Listening")
    passages = fields.get("passages") or []
    if not isinstance(passages, list) or not passages:
        raise ValueError("No Listening passages")

    total, missing_explanations = 0, []
    for passage in passages:
        for block in passage.get("questions") or []:
            label = block.get("title") or "untitled group"
            questions = block.get("list_of_questions") or []
            options = block.get("list_of_options") or []
            if questions:
                if not all(isinstance(q, dict) and q.get("correct") is not None for q in questions):
                    raise ValueError("Unverified question answers in " + label)
                total += len(questions)
            elif options:
                if not all(isinstance(o, dict) and isinstance(o.get("correct"), bool) for o in options):
                    raise ValueError("Unverified option answers in " + label)
                if not any(o["correct"] for o in options):
                    raise ValueError("No correct option in " + label)
                match = re.search(r"(\d+)\s*[–-]\s*(\d+)", label)
                if not match or int(match[2]) < int(match[1]):
                    raise ValueError("Unknown question count in " + label)
                total += int(match[2]) - int(match[1]) + 1
            else:
                raise ValueError("No questions or choices in " + label)
            if not any(x.get("content") for x in block.get("explanations") or []):
                missing_explanations.append(label)
    if not total:
        raise ValueError("No verified questions")

    audio_urls = []
    main_audio = (fields.get("audio") or {}).get("node") or {}
    if main_audio.get("mediaItemUrl"):
        audio_urls.append(main_audio["mediaItemUrl"])
    for passage in passages:
        if passage.get("audio_url"):
            audio_urls.append(passage["audio_url"])
    audio_urls = list(dict.fromkeys(audio_urls))
    if not audio_urls:
        raise ValueError("No audio URL")
    for url in audio_urls:
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in {
            "qaezioqosgthhqxzqjyd.supabase.co", "ieltspredictiontest.com", "www.ieltspredictiontest.com"
        }:
            raise ValueError("Unexpected audio host: " + str(parsed.hostname))

    selected = {k: post.get(k) for k in ("id", "slug", "title", "date", "link")}
    selected["quizFields"] = {k: fields.get(k) for k in (
        "skill", "type", "scoreType", "time", "passages", "audio"
    )}
    return {"source": BASE + "/take-the-test/" + expected_slug,
            "post": selected, "validation": {"question_count": total,
            "groups_without_explanations": missing_explanations,
            "transcript_field": "No dedicated field observed; inspect explanations HTML"},
            "audio_urls": audio_urls}


class Gate:
    def __init__(self, interval, jitter):
        self.interval = interval
        self.jitter = jitter
        self.lock = asyncio.Lock()
        self.next_time = 0.0

    async def wait(self):
        async with self.lock:
            await asyncio.sleep(max(0, self.next_time - time.monotonic()))
            self.next_time = time.monotonic() + self.interval + random.uniform(0, self.jitter)


async def goto(page, url, gate, stop):
    await gate.wait()
    resp = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    if resp and resp.status in STOP_CODES:
        stop.set()
        raise PermissionError("Site response HTTP " + str(resp.status))
    if "/account/login" in page.url:
        stop.set()
        raise PermissionError("Sign-in needed for " + url)
    return resp


async def discover(page, db, gate, stop, max_pages):
    seen = set()
    first_slug = None
    for number in range(1, max_pages + 1):
        if stop.is_set():
            return
        if number > 1:
            next_button = page.get_by_role("button", name="chevron_right")
            if not await next_button.count() or not await next_button.is_enabled():
                return
            await gate.wait()
            await next_button.click(timeout=15000)
            await page.wait_for_url(re.compile(r"[?&]page=" + str(number) + r"(?:&|$)"), timeout=15000)
            if first_slug:
                await page.wait_for_function("""old => {
                    const a = [...document.querySelectorAll('a[href^="/ielts-practice-library/"]')]
                        .find(a => /[a-z0-9]-[a-z0-9-]+$/.test(a.getAttribute('href') || ''));
                    return a && !a.getAttribute('href').endsWith('/' + old);
                }""", arg=first_slug, timeout=15000)
        # The catalog fills its cards after the page itself has loaded.
        await page.wait_for_function(r"""() => [...document.querySelectorAll(
            'a[href^="/ielts-practice-library/"]')].some(a =>
            /^\/ielts-practice-library\/[a-z0-9]+(?:-[a-z0-9]+)+$/.test(
                new URL(a.href).pathname))""", timeout=20000)
        links = await page.locator('a[href*="/ielts-practice-library/"]').evaluate_all(
            "els => els.map(a => ({url:a.href,title:(a.querySelector('h3')?.textContent || a.textContent || '').trim()}))")
        new = 0
        matched = 0
        page_first = None
        for item in links:
            parsed = urlparse(item["url"])
            match = SLUG.fullmatch(parsed.path)
            if parsed.hostname not in {"ieltspredictiontest.com", "www.ieltspredictiontest.com"} or not match:
                continue
            slug = match[1]
            if slug in {"listening", "reading"}:
                continue
            matched += 1
            if page_first is None:
                page_first = slug
            if slug in seen:
                continue
            seen.add(slug)
            title = item["title"][:250] or slug
            new += db.execute("INSERT OR IGNORE INTO exercises(slug,detail_url,title,listing_page) VALUES(?,?,?,?)",
                              (slug, BASE + parsed.path, title, number)).rowcount
        db.commit()
        log(f"[DISCOVER] page={number}, new={new}, queue={progress(db)}")
        first_slug = page_first
        if not matched:
            return


async def audio_download(ctx, url, slug, ordinal, gate, stop):
    await gate.wait()
    resp = await ctx.request.get(url, timeout=45000)
    if resp.status in STOP_CODES:
        stop.set()
        raise PermissionError("Audio HTTP " + str(resp.status))
    if not resp.ok:
        raise RuntimeError("Audio HTTP " + str(resp.status))
    ctype = (resp.headers.get("content-type") or "").lower()
    if "audio/" not in ctype and "octet-stream" not in ctype:
        raise ValueError("Unexpected audio type " + ctype[:60])
    length = int(resp.headers.get("content-length") or 0)
    if length > 120_000_000:
        raise ValueError("Audio exceeds 120MB")
    payload = await resp.body()
    if not 1_000 < len(payload) <= 120_000_000:
        raise ValueError("Audio payload missing or too large")
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix not in {".mp3", ".m4a", ".wav", ".ogg", ".aac", ".opus"}:
        suffix = ".bin"
    name = f"{slug}_{ordinal}_{hashlib.sha256(payload).hexdigest()[:12]}{suffix}"
    target = OUTPUT / "audio" / name
    if not target.exists():
        await asyncio.to_thread(atomic_bytes, target, payload)
    return {"file": "audio/" + name, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}


async def collect(ctx, slug, detail_url, gate, stop, index):
    page = await ctx.new_page()
    try:
        log(f"[W{index} DETAIL] {slug}")
        await goto(page, detail_url, gate, stop)
        link = page.get_by_role("link", name="Làm bài").first
        href = await link.get_attribute("href", timeout=15000)
        expected = "/take-the-test/" + slug
        if not href or urlparse(href).path != expected:
            raise ValueError("Missing matching practice link")
        log(f"[W{index} TEST] {slug}")
        await goto(page, BASE + expected, gate, stop)
        await page.locator("#__NEXT_DATA__").wait_for(timeout=15000)
        props = await page.locator("#__NEXT_DATA__").evaluate(
            "node => JSON.parse(node.textContent).props.pageProps")
        result = quiz_from_props(props, slug)
        audios = []
        for ordinal, url in enumerate(result.pop("audio_urls"), 1):
            log(f"[W{index} AUDIO] {slug} ({ordinal})")
            audios.append(await audio_download(ctx, url, slug, ordinal, gate, stop))
        result["audio"] = audios
        output = OUTPUT / "quizzes" / (slug + ".json")
        await asyncio.to_thread(atomic_bytes, output,
                                json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8"))
        return result["validation"]["question_count"], ",".join(a["file"] for a in audios)
    finally:
        await page.close()


async def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=12, help="Maximum distinct quizzes for this run")
    ap.add_argument("--max-pages", type=int, default=28)
    ap.add_argument("--delay", type=float, default=2)
    ap.add_argument("--jitter", type=float, default=1)
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--skip-discovery", action="store_true")
    ap.add_argument("--discover-only", action="store_true")
    ap.add_argument("--retry-failed", action="store_true", help="Reset failed items after fixing their cause")
    args = ap.parse_args()
    if not 1 <= args.workers <= 6 or args.limit < 1 or args.max_pages < 1 or args.delay < 1 or args.jitter < 0 or args.retries < 1:
        ap.error("workers 1-6, delay >= 1, and positive limits required")
    db = open_database(DATABASE)
    db.execute("UPDATE exercises SET state='retry' WHERE state='running'")
    if args.retry_failed:
        db.execute("UPDATE exercises SET state='retry',attempts=0,error='' WHERE state='failed'")
    db.commit()
    stop = asyncio.Event()
    gate = Gate(args.delay, args.jitter)
    try:
        async with async_playwright() as p:
            ctx = await p.chromium.launch_persistent_context(
                str(PROFILE), channel="chrome", headless=False)
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await gate.wait()
                response = await page.goto(LIST, wait_until="domcontentloaded", timeout=45000)
                if response and response.status in STOP_CODES:
                    stop.set()
                    raise PermissionError("Listing HTTP " + str(response.status))
                viewer = await page.locator("#__NEXT_DATA__").evaluate(
                    "node => JSON.parse(node.textContent).props.pageProps.masterData?.viewer || null")
                if not viewer:
                    await gate.wait()
                    await page.goto(BASE + "/account/login?redirect=%2Fielts-practice-library%2Flistening",
                                    wait_until="domcontentloaded", timeout=45000)
                    await asyncio.to_thread(input, "Sign in in Chrome, then press ENTER here: ")
                    await goto(page, LIST, gate, stop)
                    viewer = await page.locator("#__NEXT_DATA__").evaluate(
                        "node => JSON.parse(node.textContent).props.pageProps.masterData?.viewer || null")
                    if not viewer:
                        log("[STOP] Signed-in session was not detected")
                        return
                if not args.skip_discovery:
                    await discover(page, db, gate, stop, args.max_pages)
                log("[QUEUE]", progress(db))
                if args.discover_only or stop.is_set():
                    return
                rows = db.execute("""SELECT slug,detail_url FROM exercises
                    WHERE state IN ('pending','retry') AND attempts < ?
                    ORDER BY listing_page,slug LIMIT ?""", (args.retries, args.limit)).fetchall()
                if not rows:
                    log("[EMPTY] No eligible exercises; use --max-pages to discover more")
                    return
                async def attempt(row, index):
                    slug, url = row
                    for turn in range(args.retries):
                        if stop.is_set():
                            return False
                        db.execute("UPDATE exercises SET state='running',attempts=attempts+1,updated=? WHERE slug=?",
                                   (time.time(), slug))
                        db.commit()
                        try:
                            count, audio = await collect(ctx, slug, url, gate, stop, index)
                            db.execute("""UPDATE exercises SET state='done',error='',question_count=?,audio_file=?,updated=?
                                          WHERE slug=?""", (count, audio, time.time(), slug))
                            db.commit()
                            log(f"[W{index} DONE] {slug}, questions={count}, {progress(db)}")
                            return True
                        except PermissionError as exc:
                            stop.set()
                            error = str(exc)
                        except Exception as exc:
                            error = f"{type(exc).__name__}: {str(exc).splitlines()[0][:140]}"
                        attempts = db.execute("SELECT attempts FROM exercises WHERE slug=?", (slug,)).fetchone()[0]
                        state = "failed" if attempts >= args.retries else "retry"
                        db.execute("UPDATE exercises SET state=?,error=?,updated=? WHERE slug=?",
                                   (state, error, time.time(), slug))
                        db.commit()
                        log(f"[W{index} {state.upper()}] {slug}: {error}")
                        if stop.is_set() or state == "failed":
                            return False
                        await asyncio.sleep(min(30, 5 * (turn + 1)))
                    return False

                # First exercise validates this account and page shape before opening six tabs.
                if not await attempt(rows[0], 1):
                    log("[STOP] Pilot failed. Remaining exercises are untouched.")
                    return
                queue = asyncio.Queue()
                for row in rows[1:]:
                    queue.put_nowait(row)
                async def worker(index):
                    while not queue.empty() and not stop.is_set():
                        try:
                            row = queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        try:
                            await attempt(row, index)
                        finally:
                            queue.task_done()
                await asyncio.gather(*(worker(i) for i in range(1, args.workers+1)))
                log("[FINAL]", progress(db), "output", OUTPUT)
            finally:
                try:
                    await ctx.close()
                except Exception as exc:
                    log("[CLOSE]", type(exc).__name__)
    except KeyboardInterrupt:
        log("[INTERRUPTED] Run again to resume the queue")
    finally:
        db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("[INTERRUPTED] Progress saved. Run again to resume")
