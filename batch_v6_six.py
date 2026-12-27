"""Six-worker YouPass Reading V6. Local captures only; use with permission."""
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
from capture import OUT, PROFILE, allowed_response, sanitize
from batch_v6 import DEFAULT_LISTING, database, counts, add_exercises, is_quiz_list
from export_reading import export

ROOT = Path(__file__).resolve().parent
DB = ROOT / "crawl_progress_v6.sqlite3"

def quiz_details(body, expected):
    """Check the actual quiz identity and nonempty questions, not just a response URL."""
    data = body.get("data") if isinstance(body, dict) else None
    quiz = data.get("data") if isinstance(data, dict) else None
    if not isinstance(quiz, dict) or str(quiz.get("id")) != str(expected):
        return None
    parts = quiz.get("parts")
    if not isinstance(parts, list) or not parts:
        return None
    questions = [q for p in parts if isinstance(p, dict)
                 for group in (p.get("question_sets") or []) if isinstance(group, dict)
                 for q in (group.get("questions") or []) if isinstance(q, dict)]
    if not questions or not any(p.get("content") for p in parts if isinstance(p, dict)):
        return None
    return len(questions)

def reserve(db, max_attempts):
    row = db.execute(
        "SELECT quiz_id,title,listing_page,attempts FROM exercises "
        "WHERE state IN ('pending','retry') AND attempts < ? "
        "ORDER BY CASE state WHEN 'retry' THEN 0 ELSE 1 END, listing_page,quiz_id LIMIT 1",
        (max_attempts,)).fetchone()
    if row:
        db.execute("UPDATE exercises SET state='running', attempts=attempts+1, updated=? WHERE quiz_id=?",
                   (time.time(),row[0]))
        db.commit()
    return row

def mark(db, quiz_id, state, message=""):
    db.execute("UPDATE exercises SET state=?, error=?, updated=? WHERE quiz_id=?",
               (state,message[:300],time.time(),quiz_id))
    db.commit()

