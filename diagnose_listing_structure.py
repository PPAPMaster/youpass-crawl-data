"""Inspect YouPass Reading listing cards and quiz-list response structure.

No answer submission, no clicking exercises, and no response-body export.
Only key names, counts, and safe element labels are written.
"""
import asyncio
import json
from pathlib import Path
from urllib.parse import urlparse
from playwright.async_api import async_playwright
from capture import PROFILE

URL = "https://youpass.vn/luyen-thi/ielts/reading?quiz_type=quiz&status=unfinished"
OUTPUT = Path(__file__).resolve().parent / "youpass_listing_structure.json"

def shape(value, depth=0):
    if depth >= 3:
        return type(value).__name__
    if isinstance(value, dict):
        return {str(k): shape(v, depth + 1) for k, v in list(value.items())[:35]}
    if isinstance(value, list):
        return {"type": "array", "length": len(value), "first_item": shape(value[0], depth + 1) if value else None}
    return type(value).__name__

async def main():
    report = {"quiz_responses": [], "cards": [], "pagination": []}
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE), channel="chrome", headless=False
        )
        page = context.pages[0] if context.pages else await context.new_page()
        tasks = set()
        async def observe(response):
            try:
                parsed = urlparse(response.url)
                if parsed.path.rstrip("/") != "/v1/quizzes" or response.status != 200:
                    return
                if "json" not in response.headers.get("content-type", "").lower():
                    return
                data = await response.json()
                report["quiz_responses"].append({
                    "host": parsed.hostname,
                    "status": response.status,
                    "structure": shape(data),
                })
            except Exception as exc:
                print("Response inspection skipped:", type(exc).__name__)
        def on_response(response):
            task = asyncio.create_task(observe(response))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        context.on("response", on_response)
        try:
            await page.goto(URL, wait_until="domcontentloaded", timeout=45000)
            await asyncio.to_thread(input, "Wait until Reading cards load, then press ENTER: ")
            report["cards"] = await page.locator("button").filter(has_text="Luyện đề").evaluate_all(
                """nodes => nodes.slice(0, 8).map(b => {
                    let parent = b.parentElement;
                    for (let i = 0; i < 3 && parent; i++, parent = parent.parentElement) {
                        if ((parent.innerText || '').length > 40) break;
                    }
                    return {
                        button_text: (b.innerText || '').trim().slice(0, 90),
                        button_html: b.outerHTML.slice(0, 650),
                        parent_text: (parent?.innerText || '').trim().slice(0, 400),
                        parent_html: (parent?.outerHTML || '').slice(0, 1200)
                    };
                })"""
            )
            report["pagination"] = await page.locator(
                "button, [role=button], [aria-label], [class*=pagination]"
            ).evaluate_all(
                """nodes => nodes.filter(e => /next|previous|trang|page|sau|trước|\\d+/i.test(
                    (e.innerText || '').trim().slice(0, 30) + ' ' + (e.getAttribute('aria-label') || '')
                )).slice(0, 35).map(e => ({
                    tag: e.tagName,
                    text: (e.innerText || '').trim().slice(0, 60),
                    aria: e.getAttribute('aria-label')
                }))"""
            )
            if tasks:
                await asyncio.wait(tasks, timeout=15)
            OUTPUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"Saved {OUTPUT.name}; responses: {len(report['quiz_responses'])}, sample buttons: {len(report['cards'])}")
        finally:
            context.remove_listener("response", on_response)
            await context.close()

if __name__ == "__main__":
    asyncio.run(main())
