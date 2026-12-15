# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Big picture

This project is **not a long-running service**. It is a cron-driven scrape-and-publish pipeline whose output is a set of generated files (`index.html`, `data.json`, `version.json`) committed into the repo and served by **GitHub Pages**. The end user only ever sees that page (or the app reading `data.json`).

**Two repos are involved.** Production is `amapr24/tee-time-monitor` (upstream): cron-job.org dispatches its workflow and GitHub Pages serves its output. Development happens in the fork `linksgolfpr/tee-time-monitor-cursor`; changes flow upstream via cross-repo PR (`fork:main` → `upstream:production`), and the fork is periodically synced back from upstream. Code you change here does not run in production until that upstream PR is merged.

Flow on every production run:

1. `cron-job.org` (external) fires `POST https://api.github.com/repos/amapr24/tee-time-monitor/actions/workflows/tee-time-monitor.yml/dispatches` with a PAT (~every 10 minutes), triggering the workflow on `production`.
2. The GitHub Action checks out the repo, installs pinned dependencies + Chromium (both cached, keyed on `requirements.txt`), restores per-course JSON caches from Actions cache, runs `python tee_time_monitor.py`, saves the caches back, then commits and pushes any change to the generated files.
3. GitHub Pages serves the updated `index.html`; the page polls `version.json` every 30 s and reloads itself when the `ts` value changes (there is no meta refresh).

The pipeline used to route through Vercel serverless functions (`api/trigger.js` dispatched the workflow, `api/teetimes.js` proxied the HTML, and the root `index.html` was a loader that fetched from `/api/teetimes`). That layer was removed on 2026-04-19 in response to the Vercel incident. Do not reintroduce a `/api/*` dependency on a backend that doesn't exist — GitHub Pages has no server side. If a "trigger now from the browser" feature is ever wanted back, it needs a separate host (Cloudflare Workers is the obvious pick) because a GitHub PAT cannot live in static HTML.

`.nojekyll` at the repo root disables Jekyll processing on Pages.

State lives in three places:
- **Per-course cache files** (`cache_<course>.json`) — restored/saved via `actions/cache`. Used to detect *new* slots vs. previous run. Each date entry is `{"slots": [...], "fetched_at": iso}` (bare-list legacy entries still load); preserved data is badged stale after 30 minutes and stops being shown after 2 hours, so a long outage can't present hours-old slots as available. `data.json` days carry additive `fetchedAt`/`stale` fields. The cache key uses `${{ github.run_id }}` on save with `restore-keys: teetime-cache-` so each run writes a fresh entry and reads the latest one (see the comment block in the workflow — do not "simplify" this to a static key).
- **`index.html` + `version.json`** — committed back on every run. `index.html` is both the published UI and the durable record of the last successful scrape; `generate_html()` rebuilds it entirely from the cache files. `version.json` holds a timestamp the page polls to know when to reload.
- **`data.json`** — committed on every run by `generate_data_json()`; consumed by the Miami Tee Times app. Keep its schema stable unless the app changes too.

## `tee_time_monitor.py` architecture

Single file, organized as:

