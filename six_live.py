"""Six async workers for the existing V6 folder. Run one crawler at a time."""
import argparse
import asyncio
import hashlib
import json
import random
import re
import time
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from playwright.async_api import async_playwright
from batch_v6 import DEFAULT_LISTING, database, add_exercises, counts, is_quiz_list
from capture import OUT, PROFILE, sanitize, allowed_response
from export_reading import export

ROOT = Path(__file__).resolve().parent
DB = ROOT / "crawl_progress_v6.sqlite3"


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


def save(body, key, folder):
    data = sanitize(body)
    quiz = data.get("data") or {}
    if isinstance(quiz.get("data"), dict):
        data, quiz = quiz, quiz["data"]
    if str(quiz.get("id")) != key or not quiz.get("parts"):
        return 0
    count = 0
    for part in quiz["parts"]:
        if not part.get("content") and not part.get("passage"):
            return 0
        for group in part.get("question_sets") or []:
            questions = group.get("questions") or []
            if not questions or not all(isinstance(q, dict) and q for q in questions):
                return 0
            if group.get("question_count") and int(group["question_count"]) != len(questions):
                return 0
            count += len(questions)
    if not count:
        return 0
    folder.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True).encode()
    name = f'v1_quizzes_{key}_{hashlib.sha256(raw).hexdigest()[:16]}.json'
    target = folder / name
    if not target.exists():
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps({"source_path": f"/v1/quizzes/{key}", "data": data},
                                  ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
    return count


async def capture(page, key, folder, stop):
    received = asyncio.Queue()

    def listen(response):
        if urlparse(response.url).path.rstrip("/") != f"/v1/quizzes/{key}":
            return
        if response.status in (401, 403, 429) and urlparse(response.url).hostname == "api.youpass.vn":
            stop.set()
            received.put_nowait(None)
        elif allowed_response(response.url, response.headers.get("content-type", ""), response.status):
            received.put_nowait(response)

    page.on("response", listen)
    try:
        result = await page.goto(f"https://e-learning.youpass.vn/practice/reading/{key}",
                                 wait_until="commit", timeout=15000)
        if result and result.status in (401, 403, 429):
            stop.set()
            raise RuntimeError(f"HTTP {result.status}")
        deadline = time.monotonic() + 18
        best = 0
        while True:
            try:
                resp = await asyncio.wait_for(received.get(), max(.01, deadline-time.monotonic()))
            except asyncio.TimeoutError:
                if best:
                    return best
                if "login" in page.url or "accounts.google." in page.url:
                    stop.set()
                raise RuntimeError("No verified quiz response on " + urlparse(page.url).path[:80])
            if resp is None:
                raise RuntimeError("Quiz access denied or rate limited")
            n = await asyncio.to_thread(save, await resp.json(), key, folder)
            if n and not best:
                deadline = time.monotonic() + 3
            best = max(n, best)
            if time.monotonic() >= deadline and best:
                return best
    finally:
        page.remove_listener("response", listen)


async def run(ctx, db, limit, delay=2, jitter=1, prompt=True):
    listing = ctx.pages[0] if ctx.pages else await ctx.new_page()
    pages = asyncio.Queue()
    stop = asyncio.Event()
    run_id = uuid4().hex[:12]
    raw = OUT / ("six_" + run_id)
    dest = ROOT / "exported_reading" / ("six_" + run_id)
    jobs = asyncio.Queue(maxsize=6)
    gate = asyncio.Lock()
    next_launch = 0
    done = attempts = 0
    ready = asyncio.Event()
    reserved = set()
    retry = {}

    def response(r):
        if is_quiz_list(r):
            pages.put_nowait(r)
        elif (urlparse(r.url).hostname == "api.youpass.vn" and
              urlparse(r.url).path.rstrip("/") == "/v1/quizzes" and
              r.status in (401, 403, 429) and ready.is_set()):
            log("[STOP] Listing HTTP", r.status)
            stop.set()

    async def worker(i):
        nonlocal next_launch, done, attempts
        while True:
            key = await jobs.get()
            page = None
            try:
                if stop.is_set():
                    continue
                async with gate:
                    await asyncio.sleep(max(0, next_launch-time.monotonic()))
                    if stop.is_set():
                        continue
                    next_launch = time.monotonic() + delay + random.uniform(0, jitter)
                    attempts += 1
                    log(f"[W{i} OPEN] quiz={key} launch={attempts}")
                    db.execute("UPDATE exercises SET state='running',updated=? WHERE quiz_id=?",
                               (time.time(), key))
                    db.commit()
                page = await ctx.new_page()
                n = await asyncio.wait_for(capture(page, key, raw, stop), 38)
                db.execute("UPDATE exercises SET state='done', attempts=attempts+1,error='',updated=? WHERE quiz_id=?",
                           (time.time(), key))
                db.commit()
                done += 1
                log(f"[W{i} DONE] {key} questions={n} completed={done}/{limit}")
                ready.set()
            except Exception as exc:
                reason = str(exc).splitlines()[0][:140] if str(exc) else type(exc).__name__
                db.execute("""UPDATE exercises SET attempts=attempts+1,
                    state=CASE WHEN attempts+1>=5 THEN 'failed' ELSE 'retry' END,
                    error=?,updated=? WHERE quiz_id=?""", (reason, time.time(), key))
                db.commit()
                log(f"[W{i} ERROR] {key}", reason)
                if ready.is_set() and not stop.is_set():
                    state = db.execute("SELECT state FROM exercises WHERE quiz_id=?", (key,)).fetchone()[0]
                    if state == "retry":
                        retry[key] = time.monotonic() + 20
                if not ready.is_set():
                    log("[STOP] Direct Practice check failed. Remaining quizzes untouched.")
                    stop.set()
                    ready.set()
            finally:
                jobs.task_done()
                reserved.discard(key)
                if page and not page.is_closed():
                    try:
                        await page.close()
                    except Exception:
                        pass

    listing.on("response", response)
    workers = [asyncio.create_task(worker(i)) for i in range(1, 7)]
    try:
        log("[START] 1 listing, 6 workers", counts(db))
        await listing.goto(DEFAULT_LISTING, wait_until="domcontentloaded", timeout=30000)
        if prompt:
            await asyncio.to_thread(input, "Sign in if needed. With Reading cards visible, press ENTER here: ")
        db.execute("UPDATE exercises SET state='retry',updated=0 WHERE state='running'")
        db.execute("UPDATE exercises SET state='failed' WHERE state='retry' AND attempts>=5")
        db.commit()
        if pages.empty():
            await listing.goto(DEFAULT_LISTING, wait_until="domcontentloaded", timeout=30000)
        seen = set()
        submitted = 0
        while submitted < limit and not stop.is_set():
            log("[LIST] waiting for page", len(seen)+1)
            try:
                r = await asyncio.wait_for(pages.get(), 12)
                while not pages.empty():
                    r = pages.get_nowait()
                data = (await r.json())["data"]
            except asyncio.TimeoutError:
                log("[STOP] No listing response within 12s. Check login and Reading filter.")
                break
            number = int(data["page"])
            if number in seen:
                log("[STOP] Repeated listing", number)
                break
            seen.add(number)
            items = data["items"]
            add_exercises(db, items, number)
            log("[LIST]", number, counts(db))
            if not items:
                break
            cards = listing.locator("div.p-4.h-full.flex.flex-col")
            await cards.first.wait_for(state="visible", timeout=8000)
            candidates = []
            for item in items:
                key, title = str(item.get("id")), item.get("title")
                if not re.fullmatch("[0-9]+", key) or not title or key in reserved:
                    continue
                row = db.execute("SELECT state,attempts,updated FROM exercises WHERE quiz_id=?", (key,)).fetchone()
                if row[0] not in ("pending", "retry") or row[1]>=5:
                    continue
                if row[0]=="retry" and time.time()-row[2]<20:
                    continue
                candidates.append((key, title))
            if candidates:
                # Wait for the new page's cards, since JSON often arrives before rendering.
                await listing.wait_for_function("""titles => Array.from(document.querySelectorAll(
                    'div.p-4.h-full.flex.flex-col p')).some(p => titles.includes(p.textContent.trim()))""",
                    arg=[t.strip() for _, t in candidates], timeout=8000)
            for key, title in candidates:
                if submitted >= limit or stop.is_set():
                    break
                card = cards.filter(has=listing.locator("p").filter(has_text=title))
                free = card.locator("button").filter(has_text="FREE")
                if (sum(x.get("title")==title for x in items)!=1 or await card.count()!=1
                        or await free.count()!=1 or not await free.is_visible() or not await free.is_enabled()):
                    log("[SKIP] No unique visible FREE button", key)
                    continue
                reserved.add(key)
                await jobs.put(key)
                submitted += 1
                if submitted == 1:
                    await ready.wait()
            if submitted >= limit or stop.is_set() or number*int(data.get("page_size") or 20)>=int(data["total"]):
                break
            nxt = listing.locator('a[aria-label="Go to next page"]').first
            await asyncio.sleep(delay)
            if not stop.is_set():
                await nxt.click(timeout=8000)
        await jobs.join()
        while retry and not stop.is_set():
            key = min(retry, key=retry.get)
            wait = max(0, retry.pop(key) - time.monotonic())
            log(f"[RETRY] {key} in {wait:.1f}s")
            await asyncio.sleep(wait)
            if not stop.is_set():
                await jobs.put(key)
                await jobs.join()
    except Exception as exc:
        log("[LIST ERROR]", type(exc).__name__, str(exc)[:160])
        await jobs.join()
        raise
    finally:
        for w in workers:
            w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        listing.remove_listener("response", response)
        log("[FINAL]", counts(db))
        if raw.is_dir():
            await asyncio.to_thread(export, raw, dest)
            log("[OUTPUT]", dest)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=12)
    args = parser.parse_args()
    if args.limit < 1 or not DB.is_file():
        parser.error("Use a positive limit and place six_live.py beside crawl_progress_v6.sqlite3")
    async with async_playwright() as pw:
        ctx = await pw.chromium.launch_persistent_context(str(PROFILE), channel="chrome", headless=False)
        db = database(DB)
        try:
            await run(ctx, db, args.limit)
        finally:
            db.close()
            await ctx.close()


if __name__ == "__main__":
    asyncio.run(main())
