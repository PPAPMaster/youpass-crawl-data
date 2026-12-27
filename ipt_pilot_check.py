"""Offline completeness check for authorized IPT files. No network access."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import re
from ipt_normalize_v52 import normalize
from ipt_full_tests import verify_local_mp3

ROOT = Path(__file__).resolve().parent / "ipt_full_tests_data"

def check(path, skill, root):
    report = {"slug": path.stem, "skill": skill, "answers": 0,
              "structure": False, "explanation_parts": 0, "timestamp_candidates": 0}
    try:
        data = json.loads(path.read_bytes())
        review = root / "reviews" / path.name
        if review.is_file():
            candidate = json.loads(review.read_bytes())
            if candidate["post"]["id"] != data["post"]["id"]:
                raise ValueError("Review ID mismatch")
            data = candidate
        post = data["post"]
        if post["slug"] != path.stem or data["skill"] != skill:
            raise ValueError("Record mismatch")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", path.stem):
            raise ValueError("Invalid slug")
        if not post.get("id"):
            raise ValueError("Missing test ID")
        parts = post["quizFields"]["passages"]
        if len(parts) != (3 if skill == "reading" else 4):
            raise ValueError("Unexpected section count")
        normalized = normalize(data)
        report.update(
            id=post["id"], structure=True, answers=len(normalized["answers"]),
            missing_answers=normalized["missing_answers"],
            explanation_parts=sum(bool(p["explanations"]) for p in normalized["parts"]),
            timestamp_candidates=sum(len(p["timestamp_candidates"]) for p in normalized["parts"]),
            audio_sync_verified=False,
        )
        if skill == "listening":
            audio = verify_local_mp3(root / "audio" / (path.stem + ".mp3"), parts)
            report["audio"] = audio
            latest = max((c["end"] for p in normalized["parts"]
                          for c in p["timestamp_candidates"]), default=0)
            report["timestamp_bounds_ok"] = (latest > 0 and audio["status"] == "local_verified"
                                               and latest <= audio["duration_seconds"] + 0.5)
    except Exception as exc:
        report["error"] = type(exc).__name__
    return report

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--reading", type=int, default=10)
    parser.add_argument("--listening", type=int, default=10)
    parser.add_argument("--workers", type=int, default=6, choices=range(1, 7))
    args = parser.parse_args()
    if min(args.reading, args.listening) < 1:
        parser.error("Targets must be positive")
    rows = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        jobs = [pool.submit(check, p, skill, args.root)
                for skill in ("reading", "listening")
                for p in sorted((args.root / skill).glob("*.json"))]
        for future in as_completed(jobs):
            r = future.result()
            rows.append(r)
            print(f'[{r["skill"]}] {r["slug"]}: answers {r["answers"]}/40; '
                  f'parts with explanations {r["explanation_parts"]}; '
                  f'audio {r.get("audio", {}).get("status", "n/a")}; '
                  f'{r.get("error", "")}', flush=True)
    for skill, target in (("reading", args.reading), ("listening", args.listening)):
        unique = {}
        for r in sorted(rows, key=lambda x: (x["slug"])):
            if r["skill"] == skill and r["structure"] and not r.get("error"):
                unique.setdefault(r["id"], []).append(r)
        complete = sum(any(r["answers"] == 40 and
                           r["explanation_parts"] == (3 if skill == "reading" else 4)
                           and (skill == "reading" or
                                (r.get("audio", {}).get("status") == "local_verified"
                                 and r.get("timestamp_bounds_ok")))
                           for r in variants) for variants in unique.values())
        print(f'[TOTAL] {skill}: {len(unique)}/{target} structurally valid unique tests; '
              f'{complete}/{target} pass local checks; '
              f'{max(0, target-len(unique))} additional records needed', flush=True)
    print("Local checks do not establish answer correctness, per-question explanation coverage, "
          "full transcript coverage, or speech/audio alignment.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
