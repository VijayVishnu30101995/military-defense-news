# Defense Brief: Application Overview

Defense Brief is a news monitoring app for military and defense coverage. It collects
stories from a fixed set of news feeds every few minutes, keeps the ones that are
actually about defense, sorts them into topics, and shows them on a dashboard. Readers
can search and filter stories, read a fuller version of each one, follow topics with
watchlists, and export a daily brief or their own selection of stories as a PDF.

This document describes the app as it is on the `dev` branch (commit `712de0d`). It
was written from the code. `PROJECT_SUMMARY.md` is older and names some files that no
longer exist, so trust this file where the two disagree.

| | |
|---|---|
| Frontend (live) | https://military-defense-news.pages.dev |
| Backend API (live) | https://military-defense-news-api.onrender.com |
| API docs (FastAPI) | `<api-url>/docs` |
| Repository | https://github.com/VijayVishnu30101995/military-defense-news |

---

## 1. Who uses it

There are two roles, stored on each user (`users.role`):

| Role | Can do |
|---|---|
| **viewer** | Sign in, browse the dashboard, search and filter stories, open story details, build PDF reports, manage their own watchlists, open and download the daily brief. |
| **admin** | Everything a viewer can, plus: manage news sources, start a collection run, generate the daily brief, see source health, create users, and delete all stories. |

On startup the app creates one admin account from `ADMIN_EMAIL` (default
`admin@defensebrief.com`) and `ADMIN_PASSWORD`. If you change `ADMIN_PASSWORD`, the
admin's password is reset on the next restart. Viewer accounts are created with
`POST /api/v1/users`. There is no screen for this in the UI yet.

---

## 2. What it does

### Dashboard
- Headline numbers: total stories shown, high-importance stories, and the number of categories and sources.
- **Lead stories** and **Top developments**, ranked by defense relevance, then importance, then how recent they are.
- **Latest news** list and a scrolling headline ticker.
- **Filtered coverage**: search text plus filters for category, country, region, source and publication date range, with paging and a grid or list view.
- **Story detail**: photo with credit, summary, the story's opening text, source, author, categories, a link to the original article, and related stories (those sharing the most categories).
- **Current summary**: shows today's brief and lets you download it as a PDF. Admins can also generate it.
- Light and dark theme. The choice is kept in `localStorage`.

### Daily brief (newsletter)
- An admin clicks *Generate brief*. The app picks 5 stories from the 40 most recent visible ones: the strongest defense stories first, stories with full text ahead of summary-only ones, and no more than 2 from any one source.
- There is one brief per calendar day in `NEWS_TIMEZONE` (default `Asia/Kolkata`). If that day's brief exists but has no stories, generating again refills it.
- The PDF has a cover page, a teaser for the lead story, a section per story with its photo, related stories, and a reference list (`services/newsletter_pdf.py`, built with ReportLab).

### Custom PDF reports
- Readers tick stories in the filtered list, or select every story that matches the current filters, and open the **report builder**.
- In the builder you set a title and date range, choose the order (newest, oldest, or your own order, using up and down buttons), and choose which parts to include: summary, dates, sources, images, links. You can preview before downloading.
- A report holds at most 50 stories, because every photo is downloaded while the PDF is built.
- The selection is kept in the browser between page loads.

### Watchlists
- A reader saves a topic as a list of words or phrases plus words to exclude. A story matches if its headline, summary or text mentions any of the terms as a whole word. Case is ignored, and a plural ending also matches, so `drone` matches "Drones" and "anti-drone".
- When you create or edit a watchlist, it is filled with matches from the past 7 days. The form shows a live preview of what would match.
- Each watchlist shows a count of unread matches, and the **Watchlists** tab shows the total as a badge.
- Optional email alerts: `off`, `instant` (checked every 5 minutes), or a `daily` digest at 08:00 in `NEWS_TIMEZONE`. Email needs SMTP settings. Without them, alerts appear in the app only.

