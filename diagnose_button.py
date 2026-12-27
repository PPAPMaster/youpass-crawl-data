"""Inspect one YouPass Reading card's navigation, without submitting answers."""
import asyncio
import json
from pathlib import Path
from urllib.parse import urlparse
from playwright.async_api import async_playwright
from capture import PROFILE

START = "https://youpass.vn/luyen-thi/ielts/reading?quiz_type=quiz&status=unfinished"
OUT = Path(__file__).resolve().parent / "youpass_button_diagnostic.json"

def safe_path(url):
    p = urlparse(url)
    if p.scheme == "https" and (p.hostname == "youpass.vn" or (p.hostname or "").endswith(".youpass.vn")):
        return p.path
    return "[external]"

async def main():
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE), channel="chrome", headless=False
        )
        page = context.pages[0] if context.pages else await context.new_page()
        observations = []
        def on_request(req):
            if req.resource_type in ("xhr", "fetch") and "youpass.vn" in urlparse(req.url).hostname if urlparse(req.url).hostname else False:
                observations.append({"method": req.method, "path": safe_path(req.url)})
        context.on("request", on_request)
        try:
            await page.goto(START, wait_until="domcontentloaded", timeout=45000)
            await asyncio.to_thread(input, "Wait until Reading cards are visible, then press ENTER: ")
            buttons = page.locator("button").filter(has_text="Luyện đề")
            count = await buttons.count()
            print(f"Found {count} buttons containing 'Luyện đề'.")
            if count == 0:
                print("No matching buttons. Check that the Reading cards are visible and try again.")
                return
            before = safe_path(page.url)
            pages_before = set(context.pages)
            print("Clicking only the FIRST exercise button for diagnosis.")
            await buttons.first.click(timeout=15000)
            await asyncio.sleep(5)
            new_pages = [tab for tab in context.pages if tab not in pages_before]
            report = {
                "listing_path": before,
                "button_count": count,
                "current_page_path": safe_path(page.url),
                "new_tab_paths": [safe_path(tab.url) for tab in new_pages],
                "network_requests": observations[-80:]
            }
            OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"Saved diagnostic to {OUT.name}")
            print("Upload this JSON file. Do not click submit or answer buttons.")
        finally:
            await context.close()

if __name__ == "__main__":
    asyncio.run(main())
