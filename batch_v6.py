"""V6: bounded, resumable, locally authenticated YouPass Reading collector.

Discovers links only from user-supplied, accessible listing pages. Does not guess
quiz IDs, bypass authentication, or crawl unrelated sites.
"""
import argparse
import asyncio
import json
import random
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, urldefrag

from playwright.async_api import async_playwright

from capture import PROFILE, OUT, allowed_response, sanitize
from export_reading import export

ROOT = Path(__file__).resolve().parent
DB = ROOT / "crawl_progress.sqlite3"
EXERCISE_PATH = re.compile(r"/(?:reading|quizzes?|tests?)(?:/|$)", re.I)


def canonical(url):
    url = urldefrag(url)[0]
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if p.scheme != "https" or not (host == "youpass.vn" or host.endswith(".youpass.vn")):
        return None
    return url


def database(path):
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE IF NOT EXISTS queue (
        url TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0, error TEXT, updated REAL NOT NULL DEFAULT 0
    )""")
    conn.commit()
    return conn


def add(conn, url, kind):
    url = canonical(url)
    if url:
        conn.execute("INSERT OR IGNORE INTO queue(url, kind) VALUES(?,?)", (url, kind))
        conn.commit()


def counts(conn):
    return dict(conn.execute("SELECT kind || ':' || state, COUNT(*) FROM queue GROUP BY kind, state"))


def next_item(conn, kind, max_attempts):
    return conn.execute(
        "SELECT url, attempts FROM queue WHERE kind=? AND state IN ('pending','retry') "
        "AND attempts < ? ORDER BY updated ASC, url ASC LIMIT 1", (kind, max_attempts)
    ).fetchone()


def mark(conn, url, state, error=None):
    conn.execute("UPDATE queue SET state=?, attempts=attempts+1, error=?, updated=? WHERE url=?",
                 (state, (error or "")[:300], time.time(), url))
    conn.commit()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listing", action="append", help="Accessible listing URL; repeat as needed")
    parser.add_argument("--listing-file", type=Path, help="Text file of listing URLs")
    parser.add_argument("--limit", type=int, default=1000, help="Maximum exercise pages in this run")
    parser.add_argument("--max-listings", type=int, default=30, help="Maximum listing pages to inspect")
    parser.add_argument("--delay", type=float, default=5, help="Minimum seconds between navigations")
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--db", type=Path, default=DB)
    parser.add_argument("--discover-only", action="store_true")
    args = parser.parse_args()
    if args.limit < 1 or args.max_listings < 1 or args.delay < 2 or args.retries < 1:
        parser.error("limit/max-listings/retries must be positive and delay >= 2 seconds")
    conn = database(args.db)
    for url in args.listing or []:
        if not canonical(url):
            parser.error("Listing URLs must be HTTPS YouPass URLs")
        add(conn, url, "listing")
    if args.listing_file:
        for line in args.listing_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                if not canonical(line):
                    parser.error(f"Invalid listing URL: {line}")
                add(conn, line, "listing")
    if not conn.execute("SELECT 1 FROM queue LIMIT 1").fetchone():
        parser.error("Provide --listing or --listing-file on the first run")

    tasks = set()
    capture_count = 0

    async def collect(response):
        nonlocal capture_count
        try:
            if not allowed_response(response.url, response.headers.get("content-type", ""), response.status):
                return
            data = sanitize(await response.json())
            import hashlib
            raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
            digest = hashlib.sha256(raw.encode()).hexdigest()[:16]
            path = urlparse(response.url).path
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", path.strip("/"))[-65:] or "root"
            OUT.mkdir(exist_ok=True, parents=True)
            file = OUT / f"{slug}_{digest}.json"
            if not file.exists():
                await asyncio.to_thread(file.write_text,
                    json.dumps({"source_path": path, "data": data}, ensure_ascii=False, indent=2),
                    encoding="utf-8")
                capture_count += 1
                print(f"[JSON {capture_count}] {file.name}", flush=True)
        except Exception as exc:
            print(f"[CAPTURE SKIP] {type(exc).__name__}", flush=True)

    def on_response(response):
        if allowed_response(response.url, response.headers.get("content-type", ""), response.status):
            task = asyncio.create_task(collect(response))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE), channel="chrome", headless=False
        )
        page = context.pages[0] if context.pages else await context.new_page()
        try:
            print("Using local Chrome profile. If login is needed, complete it in Chrome.")
            await page.goto("https://e-learning.youpass.vn/", wait_until="commit", timeout=30000)
            await asyncio.to_thread(input, "When signed in, press ENTER to begin V6... ")
            context.on("response", on_response)
            listings = 0
            while listings < args.max_listings:
                item = next_item(conn, "listing", args.retries)
                if not item:
                    break
                url, attempts = item
                try:
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    await asyncio.sleep(2)
                    if response and response.status in (401, 403, 429):
                        raise RuntimeError(f"Access/rate limit HTTP {response.status}; stop and verify access")
                    if "login" in urlparse(page.url).path.lower():
                        raise RuntimeError("Login required; stop and sign in")
                    # Collect only hrefs rendered on accessible listing pages.
                    links = await page.locator("a[href]").evaluate_all(
                        "(nodes) => nodes.map(n => n.href)"
                    )
                    for link in links:
                        link = canonical(link)
                        if not link:
                            continue
                        path = urlparse(link).path
                        if EXERCISE_PATH.search(path) and re.search(r"/\\d+(?:/|$)", path):
                            add(conn, link, "exercise")
                        # Only follow listing pages on the same path hierarchy.
                        elif urlparse(link).hostname == urlparse(url).hostname and (
                            path.rstrip("/") == urlparse(url).path.rstrip("/") or
                            (path.startswith(urlparse(url).path.rstrip("/") + "/")
                             and not re.search(r"/\\d+(?:/|$)", path))
                        ):
                            add(conn, link, "listing")
                    mark(conn, url, "done")
                    listings += 1
                    print(f"[DISCOVER] {listings} listing pages; {counts(conn)}", flush=True)
                except Exception as exc:
                    message = str(exc)
                    mark(conn, url, "retry" if attempts + 1 < args.retries else "failed", message)
                    print(f"[LISTING ERROR] {message[:180]}", flush=True)
                    if any(x in message.lower() for x in ("403", "401", "429", "login required")):
                        break
                await asyncio.sleep(args.delay + random.uniform(0, 2))
            if not args.discover_only:
                done = 0
                while done < args.limit:
                    item = next_item(conn, "exercise", args.retries)
                    if not item:
                        break
                    url, attempts = item
                    try:
                        response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                        await asyncio.sleep(3)
                        if response and response.status in (401, 403, 429):
                            raise RuntimeError(f"Access/rate limit HTTP {response.status}")
                        if "login" in urlparse(page.url).path.lower():
                            raise RuntimeError("Login required")
                        mark(conn, url, "done")
                        done += 1
                        print(f"[PROGRESS] {done}/{args.limit} this run; {counts(conn)}", flush=True)
                    except Exception as exc:
                        message = str(exc)
                        mark(conn, url, "retry" if attempts + 1 < args.retries else "failed", message)
                        print(f"[EXERCISE ERROR] {message[:180]}", flush=True)
                        if any(x in message.lower() for x in ("403", "401", "429", "login required")):
                            break
                    await asyncio.sleep(args.delay + random.uniform(0, 2))
            context.remove_listener("response", on_response)
            if tasks:
                await asyncio.wait(tasks, timeout=30)
            if not args.discover_only:
                print("[EXPORT] Consolidating captured quizzes", flush=True)
                await asyncio.to_thread(export, OUT, ROOT / "exported_reading")
            print(f"[FINAL] {counts(conn)}; JSON captured this run: {capture_count}", flush=True)
        finally:
            await context.close()
            conn.close()


if __name__ == "__main__":
    asyncio.run(main())
