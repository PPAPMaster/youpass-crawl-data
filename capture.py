"""Responsive YouPass Reading JSON collector. Use only with content you can access."""
import argparse
import asyncio
import hashlib
import json
import re
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "captured_data"
PROFILE = ROOT / "browser_profile"
PATH_HINTS = ("quizz", "passage", "answer-explanation", "vocab", "xem-truoc")
SENSITIVE = ("token", "secret", "password", "cookie", "authorization", "email", "phone", "session", "access_key", "refresh_key")


def allowed_response(url: str, content_type: str, status: int) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return (parsed.scheme == "https"
            and (host == "youpass.vn" or host.endswith(".youpass.vn"))
            and status == 200 and "json" in content_type.lower()
            and any(hint in parsed.path.lower() for hint in PATH_HINTS))


def sanitize(obj):
    if isinstance(obj, dict):
        return {k: sanitize(v) for k, v in obj.items()
                if not any(word in k.lower() for word in SENSITIVE)}
    if isinstance(obj, list):
        return [sanitize(x) for x in obj]
    return obj


def load_urls(path: Path, limit: int):
    urls = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")]
    for url in urls[:limit]:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not (
            parsed.hostname == "youpass.vn" or (parsed.hostname or "").endswith(".youpass.vn")
        ):
            raise ValueError(f"Not a YouPass HTTPS URL: {url}")
        yield url


def login_only():
    """Launch ordinary Chrome with the persistent crawler profile."""
    paths = [
        shutil.which("chrome"),
        os.path.join(os.environ.get("PROGRAMFILES", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("PROGRAMFILES(X86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
    ]
    chrome = next((x for x in paths if x and Path(x).is_file()), None)
    if not chrome:
        raise SystemExit("Google Chrome was not found.")
    PROFILE.mkdir(parents=True, exist_ok=True)
    print("Normal Chrome starting. Sign in, then close its window.")
    subprocess.Popen([chrome, f"--user-data-dir={PROFILE}", "--no-first-run",
                      "https://e-learning.youpass.vn/"]).wait()
    print("Chrome closed. Now run: py capture.py")


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--login-only", action="store_true")
    parser.add_argument("--urls", type=Path, help="Authorized quiz URLs, one per line")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--settle", type=float, default=3.0)
    args = parser.parse_args()
    if args.login_only:
        await asyncio.to_thread(login_only)
        return
    if args.limit < 1 or args.settle < 0:
        parser.error("--limit must be >= 1 and --settle >= 0")

    tasks = set()
    seen = set()
    semaphore = asyncio.Semaphore(3)

    async def capture(response):
        try:
            if not allowed_response(response.url, response.headers.get("content-type", ""), response.status):
                return
            async with semaphore:
                data = sanitize(await response.json())
                raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
                digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
                if digest in seen:
                    return
                seen.add(digest)
                parsed = urlparse(response.url)
                slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", parsed.path.strip("/"))[-65:] or "root"
                OUT.mkdir(parents=True, exist_ok=True)
                target = OUT / f"{slug}_{digest}.json"
                payload = json.dumps({"source_path": parsed.path, "data": data},
                                     ensure_ascii=False, indent=2)
                await asyncio.to_thread(target.write_text, payload, encoding="utf-8")
                print(f"[SAVED] {target.name}", flush=True)
        except Exception as exc:
            print(f"[SKIPPED] {type(exc).__name__}", flush=True)

    def on_response(response):
        # Schedule response parsing without blocking Playwright's event callback.
        if not allowed_response(response.url, response.headers.get("content-type", ""), response.status):
            return
        task = asyncio.create_task(capture(response))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE), channel="chrome", headless=False,
            service_workers="allow",
        )
        page = context.pages[0] if context.pages else await context.new_page()
        async def save_pages():
            """Save visible Reading text from every open YouPass tab."""
            saved = 0
            for tab in context.pages:
                try:
                    parsed = urlparse(tab.url)
                    if not (parsed.hostname == "youpass.vn" or (parsed.hostname or "").endswith(".youpass.vn")):
                        continue
                    if "/reading/" not in parsed.path:
                        continue
                    data = await tab.evaluate("""() => {
                        const clean = el => (el?.innerText || '').trim();
                        const roots = [...document.querySelectorAll('main, article, [class*="passage"], [class*="question"], [class*="reading"]')];
                        const blocks = roots.map(el => clean(el)).filter(s => s.length > 20);
                        const text = clean(document.body);
                        return {
                            title: document.title,
                            visible_text: text,
                            candidate_sections: [...new Set(blocks)].sort((a,b) => a.length-b.length).slice(0, 80)
                        };
                    }""")
                    if not data["visible_text"]:
                        print("[EMPTY] Reading page has no visible text yet", flush=True)
                        continue
                    OUT.mkdir(parents=True, exist_ok=True)
                    quiz_id = re.search(r"/reading/(\\d+)", parsed.path)
                    name = quiz_id.group(1) if quiz_id else "unknown"
                    digest = hashlib.sha256(data["visible_text"].encode("utf-8")).hexdigest()[:12]
                    target = OUT / f"reading_{name}_{digest}.json"
                    await asyncio.to_thread(target.write_text,
                        json.dumps({"source_path": parsed.path, "extraction": "visible_dom", "data": data},
                                   ensure_ascii=False, indent=2), encoding="utf-8")
                    print(f"[SAVED PAGE] {target.name}", flush=True)
                    saved += 1
                except Exception as exc:
                    print(f"[PAGE ERROR] {type(exc).__name__}: {exc}", flush=True)
            if not saved:
                print("[NO PAGES] Open a YouPass Reading exercise in this Chrome window, then type save.", flush=True)

        try:
            # Login before enabling response-body parsing for best responsiveness.
            await page.goto("https://e-learning.youpass.vn/", wait_until="commit", timeout=30000)
            context.on("response", on_response)
            print("Capture ON. Commands: save | status | quit", flush=True)
            if args.urls:
                for index, url in enumerate(load_urls(args.urls, args.limit), 1):
                    print(f"[{index}] {url}", flush=True)
                    try:
                        await page.goto(url, wait_until="commit", timeout=30000)
                        await asyncio.sleep(args.settle)
                        await save_pages()
                    except Exception as exc:
                        print(f"[NAVIGATION ERROR] {type(exc).__name__}: {exc}", flush=True)
            while True:
                cmd = (await asyncio.to_thread(input, "crawler> ")).strip().lower()
                if cmd == "save":
                    await save_pages()
                elif cmd == "status":
                    print(f"Open tabs: {len(context.pages)}; pending captures: {len(tasks)}; saved API responses: {len(seen)}", flush=True)
                    for tab in context.pages:
                        print(" -", urlparse(tab.url).path, flush=True)
                elif cmd in ("quit", "exit"):
                    await save_pages()
                    break
                else:
                    print("Type save, status, or quit. Enter alone does not exit.", flush=True)
            context.remove_listener("response", on_response)
            if tasks:
                await asyncio.wait(tasks, timeout=15)
        finally:
            await context.close()


if __name__ == "__main__":
    asyncio.run(main())
