# Hosting performance: findings and fixes

Date: 2026-12-10. Covers the live setup in `DEPLOYMENT.md`: Render free web service
(Oregon, US), Neon free Postgres (Singapore), Cloudflare Pages for the frontend.

## Summary

The four reported problems have three root causes. Two of them are in the hosting setup,
not the code:

1. **Render's free plan puts the backend to sleep.** After 15 minutes without traffic,
   Render stops the service. The next visitor waits for it to start again. I measured
   **52.8 seconds** for the first request today. The cron-job.org pinger that was meant
   to prevent this is not working: the service was asleep when I checked.
2. **The app and its database are on opposite sides of the Pacific.** The backend runs in
   Oregon and the database in Singapore. Every query costs about **0.23 seconds** of
   travel time, and every page needs several queries. A request that only runs
   `SELECT 1` takes 1.1 s, compared with 0.4 s for one that touches no database.
3. **The code made more round trips and used more CPU than it needed to.** Examples: the
   dashboard ran one extra query per story, startup ran one query per seeded row, and
   password checks were tuned for a full CPU, not Render's 0.1 of a CPU. These are fixed
   on this branch (see below).

A fourth risk explains outages that last for days: **Neon's free plan runs out.** It
includes about 100 compute-hours a month and suspends the database until the next month
once they are used. It also suspends the database after 5 idle minutes. The app's
background jobs query the database every 5 minutes, so whenever the backend is awake,
the database never gets to sleep. Running around the clock costs about 186 hours a month.
**Check the usage page in the Neon console.**

## Measurements (live, 2026-12-10, from India)

| Request | Time | What it shows |
|---|---|---|
| `GET /health`, first request | **52.8 s** | Render was waking the service from sleep |
| `GET /health`, awake | 0.40 s | Network time, India to Oregon, with no database |
| `GET /ready` (one `SELECT 1`) | 1.10 s | About 0.7 s of that is database round trips to Singapore |

Measured on a local copy:

| | Before | After |
|---|---|---|
| Database queries for the dashboard | 18 | **10** |
| Database queries in startup seeding | 41 | **6** |
| Password check (12-core machine) | 63 ms | **22 ms** |
| Dashboard response size | 40.8 KB | **13.4 KB** (gzip) |
| Story list response size (12 stories) | 32.6 KB | **10.8 KB** (gzip) |

With 0.23 s per query, cutting 8 dashboard queries saves about 1.8 s per dashboard load
on the current setup. Cutting 35 startup queries saves about 8 s on every cold start.
Render's free plan has about 0.1 of a CPU, so the old password settings likely took 1–2 s
per login there. The new settings should take a fraction of that.

## What this branch changes

