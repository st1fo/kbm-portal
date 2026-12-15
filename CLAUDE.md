# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

KBM portal is a test prototype (MVP), not a production deployment. It bundles a shared landing page with single sign-on (`portal/`) and two existing apps: **Workplan** (attendance, leave requests, exports) and **Kniha jázd** / vehicle logbook (trips, vehicles, refuelling, Vyplniť mesiac, PDF/XLSX reports). All UI text, error messages and docs are in **Slovak**. Keep new user-facing strings in Slovak.

## Commands

Everything runs through the root Docker Compose project (`kbm-portal-demo`). Do not use the apps' original standalone Compose setups. Their READMEs describe standalone deployment and are only useful as feature docs.

```bash
sh init.sh                       # creates .env with random secrets once; never overwrites an existing one
docker compose up -d --build     # build and start; gateway on ${BIND_ADDRESS}:${PORT} (default 0.0.0.0:8090)
docker compose logs --tail=100 portal workplan-api logbook-api gateway
docker compose exec portal python reset_password.py maros
```

Never run `docker compose down -v`. It deletes the database volumes. Don't change `POSTGRES_PASSWORD` after the databases have been initialised.

Run the integration tests from the repo root with Python 3.12:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-test.txt
python -m pytest tests -q                                   # all SSO integration tests
python -m pytest tests/test_sso.py::test_employee_permissions -q   # single test
```

`tests/test_sso.py` starts the real portal and both APIs with uvicorn on ports 19100–19102. Each uses its own temporary SQLite DB. The schemas come from `Base.metadata.create_all` rather than Alembic, because Workplan's migration is PostgreSQL-only DDL.

`apps/vehicle-logbook/backend/tests/test_fill.py` covers Vyplniť mesiac. It stubs `portal_identity`, so it runs from `apps/vehicle-logbook/backend` with `python -m pytest tests/test_fill.py -q`.

`apps/vehicle-logbook/backend/tests/test_logbook.py` (ledger, closings, exports, invoices, vehicle deletion) uses the same stub; run it separately from `test_fill.py`, because both share one SQLite DB per process. The PDF check runs only when `PDF_FONT`, or the DejaVu font, exists. Workplan's backend tests run from `apps/workplan/backend` with `python -m pytest tests -q` (pytest is not in its requirements).

To build the frontends, run `npm ci && npm run build` in `apps/<app>/frontend`. Each build type-checks with `tsc` first, then runs `vite build`. Vite `base` is `/workplan/` or `/vehicle-logbook/`, and the dev server proxies `/api` to `127.0.0.1:8000`.

## Architecture

```
browser ─► gateway (nginx, gateway/nginx.conf, only exposed service)
            ├─ /                      → portal:8000        (FastAPI + static landing page, SQLite in portal_data volume)
            ├─ /workplan/api/         → workplan-api:8000/api/   (FastAPI, SQLAlchemy, Alembic, Postgres 16)
            ├─ /workplan/             → workplan-ui (React/Tailwind)       [auth_request → portal /auth/app/<app>]
            ├─ /vehicle-logbook/api/  → logbook-api:8000/api/    (FastAPI, SQLAlchemy, Alembic, Postgres 17)
            ├─ /vehicle-logbook/      → logbook-ui (React/MUI)             [auth_request → portal /auth/app/<app>]
            └─ /internal/             → 404 (blocked externally)
