"""Capture authorized review content into separate local sidecars."""
import json
import re
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
from ipt_full_tests import OUT, PROFILE, SLUG, validate_full_post, write_record

def main():
    folder = OUT / "reviews"
    folder.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(PROFILE), channel="chrome", headless=False)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://ieltspredictiontest.com", wait_until="domcontentloaded")
            while True:
                command = input("Open your existing review page in Chrome. ENTER to capture, q to quit: ")
                if command.strip().lower() == "q":
                    break
                try:
                    candidates = [x for x in ctx.pages if urlsplit(x.url).hostname in ("ieltspredictiontest.com","www.ieltspredictiontest.com") and urlsplit(x.url).path.startswith("/test-result/explanation/")]
                    if len(candidates) != 1:
                        print("[SKIP] Open exactly one review tab.")
                        continue
                    props = candidates[0].locator("#__NEXT_DATA__").evaluate("n => JSON.parse(n.textContent).props.pageProps")
                    post = props["post"]
                    slug = post["slug"]
                    if not SLUG.fullmatch(slug):
                        raise ValueError("Invalid slug")
                    matches = [(s, OUT / s / (slug+".json")) for s in ("reading","listening") if (OUT / s / (slug+".json")).is_file()]
                    if len(matches) != 1:
                        raise ValueError("No unique existing test")
                    skill, original = matches[0]
                    old = json.loads(original.read_text(encoding="utf-8-sig"))
                    if old["post"]["id"] != post["id"]:
                        raise ValueError("Quiz ID mismatch")
                    result = props["testResult"]["testResultFields"]
                    if result["quiz"]["node"]["id"] != post["id"]:
                        raise ValueError("Review quiz mismatch")
                    checked = validate_full_post(post, skill, slug, local=True)
                    target = folder / (slug+".json")
                    if target.exists():
                        print("[SKIP] Existing review preserved", slug)
                        continue
                    checked["source"] = "authenticated review"
                    write_record(target, checked)
                    v = checked["validation"]
                    print("[SAVED]", target)
                    print("Missing verified answer groups:", v["groups_with_missing_answers"])
                    print("Missing explanation groups:", v["groups_without_explanations"])
                    print("Submitted answers and account metadata excluded.")
                except Exception as exc:
                    print("[FAILED]", type(exc).__name__, str(exc)[:120])
        finally:
            ctx.close()

if __name__ == "__main__":
    main()
