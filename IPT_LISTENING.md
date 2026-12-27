# IELTS Prediction Test Listening collector

The standalone `ipt_listening.py` script discovers exercises from the signed-in
Listening library, saves verified question data and audio to local files, and
resumes through an SQLite queue. It does not use the YouPass profile or database.

## First run on Windows

Stop other Chrome processes using the same IPT profile before starting.
Install Playwright if needed with `py -m pip install playwright`. Ordinary
Chrome must be installed. From the repository directory run:

```powershell
py -u .\ipt_listening.py --workers 6 --limit 12 --max-pages 2
```

The first run opens an `ipt_browser_profile` Chrome window. Sign in there if
prompted, then press ENTER in PowerShell. The program validates the first
exercise and audio before running the remaining workers. It displays progress
for each listing page, exercise, audio file, retry, and completion.

To discover more listing pages and continue later:

```powershell
py -u .\ipt_listening.py --workers 6 --limit 50 --max-pages 28
```

After full discovery, skip the listing walk on later runs:

```powershell
py -u .\ipt_listening.py --workers 6 --limit 50 --skip-discovery
```

`--limit` counts distinct exercises selected for the current run. Existing
`done` records are never scheduled again. After fixing a persistent failure,
use `--retry-failed` to reset failed items. Press Ctrl+C to stop and resume later.

## Outputs and checks

- `ipt_listening.sqlite3` tracks pending, retry, running, failed, and done.
- `ipt_listening_data/quizzes/<slug>.json` contains quiz metadata, passages,
  questions, correct-answer fields, available explanation HTML, and audio
  checksums. Viewer information and individual test attempts are excluded.
- `ipt_listening_data/audio/<slug>_*.mp3` contains downloaded audio where
  supplied by the exercise. The quiz is marked done after audio is verified.
- `validation.groups_without_explanations` records missing explanations from
  the site. A standalone transcript field was not found in the observed test.
  Check explanation HTML for speaker-labelled dialogue.

The first inspected VIP test had four question groups and ten questions. Its
audio used a Supabase storage host. Other page formats are checked before
saving and may need parser updates. HTTP 401, 403, or 429 stops the run.

The GitHub repository contains code only. Keep downloaded media and account
profile private, and check the provider's permission for any intended sharing
or redistribution of their exercise material.
