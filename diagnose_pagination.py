"""Inspect public quiz-list metadata and pagination without exporting quiz content."""
import asyncio
import json
from pathlib import Path
from urllib.parse import urlparse
from playwright.async_api import async_playwright
from capture import PROFILE

START = "https://youpass.vn/luyen-thi/ielts/reading?quiz_type=quiz&status=unfinished"
OUT = Path(__file__).resolve().parent / "youpass_pagination_metadata.json"

async def main():
    records = []
    tasks = set()
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(user_data_dir=str(PROFILE), channel="chrome", headless=False)
        page = context.pages[0] if context.pages else await context.new_page()
        async def inspect(response):
            try:
                parsed = urlparse(response.url)
                if parsed.hostname != "api.youpass.vn" or parsed.path != "/v1/quizzes" or response.status != 200:
                    return
                obj = await response.json()
                data = obj.get("data") if isinstance(obj, dict) else None
                if not isinstance(data, dict):
                    return
                items = data.get("items", [])
                records.append({
                    "total": data.get("total"),
                    "page": data.get("page"),
                    "page_size": data.get("page_size"),
                    "item_count": len(items) if isinstance(items, list) else None,
                    "item_keys": sorted(items[0].keys()) if isinstance(items, list) and items and isinstance(items[0], dict) else [],
                    "query_parameter_names": sorted(set(k for k, _ in __import__("urllib.parse", fromlist=["parse_qsl"]).parse_qsl(parsed.query))),
                })
            except Exception as exc:
                print("Response skipped:", type(exc).__name__)
        def on_response(response):
            task = asyncio.create_task(inspect(response))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        context.on("response", on_response)
        try:
            await page.goto(START, wait_until="domcontentloaded", timeout=45000)
            await asyncio.to_thread(input, "Wait for cards to load, then press ENTER: ")
            next_link = page.locator('a[aria-label="Go to next page"]')
            if await next_link.count() and await next_link.first.is_visible():
                print("Opening page 2 through the site's own pagination.")
                await next_link.first.click()
                await asyncio.sleep(4)
            if tasks:
                await asyncio.wait(tasks, timeout=15)
            OUT.write_text(json.dumps({"responses": records}, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"Saved {OUT.name} with {len(records)} response summaries.")
        finally:
            context.remove_listener("response", on_response)
            await context.close()

if __name__ == "__main__":
    asyncio.run(main())
