# IELTS Prediction Test full exams (Reading + Listening)

This collector is separate from the YouPass scripts. It visits full exam detail
pages exposed in your signed-in VIP session, saves structured JSON locally, and
keeps a resumable SQLite queue. Its default target is **five Reading and five
Listening records** (complete or partial) with six concurrent Playwright tabs. Every saved exam must
contain three Reading passages or four Listening parts and cover question
numbers 1–40 exactly once.

The site sometimes omits answer fields, explanations, or a dedicated transcript
field in the detail page. Each JSON records exactly which question ranges have
unverified answers and which groups lack explanations. Fill-in answers inside
explanation HTML are retained as HTML and flagged as needing review. A link
to Listening audio is not a downloaded recording. This collector does not
request the audio URL, which was restricted during the Cloud Browser pilot.
It can validate full MP3s obtained through a permitted export or provided by
the content owner and associated with the correct test by you.

## Windows setup

Place `ipt_full_tests.py` and `ipt_listening.py` together in your project folder.
Use a separate Chrome profile named `ipt_browser_profile`; do not reuse your
YouPass profile. Install Playwright and Chrome if necessary:

```powershell
py -m pip install playwright imageio-ffmpeg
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
`ipt_full_tests.sqlite3`. The `done` state now requires passing the data
completeness checks. A saved record with missing items is `partial`.
Both count towards the pilot limit, so missing media cannot trigger a crawl of
the entire catalog. Old `done` records are automatically re-audited; saved
JSON and existing YouPass files are preserved. If the target is already
saved, Chrome will not start again.
`--discover-only` previews the queued exams without collecting details.
`--max-pages 2` searches another catalog page if page 1 lacks enough accessible
exams. Login failures and HTTP 401/403/429 stop the run; do not route around
access controls or site restrictions.

## Attach and validate authorized audio (offline)

Put the full MP3 for each Listening exam, obtained through an authorized
download or supplied by its owner, in the `ipt_full_tests_data/audio/` folder.
Match the JSON slug and use the `.mp3` extension. For example, the recording
associated with `listening/listening-test-51-jgget.json` belongs at:

```text
ipt_full_tests_data/audio/listening-test-51-jgget.mp3
```

Run the offline audit:

```powershell
py -u .\ipt_full_tests.py --audit-only
```

No Chrome window or web requests are required. The audit decodes the complete
local MP3 with FFmpeg, checks that the decoded length is at least 20 minutes
and reaches the available section timestamps, and records duration, size and
SHA-256. If the file is missing, corrupt or short, the test remains `partial`.
These checks cannot prove that the recording matches the exam or contains its
entire intended content; use the correct full recording from your source.

For `done`, Reading also needs explicit answer fields and explanation groups;
Listening additionally needs audio, dedicated transcript fields and valid
start/end timestamps for every part. Fields embedded only in HTML may require
human review. See the JSON's `validation.completion_blockers` for what remains.
The audit does not invent answers, transcripts or timestamps. You can audit
again after correcting or supplying these fields in the local JSON.

Do not commit the profile, SQLite database, captured JSON, cookies, or media to
GitHub. Share copyrighted test material only as your permissions allow.
