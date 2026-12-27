"""Recover audio for up to five existing Listening records with permission."""
import argparse
import json
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen, HTTPRedirectHandler, build_opener
from urllib.error import HTTPError
from ipt_full_tests import OUT, MEDIA_HOSTS, SLUG, verify_local_mp3, audit_saved, database, log

def allowed(url):
    p = urlparse(url)
    return p.scheme == "https" and p.hostname in MEDIA_HOSTS and not p.username and not p.password and p.port in (None, 443)

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--authorized", action="store_true")
    args = parser.parse_args()
    if not args.authorized:
        parser.error("Confirm permission for automated audio downloads with --authorized")
    opener = build_opener(NoRedirect())
    folder = OUT / "audio"
    folder.mkdir(parents=True, exist_ok=True)
    paths = sorted((OUT / "listening").glob("*.json"))[:5]
    for path in paths:
        temp = None
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            slug = data["post"]["slug"]
            if slug != path.stem or not SLUG.fullmatch(slug):
                raise ValueError("Invalid slug")
            parts = data["post"]["quizFields"]["passages"]
            target = folder / (slug + ".mp3")
            if target.exists():
                log("[EXISTING]", slug, verify_local_mp3(target, parts)["status"])
                continue
            urls = data.get("audio_urls", [])
            if len(urls) != 1 or not allowed(urls[0]):
                log("[SKIP]", slug, "No single approved full recording URL")
                continue
            temp = folder / (slug + ".download")
            log("[DOWNLOAD]", slug)
            with opener.open(Request(urls[0], headers={"Accept": "audio/mpeg, application/octet-stream", "Accept-Encoding": "identity"}), timeout=60) as response:
                if response.status != 200:
                    raise ValueError("Expected complete HTTP 200 response")
                ctype = response.headers.get_content_type()
                if ctype not in ("audio/mpeg", "audio/mp3", "application/octet-stream"):
                    raise ValueError("Unexpected media type")
                length = int(response.headers.get("Content-Length") or 0)
                if length > 120_000_000:
                    raise ValueError("Recording exceeds size limit")
                total = 0
                with temp.open("wb") as f:
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if total > 120_000_000:
                            raise ValueError("Recording exceeds size limit")
                        f.write(chunk)
                if length and total != length:
                    raise ValueError("Incomplete response")
            check = verify_local_mp3(temp, parts)
            if check["status"] != "local_verified":
                raise ValueError("Audio validation: " + check["status"])
            temp.replace(target)
            log("[AUDIO SAVED]", slug, check["duration_seconds"], "seconds")
        except HTTPError as exc:
            log("[STOP]", slug, "HTTP", exc.code)
            break
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log("[FAILED]", path.stem, type(exc).__name__)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        time.sleep(3)
    with database() as db:
        audit_saved(db)
    log("[FINISHED] Review audit blockers")

if __name__ == "__main__":
    main()