async def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--workers",type=int,default=6)
    ap.add_argument("--limit",type=int,default=12)
    ap.add_argument("--delay",type=float,default=5)
    ap.add_argument("--jitter",type=float,default=3)
    ap.add_argument("--retries",type=int,default=5)
    ap.add_argument("--retry-wait",type=float,default=20)
    ap.add_argument("--skip-discovery",action="store_true")
    ap.add_argument("--max-listings",type=int,default=29)
    ap.add_argument("--db",type=Path,default=DB)
    ap.add_argument("--listing",default=DEFAULT_LISTING)
    args=ap.parse_args()
    u=urlparse(args.listing)
    if u.scheme!="https" or u.hostname!="youpass.vn" or u.path!="/luyen-thi/ielts/reading":
        ap.error("Only the YouPass Reading listing is supported")
    if not 1<=args.workers<=6 or args.limit<1 or args.delay<2 or args.jitter<0 or args.retries<1 or args.retry_wait<0:
        ap.error("Use 1-6 workers, delay >=2, and valid positive limits")
    db=database(args.db)
    # A previous interrupted run must not strand reserved rows.
    db.execute("UPDATE exercises SET state='retry' WHERE state='running'")
    db.commit()
    db_lock=asyncio.Lock()
    rate_lock=asyncio.Lock()
    next_action=[0.0]
    successes=[0]
    stop=asyncio.Event()
    async def throttle():
        async with rate_lock:
            wait=max(0,next_action[0]-time.monotonic())
            if wait: await asyncio.sleep(wait)
            next_action[0]=time.monotonic()+args.delay+random.uniform(0,args.jitter)
    async def navigate(page,url):
        await throttle()
        response=await page.goto(url,wait_until="domcontentloaded",timeout=45000)
        if response and response.status in (401,403,429):
            stop.set()
            raise RuntimeError(f"HTTP {response.status}: stopping for access/rate limits")
        if "login" in urlparse(page.url).path.lower():
            stop.set()
            raise RuntimeError("Login required")
    print(f"[CONFIG] workers={args.workers}, limit={args.limit}, shared delay={args.delay}+0..{args.jitter}s",flush=True)
    async with async_playwright() as p:
        context=await p.chromium.launch_persistent_context(user_data_dir=str(PROFILE),channel="chrome",headless=False)
        listing=context.pages[0] if context.pages else await context.new_page()
        try:
            await navigate(listing,args.listing)
            await asyncio.to_thread(input,"Sign in if needed; when Reading cards load press ENTER: ")
            if not args.skip_discovery:
                listing_queue=asyncio.Queue()
                tasks=set()
                def listing_listener(resp):
                    if not is_quiz_list(resp): return
                    async def receive():
                        try:
                            body=await resp.json()
                            data=body.get("data") if isinstance(body,dict) else None
                            if isinstance(data,dict) and isinstance(data.get("items"),list):
                                await listing_queue.put(data)
                        except Exception: pass
                    task=asyncio.create_task(receive())
                    tasks.add(task);task.add_done_callback(tasks.discard)
                listing.on("response",listing_listener)
                try:
                    await navigate(listing,args.listing)
                    seen=set()
                    for _ in range(args.max_listings):
                        try:
                            data=await asyncio.wait_for(listing_queue.get(),timeout=15)
                            while data.get("page") in seen:
                                data=await asyncio.wait_for(listing_queue.get(),timeout=5)
                        except asyncio.TimeoutError: break
                        number=data.get("page")
                        if not isinstance(number,int): break
                        seen.add(number)
                        async with db_lock:
                            new=add_exercises(db,data["items"],number)
                            status=counts(db)
                        print(f"[DISCOVER] page={number} new={new} {status}",flush=True)
                        total=data.get("total")
                        if total and number*int(data.get("page_size") or 20)>=int(total): break
                        nxt=listing.locator('a[aria-label="Go to next page"]')
                        if not await nxt.count() or not await nxt.first.is_visible(): break
                        await throttle()
                        await nxt.first.click(timeout=15000)
                finally:
                    listing.remove_listener("response",listing_listener)
                    if tasks: await asyncio.wait(tasks,timeout=5)
            async def worker(n):
                page=await context.new_page()
                try:
                    while not stop.is_set():
                        async with db_lock:
                            if successes[0]>=args.limit: break
                            row=reserve(db,args.retries)
                        if not row: break
                        quiz_id,title,listing_page,attempts=row
                        response_tasks=set()
                        captured=[]
                        # Proven V6 capture format; verify quiz identity before marking done.
                        async def capture_response(resp):
                            try:
                                data=sanitize(await resp.json())
                                question_count=quiz_details(data,quiz_id)
                                if question_count is None: return
                                raw=json.dumps(data,sort_keys=True,ensure_ascii=False)
                                digest=hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
                                slug=re.sub(r"[^a-zA-Z0-9_-]","_",urlparse(resp.url).path.strip("/"))[-70:]
                                OUT.mkdir(parents=True,exist_ok=True)
                                target=OUT/f"{slug}_{digest}.json"
                                if not target.exists():
                                    await asyncio.to_thread(target.write_text,
                                        json.dumps({"source_path":urlparse(resp.url).path,"data":data},ensure_ascii=False,indent=2),
                                        encoding="utf-8")
                                captured.append((target,question_count))
                                print(f"[W{n} CAPTURE] {target.name}",flush=True)
                            except Exception as e:
                                print(f"[W{n} RESPONSE ERROR] {type(e).__name__}: {e}",flush=True)
                        def listener(resp):
                            if allowed_response(resp.url,resp.headers.get("content-type",""),resp.status):
                                t=asyncio.create_task(capture_response(resp))
                                response_tasks.add(t);t.add_done_callback(response_tasks.discard)
                        page.on("response",listener)
                        try:
                            await navigate(page,args.listing)
                            await page.locator("div.p-4.h-full.flex.flex-col").first.wait_for(state="visible",timeout=20000)
                            for current in range(1,listing_page):
                                nxt=page.locator('a[aria-label="Go to next page"]')
                                if not await nxt.count() or not await nxt.first.is_visible():
                                    raise RuntimeError(f"Pagination next button missing at page {current}")
                                await throttle()
                                await nxt.first.click(timeout=15000)
                                await page.wait_for_timeout(700)
                            cards=page.locator("div.p-4.h-full.flex.flex-col")
                            # Match title like the successful single-worker V6; allow one
                            # visible title prefix because YouPass sometimes truncates titles.
                            matches=cards.filter(has=page.locator("p").filter(has_text=title))
                            if await matches.count()!=1:
                                prefix=title[:min(len(title),35)]
                                matches=cards.filter(has_text=prefix)
                            if await matches.count()!=1:
                                raise RuntimeError(f"Card title ambiguous/missing (matches={await matches.count()}): {title[:70]}")
                            free=matches.first.locator("button").filter(has_text="FREE")
                            if not await free.count():
                                raise RuntimeError("FREE exercise button missing; paid access skipped")
                            await throttle()
                            await free.first.click(timeout=15000)
                            # Use V6's proven text selector; modal may be rendered elsewhere.
                            started=False
                            for _ in range(20):
                                start=page.get_by_text(re.compile(r"bắt đầu làm bài",re.I))
                                for i in range(min(await start.count(),8)):
                                    button=start.nth(i)
                                    if await button.is_visible():
                                        try:
                                            await throttle()
                                            await button.click(timeout=3000)
                                            print(f"[W{n} MODE] Clicked Bắt đầu làm bài",flush=True)
                                            started=True
                                            break
                                        except Exception: pass
                                if started: break
                                await asyncio.sleep(0.5)
                            if not started: raise RuntimeError("Bắt đầu làm bài not clickable")
                            deadline=time.monotonic()+20
                            while not captured and time.monotonic()<deadline:
                                await asyncio.sleep(0.5)
                            if response_tasks: await asyncio.wait(response_tasks.copy(),timeout=10)
                            if not captured: raise RuntimeError("No matching verified quiz response")
                            async with db_lock:
                                mark(db,quiz_id,"done")
                                successes[0]+=1
                                status=counts(db)
                                completed=successes[0]
                            print(f"[W{n} DONE] {quiz_id}: {captured[0][1]} questions; {completed}/{args.limit}; {status}",flush=True)
                        except Exception as e:
                            state="retry" if attempts+1<args.retries else "failed"
                            async with db_lock:
                                mark(db,quiz_id,state,str(e))
                            print(f"[W{n} {state.upper()}] {quiz_id}: {str(e)[:180]}",flush=True)
                            if state=="retry" and args.retry_wait: await asyncio.sleep(args.retry_wait)
                        finally:
                            page.remove_listener("response",listener)
                            if response_tasks: await asyncio.wait(response_tasks.copy(),timeout=10)
                finally:
                    await page.close()
            await asyncio.gather(*(worker(i+1) for i in range(args.workers)))
            await asyncio.to_thread(export,OUT,ROOT/"exported_reading")
            print("[FINAL]",counts(db),flush=True)
        finally:
            await context.close()
            db.close()

if __name__=="__main__":
    asyncio.run(main())
