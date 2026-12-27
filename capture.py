"""Capture authorized Reading-related JSON while browsing YouPass locally."""
import argparse
import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "captured_data"
PROFILE = ROOT / "browser_profile"
ALLOWED_HOSTS = {"youpass.vn"}
PATH_HINTS = ("quizz", "passage", "answer-explanation", "vocab", "xem-truoc")
SENSITIVE = ("token", "secret", "password", "cookie", "authorization", "email", "phone", "session", "access_key", "refresh_key")


def allowed_response(url: str, content_type: str, status: int) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return (
        parsed.scheme == "https"
        and (host == "youpass.vn" or host.endswith(".youpass.vn"))
        and status == 200
        and "json" in content_type.lower()
        and any(hint in parsed.path.lower() for hint in PATH_HINTS)
    )


def sanitize(obj):
    if isinstance(obj, dict):
        return {k: sanitize(v) for k, v in obj.items()
                if not any(word in k.lower() for word in SENSITIVE)}
    if isinstance(obj, list):
        return [sanitize(x) for x in obj]
    return obj


def capture(response):
    try:
        if not allowed_response(response.url, response.headers.get("content-type", ""), response.status):
            return
        data = sanitize(response.json())
        parsed = urlparse(response.url)
        identifier = hashlib.sha256((parsed.netloc + parsed.path).encode()).hexdigest()[:12]
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", parsed.path.strip("/"))[-70:] or "root"
        OUT.mkdir(parents=True, exist_ok=True)
        target = OUT / f"{slug}_{identifier}.json"
        target.write_text(json.dumps({
            "source_path": parsed.path, "data": data
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[SAVED] {target.name}", flush=True)
    except Exception as exc:
        print(f"[SKIPPED] response unavailable: {type(exc).__name__}", flush=True)


def load_urls(path: Path, limit: int):
    urls = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")]
    for url in urls[:limit]:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not (
            parsed.hostname == "youpass.vn" or
            (parsed.hostname or "").endswith(".youpass.vn")
        ):
            raise ValueError(f"Not a YouPass HTTPS URL: {url}")
        yield url


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--urls", type=Path, help="File with authorized quiz URLs, one per line")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--settle", type=float, default=3.0, help="Seconds after each navigation")
    args = parser.parse_args()
    if args.limit < 1 or args.settle < 0:
        parser.error("--limit must be >= 1 and --settle >= 0")
    with sync_playwright() as p:
        browser = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE), channel="chrome", headless=False,
            service_workers="allow",
        )
        browser.on("response", capture)
        page = browser.pages[0] if browser.pages else browser.new_page()
        try:
            if args.urls:
                for idx, url in enumerate(load_urls(args.urls, args.limit), 1):
                    print(f"[{idx}] {url}", flush=True)
                    try:
                        page.goto(url, wait_until="commit", timeout=30000)
                        page.wait_for_timeout(int(args.settle * 1000))
                    except Exception as exc:
                        print(f"[NAVIGATION ERROR] {type(exc).__name__}: {exc}", flush=True)
                input("Finished. Press Enter to close browser... ")
            else:
                page.goto("https://e-learning.youpass.vn/", wait_until="commit", timeout=30000)
                print("Sign in and open Reading quizzes in the browser. Press Enter to finish.")
                input()
                page.wait_for_timeout(500)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
