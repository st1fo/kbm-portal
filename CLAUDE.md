# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

KBM portal is a test prototype (MVP), not a production deployment. It bundles a shared landing page with single sign-on (`portal/`) and two existing apps: **Workplan** (attendance, leave requests, exports) and **Kniha jázd** / vehicle logbook (trips, vehicles, refuelling, monthly wizard, PDF/XLSX reports). All UI text, error messages and docs are in **Slovak**. Keep new user-facing strings in Slovak.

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

`apps/vehicle-logbook/backend/tests/test_assistant.py` covers the monthly assistant. It stubs `portal_identity` and `ai.post`, so it runs from `apps/vehicle-logbook/backend` with `python -m pytest tests/test_assistant.py -q`. The PDF check runs only when `PDF_FONT`, or the DejaVu font, exists.

`apps/vehicle-logbook/backend/tests/test_logbook.py` (ledger, closings, exports, monthly drafts, vehicle deletion) uses the same stub; run it separately from `test_assistant.py`, because both share one SQLite DB per process. Workplan's backend test suite was written before SSO. It logs in through `/api/auth/login`, which now returns 410, so expect it to fail until it is updated to mock `portal_identity`.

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
- The portal and both APIs reject state-changing requests whose `Origin` or `Sec-Fetch-Site` is cross-site, which gives CSRF protection. The portal limits login attempts by `X-Real-IP`, a header nginx overwrites. The gateway also caps requests per address on `/auth/` and both APIs (`limit_req`, 429). Invite/reset links carry the token in the fragment (`/#invite=…`) and the page posts it to `/auth/invite/info`, so it stays out of access logs. AI use is throttled per user in memory (`journal_ai.ai_enter` in Workplan, `assistant.spend` in the logbook). Calendar/statistics blank `note`/`reason` of other people's absences for non-admins (`common.private_row`).

Workplan admins can hide pages (Dochádzka/Denník/Prehľad/Žiadosti) per portal group or per person (`app/pages.py`, setting `page_access`; personal setting wins, otherwise union of groups, unconfigured group = all). `current_user` enforces it on the API via `check_request`, and `/api/auth/me` returns `pages` for the menu.

Workplan's monthly hours sheet (`app/hours.py`, `GET /api/hours`, `/api/hours/export` XLSX; frontend `HoursReport.tsx` on Prehľad) is computed only from the attendance plan, not from Denník pípnutia: fund = working days × the user's `daily_hours`; a work-category day (`common.is_work`) counts the full úväzok minus approved partial-day absences; a full-day absence counts as hours of that type; a past working day without an entry counts as worked but is flagged. Partial-day absences are leave requests with `hours` (one day only, migration 0005); on approval they do not replace the day's plan. Admins see everyone (team filter), other users only themselves.

Workplan's Denník has kanban boards (`app/boards.py`, migration 0004 moved the old `todos` into a personal board „Moje úlohy“; frontend `journal/Board*.tsx` with `@dnd-kit`). A board without members is personal; members see and edit cards and columns, only the owner (or an admin) changes settings, members or deletes it. Cards are deliberately not linked to Denník tasks/time; „Zapísať ako aktivitu“ only prefills the activity form.

Denník also has an AI day fill (`app/journal_ai.py`, `app/gemini.py`, frontend `journal/AiDayDialog.tsx`): free text → Gemini proposes activities/new tasks inside the day's unlogged worked time; the backend checks overlaps and pípnutia, and only `POST /api/journal/ai/apply` writes (one transaction). Tests replace `gemini.propose`.

On phones the logbook (≤700 px) shows the data pages (`NAV` items with `context`) in a fixed bottom bar (`.bottom-nav`) and the remaining pages, theme and logout in the avatar menu; the vehicle/month bar is one row; columns marked `.wide-only` are hidden. Workplan (≤640 px) turns its `.topbar nav` into the same kind of fixed bottom bar purely in CSS (`.nav-short` gives „Správa“ for Administrácia).