- `COURSES` list at the top — the config. Five courses: **Miami Lakes**, **Miami Beach**, **Normandy Shores**, **Plantation Preserve**, **Miami Shores**. Each entry has a `type` that routes to a scraper:
  - `chronogolf` → two paths: all four Chronogolf courses carry a `chronogolf_club_id` and hit the club-widget JSON API (South Florida Resident affiliation for Lakes/Beach/Normandy, Resident Public for Miami Shores — verified 2026-12-15 that resident inventory matches public exactly, only price differs; dashboard therefore reflects resident pricing/inventory) — fetched from inside the widget page in Chromium first (`fetch_chronogolf_club_teetimes_via_browser`), with the plain-`requests` version (`fetch_chronogolf_club_teetimes`, retried with backoff) as fallback, because Chronogolf intermittently 403s bare requests from GitHub Actions IPs (2026-12-15: Miami Shores false-zero in 112/250 runs); Miami Beach, Normandy Shores, and Miami Lakes migrated from the Playwright marketplace scraper to the API on 2026-12-15 (API counts matched the dashboard exactly on all nine course-days); `scrape_chronogolf` remains as a last-resort fallback for courses with a marketplace `url` when both API paths fail (`skip_past_dates: True` because Chronogolf silently redirects past dates to today and would poison the cache). **Fetch failure must never look like an empty tee sheet**: Chronogolf fetchers raise `TeeTimeFetchError` on HTTP errors, unexpected payloads, redirects, or a page with no cards and no "no tee times found" message, so `check_course` preserves the previous cache instead of publishing a false "Fully Booked" (and re-alerting known slots as new on recovery). Only a successful fetch may return `[]`. Miami Lakes migrated off the CPS Golf platform (`cps.golf`) to its Chronogolf marketplace listing (`chronogolf.com/club/miami-lakes-golf-club`) on 2026-07-23; the old `scrape_cpsgolf` calendar-widget scraper and its `parse_cpsgolf` parser were removed with it (see git history if the CPS site is ever needed again).
  - `webtrac` → `scrape_webtrac` (Plantation Preserve; plain GET form — must first load the base page to grab `#_csrf_token`, then navigate to the results URL with `begintime=12:00 am` to get all times regardless of the site's default cutoff). Uses `domcontentloaded` + explicit element waits, **not** `networkidle` — the site's edge (bot filtering, observed 2026-06-11) intermittently leaves connections hanging, which stalls `networkidle` for the full timeout even when the page is usable.
- One shared Chromium per run: `main` launches a single browser (skipped only if Playwright isn't installed, in which case club-API courses degrade to plain `requests`) and each course gets its **own browser context** in `check_course` — per-course cookie/UA isolation so each course still looks like a returning human visitor, without five browser processes on a 2-core runner. Each date is in its own try/except so one failure doesn't abort the rest, and every date is always attempted — an earlier break after 2 consecutive failures starved Sunday whenever Fri/Sat kept failing (dates are tried in order); typical runs finish in 1–2 minutes against the 20-minute job timeout. Blocking `requests` calls (club API, Pushover) run via `asyncio.to_thread` so they can't stall concurrent scrapes.
- `main` runs all courses concurrently via `asyncio.gather(..., return_exceptions=True)`, logs any course-level failures, then calls `generate_html()` and `generate_data_json()` once at the end.
- Time-window filtering: each course has `tee_time_min`/`tee_time_max`, but the upper bound is overridden per-day by `get_sunset_cutoff` (sunset − 4 h 10 m, derived from the `lru_cache`d `get_sunset`). Do not hard-code `tee_time_max` as the final filter. Separately, `_slot_time_class` marks slots within 4 h 30 m of sunset as twilight for page styling — the two thresholds are intentionally different.
- Dates come from `get_monitor_dates()`: days within the next 7 whose weekday is in `DEFAULT_SCRAPE_WEEKDAYS` (Fri/Sat/Sun) ∪ `EXTRA_SCRAPE_WEEKDAYS`, computed in `America/New_York`. To monitor an extra day, add it to `EXTRA_SCRAPE_WEEKDAYS` — don't touch the date loop.
- Notifications are **Pushover only** (`send_pushover`, retried 3× — slots are cached before the alert sends, so a dropped alert would never re-fire); the email layer was removed 2026-06-11. Alerts include booking links — per-date deep links for Chronogolf courses (`chronogolf_book_url`), the course URL otherwise.
- The generated page has no trigger button. Don't add one back without adding a backend.
- **Do not hand-edit `index.html`, `data.json`, or `version.json`** — they are fully regenerated on every run. Any manual changes will be overwritten on the next workflow execution.

When adding a new course, add a dict to `COURSES` **and** add its `cache_file` to the `path:` list in *both* the restore and save steps of `.github/workflows/tee-time-monitor.yml`, otherwise its cache will be wiped every run and every slot will look "new".

## Running

Dependencies are pinned in `requirements.txt` (runtime) and `requirements-dev.txt` (adds pytest).

To run the scraper locally (rarely needed — usually debug in Actions):

```bash
pip install -r requirements.txt
playwright install chromium
python tee_time_monitor.py                                 # all courses
python tee_time_monitor.py --course "miami beach"          # filter by substring, repeatable
```

A filtered local run deliberately skips `generate_html()`/`generate_data_json()` so a partial scrape can't overwrite the published output with a subset of course data.

Required env vars for notifications: `PUSHOVER_USER`, `PUSHOVER_TOKEN`. Missing creds are logged and skipped, not fatal.

To validate a change with a real scrape: push a branch to the fork and manually dispatch **Tee Time Monitor Miami** from the fork's Actions tab against that branch (generated-output commits will land on that branch — use a throwaway branch, not `main`). Production runs happen only in the upstream repo via cron-job.org.

## Tests

Parser logic is pure Python and tested without a browser. The scrapers' `page.evaluate` blocks only *select* DOM elements and return raw innerText (or table cell arrays); `parse_chronogolf` / `parse_chronogolf_club_api` / `parse_webtrac` do all extraction, so `tests/test_parsers.py` can feed fixtures directly.

```bash
pip install -r requirements-dev.txt
pytest tests/ -q
```

Tests run automatically on PRs via `.github/workflows/tests.yml`, and on pushes to `main`/`production` except commits that only touch generated output. If you change a site-parsing regex, update the corresponding tests — they encode the exact current behavior (including quirks like "18 HOLES" capturing as "18 HOLE").

Playwright is imported via a guarded `try/except` so the parsers module stays importable in environments where the Chromium binary isn't installed.

`page.goto` is wrapped by `goto_with_retry` (3 attempts, exponential backoff) to ride through transient timeouts without losing the whole day.

## Workflow (`tee-time-monitor.yml`)

- `workflow_dispatch` only — no schedule; the cadence comes from cron-job.org hitting the upstream repo.
- `concurrency: group: tee-time-monitor / cancel-in-progress: false` serializes runs. GitHub keeps at most **one pending run** per group, so extra triggers arriving during a run are dropped by design. `timeout-minutes: 20` caps how long a hung run can block the group.
- The save-cache and commit steps use `if: always()` so a partial scrape failure still persists whatever was gathered — preserve this behavior.
- The commit step runs `git add` → `git commit` → `git pull --rebase -X theirs` → `git push`, **in that order**. The scraper leaves the working tree dirty, and git refuses to rebase over unstaged changes — moving the pull before the commit broke every automated run on 2026-06-10 (`c7508f1`, reverted by `1c95fee`). Do not reorder. The `-X theirs` matters too: a queued run's checkout SHA is resolved at dispatch time, so when a slow run outlasts the cron interval the next run rebases its regenerated files over the previous run's commit and would conflict on every line (this broke runs on 2026-06-11 when Plantation's site slowdowns pushed runs past 10 minutes).
- pip and Playwright caches are keyed on `hashFiles('requirements.txt')`; a dependency bump invalidates them (one slow cold run, then cached again).
