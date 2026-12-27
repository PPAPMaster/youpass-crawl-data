"""IPT V4: download authorized full-test MP3s using the existing VIP profile."""
import argparse
import asyncio
import json
from urllib.parse import urlsplit
from playwright.async_api import async_playwright
from ipt_full_tests import OUT, PROFILE, MEDIA_HOSTS, SLUG, STOP_CODES, verify_local_mp3, database, audit_saved

async def run(args):
    audio = OUT / "audio"
    audio.mkdir(parents=True, exist_ok=True)
    jobs = sorted((OUT / "listening").glob("*.json"))[:args.limit]
    stop = asyncio.Event()
    queue = asyncio.Queue()
    for path in jobs:
        queue.put_nowait(path)
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(str(PROFILE), channel="chrome", headless=False)
        async def worker():
            while not stop.is_set():
                try:
                    path = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                response = None
                slug = path.stem
                target = audio / (slug + ".mp3")
                temp = audio / (slug + ".pending.mp3")
                try:
                    if not SLUG.fullmatch(slug):
                        raise ValueError("Invalid slug")
                    data = json.loads(path.read_text(encoding="utf-8-sig"))
                    if data["post"]["slug"] != slug or data["skill"] != "listening":
                        raise ValueError("Record mismatch")
                    parts = data["post"]["quizFields"]["passages"]
                    if target.exists():
                        result = await asyncio.to_thread(verify_local_mp3, target, parts)
                        print("[EXISTING]", slug, result["status"], flush=True)
                        continue
                    if temp.exists():
                        result = await asyncio.to_thread(verify_local_mp3, temp, parts)
                        if result["status"] == "local_verified":
                            temp.rename(target)
                            print("[RECOVERED]", slug, flush=True)
                        else:
                            print("[PRESERVED]", slug, result, flush=True)
                        continue
                    urls = data.get("audio_urls", [])
                    if len(urls) != 1:
                        raise ValueError("Expected one audio URL")
                    url = urls[0]
                    u = urlsplit(url)
                    if u.scheme != "https" or u.hostname not in MEDIA_HOSTS or u.username or u.password or u.port not in (None,443):
                        raise ValueError("Invalid media URL")
                    if stop.is_set():
                        return
                    print("[DOWNLOAD]", slug, flush=True)
                    response = await ctx.request.get(url, timeout=300000, max_redirects=0)
                    print("[HTTP]", slug, response.status, flush=True)
                    if response.status in STOP_CODES:
                        stop.set()
                        continue
                    if response.status != 200 or "audio/mpeg" not in response.headers.get("content-type",""):
                        continue
                    body = await response.body()
                    length = response.headers.get("content-length")
                    if not length or int(length) != len(body) or not 1024 < len(body) <= 120*1024*1024:
                        print("[FAILED] Size check", slug, flush=True)
                        continue
                    with temp.open("xb") as f:
                        f.write(body)
                    result = await asyncio.to_thread(verify_local_mp3, temp, parts)
                    if result["status"] == "local_verified":
                        temp.rename(target)
                        print("[VERIFIED]", slug, result, flush=True)
                    else:
                        print("[PRESERVED]", slug, result, flush=True)
                except Exception as exc:
                    print("[FAILED]", slug, type(exc).__name__, flush=True)
                finally:
                    if response is not None:
                        await response.dispose()
                    queue.task_done()
        try:
            await asyncio.gather(*(worker() for _ in range(args.workers)))
        finally:
            await ctx.close()
    db = database()
    try:
        audit_saved(db)
    finally:
        db.close()

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--authorized", action="store_true", required=True)
    ap.add_argument("--workers", type=int, default=6, choices=range(1,7))
    ap.add_argument("--limit", type=int, default=5)
    args = ap.parse_args()
    if args.limit < 1:
        ap.error("limit must be positive")
    asyncio.run(run(args))
