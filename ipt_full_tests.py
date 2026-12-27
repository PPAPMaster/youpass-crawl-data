"""Collect full IELTS Prediction Test Reading and Listening exams from your VIP session.

Defaults to five saved records per skill, distinguishing complete and partial
tests. Keeps account state and locally supplied audio private.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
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
VALIDATION_VERSION = 2
MIN_AUDIO_SECONDS = 1200  # Conservative floor for a full Listening recording.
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


def has_value(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return value is not None


def seconds(value):
    try:
        result = float(value)
        return result if 0 <= result < 86400 else None
    except (TypeError, ValueError):
        return None


def validate_full_post(post, skill, slug, *, local=False):
    if not isinstance(post, dict) or post.get("slug") != slug:
        raise ValueError("Quiz slug mismatch")
    if not local and post.get("hasAccess") is not True:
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
                    isinstance(q, dict) and has_value(q.get("correct")) for q in questions))
                source = "questions.correct"
            elif options:
                answer = all(isinstance(x.get("correct"), bool) for x in options) and sum(
                    x["correct"] for x in options) == end-start+1
                source = "options.correct"
            elif matrix:
                answer = len(matrix) == end - start + 1 and all(
                    x.get("correctCategoryLetter") for x in matrix)
                source = "matrixItems.correctCategoryLetter"
            elif matching:
                answer = len(matching) == end-start+1 and all(
                    has_value(x.get("correctAnswer")) for x in matching)
                source = "matchingItems.correctAnswer" if answer else "missing"
            else:
                # Fill-in answers are not always represented as separate fields.
                # Keep the original question HTML and explanation without inventing an answer.
                html_available = bool(group.get("question") and any(x.get("content") for x in explains))
                answer = False  # Presence of explanation HTML does not prove an answer key.
                source = "question_and_explanation_html" if html_available else "missing"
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
        # References are descriptive metadata only; this collector never fetches them.
        audio = list(dict.fromkeys(url for url in audio if isinstance(url, str)
                    and urlparse(url).scheme == "https" and urlparse(url).hostname in MEDIA_HOSTS))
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


def ffmpeg_executable():
    executable = shutil.which("ffmpeg")
    if executable:
        return executable
    try:
        from imageio_ffmpeg import get_ffmpeg_exe
        return get_ffmpeg_exe()
    except (ImportError, RuntimeError, OSError):
        return None


def verify_local_mp3(path, parts):
    """Decode a user-supplied local file; do not request the source audio URL."""
    if not path.is_file():
        return {"status": "missing", "file": None}
    executable = ffmpeg_executable()
    if not executable:
        return {"status": "validation_unavailable", "file": path.name,
                "error": "Install imageio-ffmpeg or ffmpeg"}
    # Force the MP3 demuxer and decode the entire input, counting decoded time.
    # The local file name must be associated with the correct test by the user.
    try:
        result = subprocess.run([executable, "-nostdin", "-hide_banner",
            "-loglevel", "error", "-xerror", "-f", "mp3", "-err_detect", "explode",
            "-i", str(path), "-map", "0:a:0", "-progress", "pipe:1", "-nostats",
            "-f", "null", "-"], capture_output=True, text=True, timeout=180)
        times = [int(m) for m in re.findall(r"^out_time_us=(\d+)\s*$", result.stdout, re.M)]
        if result.returncode != 0 or not times or "progress=end" not in result.stdout:
            return {"status": "invalid", "file": path.name, "error": "MP3 decode failed"}
        duration = max(times)/1_000_000
        starts = [seconds(part.get("audio_start")) for part in parts]
        ends = [seconds(part.get("audio_end")) for part in parts]
        lower_bound = max([MIN_AUDIO_SECONDS] + [x+1 for x in starts if x is not None]
                          + [x for x in ends if x is not None])
        if duration + 0.5 < lower_bound:
            return {"status": "too_short", "file": path.name,
                    "duration_seconds": round(duration, 2), "minimum_seconds": lower_bound}
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024*1024), b""):
                digest.update(chunk)
        return {"status": "local_verified", "file": path.name,
                "duration_seconds": round(duration, 2), "size": path.stat().st_size,
                "sha256": digest.hexdigest()}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {"status": "invalid", "file": path.name, "error": "MP3 check failed"}


def assess_completion(data, root=OUT):
    """Keep structure, content completeness, and local media checks separate."""
    v = data["validation"]
    skill = data["skill"]
    parts = data["post"]["quizFields"]["passages"]
    slug = data["post"]["slug"]
    blockers = []
    if v["groups_with_missing_answers"]:
        blockers.append("unverified_answers")
    if v["groups_without_explanations"]:
        blockers.append("missing_explanations")
    if skill == "listening":
        audio = verify_local_mp3(root / "audio" / (slug + ".mp3"), parts)
        v["audio_status"] = audio["status"] if audio["status"] != "missing" else (
            "reference_only" if data["audio_urls"] else "missing")
        v["local_audio"] = audio
        if audio["status"] != "local_verified":
            blockers.append("audio_" + v["audio_status"])
        transcript_missing = [i for i, part in enumerate(parts, 1) if not any(
            has_value(part.get(key)) for key in
            ("transcript", "transcription", "audio_transcript", "listening_transcript"))]
        v["parts_without_verified_transcript"] = transcript_missing
        v["transcript_field"] = ("Dedicated transcript fields present in all parts" if not transcript_missing
                                 else "Dedicated transcript fields missing; explanation HTML remains available")
        if transcript_missing:
            blockers.append("unverified_transcripts")
        boundaries = []
        duration = audio.get("duration_seconds") if audio["status"] == "local_verified" else None
        for i, part in enumerate(parts, 1):
            start, end = seconds(part.get("audio_start")), seconds(part.get("audio_end"))
            if start is None or end is None or start >= end or (duration is not None and end > duration + 0.5):
                boundaries.append(i)
        v["parts_without_verified_timestamps"] = boundaries
        if boundaries:
            blockers.append("unverified_timestamps")
    else:
        v["audio_status"] = "not_applicable"
    v["validation_version"] = VALIDATION_VERSION
    v["completion_blockers"] = blockers
    v["completion_state"] = "partial" if blockers else "done"
    return v["completion_state"]


def write_record(path, data):
    atomic_bytes(path, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))


def record_status(db, data):
    v = data["validation"]
    db.execute("""UPDATE tests SET state=?,error=?,updated=?,parts=?,questions=?,
               audio_references=? WHERE slug=?""",
               (v["completion_state"], ", ".join(v["completion_blockers"]), time.time(),
                v["parts"], v["question_count"], len(data["audio_urls"]), data["post"]["slug"]))


def audit_saved(db, root=OUT):
    """Reclassify old captures locally, import existing JSONs, and avoid recrawling."""
    (root / "audio").mkdir(parents=True, exist_ok=True)
    seen = set()
    for skill in ("reading", "listening"):
        for path in sorted((root / skill).glob("*.json")):
            slug = path.stem
            if not SLUG.fullmatch(slug):
                log("[AUDIT SKIP] Invalid filename", path.name)
                continue
            try:
                old = json.loads(path.read_text(encoding="utf-8-sig"))
                if old.get("skill") != skill:
                    raise ValueError("Saved skill mismatch")
                checked = validate_full_post(old.get("post"), skill, slug, local=True)
                # Preserve the supplied post and unrelated metadata. Refresh validation only.
                checked["post"] = old["post"]
                assess_completion(checked, root)
                updated = {**old, "validation": checked["validation"], "audio_urls": checked["audio_urls"]}
                previous = db.execute("SELECT skill FROM tests WHERE slug=?", (slug,)).fetchone()
                if previous and previous[0] != skill:
                    raise ValueError("Queue skill mismatch")
                if updated != old:
                    write_record(path, updated)
                db.execute("""INSERT OR IGNORE INTO tests (slug,skill,title,detail_url,collection,
                        collection_rank,item_rank) VALUES(?,?,?,?,?,?,?)""",
                           (slug, skill, old["post"].get("title") or slug, CATALOG+"/"+slug,
                            "Local capture", 0, 0))
                record_status(db, checked)
                seen.add(slug)
                log("[AUDIT]", slug, checked["validation"]["completion_state"],
                    ", ".join(checked["validation"]["completion_blockers"]) or "all checks passed")
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                # Preserve malformed local files for inspection instead of replacing them.
                db.execute("""INSERT OR IGNORE INTO tests (slug,skill,title,detail_url,collection,
                    collection_rank,item_rank,state,error) VALUES(?,?,?,?,?,?,?,'failed',?)""",
                    (slug, skill, slug, CATALOG+"/"+slug, "Local capture", 0, 0,
                     "Local file failed validation"))
                db.execute("UPDATE tests SET state='failed',error=? WHERE slug=? AND skill=?",
                           ("Local file failed validation", slug, skill))
                log("[AUDIT ERROR]", path.name, type(exc).__name__, str(exc)[:120])
    for slug, in db.execute("SELECT slug FROM tests WHERE state IN ('done','partial')").fetchall():
        if slug not in seen:
            db.execute("UPDATE tests SET state='retry',attempts=0,updated=0,error=? WHERE slug=?",
                       ("Saved JSON missing", slug))
    db.commit()


async def navigate(page, url, gate, stop):
    if stop.is_set():
        raise PermissionError("Collection paused after access restriction")
    await gate.wait()
    if stop.is_set():
        raise PermissionError("Collection paused after access restriction")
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
        await asyncio.to_thread(assess_completion, data)
        output = OUT / skill / (slug + ".json")
        if output.exists():
            raise ValueError("Existing local JSON must be audited or moved manually before recollecting")
        await asyncio.to_thread(write_record, output, data)
        return data
    finally:
        await page.close()


async def run(args):
    db = database()
    audit_saved(db)
    if args.audit_only:
        log("[FINAL]", counts(db), "folder", OUT)
        db.close()
        return
    db.execute("UPDATE tests SET state='retry',updated=0 WHERE state='running'")
    if args.retry_failed:
        db.execute("""UPDATE tests SET state='retry',attempts=0,error='',updated=0
                       WHERE state='failed' AND error!='Local file failed validation'""")
    db.commit()
    stop = asyncio.Event()
    lock = asyncio.Lock()
    gate = Gate(args.delay, args.jitter)
    goals = {"reading": args.reading, "listening": args.listening}
    if not args.discover_only and all(db.execute("SELECT count(*) FROM tests WHERE skill=? AND state IN ('done','partial')",
                                               (skill,)).fetchone()[0] >= goal for skill, goal in goals.items()):
        log("[TARGET ALREADY SAVED]", counts(db), "Use --audit-only after supplying local files.")
        db.close()
        return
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
                            done = db.execute("SELECT count(*) FROM tests WHERE skill=? AND state IN ('done','partial')",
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
                                    db.execute("SELECT count(*) FROM tests WHERE skill=? AND state IN ('done','partial')",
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
                            data = await collect(ctx, slug, skill, gate, stop, index)
                            v = data["validation"]
                            async with lock:
                                record_status(db, data)
                                db.commit()
                                log(f"[W{index} {v['completion_state'].upper()}] {skill} {slug}, "
                                    f"audio={v['audio_status']}, blockers={v['completion_blockers']}, {counts(db)}")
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
    ap.add_argument("--audit-only", action="store_true", help="Verify saved JSON and local MP3 files without opening Chrome")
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
