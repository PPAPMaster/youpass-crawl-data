# IELTS Prediction Test full exams (Reading + Listening)

This collector is separate from the YouPass scripts. It visits full exam detail
pages exposed in your signed-in VIP session, saves structured JSON locally, and
keeps a resumable SQLite queue. Its default target is **five Reading and five
Listening exams** with six concurrent Playwright tabs. Every saved exam must
contain three Reading passages or four Listening parts and cover question
numbers 1–40 exactly once.

The site sometimes omits answer fields, explanations, or a dedicated transcript
field in the detail page. Each JSON records exactly which question ranges have
unverified answers and which groups lack explanations. Fill-in answers inside
explanation HTML are retained as HTML, not guessed or normalized. Listening
JSONs include an audio URL reference and `audio_status: reference_only`;
**this script does not download audio**. Never treat a reference as a playable
local recording.

## Windows setup

Place `ipt_full_tests.py` and `ipt_listening.py` together in your project folder.
Use a separate Chrome profile named `ipt_browser_profile`; do not reuse your
YouPass profile. Install Playwright and Chrome if necessary:

```powershell
py -m pip install playwright
py -m playwright install chrome
```

Run from the folder containing those scripts:

```powershell
py -u .\ipt_full_tests.py --workers 6 --reading 5 --listening 5 --delay 2 --jitter 1
```

The first run opens Chrome. Sign in to your VIP account if requested, then
press Enter in PowerShell. If the account session is already recognized, the
collector proceeds without asking. A single persistent browser context creates
up to six worker tabs; the shared gate spaces page navigations by at least two
seconds plus random jitter. You can reduce workers (`--workers 3`) when the
site or your connection slows down. Stop with Ctrl+C and run the same command
again to resume. `--retry-failed` requeues items that exhausted three tries.

Files are stored under `ipt_full_tests_data/reading/` and
`ipt_full_tests_data/listening/`. The SQLite progress database is
`ipt_full_tests.sqlite3`; `state='done'` means the structurally validated JSON
was written, **not** that the site provided every answer or transcript.
`--discover-only` previews the queued exams without collecting details.
`--max-pages 2` searches another catalog page if page 1 lacks enough accessible
exams. Login failures and HTTP 401/403/429 stop the run; do not route around
access controls or site restrictions.

Do not commit the profile, SQLite database, captured JSON, cookies, or media to
GitHub. Share copyrighted test material only as your permissions allow.