### News retention (admin)
- On the **Sources** screen, the *News retention* card sets how many days of news to keep: 7, 10, 15, 30, 60 or 90 days, any whole number from 1 to 365, or off (keep everything). **It is off until an admin saves a period.**
- Every night at 02:30 (`NEWS_TIMEZONE`) a cleanup deletes stories **published** before the start of the day N days ago, so whole days are always kept. Stories with no publication date are never deleted.
- Saving a period deletes nothing straight away. The card shows how many stories the next cleanup will remove, and a list of recent runs (status, number deleted, duration, errors).
- Deletion runs in batches of 500 with a short pause between them, and each batch is committed on its own. A story's category links, related-story links, brief entries and watchlist matches go with it (database cascades). Briefs dated before the cutoff that are left empty are removed too.
- Only one cleanup can run at a time: there is a lock inside the app and a Postgres advisory lock across instances. A failed run is retried up to 3 times, and the next night carries on where it stopped. Every run is recorded in `retention_runs` and in the logs.
- The collector doesn't store feed items that are already older than the retention period, so deleted stories don't come back.

### Source management (admin)
- Add, edit, pause or delete feeds. Each source has a name, website, feed URL, country, region, type, language, a reliability score (0–100) and a collection frequency in minutes.
- **Collect latest news** runs every source (or the ones you pick) in the background, with a live progress bar for each source.
- **Source health** shows `ok`, `warning` or `critical` depending on how long it has been since the last successful collection, compared with the source's frequency. It refreshes on its own, and there are pop-ups with details for each source.

---

## 3. Architecture

```
 Browser (static HTML/CSS/JS)                        Cloudflare Pages
   frontend/index.html, app.js, styles.css
          │  fetch + "Authorization: Bearer <JWT>"
          ▼
 FastAPI app (backend/app)                           Render (free web service)
   ├─ api/v1/*         HTTP routes
   ├─ services/*       collection, scoring, PDFs, watchlists, email
   ├─ repositories/*   database queries and duplicate checks
   ├─ models/*         SQLAlchemy tables
   └─ APScheduler      background jobs, run inside the API process
          │
          ▼
 PostgreSQL 16                                        Neon (prod) / Docker (local)
          ▲
          │  RSS/Atom feeds, article pages, Google News
 Public news sites
```

| Layer | Technology |
|---|---|
| Backend | Python 3.13, FastAPI, Uvicorn, Pydantic Settings |
| Database | PostgreSQL 16 via SQLAlchemy 2 + psycopg 3. Schema managed by Alembic. |
| Auth | JWT bearer tokens (PyJWT). Passwords hashed with Argon2 (pwdlib). |
| Jobs | APScheduler `BackgroundScheduler`, running inside the API process |
| Feeds and HTML | `xml.etree`, `selectolax`, `requests`, `googlenewsdecoder` |
| PDF | ReportLab |
| Frontend | Plain HTML, CSS and JavaScript. No framework and no build step. |

The frontend reads the API address from `frontend/config.js`: `localhost:8001` when
it runs on localhost, otherwise the Render URL. CORS accepts any origin, and the token
is kept in `localStorage`, so the frontend and backend can run on different domains.

---

## 4. How news gets in (collection pipeline)

The pipeline lives in `services/collector.py`, `services/scheduler.py` and
`services/collection_run.py`.

1. **Scheduling.** Every 5 minutes the scheduler gives any active source that has a feed
   but no collection job a job of its own. It then runs every job that is due, based on
   the source's `collection_frequency`.
2. **Fetch.** The feed is downloaded through `safe_fetch`. This only allows public
   http(s) hosts: no loopback addresses, private networks or cloud metadata addresses,
   and redirects are checked the same way. It also caps the size of each download
   (feeds 10 MB, pages 3 MB, images 8 MB).
3. **Parse.** RSS and Atom items are read for title, link, summary, body, author, date
   and image. Links are normalized (tracking parameters and fragments removed,
   relative links resolved). Google News links are decoded to the publisher's own URL.
