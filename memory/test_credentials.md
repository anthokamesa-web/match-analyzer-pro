# NDAKUBET Test Credentials

## API Keys (in /app/backend/.env)
- `RAPIDAPI_KEY` — API-Sports **Mega plan**, 150 000 req/day, expires 2026-06-28 (cbondsavoir@gmail.com); value held only in `/app/backend/.env`
- `B365_TOKEN` — has PERMISSION_DENIED on free endpoints (no-op secondary fallback only); value held only in `/app/backend/.env`
- `FERNET_KEY` — encrypts Betway creds at rest (value held only in `/app/backend/.env`)
- `JWT_SECRET` — JWT signing key; value held only in `/app/backend/.env`
- `JWT_EXPIRE_MINUTES=10080` — 7-day tokens
- `BETWAY_PROXY_SERVER` / `BETWAY_PROXY_USERNAME` / `BETWAY_PROXY_PASSWORD` — **OPTIONAL** upstream proxy for regionally geo-fenced Betway products (e.g. betway.com/g/en-ca/sports only accepts Canadian IPs). Any Playwright-compatible proxy works (BrightData, Oxylabs, Smartproxy, Webshare residential, or a self-hosted SOCKS/HTTP tunnel). When set, every `_launch()` egresses through it. Unset by default — the automation runs direct.
- `BETWAY_USERNAME` / `BETWAY_PASSWORD` — owner-supplied Betway account creds for the Iter 202 Bet Coach auto-sync. Region: `betway.com/g/en-ca/`. Values held only in `/app/backend/.env`; refer by variable name.
- `BETWAY_LOGIN_URL=https://betway.com/g/en-ca/` / `BETWAY_MY_BETS_URL=https://betway.com/g/en-ca/my-bets/open` — Iter 202 scraper endpoints.
- `SENDGRID_API_KEY` — **NEW (Feb 2026)** SendGrid Mail Send key, validated 202 Accepted. Shared with `talitha-koumi-events` Emergent project. Value held only in `/app/backend/.env`.
- `SENDGRID_FROM_EMAIL=betslips@ndakubet.com` — authenticated single-sender on SendGrid.
- `SENDGRID_FROM_NAME=NDAKUBET` — display name on outbound digests.

## App Auth (NEW — April 2026)
- JWT-based user auth on `/api/auth/{register,login,me}`
- Passwords hashed with bcrypt (auth.py)
- Test account already seeded:
  - **email**: `testuser1@ndakubet.com`
  - **password**: refer to env variable `TESTUSER1_PASSWORD` (value held only in `/app/backend/.env`)
  - has Betway creds linked (variables `BETWAY_USERNAME` / `BETWAY_PASSWORD`) for parlay smoke testing
- **Admin account (NEW Iter 49 — May 2026)**:
  - **email**: `admin@ndakubet.com`
  - **password**: refer to env variable `ADMIN_PASSWORD` (value held only in `/app/backend/.env`)
  - `is_admin=true` (auto-promoted via `ADMIN_EMAILS` env var)
  - Required for `/api/admin/health` and `/admin/health` page
- Register any new email with password ≥ 10 chars (must include a letter and a digit) via POST /api/auth/register
- `ADMIN_EMAILS` env var (comma-separated) auto-promotes matching emails on
  register/login. Default: `admin@ndakubet.com,nzomatankama@yahoo.com`.

## Betway Integration (NEW)
- POST   /api/betway/account       — save encrypted username+password+betway_url (JWT required)
- GET    /api/betway/account       — { linked, username_masked, betway_url, updated_at }
- DELETE /api/betway/account       — remove stored creds
- POST   /api/betway/parlay        — submit parlay (background); body may include `"action": "place" | "booking_code"` (default: "place")
- GET    /api/betway/parlay/{id}   — poll status. Response includes `booking_code` field when available
- GET    /api/betway/parlays       — list recent parlays (strips screenshot_b64)
- POST   /api/betway/diagnostic    — credential-free probe; returns { diag_id } (fire-and-poll)
- GET    /api/betway/diagnostic/{id} — { status, report }
- POST   /api/sanity/scan          — on-demand model-sanity scan (normally runs daily 01:00 UTC)
- GET    /api/sanity/flags         — list current disagreement flags

### Parlay actions
- **place**: bot logs in, fills slip, sets stake, clicks Place Bet. Tries to capture a booking_code before placing too (bonus).
- **booking_code**: bot logs in, fills slip, clicks Share Betslip, extracts the alphanumeric code (6-10 chars) and returns it. NO actual bet is placed — user enters the code on betway.com/app themselves.

### Betway regional notes
- `www.betway.com` does a GeoIP redirect to `us.betway.com` (a different, US-only product).
- Users must save their **exact regional Betway URL** on the /account page:
  - Canada (Ontario): `https://www.betway.ca`
  - UK: `https://sports.betway.com/en`
  - South Africa: `https://www.betway.co.za`
  - Ghana: `https://www.betway.com.gh`
- Selectors verified green against `www.betway.co.za` from this sandbox (April 2026).
- Playwright headless Chromium installed at /pw-browsers, auto-healed on startup.

## Backend URL (for tests)
- External: `https://match-analyzer-pro-30.preview.emergentagent.com`
- Internal: `http://localhost:8001`

## Daily cron jobs (asyncio, in /app/backend/cron_jobs.py)
- `settle@23:00 UTC` — settles finished predictions
- `fixtures-sync@00:30 UTC` — re-syncs today + tomorrow fixtures