Both apps have a first-run tour (`Tour.tsx` in each frontend, same logic): steps highlight `[data-tour=…]` elements and may switch the page; it opens once per user (`localStorage` `kbm-workplan-tour-done:<id>` / `kbm-logbook-tour-done:<username>`) and again from the „?“ button (on phones in the logbook from the avatar menu). A missing target skips the step.

All three UIs share a light/dark theme: `localStorage['kbm-theme']` (`light`/`dark`/`auto`) → `data-theme` on `<html>`, applied before paint by a small non-inline script (CSP forbids inline) and switched from the top bar. Use the CSS tokens on `:root` in `apps/workplan/frontend/src/styles.css` instead of hex colours.

Logbook domain logic sits in `apps/vehicle-logbook/backend/app/`:
- `assistant.py` runs the monthly wizard. Its draft lives in `assistant_sessions` and uploaded receipts in `assistant_files`. The user enters everything (odometers, receipts, trips via „+“ in the month view); every edit is an `Operation` on one concrete row, the backend recomputes km and odometers (`recalculate`, `distribute`, `chain`), and approval writes trips and fuel purchases in one transaction (linked through `draft_id`). There is no automatic trip planning any more. Trips are edited inline in the day row (`TripLine`): „+“ adds a trip and focuses the destination (dropdown of `destinations`: the vehicle's catalogue and recent trips, or free text), picking a destination driven before fills the km of its last trip (`history_km`), Enter saves destination + km in one `update_trip`, Esc discards (a fresh trip is deleted), leaving the row saves; „⛽“ adds a receipt (dialog), „⋯“ opens the trip dialog for the date and fuel detail. The trip type follows the destination (`distances.is_city`: „Mesto“ = mesto, anything else mimo mesto). Picking „Mesto“ fills km into the field: the last trip of the month gets the rest to the closing reading (`rest` = end_odo − its start) when that is within the limit, otherwise random km (`cityKm`: uniform 10…`city_limit`, „Najviac km jazdy po meste“ in the vehicle form; it may change even in a locked vehicle). The backend never puts history km on a city trip. Purpose is always `PURPOSE` („Služobná cesta“), there is no purpose field.
- `ai.py` is the only AI client, through OpenRouter (`OPENROUTER_API_KEY`, `OPENROUTER_MODEL` default `anthropic/claude-haiku-5.5`, one retry with `OPENROUTER_FALLBACK_MODEL` default `google/gemini-3.6-flash` on 429/5xx/timeout). Receipts use strict JSON schema output (`_strict`). The chat is an advisor agent (`advise`): it gets `context()` (trips, receipts, destinations with km, `month_check`: blocking problems and every refuel window vs the norm) and may call its one tool `vyskusaj`, which applies trip changes to a deepcopy (`simulate`) and returns the check; it then writes numbered steps for the user and never changes the draft. Tests replace `ai.post` with a fake. Google Gemini is no longer used by the logbook (Workplan still has its own `gemini.py`/`openrouter.py`).
- `fuel_invoice.py` imports FleetCor (Shell Card) summary invoices (admin only, `POST /api/fuel-invoices`, preview then `apply` with the PDF digest; frontend `FuelInvoice.tsx` on Tankovanie). Text comes from pdfplumber (`x_tolerance=1`), no AI; per-card and grand totals must match to the cent. Rows are matched to vehicles by normalised ŠPZ; every skipped row carries a reason (unknown vehicle, duplicate, closed period, over capacity, non-fuel product). A repeated upload is decided per row (voucher in the note or same day/litres/amount = duplicate), so rows skipped earlier (e.g. the vehicle was added later) can still be written; `fuel_invoices` only records what was imported. Each fuel row's note is `FleetCor <invoice>, poukážka <n>`.
- The monthly assistant loads the month's rows already in the logbook (`saved_rows`): fuel purchases (e.g. from a FleetCor invoice) count in the tank and manually entered trips stay as fixed odometer spans (`kept_spans`, segments with `fixed=True`). Earlier wizard estimates still need „Nahradiť uložený odhad“. The opening odometer comes from the logbook (`session_for`); the closing reading may carry a date (`end_day`), trips are allowed only up to it, also into the next month. When the first later trip starts below the closing reading, „Skrátiť jazdu …“ (`state.shorten_next`) moves its start on approval. `tank_balance` uses the ledger's full-tank model (first window starts at the last refuel before the month, `prior_window`) and adds refuel warnings and `norm_hints` (`norm_km` ≈ burned × 100 / window norm, `gap`, `status` ok/low/high), shown as chips at refuels; the advisor works from the same numbers. Rows of a day can be dragged (`@dnd-kit`, op `reorder`): a refuel without an odometer stores how many of the day's trips precede it (`slot`, `state.fuel_slots`) and approval writes the odometer from that position (`slot_reading`).
- `fuel_purchases.odo` is nullable because receipts without an odometer reading stay empty. The ledger sorts such rows after the day's trips.
- `ledger.py` handles fuel and consumption balances and reports.
- `planner.py` is the deterministic monthly-trip wizard.
- `importer.py` imports the legacy `vzor_cesr.xlsm` workbook.
- `exports.py` produces PDF and XLSX output; the header carries the KBM logo (`app/assets/kbm-logo.png`) and `COMPANY` (env `REPORT_COMPANY`). `?inline=1` serves the PDF for the in-page preview (Výkazy → Náhľad).
- Consumption is shown in l/100 km (what the users think in), from refuel to refuel, and every refuel fills the tank (the boss confirmed they always fill up; a `measured` level overrides it). After the frozen date (`ledger.frozen_until`: last closed month or `imported_lock`) the trip rate is not the stored `rate`: `window_rates` (Excel `FillFuelTank`) splits the litres burned until the next refuel (start tank − (full − refuel litres)) over the km, city km weighted by city/outside norm; trips after the last refuel use the norm (`per100_estimate`, „≈“). So the tank never leaves 0…capacity and the boss tunes a window by adding/removing trips: the refuel gets warnings when its average is above the norm (missing km), below 70 % of it, has no trips before it, or does not fit into the tank. A refuel without odometer before 11:00 is ordered before that day's trips (Excel rule). `ledger.per_refuel` puts the window average (`per100`, `window_km`) on the refuel and each trip's own rate on the trip. Closed months keep their snapshot, but `months()` overlays the live `per100`. An admin can reopen any closed month (`/reopen`); later closings and an imported lock from that month on are removed too. The Jazdy page lists the refuels between the trips in red (`.refuel-row`) and shows the tank after each row (`end_liters`); the Jazdy Excel export (`kind=trips`) does the same. The výkaz (PDF/XLSX `kind=report`) no longer lists trips. The wizard's `tank_balance` uses the same full-tank model (the first window starts at the last refuel before the month, `prior_window`, so last month's trips since then share the first refuel) and the same refuel warnings; Closing a month writes the live rates into `trips.rate`, so the frozen ledger keeps them. The wizard trip dialog recomputes that average, the trip's consumption and the tank live while km are typed; the logbook trip dialog (`forms.tsx`) has a „Najazdené km“ field (sets the closing odometer), shows the trip's refuel-window average instead of the removed „Vlastná spotreba“, and „Tankoval som cestou“: `TripIn.refuel` (odometer + an existing fuel row of that day or a new one) makes `save_trip` store the trip there, the refuel with that odometer and the trip back (origin/destination swapped), so the window splits at the refuel.
- `importer.py` keeps the odometer chain going past a bad row (missing cached E/F, empty category, near-zero rate, amounts stored as dates) and warns instead of dropping the rest of the workbook.

`EXCEL_ANALYSIS.md` documents how the original Excel formulas and VBA map onto the app.

Config lives in `.env`: `PORT`, `BIND_ADDRESS`, `COOKIE_SECURE` (set it to 1 only behind HTTPS), `POSTGRES_PASSWORD`, `SSO_INTERNAL_KEY`, `DEMO_PASSWORD`, `OPENROUTER_API_KEY` (both APIs) and `GEMINI_API_KEY` / `GEMINI_MODEL` (Workplan only). Backends run with `TZ=Europe/Bratislava`.