| Change | File | Effect |
|---|---|---|
| Category names for dashboard, related stories and brief loaded in one query | `api/v1/articles.py` | 8 fewer queries per dashboard load |
| Startup seeding checks each table once | `core/reference_data.py` | 35 fewer queries on every start |
| Argon2 at OWASP's recommended settings (19 MiB, 2 passes, 1 lane) instead of 64 MiB, 3 passes, 4 lanes | `core/security.py` | Faster logins on a small CPU. Old hashes still work and are re-hashed at the user's next login (and the admin's at startup). |
| Gzip on API responses over 1 KB | `main.py` | About 3× less data per story list |
| Frontend requests `/health` as soon as the login page opens | `frontend/app.js` | A sleeping backend starts waking while the user types |
| Login shows "Starting the server…" after 4 s, and "Could not reach the server" for network or 5xx errors | `frontend/app.js`, `styles.css` | Before, a slow or sleeping server showed "Invalid email or password" |
| Login button disabled while signing in | `frontend/app.js` | No duplicate login requests |
| `ACCESS_TOKEN_EXPIRE_MINUTES` setting (default 60, unchanged) | `config.py`, `core/jwt.py` | Sign-in length can be set without code changes |
| `SCHEDULER_INTERVAL_MINUTES` setting (default 5, unchanged) | `config.py`, `services/scheduler.py` | Lets a free Neon database sleep between job runs (see option B) |

The backend tests pass (104 passed, 1 skipped). Checked locally:
- Wrong password returns 401.
- A user with an old-format hash logs in, and the hash is replaced with the new format.
- The dashboard returns the same stories and categories as before.
- Responses come back gzip-encoded.

**Code alone can't remove the distance to the database.** Sleeping is handled for free by the
keep-alive job (option B). Option A is the paid alternative.

## Hosting options

### A. Paid: Render in Singapore, with Neon in Singapore

- Render's paid plans do not sleep. The Starter plan is about $7/month; check
  [render.com/pricing](https://render.com/pricing). Starter also has more CPU than the
  free plan.
- Run the backend in **Singapore**, the same region as the Neon database. Queries then
  take about 1 ms instead of 230 ms.
- Your users appear to be in India. Singapore is much closer to them than Oregon.
- **Neon:** with the backend always on, the background jobs keep the database awake
  around the clock, which goes beyond Neon's free allowance. Either move Neon to a paid
  plan (recommended for production), or set `SCHEDULER_INTERVAL_MINUTES=15` to stay on
  the free plan. The second choice gives the first request after a quiet period a
  database wake-up of a few hundred milliseconds.
- Once this is set up, stop the cron-job.org pinger. It is no longer needed.

**Steps.** Render can't move an existing service to another region, so you create a new
one:

1. In `render.yaml`, add `region: singapore` and change `plan: free` to `plan: starter`
   on the web service. Give it a new `name`, or delete the old service first if you want
   to keep the `military-defense-news-api.onrender.com` address.
2. Create it on Render from the blueprint. Set `DATABASE_URL` (the same Neon string) and
   `ADMIN_PASSWORD`.
3. If the address changed, update `frontend/config.js` and push.
4. Check that `<new-url>/ready` answers in well under a second. Then delete the old
   Oregon service.

### B. Keep everything free (chosen)

Already built on this branch:

- **The app pings itself.** Render sets `RENDER_EXTERNAL_URL` on every web service.
  When it is present, the app requests its own public `/health` every 10 minutes
  (`keep-alive` job in `services/scheduler.py`). Render counts that as incoming
  traffic, so the 15-minute sleep timer never runs out. `/health` doesn't touch the
  database. The job starts again by itself after every deploy or restart. To use a
  different address, set `KEEP_ALIVE_URL`.
- **`render.yaml` sets `SCHEDULER_INTERVAL_MINUTES=15`.** Neon suspends after 5 idle
  minutes, so with jobs every 15 minutes the database sleeps for most of each interval
  instead of running around the clock. That is roughly 60–80 compute-hours a month
  against the 100 free, plus whatever users add. Watch the Neon usage page for the
  first month.
- One always-on service uses about 744 of Render's 750 free hours a month. **Keep no
  other free services in the same Render workspace**, or the hours run out and Render
  suspends them all until the next month.

You still need to do these by hand:

- **Re-enable the cron-job.org pinger** for `https://military-defense-news-api.onrender.com/health`,
  every 10 minutes, as a backup. The self-ping can only keep a running service awake.
  If Render stops it for any other reason, the outside pinger wakes it up again.
- **Optional, a large speed-up:** move the Neon database to **US West (Oregon)** to match
  Render. That removes the ~0.23 s added to every query. Create a new Neon project in
  that region and copy the data across:
  ```sh
  pg_dump "$OLD_URL" -Fc -f defense.dump
  pg_restore --no-owner -d "$NEW_URL" defense.dump
  ```
  Then put the new connection string in Render's `DATABASE_URL`.

What remains on the free plans: Render's free instance has about 0.1 of a CPU, so pages
are slower than on a paid instance. Both services also have monthly limits.

### C. Moving to a different provider

This is not needed to fix the reported problems. Option A solves them with the least
change. Consider moving only if you want hosting inside India, for example a small VM in
Mumbai or Bangalore on AWS Lightsail or DigitalOcean, running the app and Postgres on
the same machine. That gives the lowest latency for Indian users at a fixed monthly cost.
In exchange, you take on server maintenance: OS updates, TLS certificates, database
backups and monitoring. Platforms with India or Singapore regions, such as Fly.io and
Railway, sit in between.

## Still to check (needs your account access)

- **Neon console → Usage:** has the free compute allowance run out this month or in past
  months?
- **cron-job.org:** is the `/health` job still enabled, and what does its run history
  show?
- **Render dashboard:** are there other free services in the same workspace sharing the
  750 hours?