4. **Relevance scoring.** `core/content_filters.py` gives each story a defense-relevance
   score from 0 to 100 based on weighted keyword lists. Matches in the headline count
   extra, matches in the body count less, and some words count against the story.
   Sports and other off-topic stories score 0. **Every story is stored.** Only
   stories at or above `RELEVANCE_THRESHOLD` (default 30) are shown, so changing the
   threshold takes effect without collecting again.
5. **Duplicate check.** Stories are matched by normalized URL and normalized title. When
   a duplicate turns up, it is used to fill gaps in the stored story (missing photo,
   summary, date, text or author) instead of being added again.
6. **Enrichment for new stories.** The article page is fetched once to get the best
   available photo (OpenGraph/Twitter tags, JSON-LD, or the feed itself, with logos and
   tracking pixels skipped) and, for feeds that only send a one-line summary, the
   story's opening paragraphs. An importance score is calculated, and up to 3
   categories are assigned by keyword matching. If none match, the category is
   *Geopolitics*.
7. **Blocked publishers.** Reuters blocks direct page requests. For those stories,
   `services/syndicated_copies.py` searches for the same wire story on outlets that
   republish it (Yahoo, The Straits Times, and others) and takes the photo or text from
   a copy only when the headline is nearly identical. The photo is then credited to
   that outlet.
8. **Bookkeeping.** Each run is recorded in `job_runs`, along with the source's
   last-success and last-failure times, which feed the health status.

A manual run and the scheduled runs share one lock, so two runs can never collect the
same feeds at the same moment.

### Seeded data

On startup `core/reference_data.py` adds anything missing from the following lists:

- **12 sources:** Reuters Defense (through a Google News search limited to reuters.com), BBC World, The Diplomat, Defense News, Al Jazeera, Army Recognition, The War Zone, Naval News, Air & Space Forces Magazine, Defense One, The Aviationist, DefenseScoop
- **10 categories:** Air, Naval, Land, Defense Technology, Drones, Space, Cyber, Procurement, Military Exercises, Geopolitics
- **7 regions:** Asia, Europe, Middle East, North America, South Asia, Indo-Pacific, Global
- **10 countries:** India, United States, China, Russia, United Kingdom, France, Pakistan, Israel, Japan, Global

---

## 5. Background jobs

All jobs run inside the API process (`services/scheduler.py`).

| Job | When | What it does |
|---|---|---|
| `source-collection-scheduler` | every 5 min | Collects every source that is due |
| `watchlist-alerts` | every 5 min | Matches new stories to watchlists and sends instant emails |
| `watchlist-daily-digest` | daily at 08:00 (`NEWS_TIMEZONE`) | Sends daily digest emails |
| `news-retention-cleanup` | daily at 02:30 (`NEWS_TIMEZONE`) | Deletes stories older than the retention period. Does nothing while retention is off. |
| `source-health-alerts` | every `ALERT_CHECK_INTERVAL_MINUTES` (60) | Emails a health summary when at least `ALERT_CRITICAL_THRESHOLD` (3) sources are critical |

---

## 6. Data model

| Table | Holds |
|---|---|
| `users` | Email, Argon2 password hash, display name, role (`admin`/`viewer`), active flag |
| `sources` | Feed settings, reliability, frequency, health timestamps, country and region |
| `source_collection_jobs` | One per source: enabled flag, interval, next run time |
| `job_runs` | History of collection runs (status, counts, error) |
| `articles` | Story fields, URLs, image and credit, text excerpt, importance, relevance and reliability scores, published and collected times |
| `categories`, `article_categories` | Topics, and the stories in each (with a ranking position) |
| `countries`, `regions` | Reference lists for filters |
| `article_relations` | Links between related stories |
| `newsletters`, `newsletter_articles` | Daily briefs and their ordered stories |
| `watchlists`, `watchlist_matches` | Saved topics per user, matches, seen and emailed flags |
| `system_settings` | Key/value settings (`news_retention_days`) |
| `retention_runs` | One row per cleanup: status, period, cutoff, number deleted, batches, attempts, duration, error |

