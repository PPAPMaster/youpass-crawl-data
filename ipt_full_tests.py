"""Collect full IELTS Prediction Test Reading and Listening exams from your VIP session.

Defaults to five complete tests per skill. Keeps all account state and downloaded
content locally. The GitHub repository contains only code and instructions.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright

from ipt_listening import Gate, atomic_bytes, log, PROFILE

ROOT = Path(__file__).resolve().parent
BASE = "https://ieltspredictiontest.com"
CATALOG = BASE + "/ielts-exam-library"
DB = ROOT / "ipt_full_tests.sqlite3"
OUT = ROOT / "ipt_full_tests_data"
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
RANGE = re.compile(r"\b(\d+)\s*[-–]\s*(\d+)\b")
STOP_CODES = {401, 403, 429}
MEDIA_HOSTS = {"qaezioqosgthhqxzqjyd.supabase.co", "ieltspredictiontest.com",
               "www.ieltspredictiontest.com", "media.ieltspredictiontest.com"}


def database(path=DB):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS tests (
        slug TEXT PRIMARY KEY, skill TEXT NOT NULL, title TEXT NOT NULL,
        detail_url TEXT NOT NULL, collection TEXT NOT NULL,
        collection_rank INTEGER NOT NULL, item_rank INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
        error TEXT NOT NULL DEFAULT '', updated REAL NOT NULL DEFAULT 0,
        parts INTEGER DEFAULT 0, questions INTEGER DEFAULT 0,
        audio_references INTEGER DEFAULT 0
    )""")
    db.commit()
    return db


def counts(db):
    return dict(db.execute("SELECT skill||':'||state,count(*) FROM tests GROUP BY skill,state"))


def discover_catalog(db, initial_data, page=1):
    """Queue only full 3-passage Reading and 4-part Listening tests."""
    grouped = initial_data.get("data") or {}
    added = {"reading": 0, "listening": 0}
    for skill, parts in (("reading", 3), ("listening", 4)):
        for col_index, collection in enumerate(grouped.get(skill) or []):
            # Prefer the current Q3 collection; leave other collections as backup.
            title = str(collection.get("title") or "")
            rank = 0 if "Bộ Đề Thi Máy 2026" in title and "(" not in title else col_index + 1
            for item_index, exam in enumerate(collection.get("exams") or []):
                slug = exam.get("slug")
                fields = exam.get("quizFields") or {}
                if not isinstance(slug, str) or not SLUG.fullmatch(slug):
                    continue
                if len(fields.get("passages") or []) != parts:
                    continue
                cursor = db.execute("""INSERT OR IGNORE INTO tests
                    (slug,skill,title,detail_url,collection,collection_rank,item_rank)
                    VALUES(?,?,?,?,?,?,?)""", (slug, skill, exam.get("title") or slug,
                    CATALOG + "/" + slug, title, rank, page*1000 + item_index))
                added[skill] += cursor.rowcount
    db.commit()
    return added