```

**Single sign-on flow** (the main cross-cutting concern):
- `portal/main.py` is the only place that stores passwords (scrypt) and sessions, and it is the source of truth for users, per-app access (`users.apps`) and groups (`groups`, `user_groups`). Four accounts (`PEOPLE`) are seeded with `DEMO_PASSWORD` on first start only; admins add more at `/?admin=1` (`portal/static/admin.js`, `/auth/admin/*`). New users get a 72 h invite link (`invites`) to set their password, optionally e-mailed via `SMTP_*`. `migrate()` upgrades the SQLite schema in place. Sessions are 12 h, kept in the `kbm_portal_session` HttpOnly cookie. Only a SHA-256 digest of the token is stored. Changing the password deletes every session for that account.
- nginx gates each UI with `auth_request /_access/<app>` → portal `/auth/app/<app>` (401 → login, 403 → `/?denied=1`); redirects are relative (`absolute_redirect off`). Backends call `require_app()` from `portal_sso.py` and read all accounts from `/internal/directory` (`portal_directory()`, cached `PORTAL_DIRECTORY_CACHE_SECONDS`). Workplan creates missing local users and filters calendar/employees/statistics to people sharing a group (`app/directory.py`); admins see everyone. Permanent deletion (`DELETE /auth/admin/users/{slug}`) first calls each app's `/api/internal/purge-user` (`app/purge.py`, `X-SSO-Key`, via `WORKPLAN_INTERNAL_URL`/`LOGBOOK_INTERNAL_URL`; nginx returns 404 for `/<app>/api/internal/`), which deletes personal data and reassigns shared history to a "Zmazaný používateľ" placeholder, then removes the portal account.
- The API routes are **not** gated by nginx. Each backend authenticates on its own.
- Each backend's `app/portal_sso.py` (identical in both apps) forwards the cookie to `SSO_URL/internal/identity` with the `X-SSO-Key: SSO_INTERNAL_KEY` header. This happens on every protected request, through `current_user` in `workplan/backend/app/security.py` and `vehicle-logbook/backend/app/auth.py`.
- Users are mapped by **email** in Workplan and by **username** (slug) in the logbook; both are immutable in the portal. Workplan updates the local name and role from the portal identity only when they change. `app/portal_init.py` in each backend creates the four seed rows with random unusable passwords. It runs at container start after `alembic upgrade head`; see each backend's Dockerfile CMD.
- The original login endpoints in both apps only return 410; the local login code (JWT, local sessions, password checks) is gone. Local password columns hold random unusable filler.
- The portal and both APIs reject state-changing requests whose `Origin` or `Sec-Fetch-Site` is cross-site, which gives CSRF protection. The portal limits login attempts by `X-Real-IP`, a header nginx overwrites. The gateway also caps requests per address on `/auth/` and both APIs (`limit_req`, 429). Invite/reset links carry the token in the fragment (`/#invite=…`) and the page posts it to `/auth/invite/info`, so it stays out of access logs. AI use is throttled per user in memory (`journal_ai.ai_enter` in Workplan). Calendar/statistics blank `note`/`reason` of other people's absences for non-admins (`common.private_row`).

„Nahlásiť problém“ (feedback): one shared script `portal/static/feedback.js` (loaded by the portal page and both apps' `index.html` from `/static/`, opened by `window.kbmFeedback()` from a top-bar button / the logbook's phone avatar menu) takes a JPEG of the visible page with the vendored `static/html-to-image.js` (or the user's own image, file or Ctrl+V); the user first drags the region to send over the dimmed shot, like Win+Shift+S (`pick`, Enter or „Celá obrazovka“ = whole page, Esc keeps the current image, „Vybrať inú oblasť“ reopens it), and posts it with a short text to `POST /auth/feedback` (portal table `feedback`, image ≤ 2 MB checked by magic bytes, 20 per user per hour, rows go with the user on deletion). Admins see and resolve them in the „Spätná väzba“ card at `/?admin=1` (`/auth/admin/feedback*`) and get an e-mail when SMTP is set.

Workplan admins can hide pages (Dochádzka/Denník/Prehľad/Žiadosti) per portal group or per person (`app/pages.py`, setting `page_access`; personal setting wins, otherwise union of groups, unconfigured group = all). `current_user` enforces it on the API via `check_request`, and `/api/auth/me` returns `pages` for the menu.

Workplan's monthly hours sheet (`app/hours.py`, `GET /api/hours`, `/api/hours/export` XLSX; frontend `HoursReport.tsx` on Prehľad) is computed only from the attendance plan, not from Denník pípnutia: fund = working days × the user's `daily_hours`; a work-category day (`common.is_work`) counts the full úväzok minus approved partial-day absences; a full-day absence counts as hours of that type; a past working day without an entry counts as worked but is flagged. Partial-day absences are leave requests with `hours` (one day only, migration 0005); on approval they do not replace the day's plan. Admins see everyone (team filter), other users only themselves.

Workplan's Denník has kanban boards (`app/boards.py`, migration 0004 moved the old `todos` into a personal board „Moje úlohy“; frontend `journal/Board*.tsx` with `@dnd-kit`). A board without members is personal; members see and edit cards and columns, only the owner (or an admin) changes settings, members or deletes it. Cards are deliberately not linked to Denník tasks/time; „Zapísať ako aktivitu“ only prefills the activity form.

Denník also has an AI day fill (`app/journal_ai.py`, `app/gemini.py`, frontend `journal/AiDayDialog.tsx`): free text → Gemini proposes activities/new tasks inside the day's unlogged worked time; the backend checks overlaps and pípnutia, and only `POST /api/journal/ai/apply` writes (one transaction). Tests replace `gemini.propose`.

On phones the logbook (≤700 px) shows the data pages (`NAV` items with `context`) in a fixed bottom bar (`.bottom-nav`) and the remaining pages, theme and logout in the avatar menu; the vehicle/month bar is one row; columns marked `.wide-only` are hidden. Workplan (≤640 px) turns its `.topbar nav` into the same kind of fixed bottom bar purely in CSS (`.nav-short` gives „Správa“ for Administrácia).

Both apps have a first-run tour (`Tour.tsx` in each frontend, same logic): steps highlight `[data-tour=…]` elements and may switch the page; it opens once per user (`localStorage` `kbm-workplan-tour-done:<id>` / `kbm-logbook-tour-done:<username>`) and again from the „?“ button (on phones in the logbook from the avatar menu). A missing target skips the step.

All three UIs share a light/dark theme: `localStorage['kbm-theme']` (`light`/`dark`/`auto`) → `data-theme` on `<html>`, applied before paint by a small non-inline script (CSP forbids inline) and switched from the top bar. Use the CSS tokens on `:root` in `apps/workplan/frontend/src/styles.css` instead of hex colours.

Logbook domain logic sits in `apps/vehicle-logbook/backend/app/`:
- `fill.py` is Vyplniť mesiac since 12/2026, a port of the Excel macro FillCounter (frontend `MonthSheet.tsx`, `GET/POST /api/vehicles/{id}/month`). Fixed points: the end of the frozen period, refuels with an odometer (trips of that day go before/after it by odometer; a free day's estimate goes before it unless the refuel was before 11:00) and readings typed for the end of a day (`odometer_readings`). Between two of them is a section: trips with `estimated=False` keep their km, free working days (not weekend/`holidays`/„bez jazdy“, no fixed trip) share the rest like Excel (`distribute`: average per day, chance `long_trip_chance` of a catalogue trip, city km ±`city_spread` capped at `city_share`×`city_limit`, the last free day takes the rest), then all trips are chained from the section's start. A refuel's odometer can be typed or corrected right in the month (op `fuelodo`); on that refuel's day a trip is dragged by its handle above or below it (op `move`: km stay, it becomes the last trip before / first after the refuel, odometers re-chained); a reading counts as the end of its day, so that day's trips belong to the section before it. An edit never redistributes km: the touched sections only get their odometers chained (trips of a refuel's day stay before it even when the km overflow); free days are filled anew only by the user's click, Prepočítať on one section (op `recalc` with the section's end day and odometer) or „Odhadnúť do dnes“ for the open section. Typing 0 km deletes the trip and marks the day „bez jazdy“; its km field shows 0, and overwriting it with km (a trip) clears the mark. Each refuel after the frozen date carries `needed_km` (litres burned since the previous refuel at the outside norm, city km weighted) and `missing_km`, shown on the refuel row as „≈ 460 km · chýba 426 km“ when the refuel has no odometer; with an odometer the row shows the exact figure from its section instead („podľa tach. 411 km · chýba 20 km“, frontend `fuelNeed`). Writes go straight to the logbook, no draft. The old chat wizard and the monthly-draft planner were removed in 12/2026; their tables (`assistant_sessions`, `assistant_files`, `monthly_drafts`) stay because existing trips point at `monthly_drafts` (`draft_id`).
- `fuel_invoice.py` imports FleetCor (Shell Card) summary invoices (admin only, `POST /api/fuel-invoices`, preview then `apply` with the PDF digest; frontend `FuelInvoice.tsx` on Tankovanie). Text comes from pdfplumber (`x_tolerance=1`), no AI; per-card and grand totals must match to the cent. Rows are matched to vehicles by normalised ŠPZ; every skipped row carries a reason (unknown vehicle, duplicate, closed period, over capacity, non-fuel product). A repeated upload is decided per row (voucher in the note or same day/litres/amount = duplicate), so rows skipped earlier (e.g. the vehicle was added later) can still be written; `fuel_invoices` only records what was imported. Each fuel row's note is `FleetCor <invoice>, poukážka <n>`. Tankovanie and Vyplniť mesiac show the date of the last imported invoice („Posledná faktúra 30. 11. 2026“, `GET /api/fuel-invoices/last`).
- `fuel_purchases.odo` is nullable because receipts without an odometer reading stay empty. The ledger sorts such rows after the day's trips.
- `ledger.py` handles fuel and consumption balances and reports.
- `importer.py` imports the legacy `vzor_cesr.xlsm` workbook.
- `exports.py` produces PDF and XLSX output; the header carries the KBM logo (`app/assets/kbm-logo.png`) and `COMPANY` (env `REPORT_COMPANY`). `?inline=1` serves the PDF for the in-page preview (Výkazy → Náhľad). Výkazy pick the signature date (`signed`) and „Vypracoval“ (`author`, default the logged-in user, the vehicle's responsible person offered; empty = blank line for both).
- Consumption is shown in l/100 km (what the users think in), from refuel to refuel, and every refuel fills the tank (the boss confirmed they always fill up; a `measured` level overrides it). After the frozen date (`ledger.frozen_until`: last closed month or `imported_lock`) the trip rate is not the stored `rate`: `window_rates` (Excel `FillFuelTank`) splits the litres burned until the next refuel (start tank − (full − refuel litres)) over the km, city km weighted by city/outside norm; trips after the last refuel use the norm (`per100_estimate`, „≈“). So the tank never leaves 0…capacity and the boss tunes a window by adding/removing trips: the refuel gets warnings when its average is above the norm (missing km), below 70 % of it, has no trips before it, or does not fit into the tank. A refuel without odometer before 11:00 is ordered before that day's trips (Excel rule). `ledger.per_refuel` puts the window average (`per100`, `window_km`) on the refuel and each trip's own rate on the trip. Closed months keep their snapshot, but `months()` overlays the live `per100`. In a closed or imported period only the descriptive vehicle fields (name, ŠPZ, fuel type, kind, responsible) and the fill settings can change; start values, tank and norms need the closings reopened. An admin can reopen any closed month (`/reopen`); later closings and an imported lock from that month on are removed too. The separate Jazdy page was removed in 12/2026 (Vyplniť mesiac replaces it; `/jazdy` redirects there); Vyplniť mesiac lists the refuels between the trips in blue (`.refuel-row`, `--refuel-*` tokens; red is for problems) and shows the tank after each row (`end_liters`). The trips Excel export (`kind=trips`) is still in the backend but no page links it. The výkaz (PDF/XLSX `kind=report`) no longer lists trips. Closing a month writes the live rates into `trips.rate`, so the frozen ledger keeps them. The logbook trip dialog (`forms.tsx`, now opened only from Prehľad „Pridať jazdu“) has a „Najazdené km“ field (sets the closing odometer), shows the trip's refuel-window average instead of the removed „Vlastná spotreba“, and „Tankoval som cestou“: `TripIn.refuel` (odometer + an existing fuel row of that day or a new one) makes `save_trip` store the trip there, the refuel with that odometer and the trip back (origin/destination swapped), so the window splits at the refuel.
- `importer.py` keeps the odometer chain going past a bad row (missing cached E/F, empty category, near-zero rate, amounts stored as dates) and warns instead of dropping the rest of the workbook.

`EXCEL_ANALYSIS.md` documents how the original Excel formulas and VBA map onto the app.

Config lives in `.env`: `PORT`, `BIND_ADDRESS`, `COOKIE_SECURE` (set it to 1 only behind HTTPS), `POSTGRES_PASSWORD`, `SSO_INTERNAL_KEY`, `DEMO_PASSWORD`, `OPENROUTER_API_KEY` and `GEMINI_API_KEY` / `GEMINI_MODEL` (Workplan only). Backends run with `TZ=Europe/Bratislava`.
