"""Parallel, resumable YouPass Reading collector. Use only where access permits."""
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
from batch_v6 import DEFAULT_LISTING, add_exercises, counts, database, is_quiz_list
from export_reading import export

ROOT = Path(__file__).resolve().parent
DB = ROOT / "crawl_progress_v6.sqlite3"

def valid_quiz(body, expected):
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
    if not questions or not all(p.get("content") or p.get("passage") for p in parts if isinstance(p, dict)):
        return None
    return len(questions)

def reserve(db, max_attempts, retry_wait):
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT quiz_id,title,listing_page,attempts FROM exercises "
                     "WHERE (state='pending' OR (state='retry' AND updated <= ?)) AND attempts < ? "
                     "ORDER BY CASE WHEN state='pending' THEN 0 ELSE 1 END, listing_page,quiz_id LIMIT 1",
                     (time.time()-retry_wait,max_attempts)).fetchone()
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
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--workers",type=int,default=16)
    ap.add_argument("--limit",type=int,default=1000)
    ap.add_argument("--max-listings",type=int,default=100)
    ap.add_argument("--delay",type=float,default=5,help="Minimum global seconds between actions")
    ap.add_argument("--jitter",type=float,default=3,help="Additional random seconds (0..jitter) per action")
    ap.add_argument("--retries",type=int,default=3)
    ap.add_argument("--retry-wait",type=float,default=15,help="Minimum seconds before retrying a failed quiz")
    ap.add_argument("--retry-failed",action="store_true",help="Requeue previously exhausted failed quizzes")
    ap.add_argument("--discover-only",action="store_true")
    ap.add_argument("--skip-discovery",action="store_true")
    ap.add_argument("--db",type=Path,default=DB)
    ap.add_argument("--listing",default=DEFAULT_LISTING)
    args=ap.parse_args()
    u=urlparse(args.listing)
    if u.scheme!="https" or u.hostname!="youpass.vn" or u.path!="/luyen-thi/ielts/reading":
        ap.error("Listing must be the HTTPS YouPass Reading page")
    if not 1<=args.workers<=16 or args.limit<1 or args.max_listings<1 or args.retries<1 or args.delay<2 or args.jitter<0 or args.retry_wait<0:
        ap.error("Require 1-16 workers, positive limits/retries and delay >= 2")
    db=database(args.db)
    db.execute("UPDATE exercises SET state='retry' WHERE state='running'")
    if args.retry_failed:
        db.execute("UPDATE exercises SET state='pending',attempts=0,error='' WHERE state='failed'")
    db.commit()
    lock=asyncio.Lock()
    rate=asyncio.Lock()
    last=[0.0]
    stop=asyncio.Event()
    done=[0]
    async def throttle():
        async with rate:
            wait=max(0,last[0]-time.monotonic())
            if wait: await asyncio.sleep(wait)
            last[0]=time.monotonic()+args.delay+random.uniform(0,args.jitter)
    print(f"[CONFIG] workers={args.workers}, global delay={args.delay}s + random 0..{args.jitter}s",flush=True)
    async def goto(page,url):
        await throttle()
        response=await page.goto(url,wait_until="domcontentloaded",timeout=45000)
        if response and response.status in (401,403,429):
            stop.set()
            raise RuntimeError(f"HTTP {response.status}; stopped for access/rate limit")
        if "login" in urlparse(page.url).path.lower():
            stop.set()
            raise RuntimeError("Login required")
    async with async_playwright() as p:
        context=await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE),channel="chrome",headless=False)
        listing=context.pages[0] if context.pages else await context.new_page()
        try:
            await goto(listing,args.listing)
            await asyncio.to_thread(input,"Sign in if necessary; when Reading cards load press ENTER: ")
            if not args.skip_discovery:
                responses=asyncio.Queue()
                async def read_list(resp):
                    try:
                        body=await resp.json()
                        data=body.get("data") if isinstance(body,dict) else None
                        if isinstance(data,dict) and isinstance(data.get("items"),list):
                            await responses.put(data)
                    except Exception: pass
                def on_list(resp):
                    if is_quiz_list(resp):
                        asyncio.create_task(read_list(resp))
                listing.on("response",on_list)
                try:
                    await goto(listing,args.listing)
                    seen=set()
                    for _ in range(args.max_listings):
                        try:
                            data=await asyncio.wait_for(responses.get(),timeout=15)
                            number=data.get("page")
                            while number in seen:
                                data=await asyncio.wait_for(responses.get(),timeout=5)
                                number=data.get("page")
                        except asyncio.TimeoutError:
                            print("[DISCOVERY STOP] No new listing response",flush=True)
                            break
                        if not isinstance(number,int) or number in seen: break
                        seen.add(number)
                        async with lock:
                            new=add_exercises(db,data["items"],number)
                            tally=counts(db)
                        print(f"[DISCOVER] page={number} new={new} queue={tally}",flush=True)
                        total=data.get("total")
                        if total and number*int(data.get("page_size") or 20)>=int(total): break
                        next_link=listing.locator('a[aria-label="Go to next page"]')
                        if not await next_link.count() or not await next_link.first.is_visible(): break
                        await throttle()
                        await next_link.first.click(timeout=15000)
                    print("[DISCOVERY COMPLETE]",counts(db),flush=True)
                finally:
                    listing.remove_listener("response",on_list)
            if args.discover_only: return
            async def worker(index):
                page=await context.new_page()
                try:
                    while not stop.is_set():
                        async with lock:
                            if done[0]>=args.limit: break
                            item=reserve(db,args.retries,args.retry_wait)
                            if item:
                                done[0]+=1
                            else:
                                waiting=db.execute(
                                    "SELECT COUNT(*) FROM exercises WHERE state='retry' AND attempts < ?",
                                    (args.retries,)).fetchone()[0]
                        if not item:
                            if waiting and not stop.is_set():
                                await asyncio.sleep(min(max(args.retry_wait,1),5))
                                continue
                            break
                        quiz_id,title,listing_number,attempts=item
                        captured=[]
                        pending=set()
                        async def parse_response(resp):
                            try:
                                raw=sanitize(await resp.json())
                                count=valid_quiz(raw,quiz_id)
                                if count:
                                    payload=json.dumps(raw,ensure_ascii=False,sort_keys=True)
                                    digest=hashlib.sha256(payload.encode()).hexdigest()[:16]
                                    OUT.mkdir(parents=True,exist_ok=True)
                                    target=OUT/f"v1_quizzes_{quiz_id}_{digest}.json"
                                    if not target.exists():
                                        await asyncio.to_thread(target.write_text,
                                            json.dumps({"source_path":urlparse(resp.url).path,"data":raw},
                                                       ensure_ascii=False,indent=2),encoding="utf-8")
                                    captured.append((target,count))
                            except Exception as e:
                                print(f"[W{index} CAPTURE ERROR] {type(e).__name__}: {e}",flush=True)
                        def listen(resp):
                            if allowed_response(resp.url,resp.headers.get("content-type",""),resp.status):
                                t=asyncio.create_task(parse_response(resp))
                                pending.add(t)
                                t.add_done_callback(pending.discard)
                        page.on("response",listen)
                        try:
                            # Read the listing API for THIS tab. Its item IDs provide
                            # an unambiguous card position, even when titles are truncated.
                            listing_data=asyncio.Queue()
                            def on_listing(resp):
                                if is_quiz_list(resp):
                                    async def receive():
                                        try:
                                            body=await resp.json()
                                            data=body.get("data",{})
                                            if isinstance(data,dict) and isinstance(data.get("items"),list):
                                                await listing_data.put(data)
                                        except Exception: pass
                                    t=asyncio.create_task(receive())
                                    pending.add(t)
                                    t.add_done_callback(pending.discard)
                            page.on("response",on_listing)
                            try:
                                await goto(page,args.listing)
                                async def await_listing(expected):
                                    deadline=time.monotonic()+25
                                    while time.monotonic()<deadline:
                                        data=await asyncio.wait_for(listing_data.get(),timeout=max(0.1,deadline-time.monotonic()))
                                        if data.get("page")==expected:
                                            return data
                                    raise RuntimeError(f"Listing page {expected} did not load")
                                data=await await_listing(1)
                                for number in range(2,listing_number+1):
                                    button=page.locator('a[aria-label="Go to next page"]')
                                    await button.first.wait_for(state="visible",timeout=15000)
                                    await throttle()
                                    await button.first.click(timeout=15000)
                                    data=await await_listing(number)
                                items=data["items"]
                                positions=[i for i,x in enumerate(items)
                                           if isinstance(x,dict) and str(x.get("id"))==str(quiz_id)]
                                if len(positions)!=1:
                                    raise RuntimeError(f"Quiz {quiz_id} not on listing page {listing_number}")
                                cards=page.locator("div.p-4.h-full.flex.flex-col")
                                await cards.first.wait_for(state="visible",timeout=15000)
                                await page.wait_for_function(
                                    "n => document.querySelectorAll('div.p-4.h-full.flex.flex-col').length >= n",
                                    arg=len(items),timeout=15000)
                                if await cards.count()!=len(items):
                                    raise RuntimeError("Card count differs from API items; refusing ambiguous click")
                                card=cards.nth(positions[0])
                            finally:
                                page.remove_listener("response",on_listing)
                            free=card.locator("button").filter(has_text="FREE")
                            if not await free.count():
                                raise RuntimeError("No FREE exercise option; paid content skipped")
                            await throttle()
                            await free.first.click(timeout=15000)
                            start=page.get_by_text(re.compile("Bắt đầu làm bài",re.I))
                            await start.first.wait_for(state="visible",timeout=15000)
                            await throttle()
                            await start.first.click(timeout=15000)
                            deadline=time.monotonic()+25
                            while time.monotonic()<deadline and not captured:
                                await asyncio.sleep(0.5)
                            if pending: await asyncio.wait(pending.copy(),timeout=10)
                            if not captured:
                                raise RuntimeError("No matching verified quiz response")
                            async with lock:
                                finish(db,quiz_id,"done")
                                print(f"[W{index} DONE] {quiz_id}: {captured[0][1]} questions; {counts(db)}",flush=True)
                        except Exception as exc:
                            msg=str(exc)
                            async with lock:
                                finish(db,quiz_id,"retry" if attempts+1<args.retries else "failed",msg)
                            state="retry" if attempts+1<args.retries else "failed"
                            print(f"[W{index} {state.upper()}] {quiz_id} attempt {attempts+1}/{args.retries}: {msg[:160]}",flush=True)
                        finally:
                            page.remove_listener("response",listen)
                            if pending: await asyncio.wait(pending.copy(),timeout=10)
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