def validate_full_post(post, skill, slug):
    if not isinstance(post, dict) or post.get("slug") != slug:
        raise ValueError("Quiz slug mismatch")
    if post.get("hasAccess") is not True:
        raise PermissionError("VIP access required for " + slug)
    fields = post.get("quizFields") or {}
    if skill not in [str(x).lower() for x in fields.get("skill") or []]:
        raise ValueError("Unexpected skill for " + slug)
    parts = fields.get("passages") or []
    expected_parts = 3 if skill == "reading" else 4
    if not isinstance(parts, list) or len(parts) != expected_parts:
        raise ValueError(f"Expected {expected_parts} parts, found {len(parts)}")
    numbers, group_checks = [], []
    for part_number, passage in enumerate(parts, 1):
        if skill == "reading" and len(passage.get("passage_content") or "") < 100:
            raise ValueError("Reading passage " + str(part_number) + " is empty")
        groups = passage.get("questions") or []
        if not groups:
            raise ValueError("No question groups in part " + str(part_number))
        for group in groups:
            title = group.get("title") or ""
            span = RANGE.search(title)
            pair = re.search(r"\b(\d+)\s+and\s+(\d+)\b", title, re.I)
            single = re.search(r"\bQuestion\s+(\d+)\b", title, re.I)
            if span:
                start, end = int(span[1]), int(span[2])
            elif pair:
                start, end = int(pair[1]), int(pair[2])
            elif single:
                start = end = int(single[1])
            else:
                raise ValueError("Cannot count question group " + title[:80])
            if not 1 <= start <= end <= 40:
                raise ValueError("Invalid question range " + title[:80])
            numbers.extend(range(start, end+1))
            questions = group.get("list_of_questions") or []
            options = group.get("list_of_options") or []
            matrix = (group.get("matrixQuestion") or {}).get("matrixItems") or []
            explains = group.get("explanations") or []
            matching = (group.get("matchingQuestion") or {}).get("matchingItems") or []
            if questions:
                answer = (len(questions) == end - start + 1 and all(
                    isinstance(q, dict) and q.get("correct") is not None for q in questions))
                source = "questions.correct"
            elif options:
                answer = all(isinstance(x.get("correct"), bool) for x in options) and any(
                    x["correct"] for x in options)
                source = "options.correct"
            elif matrix:
                answer = len(matrix) == end - start + 1 and all(
                    x.get("correctCategoryLetter") for x in matrix)
                source = "matrixItems.correctCategoryLetter"
            elif matching:
                answer = len(matching) == end-start+1 and all(
                    x.get("correctAnswer") is not None for x in matching)
                source = "matchingItems.correctAnswer" if answer else "missing"
            else:
                # Fill-in answers are not always represented as separate fields.
                # Keep the original question HTML and explanation without inventing an answer.
                answer = bool(group.get("question") and any(x.get("content") for x in explains))
                source = "question_and_explanation_html" if answer else "missing"
            group_checks.append({"part": part_number, "range": [start, end],
                                 "answer_source": source, "answer_verified": bool(answer),
                                 "has_explanation": any(x.get("content") for x in explains)})
    if sorted(numbers) != list(range(1, 41)):
        raise ValueError("Question numbers must cover 1–40 exactly once")
    audio = []
    if skill == "listening":
        node = (fields.get("audio") or {}).get("node") or {}
        if node.get("mediaItemUrl"):
            audio.append(node["mediaItemUrl"])
        for passage in parts:
            if passage.get("audio_url"):
                audio.append(passage["audio_url"])
        audio = list(dict.fromkeys(audio))
        if not audio:
            raise ValueError("No full-test audio supplied")
        for url in audio:
            parsed = urlparse(url)
            if parsed.scheme != "https" or parsed.hostname not in MEDIA_HOSTS:
                raise ValueError("Unexpected audio host " + str(parsed.hostname))
    selected = {k: post.get(k) for k in ("id", "title", "slug", "date", "link")}
    selected["quizFields"] = {k: fields.get(k) for k in
                              ("type", "skill", "time", "scoreType", "passages", "audio")}
    return {"skill": skill, "source": CATALOG + "/" + slug, "post": selected,
            "validation": {"parts": len(parts), "question_count": 40,
                           "groups": group_checks,
                           "answer_values_in_explanations": [
                               x["range"] for x in group_checks
                               if x["answer_source"] == "question_and_explanation_html"],
                           "groups_with_missing_answers": [
                               x["range"] for x in group_checks if not x["answer_verified"]],
                           "groups_without_explanations": [
                               x["range"] for x in group_checks if not x["has_explanation"]],
                           "transcript_field": "No dedicated field verified; inspect explanations HTML"},
            "audio_urls": audio}


async def navigate(page, url, gate, stop):
    await gate.wait()
    response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    if response and response.status in STOP_CODES:
        stop.set()
        raise PermissionError("Site HTTP " + str(response.status))
    if "/account/login" in page.url:
        stop.set()
        raise PermissionError("Sign-in required")
    return response


