"""Inspect a permitted YouPass listing's navigation structure (no credentials exported)."""
import asyncio
import json
import re
from pathlib import Path
from urllib.parse import urlparse, urlunparse
from playwright.async_api import async_playwright
from capture import PROFILE

URL = "https://youpass.vn/luyen-thi/ielts/reading?quiz_type=quiz&status=unfinished"
OUT = Path(__file__).resolve().parent / "youpass_discovery_diagnostic.json"

def safe_url(value):
    try:
        p = urlparse(value)
        if p.scheme != "https" or not (p.hostname == "youpass.vn" or (p.hostname or "").endswith(".youpass.vn")):
            return None
        # Query strings can include sensitive state; retain path only.
        return urlunparse((p.scheme, p.netloc, p.path, "", "", ""))
    except Exception:
        return None

async def main():
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE), channel="chrome", headless=False
        )
        page = context.pages[0] if context.pages else await context.new_page()
        try:
            await page.goto(URL, wait_until="domcontentloaded", timeout=45000)
            print("Wait for the Reading cards to appear in Chrome.")
            await asyncio.to_thread(input, "Press ENTER when the listing has loaded: ")
            data = await page.evaluate("""() => ({
                links: [...document.querySelectorAll('a[href]')].slice(0, 400).map(a => ({
                    href: a.href, text: (a.innerText || '').trim().slice(0, 100)
                })),
                buttons: [...document.querySelectorAll('button, [role="button"]')].slice(0, 100).map(b => ({
                    text: (b.innerText || b.getAttribute('aria-label') || '').trim().slice(0, 100)
                })),
                navigation: [...document.querySelectorAll('[onclick], [role="link"]')].slice(0, 100).map(e => ({
                    tag: e.tagName, text: (e.innerText || '').trim().slice(0, 80)
                }))
            })""")
            links = []
            for link in data["links"]:
                url = safe_url(link["href"])
                if url:
                    links.append({"path": urlparse(url).path, "label": link["text"]})
            report = {
                "page_path": urlparse(page.url).path,
                "links": links,
                "buttons": data["buttons"],
                "navigation": data["navigation"]
            }
            OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"Saved {len(links)} same-site links to {OUT.name}")
            print("Send this JSON file for discovery-pattern analysis.")
        finally:
            await context.close()

if __name__ == "__main__":
    asyncio.run(main())
