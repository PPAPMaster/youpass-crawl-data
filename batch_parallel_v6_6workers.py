"""Six-worker YouPass Reading collector. Use only with permitted account access.

Preserves the existing SQLite queue, browser profile and captured JSON.
One process only: do not run alongside batch_v6.py or another crawler.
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
from capture import OUT, PROFILE, allowed_response, sanitize
from batch_v6 import DEFAULT_LISTING, database, add_exercises, counts, is_quiz_list
from export_reading import export

ROOT = Path(__file__).resolve().parent
DB = ROOT / "crawl_progress_v6.sqlite3"


def quiz_from_response(body, expected):
    if not isinstance(body, dict):
        return None
    quiz = body.get("data")
    if isinstance(quiz, dict) and isinstance(quiz.get("data"), dict):
        quiz = quiz["data"]
    if not isinstance(quiz, dict) or str(quiz.get("id")) != str(expected):
        return None
    parts = quiz.get("parts")
    if not isinstance(parts, list) or not parts:
        return None
    questions = [q for part in parts if isinstance(part, dict)
                 for group in (part.get("question_sets") or []) if isinstance(group, dict)
                 for q in (group.get("questions") or []) if isinstance(q, dict)]
    if not questions or not any(p.get("content") for p in parts if isinstance(p, dict)):
        return None
    return len(questions)


def reserve(db, retries, retry_wait):
    db.execute("BEGIN IMMEDIATE")
    row = db.execute(
        "SELECT quiz_id,title,listing_page,attempts FROM exercises "
        "WHERE state IN ('pending','retry') AND attempts < ? "
        "AND (state='pending' OR updated <= ?) "
        "ORDER BY CASE state WHEN 'retry' THEN 0 ELSE 1 END,listing_page,quiz_id LIMIT 1",
        (retries, time.time()-retry_wait)).fetchone()
    if row:
        db.execute("UPDATE exercises SET state='running',attempts=attempts+1,updated=? WHERE quiz_id=?",
                   (time.time(),row[0]))
    db.commit()
    return row


def finish(db, quiz_id, state, error=""):
    db.execute("UPDATE exercises SET state=?,error=?,updated=? WHERE quiz_id=?",
               (state,error[:350],time.time(),quiz_id))
    db.commit()


async def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--workers",type=int,default=6)
    ap.add_argument("--limit",type=int,default=12)
    ap.add_argument("--max-listings",type=int,default=29)
    ap.add_argument("--delay",type=float,default=5)
    ap.add_argument("--jitter",type=float,default=3)
    ap.add_argument("--retries",type=int,default=5)
    ap.add_argument("--retry-wait",type=float,default=20)
    ap.add_argument("--skip-discovery",action="store_true")
    ap.add_argument("--discover-only",action="store_true")
    ap.add_argument("--retry-failed",action="store_true")
    ap.add_argument("--listing",default=DEFAULT_LISTING)
    ap.add_argument("--db",type=Path,default=DB)
    args=ap.parse_args()
    u=urlparse(args.listing)
    if u.scheme!="https" or u.hostname!="youpass.vn" or u.path!="/luyen-thi/ielts/reading":
        ap.error("Only the YouPass HTTPS Reading listing is supported")
    if not 1<=args.workers<=10 or args.limit<1 or args.max_listings<1 or args.delay<2 or args.jitter<0 or args.retries<1:
        ap.error("Require 1-10 workers, positive limits/retries, delay >= 2")
    db=database(args.db)
    db.execute("UPDATE exercises SET state='retry' WHERE state='running'")
    if args.retry_failed:
        db.execute("UPDATE exercises SET state='retry',attempts=0,error='' WHERE state='failed'")
    db.commit()
    queue_lock=asyncio.Lock()
    rate_lock=asyncio.Lock()
    next_slot=[0.]
    completed=[0]
    stop=asyncio.Event()

    async def throttle():
        async with rate_lock:
            await asyncio.sleep(max(0.,next_slot[0]-time.monotonic()))
            next_slot[0]=time.monotonic()+args.delay+random.uniform(0,args.jitter)

    async def goto(page,url):
        await throttle()
        resp=await page.goto(url,wait_until="domcontentloaded",timeout=45000)
        if resp and resp.status in (401,403,429):
            stop.set()
            raise RuntimeError("Access/rate limit HTTP "+str(resp.status))
        if "login" in urlparse(page.url).path.lower():
            stop.set()
            raise RuntimeError("Login required")

    async def start_practice(page):
        # Same text-driven button strategy as the proven batch_v6.py.
        for _ in range(20):
            for tab in list(page.context.pages):
                if tab != page:
                    continue
                locator=tab.get_by_text(re.compile("bắt đầu làm bài",re.I))
                for i in range(min(await locator.count(),8)):
                    target=locator.nth(i)
                    if await target.is_visible():
                        try:
                            await throttle()
                            await target.click(timeout=3000)
                            print("[MODE] Clicked Bắt đầu làm bài",flush=True)
                            return
                        except Exception:
                            pass
            await asyncio.sleep(.5)
        raise RuntimeError("Bắt đầu làm bài not found")

    async with async_playwright() as p:
        context=await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE),channel="chrome",headless=False)
        listing=context.pages[0] if context.pages else await context.new_page()
        try:
            await goto(listing,args.listing)
            await asyncio.to_thread(input,"Sign in if necessary; when Reading cards load press ENTER: ")
            if not args.skip_discovery:
                results=asyncio.Queue()
                pending=set()
                async def read_list(resp):
                    try:
                        body=await resp.json()
                        data=body.get("data") if isinstance(body,dict) else None
                        if isinstance(data,dict) and isinstance(data.get("items"),list):
                            await results.put(data)
                    except Exception:
                        pass
                def on_list(resp):
                    if is_quiz_list(resp):
                        t=asyncio.create_task(read_list(resp))
                        pending.add(t)
                        t.add_done_callback(pending.discard)
                listing.on("response",on_list)
                try:
                    await goto(listing,args.listing)
                    seen=set()
                    for _ in range(args.max_listings):
                        try:
                            data=await asyncio.wait_for(results.get(),timeout=15)
                            while data.get("page") in seen:
                                data=await asyncio.wait_for(results.get(),timeout=5)
                        except asyncio.TimeoutError:
                            break
                        n=data.get("page")
                        if not isinstance(n,int):
                            break
                        seen.add(n)
                        async with queue_lock:
                            new=add_exercises(db,data["items"],n)
                            print(f"[DISCOVER] page={n} new={new} {counts(db)}",flush=True)
                        total=data.get("total")
                        if (total and n*int(data.get("page_size") or 20)>=total) or len(seen)>=args.max_listings:
                            break
                        nxt=listing.locator('a[aria-label="Go to next page"]')
                        if not await nxt.count() or not await nxt.first.is_visible():
                            break
                        await throttle()
                        await nxt.first.click(timeout=15000)
                finally:
                    listing.remove_listener("response",on_list)
                    if pending:
                        await asyncio.wait(pending,timeout=10)
            print("[DISCOVERY COMPLETE]",counts(db),flush=True)
            if args.discover_only:
                return

            async def worker(index):
                page=await context.new_page()
                try:
                    while not stop.is_set():
                        async with queue_lock:
                            if completed[0]>=args.limit:
                                return
                            item=reserve(db,args.retries,args.retry_wait)
                            if item:
                                completed[0]+=1  # reservation slots; do not exceed batch limit
                        if not item:
                            return
                        quiz_id,title,listing_number,attempts=item
                        pending=set()
                        captured=[]
                        listing_data=asyncio.Queue()
                        async def handle(resp):
                            try:
                                if is_quiz_list(resp):
                                    body=await resp.json()
                                    data=body.get("data") if isinstance(body,dict) else None
                                    if isinstance(data,dict) and isinstance(data.get("items"),list):
                                        await listing_data.put(data)
                                elif allowed_response(resp.url,resp.headers.get("content-type",""),resp.status):
                                    data=sanitize(await resp.json())
                                    count=quiz_from_response(data,quiz_id)
                                    if count is None:
                                        return
                                    raw=json.dumps(data,sort_keys=True,ensure_ascii=False)
                                    digest=hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
                                    path=urlparse(resp.url).path
                                    slug=re.sub(r"[^a-zA-Z0-9_-]","_",path.strip("/"))[-70:]
                                    OUT.mkdir(parents=True,exist_ok=True)
                                    target=OUT/f"{slug}_{digest}.json"
                                    if not target.exists():
                                        await asyncio.to_thread(target.write_text,json.dumps(
                                            {"source_path":path,"data":data},ensure_ascii=False,indent=2),encoding="utf-8")
                                    captured.append((target.name,count))
                            except Exception as exc:
                                print(f"[W{index} RESPONSE ERROR] {type(exc).__name__}: {str(exc)[:100]}",flush=True)
                        def listener(resp):
                            if is_quiz_list(resp) or allowed_response(resp.url,resp.headers.get("content-type",""),resp.status):
                                task=asyncio.create_task(handle(resp))
                                pending.add(task)
                                task.add_done_callback(pending.discard)
                        page.on("response",listener)
                        try:
                            await goto(page,args.listing)
                            async def expected_page(number):
                                deadline=time.monotonic()+25
                                while time.monotonic()<deadline:
                                    data=await asyncio.wait_for(listing_data.get(),timeout=max(.1,deadline-time.monotonic()))
                                    if data.get("page")==number:
                                        return data
                                raise RuntimeError("Listing page did not load: "+str(number))
                            data=await expected_page(1)
                            for number in range(2,listing_number+1):
                                nxt=page.locator('a[aria-label="Go to next page"]')
                                await nxt.first.wait_for(state="visible",timeout=15000)
                                await throttle()
                                await nxt.first.click(timeout=15000)
                                data=await expected_page(number)
                            positions=[i for i,x in enumerate(data["items"])
                                       if isinstance(x,dict) and str(x.get("id"))==str(quiz_id)]
                            if len(positions)!=1:
                                raise RuntimeError(f"Quiz {quiz_id} not on listing page {listing_number}")
                            cards=page.locator("div.p-4.h-full.flex.flex-col")
                            await cards.first.wait_for(state="visible",timeout=15000)
                            await page.wait_for_function(
                                "n => document.querySelectorAll('div.p-4.h-full.flex.flex-col').length >= n",
                                arg=len(data["items"]),timeout=15000)
                            if await cards.count()!=len(data["items"]):
                                raise RuntimeError("Listing cards do not match observed API order")
                            free=cards.nth(positions[0]).locator("button").filter(has_text="FREE")
                            if not await free.count():
                                raise RuntimeError("No FREE exercise option")
                            await throttle()
                            await free.first.click(timeout=15000)
                            await start_practice(page)
                            deadline=time.monotonic()+30
                            while time.monotonic()<deadline and not captured:
                                await asyncio.sleep(.25)
                            if pending:
                                await asyncio.wait(pending.copy(),timeout=10)
                            if not captured:
                                raise RuntimeError("No matching verified quiz response")
                            async with queue_lock:
                                finish(db,quiz_id,"done")
                                print(f"[W{index} DONE] {quiz_id}: {captured[0][1]} questions; {counts(db)}",flush=True)
                        except Exception as exc:
                            msg=str(exc)
                            if any(s in msg.lower() for s in ("http 401","http 403","http 429","login required")):
                                stop.set()
                            state="retry" if attempts+1<args.retries else "failed"
                            async with queue_lock:
                                finish(db,quiz_id,state,msg)
                                print(f"[W{index} {state.upper()}] {quiz_id}: {msg[:160]}",flush=True)
                        finally:
                            page.remove_listener("response",listener)
                            if pending:
                                await asyncio.wait(pending.copy(),timeout=10)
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