async def collect(ctx, slug, skill, gate, stop, worker):
    page = await ctx.new_page()
    try:
        log(f"[W{worker} OPEN] {skill} {slug}")
        await navigate(page, CATALOG + "/" + slug, gate, stop)
        props = await page.locator("#__NEXT_DATA__").evaluate(
            "node => JSON.parse(node.textContent).props.pageProps")
        data = validate_full_post(props.get("post"), skill, slug)
        # The detail page exposes an audio reference. Do not retrieve media here.
        data["validation"]["audio_status"] = "reference_only" if skill == "listening" else "not_applicable"
        output = OUT / skill / (slug + ".json")
        await asyncio.to_thread(atomic_bytes, output,
                                json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
        return len(data["post"]["quizFields"]["passages"]), len(data["audio_urls"])
    finally:
        await page.close()


async def run(args):
    db = database()
    db.execute("UPDATE tests SET state='retry',updated=0 WHERE state='running'")
    if args.retry_failed:
        db.execute("UPDATE tests SET state='retry',attempts=0,error='',updated=0 WHERE state='failed'")
    db.commit()
    stop = asyncio.Event()
    lock = asyncio.Lock()
    gate = Gate(args.delay, args.jitter)
    goals = {"reading": args.reading, "listening": args.listening}
    try:
        async with async_playwright() as p:
            ctx = await p.chromium.launch_persistent_context(
                str(PROFILE), channel="chrome", headless=False)
            try:
                catalog = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await gate.wait()
                response = await catalog.goto(CATALOG, wait_until="domcontentloaded", timeout=45000)
                if response and response.status in STOP_CODES:
                    raise PermissionError("Catalog HTTP " + str(response.status))
                viewer = await catalog.locator("#__NEXT_DATA__").evaluate(
                    "node => JSON.parse(node.textContent).props.pageProps.masterData?.viewer || null")
                if not viewer:
                    await catalog.goto(BASE + "/account/login?redirect=%2Fielts-exam-library",
                                       wait_until="domcontentloaded", timeout=45000)
                    await asyncio.to_thread(input, "Sign in in Chrome, then press ENTER here: ")
                    await navigate(catalog, CATALOG, gate, stop)
                    viewer = await catalog.locator("#__NEXT_DATA__").evaluate(
                        "node => JSON.parse(node.textContent).props.pageProps.masterData?.viewer || null")
                    if not viewer:
                        log("[STOP] VIP session was not detected")
                        return
                if not args.skip_discovery:
                    for number in range(1, args.max_pages + 1):
                        if number > 1:
                            await navigate(catalog, CATALOG + "?page=" + str(number), gate, stop)
                        initial = await catalog.locator("#__NEXT_DATA__").evaluate(
                            "node => JSON.parse(node.textContent).props.pageProps.initialData")
                        added = discover_catalog(db, initial, number)
                        log(f"[DISCOVER] page={number}, added={added}, {counts(db)}")
                        if number >= int((initial.get("pageInfo") or {}).get("totalPages") or 1):
                            break
                log("[QUEUE]", counts(db))
                if args.discover_only:
                    return

                async def reserve():
                    async with lock:
                        now = time.time()
                        for skill in ("reading", "listening"):
                            done = db.execute("SELECT count(*) FROM tests WHERE skill=? AND state='done'",
                                              (skill,)).fetchone()[0]
                            running = db.execute("SELECT count(*) FROM tests WHERE skill=? AND state='running'",
                                                 (skill,)).fetchone()[0]
                            if done+running >= goals[skill]:
                                continue
                            row = db.execute("""SELECT slug,skill,attempts FROM tests WHERE skill=?
                                AND state IN ('pending','retry') AND attempts < ? AND updated <= ?
                                ORDER BY collection_rank,item_rank LIMIT 1""",
                                (skill, args.retries, now)).fetchone()
                            if row:
                                db.execute("UPDATE tests SET state='running',attempts=attempts+1,updated=? WHERE slug=?",
                                           (now, row[0]))
                                db.commit()
                                return row
                        return None

                async def work(index):
                    while not stop.is_set():
                        row = await reserve()
                        if row is None:
                            async with lock:
                                remaining = any(
                                    db.execute("SELECT count(*) FROM tests WHERE skill=? AND state='done'",
                                               (skill,)).fetchone()[0] < goal and
                                    db.execute("""SELECT count(*) FROM tests WHERE skill=?
                                        AND (state='running' OR state IN ('pending','retry') AND attempts < ?)""",
                                               (skill, args.retries)).fetchone()[0] > 0
                                    for skill, goal in goals.items())
                            if remaining:
                                await asyncio.sleep(1)
                                continue
                            return
                        slug, skill, _ = row
                        try:
                            parts, audio_count = await collect(ctx, slug, skill, gate, stop, index)
                            async with lock:
                                db.execute("""UPDATE tests SET state='done',error='',updated=?,
                                    parts=?,questions=40,audio_references=? WHERE slug=?""",
                                    (time.time(), parts, audio_count, slug))
                                db.commit()
                                log(f"[W{index} DONE] {skill} {slug}, parts={parts}, questions=40, audio_refs={audio_count}, {counts(db)}")
                        except Exception as exc:
                            if isinstance(exc, PermissionError):
                                stop.set()
                            message = f"{type(exc).__name__}: {str(exc).splitlines()[0][:150]}"
                            async with lock:
                                attempts = db.execute("SELECT attempts FROM tests WHERE slug=?", (slug,)).fetchone()[0]
                                state = "failed" if attempts >= args.retries else "retry"
                                db.execute("UPDATE tests SET state=?,error=?,updated=? WHERE slug=?",
                                           (state, message, time.time()+5*attempts, slug))
                                db.commit()
                                log(f"[W{index} {state.upper()}] {skill} {slug}: {message}")

                await asyncio.gather(*(work(i) for i in range(1, args.workers+1)))
                log("[FINAL]", counts(db), "folder", OUT)
            finally:
                await ctx.close()
    finally:
        db.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--reading", type=int, default=5)
    ap.add_argument("--listening", type=int, default=5)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--delay", type=float, default=2)
    ap.add_argument("--jitter", type=float, default=1)
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--max-pages", type=int, default=1)
    ap.add_argument("--skip-discovery", action="store_true")
    ap.add_argument("--discover-only", action="store_true")
    ap.add_argument("--retry-failed", action="store_true")
    args = ap.parse_args()
    if not 1 <= args.workers <= 6 or min(args.reading,args.listening) < 0 or args.reading+args.listening < 1:
        ap.error("Choose 1–6 workers and a positive number of tests")
    if args.delay < 1 or args.jitter < 0 or args.retries < 1 or args.max_pages < 1:
        ap.error("Delay must be >=1; other limits must be positive")
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        log("[INTERRUPTED] Progress saved. Run again to resume")


if __name__ == "__main__":
    main()
