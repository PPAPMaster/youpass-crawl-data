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