Migrations are in `backend/alembic/versions/`.

---

## 7. API reference

Every route is under `/api/v1` and needs a bearer token, except login and the two
health checks.

**Auth:** `POST /auth/login`, `GET /auth/me`, `POST /auth/logout` (the same routes also work without `/auth/` in the path: `/me`, `/logout`)

**Stories and reference data**
- `GET /dashboard`: statistics, lead and top stories, latest news, latest brief
- `GET /articles?q=&category_id=&country_id=&region_id=&source_id=&published_from=&published_to=&page=&page_size=`
- `GET /articles/selection?...`: IDs of all stories matching a filter (up to 500), used by "select all"
- `GET /articles/{id}`, `GET /articles/{id}/related`
- `DELETE /articles`: admin only, deletes all stories and briefs
- `GET /categories`, `GET /countries`, `GET /regions`

**Briefs and reports**
- `POST /newsletters/generate` (admin), `GET /newsletters/{id}`, `GET /newsletters/{id}/pdf`
- `POST /reports/pdf`: custom PDF from a list of story IDs and options

**Sources** (reading is open to any signed-in user; changes need an admin)
- `GET /sources`, `GET /sources/{id}`, `POST /sources`, `PATCH /sources/{id}`, `DELETE /sources/{id}`
- `POST /sources/{id}/collect`: collect a single source
- `POST /sources/collection-runs`, `GET /sources/collection-runs/latest`: background run with progress
- `GET|POST|PATCH|DELETE /sources/{id}/job`: the source's collection schedule
- `GET /sources/health/all`, `GET /sources/{id}/health`, `POST /sources/health/trigger` (admin)

**Watchlists** (each user sees only their own): `GET /watchlists`, `POST /watchlists`,
`POST /watchlists/preview`, `PATCH /watchlists/{id}`, `DELETE /watchlists/{id}`,
`GET /watchlists/{id}/matches`, `POST /watchlists/{id}/seen`

**Users** (admin): `GET /users`, `POST /users`

**Settings** (admin): `GET /settings/retention` (current period, next run, how many stories will be removed, recent runs), `PUT /settings/retention` with `{"retention_days": 1-365 or null}`

**Service health:** `GET /health` (always available, used by the uptime pinger), `GET /ready` (also checks the database)

---

## 8. Configuration

All settings are environment variables, read from `.env` at the repo root (see `.env.example` and `backend/app/config.py`).

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./app.db` | Use `postgresql+psycopg://...` in practice |
| `SECRET_KEY` | dev placeholder | Signs the JWTs. **Must be set** when `APP_ENV` is not `development`, or the app refuses to start. |
| `APP_ENV` | `development` | `production` on Render |
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | `admin@defensebrief.com` / none | Admin account created or reset on startup |
| `NEWS_TIMEZONE` | `Asia/Kolkata` | Time zone for brief dates, date filters and digest time |
| `RELEVANCE_THRESHOLD` | `30` | Minimum defense score a story needs to be shown |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `60` | How long a sign-in lasts |
| `SCHEDULER_INTERVAL_MINUTES` | `5` (`15` on Render) | How often the collection and watchlist jobs run. Each run queries the database. |
| `RETENTION_CLEANUP_HOUR` / `RETENTION_CLEANUP_MINUTE` | `2` / `30` | Local time of the nightly cleanup |
| `RETENTION_BATCH_SIZE` / `RETENTION_BATCH_PAUSE_SECONDS` | `500` / `0.2` | Stories deleted per batch, and the pause between batches |
| `RETENTION_MAX_ATTEMPTS` / `RETENTION_RETRY_DELAY_SECONDS` | `3` / `120` | Retries for a failed cleanup |
| `KEEP_ALIVE_URL` / `RENDER_EXTERNAL_URL` | none / set by Render | If either is set, the app requests its own `/health` every 10 minutes so Render's free plan doesn't put it to sleep |
| `FRONTEND_URL` | none | Address that links in watchlist emails point to |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_USE_TLS`, `ALERT_EMAIL_FROM` | none, 587, …, true | Email for watchlist and health alerts |
| `ALERT_CHECK_INTERVAL_MINUTES` / `ALERT_CRITICAL_THRESHOLD` | `60` / `3` | Source-health email settings |

---

## 9. Running it locally

```sh
cp .env.example .env                 # set ADMIN_PASSWORD
docker compose up -d postgres        # Postgres 16 on localhost:5434

