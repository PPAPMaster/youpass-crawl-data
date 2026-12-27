# YouPass Reading Data Collector

A local, permission-aware Playwright tool for collecting **Reading quiz JSON responses that your signed-in browser is authorized to view**. It does not bypass authentication, solve CAPTCHAs, or enumerate restricted quizzes.

## Setup (Windows PowerShell)

```powershell
git clone https://github.com/PPAPMaster/youpass-crawl-data.git
cd youpass-crawl-data
py -m pip install -r requirements.txt
py -m playwright install chromium
py capture.py
```

A browser opens. Sign in normally, then open Reading quizzes you can access. Press Enter in the terminal to finish. Only matching quiz/passage/explanation/vocabulary JSON is saved under `captured_data/`.

To automatically visit **up to 10 URLs you supply** (one URL per line), create `quiz_urls.txt` and run:

```powershell
py capture.py --urls quiz_urls.txt --limit 10
```

Sign in first if needed; use `py capture.py` once to establish a local session. If the website loads slowly, the crawler uses `commit` navigation and a short settle period instead of waiting for every asset.

## Safety and limitations

- Do not commit `browser_profile/`, `captured_data/`, HAR files, cookies, or tokens.
- Responses are restricted to known Reading-related API paths and are sanitized for common sensitive fields before saving. **Review collected data before sharing**; custom fields can still contain personal information.
- If a page returns 403, sign in through the website or verify your access; the tool does not work around restrictions.
- GitHub Actions only runs offline tests; authenticated crawling happens locally.
- Follow the website's terms and respect content owners' rights.

## Export captured Reading tests

After capturing one or more quizzes, run:

```powershell
py export_reading.py
```

Each quiz is exported to `exported_reading/reading_<quiz_id>.json`. The exporter groups captures by quiz ID, selects the most complete question set, merges vocabulary from matching captures, and reports missing answers or explanations. It does **not** invent missing data. It works offline and does not require another YouPass login.

The exporter retains passage and explanation HTML; review source rights before redistribution. The export folder is local and should not be committed.

## V6: Discover and process many Reading tests

V6 discovers **links actually rendered** on YouPass listing pages you can access.
It does not guess sequential quiz IDs, bypass login, or circumvent rate limits.

1. Sign in locally with `py capture.py --login-only` if needed; close that Chrome window.
2. Copy the URL of a YouPass page listing Reading tests.
3. Run (replace the example URL with the real listing URL):

```powershell
py batch_v6.py --listing "https://e-learning.youpass.vn/YOUR-READING-LIST" --discover-only
py batch_v6.py --limit 1000 --max-listings 100 --delay 5
```

The first command discovers links and saves them to `crawl_progress.sqlite3`.
The second resumes the queue, captures API responses and exports available quiz data.
V6 starts only after you press Enter following login. It stops on 401, 403, 429 or
a login redirect. Resume by rerunning the same command after resolving access.

Use `--listing-file reading_lists.txt` to seed multiple listing pages.
The file contains one permitted listing URL per line. This crawler does **not**
automatically click JavaScript-only pagination buttons or infer undisclosed routes.
If the listing uses those patterns, provide additional listing URLs or adapt the
discovery strategy after inspecting the actual page.

Progress is based on **visited pages**, not verified data completeness. Review
`exported_reading/` and its validation fields to confirm each test was captured.
Data, session profile, and progress database must remain private and local.

### V6 updated for the verified Reading listing (December 2026)

The older link-scanning discovery has been replaced. Use the site's observed
`/v1/quizzes` listing responses and its on-page Next button. The user's
diagnostic showed 576 exercises (29 pages at 20/page) in the `unfinished`
filter. This is not necessarily the entire Reading catalog.

```powershell
py batch_v6.py --discover-only --max-listings 29
py batch_v6.py --limit 5 --max-listings 29 --delay 5
```

**Run the five-item pilot before attempting 576.** V6 currently selects
the FREE button on a card with the title observed in the listing response;
it will not attempt a paid button. Card clicking, actual answer/explanation
completeness and quiz-to-capture association have not been validated live.
A completed row currently means a new matching JSON response was captured
during the visit, not that the full export has been independently verified.

The new database is `crawl_progress_v6.sqlite3`. The earlier
`crawl_progress.sqlite3` is left untouched. Both are ignored by Git.
