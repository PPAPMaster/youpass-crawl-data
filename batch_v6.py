"""YouPass V6: authenticated Reading discovery and resumable capture.

Uses the listing UI and its observed /v1/quizzes responses; never guesses quiz IDs.
Data stays on the local machine. Requires access permitted by YouPass.
"""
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
from capture import PROFILE, OUT, allowed_response, sanitize
from export_reading import export

ROOT = Path(__file__).resolve().parent
DB = ROOT / "crawl_progress_v6.sqlite3"
DEFAULT_LISTING = "https://youpass.vn/luyen-thi/ielts/reading?quiz_type=quiz&status=unfinished"


def database(path):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS exercises (
        quiz_id TEXT PRIMARY KEY, title TEXT NOT NULL, listing_page INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
        error TEXT NOT NULL DEFAULT '', updated REAL NOT NULL DEFAULT 0
    )""")
    db.commit()
    return db


def add_exercises(db, items, page_number):
    added = 0
    for item in items:
        if not isinstance(item, dict) or item.get("id") is None or not item.get("title"):
            continue
        cursor = db.execute(
            "INSERT OR IGNORE INTO exercises(quiz_id,title,listing_page) VALUES(?,?,?)",
            (str(item["id"]), str(item["title"]), page_number))
        added += cursor.rowcount
    db.commit()
    return added


def counts(db):
    return dict(db.execute("SELECT state, COUNT(*) FROM exercises GROUP BY state"))


def next_exercise(db, retries):
    return db.execute(
        "SELECT quiz_id,title,listing_page,attempts FROM exercises "
        "WHERE state IN ('pending','retry') AND attempts < ? "
        "ORDER BY listing_page, quiz_id LIMIT 1", (retries,)
    ).fetchone()


def mark(db, quiz_id, state, error=""):
    db.execute("UPDATE exercises SET state=?, attempts=attempts+1, error=?, updated=? WHERE quiz_id=?",
               (state, error[:250], time.time(), quiz_id))
    db.commit()


def is_quiz_list(response):
    parsed = urlparse(response.url)
    return (parsed.hostname == "api.youpass.vn" and parsed.path.rstrip("/") == "/v1/quizzes"
            and response.status == 200)


async def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--listing", default=DEFAULT_LISTING)
    ap.add_argument("--discover-only", action="store_true")
    ap.add_argument("--limit", type=int, default=1000)
    ap.add_argument("--max-listings", type=int, default=100)
    ap.add_argument("--delay", type=float, default=5)
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--db", type=Path, default=DB)
    args = ap.parse_args()
    host = urlparse(args.listing)
    if host.scheme != "https" or host.hostname != "youpass.vn" or host.path != "/luyen-thi/ielts/reading":
        ap.error("--listing must be the HTTPS YouPass Reading listing")
    if args.limit < 1 or args.max_listings < 1 or args.delay < 2 or args.retries < 1:
        ap.error("positive limits/retries and delay >= 2 are required")

    db = database(args.db)
    tasks = set()
    capture_total = 0
    list_results = asyncio.Queue()

    async def on_list(response):
        try:
            body = await response.json()
            data = body.get("data", {})
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                await list_results.put(data)
        except Exception as exc:
            print("[LIST RESPONSE ERROR]", type(exc).__name__)

    async def on_quiz(response):
        nonlocal capture_total
        try:
            data = sanitize(await response.json())
            raw = json.dumps(data, sort_keys=True, ensure_ascii=False)
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
            path = urlparse(response.url).path
            slug = re.sub(r"[^a-zA-Z0-9_-]", "_", path.strip("/"))[-70:]
            OUT.mkdir(parents=True, exist_ok=True)
            target = OUT / f"{slug}_{digest}.json"
            if not target.exists():
                await asyncio.to_thread(target.write_text,
                    json.dumps({"source_path": path, "data": data}, ensure_ascii=False, indent=2),
                    encoding="utf-8")
                capture_total += 1
                print("[CAPTURE]", target.name, flush=True)
        except Exception as exc:
            print("[CAPTURE ERROR]", type(exc).__name__, flush=True)

    def listen(response):
        if is_quiz_list(response):
            task = asyncio.create_task(on_list(response))
        elif allowed_response(response.url, response.headers.get("content-type", ""), response.status):
            task = asyncio.create_task(on_quiz(response))
        else:
            return
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def navigate(page, url):
        response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        if response and response.status in (401, 403, 429):
            raise RuntimeError(f"HTTP {response.status}; stopping to respect access limits")
        if "login" in urlparse(page.url).path.lower():
            raise RuntimeError("Login required")
        return response

    async def listing_page(page, number):
        # Navigate via the site's visible pagination rather than guessing API URLs.
        await navigate(page, args.listing)
        await asyncio.sleep(2)
        if number > 1:
            for current in range(1, number):
                next_button = page.locator('a[aria-label="Go to next page"]')
                if not await next_button.count() or not await next_button.first.is_visible():
                    raise RuntimeError(f"Pagination next button missing at page {current}")
                await next_button.first.click(timeout=15000)
                await asyncio.sleep(1)
        await asyncio.sleep(1)


    async def select_practice_mode(page):
        """Start the default Practice mode, regardless of button HTML tag."""
        for attempt in range(20):
            for tab in list(page.context.pages):
                locator = tab.get_by_text(re.compile(r"bắt đầu làm bài", re.I))
                for i in range(min(await locator.count(), 8)):
                    target = locator.nth(i)
                    if not await target.is_visible():
                        continue
                    try:
                        await target.click(timeout=3000)
                        print("[MODE] Clicked Bắt đầu làm bài", flush=True)
                        await asyncio.sleep(2)
                        return
                    except Exception:
                        continue
            await asyncio.sleep(0.5)
        visible = []
        for tab in page.context.pages:
            visible.extend((await tab.locator("button, [role=button]").all_inner_texts())[:40])
        print("[MODE DEBUG] Visible button labels:", [x.strip()[:65] for x in visible], flush=True)
        raise RuntimeError("Bắt đầu làm bài not found or not clickable; screenshot of dialog needed")

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE), channel="chrome", headless=False
        )
        page = context.pages[0] if context.pages else await context.new_page()
        context.on("response", listen)
        try:
            await navigate(page, args.listing)
            await asyncio.to_thread(input, "Sign in if needed; once Reading cards load press ENTER: ")
            # Discovery: visit the site's next-page control and read observed responses.
            await navigate(page, args.listing)
            await asyncio.sleep(3)
            seen_pages = set()
            total = None
            for _ in range(args.max_listings):
                # Wait for response data from the current page; response events may arrive
                # before the UI finishes rendering.
                try:
                    data = await asyncio.wait_for(list_results.get(), timeout=12)
                except asyncio.TimeoutError:
                    print("[DISCOVERY STOP] No quiz-list response received")
                    break
                number = data.get("page")
                if not isinstance(number, int) or number in seen_pages:
                    # Duplicate initial response: seek a new page response.
                    try:
                        while number in seen_pages:
                            data = await asyncio.wait_for(list_results.get(), timeout=5)
                            number = data.get("page")
                    except asyncio.TimeoutError:
                        break
                if not isinstance(number, int) or number in seen_pages:
                    break
                seen_pages.add(number)
                total = data.get("total", total)
                new = add_exercises(db, data["items"], number)
                print(f"[DISCOVER] page={number}, new={new}, total={total}, queued={counts(db)}", flush=True)
                if len(seen_pages) >= args.max_listings or (total and number * int(data.get("page_size") or 20) >= total):
                    break
                next_button = page.locator('a[aria-label="Go to next page"]')
                if not await next_button.count() or not await next_button.first.is_visible():
                    print("[DISCOVERY STOP] Next page not available")
                    break
                await next_button.first.click(timeout=15000)
                await asyncio.sleep(args.delay + random.uniform(0, 1))
            print("[DISCOVERY COMPLETE]", counts(db), flush=True)
            if args.discover_only:
                return

            # Each card has two 'Luyện đề' buttons; prefer the FREE one.
            # A card is selected by its exact title from the observed list response.
            completed = 0
            while completed < args.limit:
                item = next_exercise(db, args.retries)
                if not item:
                    break
                quiz_id, title, listing_number, attempts = item
                before = capture_total
                try:
                    await listing_page(page, listing_number)
                    cards = page.locator("div.p-4.h-full.flex.flex-col")
                    card = cards.filter(has=page.locator("p").filter(has_text=title))
                    if await card.count() != 1:
                        raise RuntimeError(f"Ambiguous/missing card title (matches={await card.count()})")
                    free = card.locator("button").filter(has_text="FREE")
                    if not await free.count():
                        raise RuntimeError("FREE exercise button not found; paid access not attempted")
                    await free.first.click(timeout=15000)
                    await select_practice_mode(page)
                    await asyncio.sleep(5)
                    if tasks:
                        await asyncio.wait(tasks.copy(), timeout=15)
                    if capture_total <= before:
                        raise RuntimeError("No new quiz JSON captured; not marking complete")
                    mark(db, quiz_id, "done")
                    completed += 1
                    print(f"[PROGRESS] completed={completed}/{args.limit}; {counts(db)}", flush=True)
                except Exception as exc:
                    message = str(exc)
                    mark(db, quiz_id, "retry" if attempts + 1 < args.retries else "failed", message)
                    print(f"[RETRY] {quiz_id}: {message[:150]}", flush=True)
                    if any(x in message.lower() for x in ("http 401", "http 403", "http 429", "login required")):
                        break
                await asyncio.sleep(args.delay + random.uniform(0, 2))
            await asyncio.to_thread(export, OUT, ROOT / "exported_reading")
            print("[FINAL]", counts(db), "new JSON:", capture_total, flush=True)
        finally:
            context.remove_listener("response", listen)
            if tasks:
                await asyncio.wait(tasks, timeout=20)
            await context.close()
            db.close()


if __name__ == "__main__":
    asyncio.run(main())