python3.13 -m venv .venv && source .venv/bin/activate
pip install -r backend/requirements.txt
cd backend
alembic upgrade head
uvicorn app.main:app --host 0.0.0.0 --port 8001 --reload
```

Serve the frontend from another terminal:

```sh
cd frontend && python3 -m http.server 8002    # open http://localhost:8002
```

**Tests:**

```sh
pip install -r backend/requirements-dev.txt
cd backend && pytest
```

Some tests write rows to, and delete rows from, the database that `DATABASE_URL` points
at. Only ever run them against your local database.

The test files are in `backend/test_*.py`. They cover content filtering, article images
and text, collection runs and reliability, `safe_fetch`, Reuters copies from other
outlets, source create/update/delete, reports and watchlists.

---

## 10. Deployment

Pushing to `main` deploys both halves automatically. See `README.md` and
`DEPLOYMENT.md` for the full steps.

- **Frontend:** Cloudflare Pages publishes `frontend/` (set in `wrangler.toml`). There is no build step.
- **Backend:** Render, set up from `render.yaml`. It runs `alembic upgrade head` and then starts Uvicorn. `SECRET_KEY` is generated by Render. `DATABASE_URL` and `ADMIN_PASSWORD` are set by hand.
- **Database:** Neon free Postgres, in Singapore.
- **Keep-awake:** cron-job.org requests `/health` every 10 minutes. Render's free tier otherwise sleeps after about 15 idle minutes, and the in-process scheduler stops with it.

---

## 11. Repository layout

```
backend/
  app/
    main.py              FastAPI app, routers, startup/shutdown (seed data + scheduler)
    config.py            Settings from environment
    api/v1/              articles, auth, health, reports, sources, users, watchlists
    services/            collector, scheduler, collection_run, feed_text, syndicated_copies,
                         safe_fetch, newsletter_pdf, watchlists, alerts, article, source, auth
    core/                content_filters (relevance), reference_data (seeding), jwt, security
    models/ schemas/ repositories/
  alembic/               database migrations
  test_*.py              pytest suite
frontend/
  index.html             Dashboard, Watchlists, Sources views, report builder, modals
  app.js                 API client, rendering, filters, selection, reports, watchlists
  styles.css             Design system, light/dark themes, responsive layout
  config.js              API base URL
docker-compose.yml       Local Postgres
render.yaml              Backend deployment (Render)
wrangler.toml            Frontend deployment (Cloudflare Pages)
```

---

## 12. Known limitations

- **Single instance only.** The scheduler, the collection lock and the progress of the current collection run all live in memory in the API process. Running more than one backend instance would collect twice, and progress would not be shared between instances.
- **Free hosting.** If the uptime pinger stops, Render sleeps and collection pauses. Render's free region is in the US while the database is in Singapore, so every query crosses that distance.
- **Keyword-based classification.** Categories and relevance come from keyword lists, not a language model. Borderline stories can land in the wrong category or be hidden. Adjust `RELEVANCE_THRESHOLD` to change how strict the filter is.
- **Publisher blocking.** Some sites refuse automated requests. Those stories may show only the feed summary and a placeholder image.
- **No user management screen.** Viewers can only be created through the API.
- **Tests use a real database.** They need Postgres running locally.
