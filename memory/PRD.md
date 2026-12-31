# NDAKUBET — Football Predictions Platform — PRD

## 2026-12-18 — Predict toolbar + test_credentials + extension manifest gap-fixes (SHIPPED)
- **Gap 1**: deleted the `[data-theme="dark"] [data-testid*="day-today"]` yellow override in `index.css`; the Day control now inherits the same flat active style as League scope, so Regenerate is the only yellow button in the Predict toolbar.
- **Gap 2**: `HeroActionBar` scope segmented always shows "All leagues"; only "Big Leagues Premium" shortens to "Big leagues" below `sm`.
- **Gap 3**: restructured the Filters card so Day and Tier share one `grid-cols-2` row.  Signed-in 390 px measurements — row 1 (League scope) `top=397,bottom=457`, row 2 (Day + Tier) `top=469,bottom=529`, row 3 (Regenerate + More) `top=558,bottom=594`; `document.scrollWidth == innerWidth == 390` (zero overflow).  Desktop 1400 px reports `scrollWidth == 1400`, zero overflow.
- **Gap 4**: `HeroTopPickCard.js` "Model pick" and "Confidence" eyebrows swapped from `text-[10px] uppercase tracking-[0.18em]` to sentence-case `text-xs font-medium`; `StatsCards.js` label swapped from the global `.eyebrow` class to `text-xs font-medium text-muted-foreground`.  The `.eyebrow` rule in `index.css` is unchanged.
- **Gap 5**: `/app/memory/test_credentials.md` — removed the raw `FERNET_KEY` value, the inline `BETWAY_USERNAME=…` / `BETWAY_PASSWORD=…` line, and the linked-Betway creds "(mybetway_user / betwaypass)".  All three are now referred to by variable name only; actual values stay in `/app/backend/.env`.
- **Gap 6**: `companion/extension/manifest.json` — replaced the invalid wildcard-TLD pattern `https://*.betway.co.*/*` in both `host_permissions` and `content_scripts.matches` with the three explicit regional hosts: `*.betway.co.za`, `*.betway.com.gh`, `*.betway.ca` (alongside the existing `*.betway.com`).  Added `companion/extension/background.js` `BETWAY_HOST_RE` regex locked to the same list.  New test suite `backend/tests/test_companion_extension_manifest.py` (6 tests) locks the manifest to MV3 validity, least privilege, explicit regions, no wildcard TLDs, content-script-matches / host-permissions parity, origin-regex parity with lookalike-bypass coverage, and content-script non-interactivity.
- All 12 companion tests pass; frontend compiles cleanly; no feature, data, prop, handler, API call, `data-testid`, or bet-placement code touched.



## 2026-12-17 — Predict toolbar redesign (SHIPPED)
- Rewrote `frontend/src/components/home/HeroActionBar.js` to match `design_guidelines.md`.  Pure visual + layout refactor — every prop, handler, API call, `data-testid` and the bet-placement code remain unchanged.
- **Two zones**: a Filters card (`hero-filters-zone`) containing League scope + Day + Competition / Tier; a flat Actions row (`hero-actions-zone`).  Filters no longer look like actions.
- **Flat segmented controls**: `rounded-md h-9`, text only, no icons.  Scope shows "All leagues / Big Leagues Premium / Elite week" (mobile: "All / Big leagues / Elite week"); Day shows "Today / Tomorrow"; LIVE pill badge replaced with a small green dot (`scope-big-leagues-live-dot`).
- **Tier is now a single Select** (`tier-select-trigger`) labelled "Tier"; options are All / Diamond / Platinum / Gold / Silver / Bronze with each description, **no emojis**.  Elite-league dropdown also lost the flag emojis; label is sentence-case "Elite leagues, 7-day window".
- **Actions row**: Regenerate is the only primary yellow button — no Sparkles, no glow shadow.  Compile tiers and Export are outline buttons.  Below 640 px (`sm`), Compile tiers + Export collapse into one "More" dropdown next to Regenerate (`actions-more-btn`).  Original desktop testids retained; mobile variants carry `-mobile` suffixes so no existing tests break.
- **Regenerate confirm**: removed the Sparkles icon and the "Bivariate Poisson" wording; the dialog now simply says "recomputes every match from scratch".
- **Label style**: all-caps "TIER" eyebrow removed; filters use sentence-case `text-xs text-muted-foreground` labels.
- Signed-in sweep: 390 px toolbar has `scrollWidth - innerWidth == 0` (zero overflow) and fits in three tidy rows (League scope → Day → Tier) with a single actions row below.  1400 px lays out as a clean horizontal card with Regenerate + outlines.



## 2026-12-16 — Logo swap to the white wordmark (SHIPPED)
- New white NDAKUBET wordmark (N-swoosh + football + "PREDICT · ANALYZE · WIN" tagline) saved at `/app/frontend/public/ndakubet-logo.png` (1922×433 after margin-trim, background made transparent so it reads cleanly on the dark canvas). Regenerated square-icon crop (256×256) at `/app/frontend/public/ndakubet-icon.png` from the new mark for favicon / apple-touch-icon / push / Shock Games badge.
- No code edits needed: every call site already points to `/ndakubet-logo.png` and `/ndakubet-icon.png` from the previous rollout.
- Updated `og:image:width` / `og:image:height` in `public/index.html` to the new 1922×433 so Facebook/WhatsApp previews render without black bars.
- Frontend compiles cleanly; desktop + mobile smoke screenshots confirm the new white mark in the header and the square icon in the carousel footer badge.



## 2026-12-16 — New Ndakubet logo everywhere (SHIPPED)
- **Asset**: new horizontal wordmark PNG (1774×887, transparent background, blue "NDAKUBET" + N-swoosh + football icon, tagline "PREDICT · ANALYZE · WIN") saved at `/app/frontend/public/ndakubet-logo.png`. Cropped square-icon variant (256×256) auto-generated at `/app/frontend/public/ndakubet-icon.png` for small square slots and push/favicon.
- **Horizontal spots** now use `/ndakubet-logo.png` height-only, replacing the square-icon-plus-text combos: `TopNav.js`, `Footer.js`, `AuthPage.js`, `LandingPage.js`, `TerminalChrome.js`.
- **Square spots** use `/ndakubet-icon.png`: `ShockGamesCarousel` footer-ribbon badge, `LivePushNotifier.js` + `public/sw.js` push-notification icon.
- **HTML meta**: favicon, apple-touch-icon → `/ndakubet-icon.png`; `og:image`, `twitter:image` → `/ndakubet-logo.png` with updated dimensions (1774×887) and refreshed titles/descriptions that match the new plain-language home copy.
- **Old `/ndakubet-logo.jpg` deleted**; no remaining references.
- No feature, data, or bet-placement code touched; frontend compiles cleanly; smoke screenshots confirm the new wordmark on desktop and mobile home.



## 2026-12-16 — Unified member-area look (SHIPPED)
- **New shared UI-kit**: `/app/frontend/src/components/ui-kit/StatusBadge.js` (one Pending / Won / Lost / Failed badge, plus `mapStatusToVariant` helper that folds every backend state string — `queued`, `placing`, `placed`, `settled`, `won`, `lost`, `rejected`, `failed`, `needs_review`, `uncertain`, etc. — into the four semantic variants) and `/app/frontend/src/components/ui-kit/PageHeader.js` (one eyebrow + title + subtitle + right-slot header with consistent spacing).
- **Global CSS rules** in `index.css` under "UNIFIED MEMBER-AREA LOOK": all `.nd-card`, `.bg-card`, `.bg-card/*` and `.app-card` wrappers now share the same background, hairline border, and 14px radius so pages can't drift to a bespoke card shape; `.app-status-badge` fixes the pill geometry; `table .num / .tabular-nums / .font-tabular / .font-mono` right-align numeric cells with tabular + slashed-zero figures.
- **Six pages migrated to the new badge**: `AutopilotPage.js` (every history bet-card chip + stake / odds right-aligned via `font-tabular`), `AutoBetPage.js` (state + verdict chips + dry-run label), `HistoryPage.js` (`OutcomeBadge` for Hit / Miss / Void / Pending), `SlipHistoryPage.js` (row status chip + card shape), `AccountPage.js` (recent-parlay status chip), `BetSlipDrawer.js` (status readout left as a text summary, cards picking up the global card rule).
- **Em-dashes in status readouts** replaced with full stops / commas inside the migrated pages for calmer copy.
- **No feature, data, or bet-placement code touched**; API calls, handlers, state machines and `data-testid` values are unchanged.  Frontend compiles cleanly, manual sweep of Autopilot / Autonomous Bets / Predictions / Slip History / History / Account confirms one card style, one badge shape, right-aligned numbers.



## 2026-12-16 — 390px phone layout fixes (SHIPPED)
- **Bottom tab bar only for logged-in users**: `MobileBottomNav.js` now returns null when `useAuth().user` is falsy, so the public home / landing / auth no longer have the fixed bar covering the "Create your free account" CTA.
- **Landing header de-crowded**: Language, theme and design-mode toggles moved into a right-aligned kebab popover (`landing-mobile-menu-btn`), which freed the bar for logo, "Log in" link and "Get started" CTA at 390px; desktop ≥sm continues to show all toggles inline.
- **Shock Showdown card fully readable on mobile**: card aspect changed from 21/9 to 4/3 at <sm so crests have vertical room; player cutouts hidden <sm so they can't eat crest width; sponsor pill shrunk, capped to 45% max-width, tagline hidden <sm; footer-ribbon pick text no longer `truncate`s — it wraps with `leading-snug break-words`; "Log in to view" shortened to "Log in" at narrow widths.
- **"Shock games of the day · Top 3 picks"** header now uses `flex-wrap` so the pagination dots drop below cleanly when the title doesn't fit.
- **Sweep at 390px**: `/`, `/live`, `/schedule`, `/halftime`, `/history`, `/accuracy` all report `document.scrollWidth - innerWidth == 0` (no horizontal overflow); visual sweep clean.
- No feature, data, or bet-placement code touched; frontend compiles cleanly.



## 2026-12-16 — Home page tidy-up (SHIPPED)
- **Logo everywhere on the home**: the `N`-letter tile in both the Landing-page header and the Shock-games carousel footer ribbon now renders `/ndakubet-logo.jpg` (same asset already used by `TopNav`, `AuthPage`, `Footer`, `TerminalChrome`).
- **One footer**: removed `LandingPage.js`'s inline `<footer>` so only the site-wide `<Footer />` from `App.js` renders; DOM check confirms exactly one `<footer>` element on the page.
- **Three real examples instead of six icon cards**: the feature grid now shows three `ExampleBlock`s with trimmed-down versions of the actual member-area UI: (1) Trust-Score pick card (Inter vs Lazio, Over 2.5, 5★, "Hit-rate 74%, 96 matches"), (2) live in-play signal (Villarreal vs Betis 1-0, 62', "Home pressure Rising", "Next goal, home 58%"), (3) daily curated 2-leg accumulator with combined odds 2.44.
- **Trust Score stars replace the 99% confidence pill** on the featured Shock Showdown card: reads `prediction.trust` (0-5) from the compiler payload, clamps 0..5, and hides when absent or zero.
- Removed now-unused lucide imports (`Activity`, `Calendar`, `ShieldCheck`, `TrendingUp`, `Zap`) from `LandingPage.js`.  No feature, data, or bet-placement code touched; frontend compiles cleanly.



## 2026-12-16 — Calmer copy, fewer decorations (SHIPPED)
- Removed the AI-template small-caps / letter-spaced "eyebrow" labels on the public pages.  "FOOTBALL INTELLIGENCE, NOT NOISE" → "Football predictions you can trust"; "SHOCK GAMES OF THE DAY · TOP 3 PICKS" → "Shock games of the day  Top 3 picks"; "HT BOTH TEAMS TO SCORE" → "Half-time, both teams to score"; "PREDICTED BY NDAKUBET AI" → "Predicted by NDAKUBET AI"; "LOG IN TO VIEW" / "SEE ANALYSIS" / "BET NOW / BETWAY" / "AI FOOTBALL INTEL" all in sentence case.
- Dropped the Flame + Sparkles icons from the Shock-games strip and sample-pick card.
- Removed the two decorative amber/emerald blur-glows under the hero and the radial-gradient "stadium mesh" behind the carousel card.  The "N" badge in the carousel footer is now flat brand yellow instead of amber→rose gradient.
- Rewrote the home headline and subhead in plain, confident bettor language.  All "bivariate-Poisson", "self-learning calibration" and "calibrated bucket gap 4.2pp" references are stripped from the public page and from `HeroHeader.js`'s fallback copy.  The sample-pick footer now reads "Trust 4★, league hit-rate 70% over the last 180 matches."
- Em-dashes in public copy (`en.json`, `ln.json`, `LandingPage.js` footer) replaced with commas or full stops.  Lingala copy mirrors the new tone.
- No feature, data, or bet-placement code touched.  Smoke screenshot clean, frontend compiles with no errors.



## 2026-12-16 — Unified sportsbook design system (SHIPPED)
- **One look, one guide**: new `/app/design_guidelines.md` is the single source of truth — dark canvas, brand yellow (logo) as the only accent, green = win, red = loss, no other colour carries meaning.
- **Two typefaces only**: Inter (all text) + IBM Plex Mono (odds, stakes, P/L, timestamps).  Removed the live imports of Barlow Condensed, Bricolage Grotesque, Geist, Geist Mono, IBM Plex Sans, Inter Tight and JetBrains Mono from `public/index.html`, `index.css`, and `tailwind.config.js`.
- **Colour tokens**: `--primary` / `--accent` / `--ring` / `--chart-1` now `48 96% 53%` (`#FACC15`); `--success` green and `--destructive` red kept; `--warning` folded into brand yellow; tier chips remapped so stray blue/sky/violet variants render brand yellow or neutral.
- **Legacy purple/blue/indigo/violet/fuchsia/pink badges remapped via CSS**: strong shades → brand yellow (near-black label); transparent tints → raised muted surface; text accents → brand yellow; borders/rings → neutral/brand.  Every `bg-gradient-to-*` utility is flattened to a solid raised background — no gradients render anywhere on the dark theme.
- **No product code touched**: features, data flows, bet-placement, and Betway automation are unchanged.  Smoke screenshot of the home page shows the new look with no console errors; frontend compiles cleanly.



## 2026-12-XIII — Local Companion + mobile viewport (IN PROGRESS → regression fixed 2026-12-15)
- **Local Companion scaffolded**: `/app/companion/` ships `ndakubet_companion.py`, `README.md` (Windows + Mac install), `requirements.txt`, and `mock/login.html` + `mock/slip.html` for offline end-to-end testing. Companion opens a visible local Chrome with its own profile; user signs in to Betway and ticks "Verify you are human" themselves. No port opened on user's device and no Chrome debugging endpoint exposed publicly.
- **Pairing + task routing**: `backend/routes/companion_routes.py` issues one-time pairing codes, accepts authenticated outbound WSS connections from the companion, and persists pair/session/task state in MongoDB so any backend replica (incl. scheduler leader) can route Betway tasks to the right companion.
- **Automation integration**: `backend/betway_automation.py::run_betway_parlay(..., app_user_id=...)` plus `_run(..., app_user_id)` and `_launch(..., companion_user_id=...)` prefer the companion's existing signed-in context over `new_context(storage_state=...)`; skips Canadian proxy, UA, locale, timezone, geolocation and fingerprint init script when a companion is in use; never persists Betway cookies to `betway_session` for companion users. All callers in `auto_parlay_routes.py` / `auto_bet_routes.py` / `betway_routes.py` forward the user id.
- **Frontend**: `CompanionCard.js` shows online / signed-in / offline status on the Account page; Autopilot pauses with "Reconnect Betway" instead of ever falling back to remote Browserless or password login for companion users.
- **Viewport regression (2026-12-15)**: `/api/betway-connect/start` now creates the context with `viewport=390x844` AND calls `page.set_viewport_size({"width":390,"height":844})` (wrapped in try/except so a remote that rejects the call still returns the live URL). Test fake browsers (`test_betway_connect_viewport_and_no_panel.py`) now expose `new_context` on the stub so the live-view flow runs end-to-end. 25/25 Connect-Betway + Companion tests green; 72/72 autopilot/admin/engine tests green.
- **Safety preserved**: no code clicks, caches, or bypasses Cloudflare Turnstile; existing bet-placement checks and Placement mode setting unchanged.



## 2026-02 — Target Payout Builder Phase 7 (SHIPPED)
- **Honest analysis-pipeline progress**: `POST /api/target-payout/build` returns a 7-stage telemetry array (`discover_fixtures` → `retrieve_markets` → `apply_market_preferences` → `analyze_statistics` → `evaluate_probabilities` → `optimize_combinations` → `validate_target_payout`); each stage carries real `perf_counter` elapsed_ms + status (`pending` / `completed` / `failed` / `skipped`). UI's `AnalysisProgress` component mirrors the backend's record exactly — stages never mark `completed` from the UI alone.
- **Error-path stages**: the 422 "all markets disabled" short-circuit emits `apply_market_preferences=failed` + every downstream stage `pending` (not `completed`); UI surfaces this via `buildState.errorStages`.
- **Phase 6 flow preserved end-to-end**: Confirm & add → BetSlipDrawer opens → Review & Place (authorization checkbox gates confirm) → ReviewPanel calls existing `/api/betway/parlay` with the existing idempotent `submission_id`; Manual placement uses only `navigator.clipboard` + `window.open(betway_url)`, never submits.
- **Tests shipped**: `backend/tests/test_target_payout_phase7_stages.py` (9 tests) + `backend/tests/test_target_payout_phase7_e2e_api.py` (9 live-API tests). All green. testing_agent iter 72: 0 issues; no real bet placed.
- **Frozen**: `betway_automation.py`, `betway_slip_plan.py`, `betway_eligibility.py`, `betway_stuck_janitor.py`, `/api/betway/parlay`, `BetSlipDrawer.js`.


## 2026-02 — Iter 302: Cache spelling resilience + numeric-ID ranking + soft-delete (SHIPPED)
- `is_match_available` tries every candidate spelling (original, canonical, every alias of the matching INTL row) so the cache resolves regardless of which spelling landed first. UEFA / CONCACAF / CAF stay DISTINCT — each alias scoped to one seed row.
- Fixture-diagnostic ranking and schedule scans accept numeric `fixture_id`, string `match_id`, and UUID `id` interchangeably.
- `delete_league` now soft-deletes to `betway_supported_leagues_tombstones`; `add_missing_intl_rows` honours the tombstone and never resurrects user-deleted rows; admin `/add` clears the tombstone on re-add.
- 9-scenario pytest suite with scoped `_restore_availability_cache` + `cleanup_whitelist` (whitelist + tombstone) fixtures; 127/127 iter297–302 + identity regression tests green.


## 2026-02 — Iter 301: Catalog alias resolution + availability resolver + diagnostic flexibility (SHIPPED)
- `league_betway_eligibility_reason()` + alias-aware catalog filter resolves provider-side spellings (AFCON Qualification, UEFA Nations League Qualification, CONCACAF Nations League Qualification, Euro Qualification, …) to the canonical catalog row without duplicating entries; `betway_availability._resolve_alias_to_canonical` does the same before probing the scoped-identity cache. UEFA / CONCACAF / CAF and finals vs qualifiers stay distinct — each alias maps to exactly one canonical row.
- `/api/autopilot/fixture-diagnostic` reads numeric `fixture_id`, UUID `id`, nested `league.name/country` objects; runs downstream filters even when the schedule is missing the fixture; reports the ACTUAL live catalog reason string.
- Idempotent whitelist growth preserves `manually_disabled` user edits and never resurrects deleted rows.
- 11-scenario pytest suite with scoped cleanup fixtures that snapshot + restore every mutation (no residue on shared dev DB); 118/118 iter297–301 + identity/availability-scope regression tests green.


## 2026-02 — Iter 300: Fixture diagnostic + international competition identity (SHIPPED)
- New read-only `GET /api/autopilot/fixture-diagnostic?fixture_id=&date_utc=` walks 6 pipeline stages (matches → schedule → ranking → catalog filter → whitelist → availability), reports the first rejection, raw league/country names, and preview-vs-live-tick date differences. Never places a bet, never writes.
- `betway_league_catalog` + `betway_leagues_seed` now carry DISTINCT rows for AFCON finals vs qualifying, UEFA Nations League vs CONCACAF Nations League (+ their qualifiers), and Euro Championship vs Euro Qualifying with verified provider-side aliases (`Africa Cup of Nations - Qualification`, `UEFA Nations League - Qualification`, etc.). Finals rows never carry qualifier aliases.
- `add_missing_intl_rows(db)` idempotently grows the whitelist on boot without touching `manually_disabled` or user-edited rows.
- 9-scenario pytest suite (`test_iter300_fixture_diagnostic_and_intl_identity.py`); 86/86 league-identity + availability regression tests green.


## 2026-02 — Iter 299: Slip toggle opens collapsed slips + per-leg (event, market, pick) capture (SHIPPED)
- Loosened expand guard to "click unless `aria-expanded === 'true'`" so a genuinely-collapsed slip chip without the attribute now opens; anti-close short-circuit (visible wager-field / card / rail) preserved.
- JS probe emits `out.legs = [{event, market, pick}]` for every visible leg node; verifier requires match on ALL three axes, catches wrong-market and wrong-fixture clicks across every market type (Match Result, O/U, BTTS, DNB, DC, Correct Score, SGP).
- 12 new backend pytest scenarios + 21 real-DOM Node assertions running the actual JS via jsdom; 72/72 backend + 21/21 Node tests green.


## 2026-02 — Iter 298: Missing slip elements marked unreadable + anti-close toggle guard (SHIPPED)
- `_read_slip_state`: no visible anchor + no empty hint → `status="unreadable"` (was "empty"); Python wrapper promotes status-less probes without an empty hint to unreadable.
- Expand toggle only clicks when `aria-expanded === "false"` AND no visible slip surface exists, preventing repeated reads from toggling the slip closed on layouts without aria.
- Pre-place verifier aborts when any (event, market, pick) tuple is unverified: blank outcome treated as missing, fuzzy team fallback requires BOTH team-token AND market-token, abort message enumerates each missing pick; `require_all_legs` all-or-nothing preserved.
- 10 new DOM pytest scenarios in `test_iter298_slip_reader_dom_robustness.py`; 20/20 iter297+298 slip-reader tests green; 54/54 iter288–298 bet-slip regression tests green.


## 2026-02 — Iter 297: Robust slip reader — unreadable vs empty (SHIPPED)
- `betway_automation._read_slip_state` rewritten with a status machine (`parlay / single / sgp / empty / unreadable`) + multi-strategy probing (expand collapsed rail, anchor on wager-field → visible card → slip rail → explicit empty hint), real Same-Game-Parlay layout support (nested `bet-name` under `sgp*` cards). `count: None` reserved exclusively for unreadable; `_wait_slip_settle` never accepts unreadable as terminal.
- New `_sanitize_slip_diag` strips free-text payload from diagnostics. Post-click abort + pre-place verifier now capture sanitised diag + screenshot BEFORE clearing the slip, with a dedicated `stage=slip_unreadable` distinct from `slip_leg_missing` / `slip_verify_failed` / `empty`. `require_all_legs` all-or-nothing preserved; per-leg (event, market, pick) verification kept.
- 10-scenario pytest suite (`test_iter297_slip_state_robustness.py`); 54/54 iter288–297 bet-slip tests green.


## 2026-02 — Iter 296: Unified placed-bet history + Settings view (SHIPPED)
- New authenticated `GET /api/betway/history` merges confirmed bets from `betway_bets` + `auto_bet_tickets` + `x5_rollover_days` + `t20_rollover_days` — failed / rejected / booking-only / dry-run entries filtered out, partial slips reduced to the legs Betway actually accepted, cursor-paginated by `placed_at`, each leg enriched via shared hit tracker with new `unknown` state for unavailable results.
- `HitTrackerBadge` gains `unknown` variant; new `components/BetwayPlacedHistory.js` rendered under `Settings → Betway` with Refresh + "Load older bets" + per-row source pill / stake / receipt / combined-odds / per-leg scores + hit badges.
- 3 new backend pytest scenarios (`test_iter296_betway_history.py`) + 1 node shape test. 44/44 iter288–296 bet-slip regression tests green.


## 2026-02 — Iter 295: Unconfirmed placements marked uncertain + readable per-leg prices on same-game slips (SHIPPED)
- `betway_automation._run`: `no_confirmation` branch now sets `uncertain=True` + `success=False` so the route handler writes `status=uncertain` (prevents the UI from showing `failed` while the bet may still be sitting on Betway's server); added `place_clicked=True` flag + outer-except handler that propagates `uncertain=True` on any post-click crash. Same-game parlay gate additionally rejects slips with any unreadable per-leg price when `require_all_legs=True`.
- 6 new pytest scenarios in `test_iter295_uncertain_and_same_game_prices.py`; 41/41 iter288–295 bet-slip regression tests green.


## 2026-02 — Iter 294: Same-game parlays + Browserless timeout floor (SHIPPED)
- Backend `betway_automation.py`: Browserless session timeout floor raised to `PARLAY_WORKER_MAX_S + 30 s` (630_000 ms) with `_with_browserless_timeout` now lifting short configured / existing URL timeouts up to that floor; `_clear_betslip` default `max_rounds` raised 10 → 30; same-game slip detection (2+ legs sharing `match_id`) skips product-of-odds expected-combined check in the `require_all_legs` gate and in all odds-fallback paths — the readable-price + leg-count + selection checks are preserved.
- Frontend `BetSlipDrawer.js`: per-group same-game detection; combined odds + potential return + profit rows hidden for same-game groups and replaced with an amber "Final odds set by Betway's Same Game Parlay quote" note. Non-same-game groups unchanged. "Incomplete odds" note no longer fires for same-game groups.
- Tests: 8-scenario pytest suite (`test_iter294_same_game_and_browserless_timeout.py`) + 5-scenario Node drawer-logic suite (`iter294_same_game_ui.mjs`). All 35 iter288–294 backend + iter293/294 frontend tests green.


## 2026-02 — Iter 293: Plus button on every match-dossier selection (SHIPPED)
- `AddToSlipButton` now rendered on every unsettled market card in MatchDetailsPage, LiveMatchPage and SchedulePage. Shared basket, shared dedup, shared toggle removal via `useBetSlip()`. One critical dedup bug (SchedulePage used UUID instead of fixture_id) caught + fixed during testing-agent round. 6/6 Node parity tests + 34/34 iter288–292 backend regression + full testing-agent verification PASS (`iteration_71.json`).

## 2026-02 — Iter 292: 15-leg Bet Slip + stale-slip reaper (SHIPPED)
- Max slip length raised to 30. Server timeout formula bumped to `90 + leg_count*30` (≥ 540s for 15 legs). UI poll deadline bumped to 15 min. New reaper flips bets stuck in `pending`/`running` for > 20 min to `status=uncertain / stage=orphaned_runner` so the UI can stop spinning. All-or-nothing + duplicate-protection + autopilot-parity invariants preserved. 6/6 new tests + 130/130 iter275–292 regression green.

## 2026-02 — Iter 291: Bet Slip finishing touches (SHIPPED)
- Uncertain submissions block resubmission until explicitly dismissed (hydrates `hasUncertain` from pending). `pollSubmission` + resume effect never GET a null bet_id. Failed-leg reasons (422 `failed_legs[]`) persist to localStorage and survive refresh. `/betway/eligibility` uses the same `verdict` path autopilot's parlay filter calls (parity test green). 4/4 new pytest + 124/124 iter275–291 regression green.

## 2026-02 — Iter 290: Mixed-slip tracking + retry invariants (SHIPPED)
- Pre-generated submission_ids persisted BEFORE every POST (`nd::betslip::subids::<uid>` map). Promise.allSettled lets one group fail without aborting the other. Failed groups retained + visible after refresh via hydration effect. Retries reuse the original submission_id; server dedupes via iter-288 unique index. 6/6 new pytest + 120/120 iter275–290 regression + testing_agent round 2 PASS (retest:False, issues:0).

## 2026-02 — Iter 289: Bet Slip eligibility matches autopilot (SHIPPED)
- New 5-state eligibility (selection_verified / match_listed / league_supported / unavailable / unknown) reusing autopilot's `verdict`. Pre-placement server gate rejects `unavailable` legs with 422 + `failed_legs` (never silently dropped). Stale cache → explicit `unknown`. `is_match_available==False` no longer blocks (autopilot parity). 11/11 new tests + 114/114 iter275–289 regression green.

## 2026-02 — Iter 288: Bet Slip hardening (SHIPPED)
- 7-area overhaul: queue-aware 2-phase timeout, localStorage recovery (picks + pending submissions), server-enforced idempotency (unique (user_id, submission_id) partial index + SHA-256 payload hash + 409 on content mismatch), per-group partial-failure handling, require_all_legs by default, per-group totals + mobile-safe checkout, shutdown-safe tracked workers (restart time dropped from 31.4s to 2.3s). 7/7 new tests + 103/103 iter275–288 regression green. Verified via testing_agent across two rounds.

## 2026-02 — Iter 287: Source-aware retry cutoff (SHIPPED)
- X5 + T20 schedulers now compute the retry cutoff from the pick source selected by `cfg.pick_from`. Live-schedule users get the cutoff from the live builder; saved-list users unchanged. Errors degrade to empty picks (no crash). 9/9 new tests + 87/87 iter275–286 regressions green.

## 2026-02 — Iter 286: T20 scheduler registered at startup (SHIPPED)
- `t20_rollover_scheduler.start_scheduler(app, db)` now wired into `server.py` right after X5. Honours `DISABLE_T20_ROLLOVER_SCHEDULER=1` emergency shut-off. Logs enabled-user count on startup (visibility, no mutation). Backend restart confirmed healthy. 5/5 new tests + 82/82 iter275–285 regressions green.

## 2026-02 — Iter 285: T20 settlement in its own collections (SHIPPED)
- NEW `backend/t20_rollover_settler.py::settle_t20_days` mirrors X5 settler logic, scoped to `t20_rollover_*`. Wired into `t20_rollover_scheduler._loop` before each placement tick. Cycle-isolated per iter 284 (late results from ended cycles can't disturb newer active cycles). Idempotent via `state=="placed"` gate. 7/7 new tests + 75/75 iter275–284 regressions green.

## 2026-02 — Iter 284: Protect newer X5 cycles from late settlement (SHIPPED)
- `x5_rollover_settler.settle_x5_days`: config writes now cycle-scoped — a late result from an ENDED cycle can no longer overwrite a newer active cycle's `current_stake` or disable it. Cycle status flips to `ended/leg_lost` only on still-active cycles; already-ended cycles keep their original `ended_reason`. 5/5 new tests in `tests/test_iter284_cycle_isolation_settlement.py` + all 70 iter275–283 regressions green.

## Original Problem Statement
NDAKUBET aggregates football data from multiple sources and internal models,
normalises confidence scores (0-100), and surfaces "easy-to-predict" matches with


## 2026-02 — Current status: Betway Leagues admin Edit feature COMPLETE
- Backend: `POST /api/betway-leagues/update` (routes/betway_leagues_routes.py) with `LeagueUpdateIn(id, betway_name, country, is_international, app_aliases)`; calls `bsl.update_league()` which $sets the fields and checks canonical-collision (raises 404/400 mapped correctly). `/list` now exposes `id` (ObjectId → str).
- Frontend: `BetwayLeaguesPage.js` renders a Pencil icon next to the Trash icon on every row; clicking opens a Shadcn Dialog pre-filled with name/country/aliases/intl; Save POSTs `/update`, shows toast, closes dialog, reloads list. Validation guards (empty name / empty country when not intl).
- Testing: iteration_65.json — 10/10 frontend scenarios PASS (open, pre-fill, cancel, name-validation, country-validation, country-edit persist, alias-persist, intl toggle, globe icon on intl, no backend call on validation fail). No seed data touched.
- Low-priority a11y note (not shipped, user said stop after verify): add `DialogDescription` to silence Radix warning. Open security note: whitelist mutations are gated by get_current_user only, not is_admin — admin-gate recommended.

## 2026-02 — Current status: Canadian Calendar response verified + RSC flight-stream extractor COMPLETE (see CHANGELOG)
- Live response verified Canadian via Browserless CDP + proxy (`CF-Ray=*-YUL`=Montreal, `goto_status=200`, `/en-ca/` preserved in final_url). Authoritative event data NOT in legacy `/api/sports/content/getUpcoming` XHR on en-ca — it is embedded in a Next.js RSC flight stream at `/g/en-ca/sports/cat/soccer/calendar/matches` (`text/x-component`). New `extract_group_name_schema_events_from_flight` brace-balances every full-schema event out of the stream; `capture_calendar_feed.on_response` now listens for that path and feeds results into existing `raw_v2_events` so adapter + whitelist + card-builder are unchanged. Calendar membership preserved on both response variants. 6/6 new tests green in `tests/test_calendar_ca_fixture_integration.py`; 113 pre-existing calendar tests + 20 autopilot tests still green. Sanitized fixture (232KB, no PII) at `tests/fixtures/calendar_ca_matches_rsc_sanitized.json`. Esports (`eSoccer`) excluded; unresolved countries kept explicit.


## 2026-02 — Current status: Autopilot eligibility reporting split COMPLETE (see CHANGELOG)
- `routes/autopilot_routes.py`: whitelist before/after/removed counts now derived from `ranked_after_blacklist` → `kept`; blacklist Stage 1 drops reported separately as `blacklist_removed_count`. Invariant `betway_filter_removed_count == len(betway_filter_removed_items) == sum(betway_filter_removed.values())` now holds whenever Stage 2 ran. 3/3 new tests green in `tests/test_autopilot_eligibility_reporting_split.py` (both-drops + whitelist-only + blacklist-only), 47 adjacent autopilot/betway tests still green. Placement boundary stubbed; no bets placed.

## 2026-02 — Current status: Calendar feed authoritative ID + fallback identity dedup COMPLETE (see CHANGELOG)
- `capture_calendar_feed` now preserves authoritative Betway event IDs across legacy, DOM and v2 capture. Merges repeated observations of the same ID; retains distinct IDs. Day-only team-name dedup and Python-`hash` IDs removed. Where no authoritative ID exists, a separate `fallback_identity` tuple (country_key, league_key, home_key, away_key, kickoff_utc_iso with FULL UTC timestamp) keeps rows distinct; unresolved ambiguity (missing teams / unparseable kickoff) preserved as-is. 11/11 new tests green in `tests/test_calendar_feed_authoritative_id_dedup.py`; 102/102 pre-existing calendar tests green. Esports exclusion verified across all three sources.

## 2026-02 — Current status: Autopilot diagnose ↔ live tick eligibility parity COMPLETE (see CHANGELOG)
- Issue 10 (`POST /api/autopilot/parlay-diagnose` must honor `only_betway_eligible_leagues` identically to `_run_parlay_tick`; limits + dedup must share one helper so the two paths can never drift) — SHIPPED. New shared helper `_apply_eligibility_filters(db, cfg, ranked)` in `backend/routes/autopilot_routes.py`; 8/8 parity tests green (`test_autopilot_eligibility_parity.py`); full autopilot-route suite 81/81 green. No bets placed.

## 2026-02 — Current status: Calendar feed window + DOM supplement + Canadian source verification COMPLETE (see CHANGELOG)
- Issue 9 (`betway_calendar_feed.py` must pass real window bounds to the v2 adapter, reject past/invalid/out-of-window events, SUPPLEMENT the legacy stitch with DOM harvest instead of only running it when XHR returned zero, and surface Canadian response-source verification) — SHIPPED. 102/102 calendar tests green. Unverified axes (content-language, final_url locale slug, CAD/American odds) are now stamped on `stats["response_source"]["unverified"]` for live-pod auditing.

## 2026-02 — Current status: recover_from_backup exact-state restore COMPLETE (see CHANGELOG)
- Issue 8 (recover_from_backup must not leave a canonical duplicate; must preserve `_id`s and verify write results) — SHIPPED. 10/10 apply-safety tests green; 2 new regression tests pin the rename-no-duplicate and merge-exact-restore invariants.

## 2026-02 — Current status: Explicit-country fallback fix COMPLETE (see CHANGELOG)
- Issue 7 (Explicit country must never fall back to a different country's name-only cache) — SHIPPED. 11/11 scoped-identity tests green including 5 new Nigeria vs England cross-country tests.

## 2026-02 — 10-invariant integration-coverage audit COMPLETE (see CHANGELOG)
- Issue 1 (shared identity adapter wiring) — DONE.
- Issue 2 (Calendar DOM scrolling + pagination + response-task
  drainage) — SHIPPED and tested (15 completeness + 13 adapter regression).
- Issue 3 (Coverage decisions scoped by `(country, league)` with
  explicit `is_coverage_proven`) — SHIPPED (17 tests green).
- Issue 4 (Unified migration planner for Betway league-identity
  reconcile) — SHIPPED.
- Issue 5 (Hardened apply phase: stale-plan detection, write-result
  checks, safe-delete gating, disable-flag/provenance preservation,
  canonical-collision check, status=ok/incomplete/failed, plan-file
  sha256 gating, `recover_from_backup`, cache-reload warning) —
  SHIPPED. Production `--apply` deliberately NOT run (user directive).
- Issue 6 (10 invariants — scoping / metadata-guess rejection / rejection
  criteria / migration safety — integration coverage) — SHIPPED.
  205/205 tests green (affected + neighbouring Betway). Mapping table
  in CHANGELOG top entry. No new test files added — anti-duplication
  rule, existing suites already drive production functions.

### Backlog priority (next pickup)
- P1: Walk-forward backtesting harness for veto/hardening confidence.
- P1: SSE for live fixtures (1s push, replace 20s poll).
- P1: Phase C2 — portfolio-aware parlay construction.
- P2: Timezone display (America/Toronto vs UTC) — BLOCKED on user
  architectural decision.
- P2: Hot-reload race condition in `autopilot_engine.py` (`re`
  NameError during WatchFiles partial reloads).
- P2: Investigate empty corners/cards/referee returns in lower-league
  historical ingest (API-Sports coverage).
- P3: Inject dummy `FERNET_KEY` / `MONGO_URL` in `conftest.py` so the
  full pytest suite runs locally without env plumbing.


risk levels and downloadable outputs (CSV / XLSX / JSON / PDF).

## Architecture
- **Frontend**: React 19, Tailwind, Shadcn UI
- **Backend**: FastAPI + Motor (async MongoDB)
- **DB**: MongoDB
- **Data sources**:
  - API-Sports / API-Football (primary) — fixtures, team stats, h2h, standings, live stats, league baselines
  - SofaScore (fallback)
  - Forebet (warm-on-demand scraper)
  - Internal: ELO + Bivariate Poisson, Deep Analyzer, Enhanced Engine (MRE/GTE/PPE)
- **Consensus engine** (`multi_source_consensus.py`): weighted-average across sources

## Core Modules
- `server.py` — FastAPI app + endpoints (~2.5k lines, partial split started)
- `routes/accuracy_routes.py` — accuracy router
- `now_playing.py` — live in-play matches with LMI (60s cache, timezone-safe)
- `halftime_lmi.py`, `compile_jobs.py`, `market_baselines.py`
- `multi_source_consensus.py`, `forebet_scraper.py`, `extended_markets.py`
- `accuracy_tracker.py`, `daily_compiler.py`, `data_cache_manager.py`, `match_analyzer.py`, `exports.py`

## Iter 90c (Feb 2026) — Betway URL correctness + dynamic league discovery

Three bugs stopped the autopilot from reaching real Betway matches
(user-visible as "None of your 1 pick(s) are listed on Betway" even
when the match IS on Betway):

### Bugs fixed
1. **Double `/sports/` prefix** — some users had
   `betway_accounts.betway_url = "https://betway.com/g/en-ca/sports"`
   from an older signup form. League paths all start with
   `/sports/grp/...` so concatenation produced
   `/g/en-ca/sports/sports/grp/...` → 404. Normalise target_url by
   stripping trailing `/sports` in `_run()`. Also migrated existing
   accounts via one-shot Mongo update.
2. **Wrong slug via loose substring match** — `_league_url_path(
   "Copa do Brasil U20")` was returning `/copa-do-brasil` (senior cup)
   because the substring check matched the shorter key first. Fixed:
   substring matching now returns the LONGEST matching key, so U20 /
   Women / Reserve variants win over senior keys.
3. **Hard-coded senior-only slugs** — added the user-verified
   Brazilian U20 / Women / Paulista / Paraibano / Regional Cup slugs
   to `_COUNTRY_LEAGUE_URL_MAP["brazil"]`.

### New plumbing
- `DYNAMIC_LEAGUE_URL_MAP` in-memory in `betway_automation.py` — the
  catalog crawler publishes discovered `{league_name: path}` entries
  on every refresh, consulted by `_league_url_path` after the hard-
  coded map. Enables newly-listed Betway leagues to work with no
  code change.
- `_discover_betway_leagues` now scrolls 30× and clicks every country
  accordion to expand lazy-loaded leagues; publishes results into
  `DYNAMIC_LEAGUE_URL_MAP`.
- Autopilot scheduler now reaps stale `placing` bets (>5 min)
  whose Playwright worker died, releasing the dedup slot for retry.
- `/api/autopilot/blacklist`, `/blacklist/clear`, `/blacklist/backfill`
  admin endpoints. Blacklist criterion tightened: only records
  failures with `stage=league_404` or body="Could not find requested
  resource". Transient `no_selections` no longer blacklists (was a
  false-positive after proxy session drops).

### Validation
- `_league_url_path` unit checks: U20 → `/copa-do-brasil-u20`,
  senior → `/copa-do-brasil`, Serie A disambiguated by country, etc.
- Live Playwright run confirms Botafogo U20 vs Palmeiras U20 now
  resolves to the correct URL and loads the real match page (no
  more 404).

## Iter 90 (Feb 2026) — Phase G Parlay + Sticky Proxy + Live Autopilot + P&L Chart

Four shipped at once:

### Phase G — Multi-leg Parlay Engine
- `backend/parlay_engine.py` — pure `evaluate_parlay()` per-leg + whole-slip gates:
  min/max legs, combined-odds band, min slip confidence (product of leg probs),
  stake cap, daily-slip loss stop, duplicate-slip guard, same-fixture leg block.
- `backend/routes/auto_parlay_routes.py` — JWT-protected
  `GET/POST /auto-parlay/config`, `/auto-parlay/config/enable`,
  `/auto-parlay/preview`, `/auto-parlay/single`, `/auto-parlay/positions*`,
  `/auto-parlay/positions/{id}/settle`. Reuses `run_betway_parlay` worker.
- Slip storage: new `auto_parlay_slips` collection, mirrors Phase F ticket schema.
- Tests: `tests/test_iter90_parlay_engine.py` — 24 passing.

### Sticky-Session Proxy (Iter 90)
- `BETWAY_PROXY_STICKY_USERNAME_TEMPLATE` env var (e.g. `{user}-session-{sid}`
  or `{user}-sessid-{sid}`). On each `_launch()` injects a fresh 8-char hex
  session id so every navigation egresses from the SAME residential IP.
  Fixes mid-flow cookie invalidation when the proxy rotates IPs.
- Degrades gracefully to raw username when the env var is unset.
- Launch log now prints `sticky=yes|no`.

### Live-Match Autopilot
- `AutopilotConfig` gained `include_live_fixtures`, `live_min_minute`,
  `live_max_minute`. When ON, `run_tick` additionally fetches
  `now_playing.get_now_playing()` and passes live fixture IDs to
  `rank_candidates`. Candidates in that set get `is_live=True`, bypass the
  kickoff-ahead gate, and receive a +1.5 ranking bump.
- Frontend AutopilotPage adds a toggle "Scan live fixtures too (in-play)".

### Daily P&L Chart
- `GET /api/autopilot/pnl-hourly` returns 24 UTC-hour buckets with
  `placed / settled_won/lost/void / staked / returned / pnl / cum_pnl`.
- Frontend AutopilotPage renders a cumulative-P&L SVG sparkline (green or
  rose area fill based on sign) + a compact hourly breakdown table. KPIs:
  realised P&L, staked, final cum.

## Iter 89 (Feb 2026) — Daily Autopilot (scheduled, Kelly-sized multi-bet)

Spawns a background scheduler loop that ticks every eligible user's config
every `scan_interval_minutes` (default 15). On each tick:
  1. Fetches today's /api/schedule/day
  2. Ranks picks: Betway-eligible league ∩ confidence ≥ min_confidence (default 70)
     ∩ allowed_markets ∩ risk ≤ Medium ∩ kickoff within [+15 min, +20h]
  3. Fractional-Kelly stake sizing: f* × bankroll × kelly_fraction (default 10% Kelly)
     clamped to [min_stake, max_stake]
  4. Dedup against today's non-rejected auto_bet_tickets
  5. Enqueues through the Phase F pipeline (reuses `_place_worker`)
  6. Stops cleanly when `daily_loss_stop`, `daily_profit_target`,
     `max_bets_per_day`, or the master switch flips off

- **New backend modules**:
  - `backend/autopilot_engine.py` — pure logic (Kelly, candidate ranking,
    stop-conditions). 30 pytest cases, all green.
  - `backend/autopilot_scheduler.py` — 30s-polled asyncio loop. Spawned
    at startup via `start_scheduler(app, db)` in `server.py`.
  - `backend/routes/autopilot_routes.py` — JWT-protected endpoints:
    `GET/POST /autopilot/config`, `POST /autopilot/config/enable`,
    `GET /autopilot/candidates`, `GET /autopilot/status`,
    `GET /autopilot/bets`, `POST /autopilot/tick`.
- **New frontend**: `/autopilot` page under the account menu — master
  switch, KPIs (queued / placed / P&L / loss stop progress / settled),
  editable config card, ranked candidate preview, today's bets table.
- **Tests**: `backend/tests/test_iter89_autopilot_engine.py` (30 passing).
- **Betway URL hardening (critical fix)**: 111 hardcoded `"/grp/soccer/..."`
  paths in `betway_automation.py` + `betway_availability.py` migrated to
  Betway's current `"/sports/grp/soccer/..."` schema (every placement
  was hitting 404 before). Added 5× hydration retry on `is_logged_in`
  probe so SPA widgets have time to render before falling back to
  fresh login.

## Iter 88 (Feb 2026) — Autonomous Betting · Phase F (single-bet live execution)

- **New backend module**: `backend/auto_bet_engine.py` — pure risk + state
  machine (DRAFT → VALIDATED → QUEUED → PLACING → PLACED → SETTLED;
  REJECTED/FAILED side paths). Guardrails: stake cap, daily loss stop,
  min/max odds, max open positions, Quantum/event-match confidence floors,
  canonical market whitelist, duplicate guard.
- **New routes**: `/api/auto-bet/*` (config · preview · single · positions ·
  ledger · settle), JWT-protected, reuse existing `run_betway_parlay` via
  single-leg N=1 path, with a residential-proxy configured in env.
- **Dry-run safety**: first N bets (default 3) auto-use Betway `booking_code`
  action — slip is built, screenshot captured, no money placed. Flips to
  live after N real placements.
- **Frontend**: `/auto-bet` page under the user avatar menu — master switch
  (ARMED/SAFE), editable guardrails, ledger KPIs, per-bet timeline w/
  manual Won/Lost/Void settlement.
- **Tests**: `backend/tests/test_iter88_auto_bet_engine.py` (24 passing);
  taxonomy regression still 66/66 — total 90 green.


## Iter 64 (Feb 2026) — Top 20 Elite: dynamic scoring, always exactly 20

- **Contract change**: the selector now ALWAYS returns 20 picks when 20+
  Betway-eligible markets exist. Iter 63 returned 1-3 picks on real days
  because of hard gates; Iter 64 uses a 6-stage progressive-relaxation
  ladder (A-preferred → B-strong → C-acceptable → D-fallback-1/2/3) that
  gracefully degrades quality until the pool is wide enough.
- **Composite scoring** per user spec §15: 30% historical market strength
  (edge above per-market baseline × shrunk accuracy) / 15% sample reliability
  (log-saturating) / 15% recent (weighted recent-30/20/10) / 20% current
  confidence / 10% match support / 5% risk / 5% consistency. Penalty points
  subtract for recent slumps, thin samples, Medium-risk flag.
- **Per-market baselines** so a 92% Home Win pick is compared to Home Win
  market average, not to HT BTTS. Surfaces real edges instead of markets
  with naturally high baselines.
- **Tier bands** now A / B / C / D from composite score (78 / 70 / 62).
- **Diversification** kept at 1 pick per fixture with graceful 2-per-fixture
  fallback when the pool is short.
- **Live proof**: Sep 1/2/3 all return 20 picks with clean tier distributions.
- **Tests**: 11/11 green in `tests/test_iter63_top20_elite.py`.


## Iter 63 (Feb 2026) — Top 20 Elite (new) Schedule sub-view

- **`backend/top20_elite.py`** (NEW) — historical-market-driven selector.
  Aggregates ~16k `prediction_results` outcomes into `(league_id ×
  market_type × prediction)` profiles with 30-min in-memory cache.
  Applies the 16-rule spec: hard confidence gate (≥82), risk gate (no
  High), 3-tier classification (ELITE ≥92%+n≥20+conf≥88+Low /
  VERY_STRONG ≥88%+n≥20+conf≥85+not-High / STRONG ≥85%+n≥30+conf≥85+Low),
  statistical shrinkage (prior=0.60, k=15), recency downgrades from a
  DESC-ordered recent-20 / recent-10 window, contradiction detection,
  1-pick-per-fixture diversification, composite 0-100 quality score.
  Willingly returns fewer than 20 picks — never pads.
- **`backend/schedule_routes.py`** — new
  `GET /api/schedule/top20-elite?date=YYYY-MM-DD&engine=…` endpoint.
- **`frontend/src/components/ScheduleSubViews.js`** — new
  `<Top20EliteList>` component (tier badges, historical %, n, recent-20/10 %,
  quality score, contradiction line, friendly empty state).
- **`frontend/src/pages/SchedulePage.js`** — amber-highlighted
  **"Top 20 Elite (new)"** sub-tab between "Top 20 Picks" and "x5 Odds".
- **Tests** — `tests/test_iter63_top20_elite.py`, 10/10 pytest green.

Verified live: Sep 1 returns 1 elite pick, Sep 2 returns 3 (2 VERY_STRONG +
1 STRONG) — proving the "quality over quantity" contract holds.


## Iter 61 (Feb 2026) — Journalist-style Expert Analysis + multi-language

- **`backend/expert_narrative.py`** (NEW) — deterministic ~300-400 word Markdown
  narrative builder in senior-analyst voice. 7 sections (Match Snapshot, Form &
  Momentum, Home vs Away, Head-to-Head, Tactical Read, Key Factors, Verdict) +
  a "Where the Signals Disagree" section when form and H2H contradict the model
  pick. Forbidden-phrase guard rejects "as an AI", "it is worth noting", etc.
- **`backend/expert_translation.py`** (NEW) — Claude Sonnet 4.5 (Emergent LLM
  key + `emergentintegrations`) translates the canonical English narrative into
  FR / ES / LN. Preserves Markdown structure and every numeric value.
  Mongo-cached in `db.expert_commentary_translations` keyed by
  `sha256(text) + lang`. Warm-cache reads ~1.5 s.
- **`backend/match_analyzer.py`** — `_generate_expert_commentary` delegates to
  the new module. `generate_comprehensive_analysis` computes the hardening veto
  BEFORE the narrative so dampening can be surfaced in prose.
- **`backend/server.py::/api/predictions/{id}/analysis`** — new `?lang=` query
  param (also honours Accept-Language); response now carries
  `expert_commentary_lang`.
- **Frontend** — `react-markdown` renders the narrative in
  `MatchAnalysisModal.js`. New `lib/analysisLangInterceptor.js` appends the
  active i18next language to every analysis call automatically.
- **Tests** — `tests/test_iter61_journalist_commentary.py`, 7/7 pytest green.

Verified live: Wallsend vs Newcastle Croatia narrative in English, then same
fixture translated to Spanish/French with structure and numbers preserved.


## Iter 268 (Feb 2026) — Miss Analyzer / Self-Learning Feedback Loop

Every graded miss (from `gold_daily_picks.*_picks`) is now put under a
microscope, diagnosed, and fed back into the engine.

- **`backend/miss_analyzer.py`** — new module.
  - Pulls last-30 form for both teams, last-10 H2H, in-game events
    (red cards, penalties, own goals, early bursts), 3-season league
    density (`fixtures_3y`, `market_settled`, `seasons_covered`), and
    cached sub-model probabilities from `db.predictions`.
  - Classifies each miss into root-cause tags: `low_sample_league`,
    `early_red_card`, `penalty_impact`, `own_goal_shock`,
    `early_goal_burst`, `coin_flip_variance`, `h2h_conflict`,
    `form_conflict`, `h2h_btts_conflict`, `upset_*_favored_lost`,
    `referee_candidate`, `model_disagreement`.
  - Verdict: `predictable_missed` / `unexpected_shock` /
    `coin_flip_variance` / `outlier_upset` / `low_sample_learn`.
  - Persists a full dossier per miss (with plain-English narrative) at
    `db.miss_learning_store`, keyed by pick_signature =
    `{fixture_id}::{market_type}::{prediction}`.
  - Rolls up per (league, market) into `db.miss_rollups` and applies
    autonomous corrections into `db.league_pitfalls`:
    - `predictable_missed` dominant → boost form/H2H weight
    - `low_sample_league` dominant → flag needs_backfill=True
    - `referee_candidate` on Corners/Cards → boost Layer 9 weight
  - Every applied correction appended to `db.miss_learnings_applied`
    for admin audit.
- **Cron `gold-miss-analyzer@04:30 UTC`** — nightly re-scan of last
  365 days of misses; caps at 500 dossiers per run (idempotent).
- **API endpoints (all Gold-tier gated)**:
  - `GET  /api/gold/miss-analyzer/list?days=&limit=&verdict=&league_id=&market_type=`
  - `GET  /api/gold/miss-analyzer/dossier/{pick_signature}`
  - `GET  /api/gold/miss-analyzer/rollups`
  - `GET  /api/gold/miss-analyzer/learnings`
  - `GET  /api/gold/miss-analyzer/pitfalls`
  - `POST /api/gold/miss-analyzer/run` — admin manual trigger
  - `GET  /api/gold/miss-analyzer/export/{pick_signature}` — JSON dossier download
- **UI**: `MissAnalyzerPanel.js` mounted at the bottom of `/gold`.
  Recent misses list with verdict badges (In-game shock, Predictable ·
  missed, Coin-flip variance, Outlier upset, Low sample · learning),
  expandable rows with form + H2H + density + events cards, Root-Cause
  Rollup side card with sorted bars, Applied learnings & Pitfalls
  card, filters (window, verdict), and per-miss JSON export button.
- **Tests**: `backend/tests/test_miss_analyzer_iter268.py` (3 passing).
- **Data policy**: study window now enforced as current + 2 previous
  seasons (`SEASONS_TO_STUDY=3`) — thin recent samples no longer
  dominate the diagnosis. Auto-learning always considers 3 seasons of
  fixture history.

Verified live: 25 dossiers built end-to-end from real graded misses.
Top root causes surfaced: low_sample_league (25), low_sample_learn
(17), unexpected_shock (8), penalty_impact (6), coin_flip_variance (6),
upset_home_favored_lost (3), early_red_card (2).


## Iter 263 (Feb 2026) — GOLD Schedule uses the GOLD engine strictly

- **`full_market_predictor.flatten_gold_to_schedule_markets(pred)`** — converts the 20-market GOLD prediction into the `List[MarketDTO]` shape the SchedulePage renders. Emits 12+ markets per fixture: 1X2, Double Chance, DNB, BTTS, HT Result, HT BTTS, HT O/U 0.5, HT O/U 1.5, O/U 1.5, O/U 2.5, O/U 3.5, Correct Score, Clean Sheet (when strong).
- **`schedule_routes.get_day_schedule(db, date_iso, engine="standard")`** — new `engine` arg. When `engine="gold"`, `_override_with_gold_markets(db, enriched)` runs `predict_all_markets` for every fixture in the day in parallel (semaphore 12) and swaps in the GOLD ensemble output. Results are cached per fixture in `gold_schedule_market_cache` with a 6-hour TTL — first request builds cache in ~4 s for 113 fixtures, subsequent requests are instant.
- **`GET /api/schedule/day?date=&engine=gold`** — new query param wired end-to-end.
- **Frontend `SchedulePage`** — new `engine` prop plumbs through into the axios calls (initial fetch + SSE polling fallback). `GoldSchedulePanel` now mounts `<SchedulePage embedded engine="gold" />`.
- **Verified live**: same schedule UX (day-strip, filters, per-league accordion) but every fixture now carries the GOLD ensemble picks (e.g. Monaro Panthers vs Queanbeyan City → Double Chance 81.2%, 12 market predictions).

## Iter 262 (Feb 2026) — Diversity across slates + bigger data samples + GOLD Schedule

### Diversity across the 5 slates
- Two-phase greedy assignment: (1) sort all candidates by confidence, assign each fixture to its strongest slate first (strict uniqueness; ≥ 90 % conf allowed to overlap), (2) backfill any slate below 30. Today: **93 unique fixtures / 150 slots**, pairwise overlap down ~70 %.

### Bigger data samples
- `_team_form(last=20)`, `_league_avg_goals(min_samples=30)`.
- New `sync_league_history(db, api_key, league_id, seasons)` + admin endpoint `POST /api/gold/admin/backfill/league-history` to backfill 1-2 prior seasons per league.

### GOLD Schedule
- New endpoint `GET /api/gold/schedule?start_offset=0&end_offset=7` — 7-day fixture window with ensemble's top-3 markets per fixture.
- New `GoldSchedulePanel.js` — 3D/7D/14D toggle, filter, per-day accordion, click-through to Dossier. 1,385 fixtures rendered live.

## Iter 260 (Feb 2026) — Cancelled/Postponed outcomes + calendar picker + history forever

- **Backend `gold_daily_picks.py`**:
  - `_grade_pick` now returns 5 outcomes instead of 4: `hit / miss / void / **cancelled** / **postponed** / pending`.
    - `CANC` / `ABD` / `WO` → `cancelled`.
    - `PST` / `SUSP` → `postponed`.
    - Games stuck in `NS` / `TBD` more than 6 h past kickoff → `postponed` (API-Sports has effectively given up tracking; no user-visible PENDING that never resolves).
  - `_summarise` + `gold_accuracy_overview` now split cancelled / postponed as their own columns.
  - New `ensure_history_forever(db)` boot hook drops any TTL index / `expires_at` field on the `gold_daily_picks` collection so all history is permanent.
- **Backend `gold_routes.py`** — opportunistic settle now uses `refresh_statuses_for_date(db, api_key, target_date, insert_missing=(past))` so past-date pending fixtures pick up FT / CANC / PST transitions immediately on read.
- **Frontend `GoldDailyPicksPanel.js`**:
  - `OutcomeBadge` extended with `CANCELLED` (rose) + `POSTPONED` (orange) states with distinct icons (Ban / CalendarClock).
  - `DateSelector` now includes a native `<input type="date">` calendar alongside the -2d/Yesterday/Today/Tomorrow buttons so any past day can be picked with a single tap.
- **Verified live** — yesterday's slate re-settle produced 0 pending, 1 cancelled, 4-7 postponed per category; hit-rates unchanged. Every rendered pick now shows a definitive outcome.

## Iter 259 (Feb 2026) — BTTS + Halftime BTTS slates added

- **`full_market_predictor.py`** — added `half_time_btts: {yes, no}` derived from the HT Dixon-Coles grid.
- **`gold_daily_picks.py`** — two new extractors (`_extract_btts_pick`, `_extract_ht_btts_pick`) plus two new slates: `btts_picks` (30 picks, min conf 55%) and `halftime_btts_picks` (30 picks, min conf 60%). Settle + accuracy overview updated to include both.
- **Frontend** — 2 new tabs on `GoldDailyPicksPanel.js` (BTTS + HT BTTS with Goal / Timer icons), summary strip expanded to 5 columns, `GoldAccuracyOverview.js` now shows 6 stat chips.
- **Verified live** — yesterday's slate: BTTS 95.7% (22h/1m over 23 graded), HT BTTS 90.5% (19h/2m over 21 graded).
- **Tests**: 16/16 pass in `test_gold_daily_picks_iter258.py` (5 new: BTTS Yes/No selection, HT BTTS prefix, BTTS grader hit/miss, HT BTTS grader hit/miss).

## Iter 258 Status Snapshot (Feb 2026) — GOLD Daily Picks + Accuracy Overview

### ✅ NEW — 30-picks-a-day slate + hit tracker + intelligence-wide accuracy
- **Backend `gold_daily_picks.py`** — compiles three daily slates (each capped at 30):
  1. **Picks of the Day** — top-30 highest-confidence 1X2 (auto-upgrades to DNB when the pick is a low-confidence draw).
  2. **Halftime Picks** — top-30 HT market picks (HT Result / HT O/U 0.5 / HT O/U 1.5). Skips low-value HT draws.
  3. **Double Chance Picks** — top-30 safest 1X / 12 / X2.
- Uses `predict_all_markets` from `full_market_predictor.py` behind the scenes so every slate inherits the full 20-layer + ensemble math. Runs 12-wide `asyncio.Semaphore` so 280 fixtures score in ~3s.
- **Settlement**: reuses `accuracy_tracker._evaluate_prediction` so grading is byte-for-byte identical to the platform's canonical settler. Stamps `hit` / `miss` / `void` / `pending` per pick + final scores.
- **`gold_accuracy_overview`** — rolling N-day GOLD-only accuracy aggregate: global, by category, by league, by market, by day.
- **Endpoints** (all `_gold_guard`):
  - `GET /api/gold/daily-picks?date=` — auto-compiles on first miss.
  - `POST /api/gold/daily-picks/compile?date=`
  - `POST /api/gold/daily-picks/settle?date=`
  - `GET /api/gold/accuracy/overview?days=`
- **Cron**:
  - `gold-daily-picks-compile@07:05 UTC` — compiles today + tomorrow.
  - `gold-daily-picks-settle@every-15min` — settles today + 2 prior days.
- **Frontend**:
  - New `GoldDailyPicksPanel.js` — 3-tab UI (Picks / HT / DC) with HIT/MISS/VOID/PENDING badges, per-pick confidence, kickoff time, actual score once settled, date picker (-2d / Yesterday / Today / Tomorrow), Recompile + Settle admin buttons.
  - New `GoldAccuracyOverview.js` — 5 giant stat chips + 3 sub-tabs (By League / By Market / Daily Trend) with color-graded hit-rates. Rolling window selector: 7 / 14 / 30 / 60 / 90 days.
  - Wired into `GoldMembershipPage.js` above the Match Dossier + below.
- **Tests**: `tests/test_gold_daily_picks_iter258.py` — 11/11 pass (extractors, grader, void handling, DC/HT branches, summariser).

### Verified live (preview, 2026-07-06)
- Compiled yesterday's slate: 281 fixtures scanned → 30/30/30 picks, all 3 categories at avg conf 80-95%.
- After settle: **95.7% overall hit rate** (66 hits / 3 misses / 2 voids over 90 picks yesterday).
  - Picks of the Day: 21/22 (95.5%)
  - Halftime: 20/22 (90.9%)
  - Double Chance: 25/25 (100%)
- Frontend renders all 3 tabs, HIT badges with actual scores, rolling accuracy tracker with By-League and By-Market breakdowns.

---

## Iter 230 Status Snapshot (Feb 2026)
- ✅ **Iter 230 — Betway `storageState` session persistence (CODE PATHS VERIFIED)**: New `backend/betway_session.py` Fernet-encrypts per-user Playwright `storage_state` (cookies + localStorage) at `/app/backend/.cache/betway/<sha256>.enc`. `_run()` loads saved state pre-launch, probes `is_logged_in()` post-navigate, skips the entire login flow when reusable, and persists fresh cookies after a successful login. 18/18 tests green covering all three paths (reuse / fresh / stale-clear). Live placement validation deferred (account cooling down from Iter 224-227 rate-limits).
- ✅ **Iter 229 — Bet Coach scraper repaired**: New per-card `[data-testid="my-bets-item-XXXX-XXXX-XXXX-XXXX"]` traversal; sync returns 2 active slips correctly.
- ✅ **Iter 228 — Bet Coach isolation + Terminal 2.0 Settings**: `_launch_classic_desktop` pinned UA frozen; Settings link added to TerminalChrome right cluster.
- ✅ **Iter 220 / 222-227 — Module 1 Betway Auto-Placement (LIVE VERIFIED)**: $20 wagered across multiple real-money parlays on Betway CA. WC + non-WC fixtures both placed end-to-end via mobile UA + `/sports/` URL + Montreal proxy. Remaining issue: DC/HT market-targeting blocked by Betway rate-limits (Iter 230 storageState should unblock).
- ✅ **Module 2 — Progressive Daily Auto-Betting Strategy**: 100% complete (backend + cron + settler + Strategy panel UI + alias review widget).
- 🟡 **Next**: live $5 placement to validate Iter 230 in production AND verify the DC/HT market accordion targeting that was blocked by Iter 224-227 rate-limits.
- 🟡 **Deferred / P2**: CSV/XLSX/JSON/PDF prediction download formats (no login required). Expand external API integration to 5-7 distinct sources.

## Iter 220 Status Snapshot (Feb 2026)
- ✅ **Module 1 — Betway Auto-Placement (LIVE VERIFIED)**: $5 real-money parlay placed on Betway CA (Tunisia vs Japan, World Cup 2026 Group Stage). Bet ID logged in `betway_bets` collection, screenshot confirms "Bet successfully placed | Wager $5.00 | Returns $25.00". End-to-end Playwright stack now handles modern Betway SPA card navigation.
- ✅ **Module 2 — Progressive Daily Auto-Betting Strategy (backend)**: `progressive_strategy.py` engine + `routes/strategy_routes.py` API + 11 passing unit tests. Config / preview / execute / runs / review endpoints all live under `/api/strategy/*`.
- 🟡 **Next**: Module 2 frontend UI (config panel + execute buttons + history table + weekly ROI card). Daily cron tick to run `run_strategy_for_all_users(db)` at a fixed UTC slot. Settlement hook to backfill `verdict`/`payout` into strategy_runs for accurate ROI.
- 🟡 **Deferred / P2**: Confirmation popup for 70-89% Betway fuzzy match (already supported on backend via `/api/betway/aliases/pending`); weekly email digest of strategy review.


- `slip_market_priority.py` (Iter 111) — per-(league, market) accuracy lookup that ranks daily-slip candidate legs by historical hit rate of that market IN that league, not raw confidence.


## Frontend Components
- `pages/HomePage.js` — Hero → Stats → NowPlaying → WeekSelector → Predictions list
- `components/NowPlayingSection.js` — live LMI grid, polls every 60s
- `components/WeekSelector.js` — 7-day overview, selectable
- `components/H2HInsight.js` — head-to-head bar inside every match card
- `components/TrackRecordBadge.js` — rolling 30-day verified accuracy

## API Endpoints
| Method | Path | Description |
|---|---|---|
| GET | `/api/halftime-betslip/today?date=YYYY-MM-DD` | Daily 25 HT slate (auto-compiles on miss) (Iter 145x) |
| GET | `/api/halftime-betslip/week?days=7` | 7-day strip overview for the day-picker (Iter 145y) |
| GET | `/api/halftime-betslip/history?limit=30` | Settled HT slates for Track Record |
| POST | `/api/admin/halftime-betslip/regenerate?date=` | Admin: rebuild slate |
| POST | `/api/admin/halftime-betslip/settle?date=` | Admin: grade slate vs actual HT scores |
| POST | `/api/whatsapp/subscribe` `{phone: "+E.164"}` | Self-serve opt-in to daily-25 WhatsApp drop (Iter 145y) |
| POST | `/api/whatsapp/unsubscribe` `{phone: "+E.164"}` | Self-serve opt-out (Iter 145y) |
| GET | `/api/admin/whatsapp/subscribers` | Admin: active subscriber list (Iter 145y) |
| POST | `/api/admin/whatsapp/broadcast` | Admin: fire today's blast on demand (Iter 145y) |
| GET | `/api/matches/today`, `/api/matches/{id}` | Loaded matches |
| POST | `/api/fixtures/sync`, GET `/api/fixtures/status` | Fixture sync |
| GET | `/api/predictions/top15?day=` | 11 markets per match incl. 3 Enhanced • picks |
| POST | `/api/predictions/refresh` | Clear prediction cache |
| POST | `/api/predictions/compile` | Background compile |
| GET | `/api/predictions/compile/status?job_id=` | Poll job |
| GET | `/api/predictions/tiered?day=&tier=` | Pre-compiled tier |
| GET | `/api/halftime/{id}`, `/api/halftime-live/{id}` | Halftime + LMI |
| GET | `/api/live/now-playing` | Live in-play matches with LMI |
| GET | `/api/weekly/predictions?start_offset=&end_offset=` | 7-day window |
| GET | `/api/accuracy/track_record?days=30` | Public N-day track record |
| GET | `/api/accuracy/calibration/team?team=&market_type=&min_samples=&limit=` | Per-team calibration profile (Iter 42) |
| GET | `/api/big-leagues/predictions`, `/api/big-leagues/status` | Big-league filtered |
| GET | `/api/exports/predictions?fmt=&day=&tier=&big_leagues_only=` | CSV/XLSX/JSON/PDF |


### Iter 145bo — World Cup: Classic + Quantum side-by-side + Deep Analysis modal (Feb 2026) ✅

**User mandate:** "For World Cup why did you use Quantum only? You must
ALWAYS use Classic AND Quantum side-by-side. Give full markets
predictions so I can click and learn the analysis."

**Blocker resolved:** Previous agent attempted to lazy-generate 24
Classic predictions inline in `/api/world-cup/round/{stage}` → blocked
the request for >60s and timed out at the proxy with a JSONDecodeError.

**Backend (`world_cup_routes.py`):**
- Refactored `_resolve_predictions` — now returns cached predictions
  IMMEDIATELY (<1s) and spawns a fire-and-forget `asyncio.create_task`
  background worker to generate missing Classic/Quantum predictions.
  Module-level `_LAZY_INFLIGHT` set + `_LAZY_LOCK` prevent duplicate
  work across concurrent requests.
- Background worker calls `_generate_classic_for_fixture` (uses
  `generate_professional_prediction` → `pred.markets` — fixed prior
  agent's `pred.top_predictions` AttributeError) and
  `_generate_quantum_for_fixture`, sequentially up to 24 per engine.
- Each engine's pick now includes `top_predictions` (top-6 markets
  by confidence) so the UI can render full markets like Today's picks.
- New response field `lazy_pending: {classic, quantum}` lets the
  frontend show "compiling…" hint and auto-refresh.

**Frontend (`WorldCupPage.js` — overwrite):**
- `MatchCard` redesigned with action row: **Show markets** drawer
  (expandable per card) + **Deep analysis** button.
- `MarketsDrawer` renders Classic + Quantum top markets in two columns
  (amber vs cyan) with market_type / prediction / confidence%.
- `openAnalysis(fixtureId)` hits `/api/predictions/{fid}/analysis` and
  opens `MatchAnalysisModal` — same deep-dive surface as Halftime +
  Today's picks.
- Auto-poll every 30s while `lazy_pending > 0` so users see newly
  generated picks land without manually reloading.
- Pending banner explains "Compiling fresh picks in the background…"
  so users understand why some cards may take a few minutes.

**Verified live (preview, May 28):**
- `/api/world-cup/round/group` returns in 266ms with 72 fixtures + all
  Quantum picks; 48 Classic picks generated in background within 90s
  of first hit; the rest fill in on subsequent visits.
- Sample fixture (Mexico vs South Africa) renders Classic 53.7% Mexico
  alongside Quantum 65.7% Mexico, with 7 full markets per engine in
  the drawer (HT BTTS, Double Chance, HT O/U 0.5, DNB, Cards, BTTS for
  Classic; Asian Handicap, DNB, O/U 2.5/3.5/1.5, Double Chance for
  Quantum).
- Deep Analysis modal opens correctly: Expert Analysis, Where to Watch
  (ITV HD, ITVX, STV, IQiyi CN, etc.), Our Prediction, H2H, Team
  Analysis, League Position, Attack vs Defense, Key Factors — full
  data provenance from `api-sports/teams-statistics`, `headtohead`,
  `standings`.

**Lint:** All clean.

---


### Iter 145bn — FIFA World Cup 2026 dedicated page (Feb 2026) ✅

**User mandate:** "Add World Cup to the leagues and would like to have
full World Cup matches predictions ahead, and another submenu to the
predictions to q8, q4, q2 and final and tell who is going to win.
Keep predictions history forever with hit tracker."

**Backend (`world_cup_routes.py` — new):**
- `GET /api/world-cup/overview` — fixture counts per stage + cached
  champion projection.
- `GET /api/world-cup/round/{group|r16|qf|sf|final}` — fixtures +
  Classic/Quantum picks side-by-side + per-engine HIT/MISS/VOID once
  settled.
- `GET /api/world-cup/champion` — cached predicted winner + full
  bracket path.
- `POST /api/world-cup/sync` — admin pull all season-scoped fixtures
  (`league_id=1, season=2026`).  Bypasses the 99-game ceiling of the
  `next=N` query so the full 104-match slate hydrates in one call.
- **Lazy Quantum generation**: when a WC fixture lacks a Quantum
  prediction (parallel cron only processes the next 5 days), the
  `/round/{stage}` endpoint generates up to 24 picks on each visit
  and caches them forever in `db.quantum_predictions`.  Three page
  loads → all 72 group fixtures fully predicted.
- **Bracket projection**: walks r16 → qf → sf → final, picks each
  match's Quantum winner, cascades winners into next round, and
  multiplies champion-path probabilities for a compound confidence.
  Settled matches anchor the bracket (real result overrides the
  prediction).
- **Hit tracking**: `_format_picks` + the `hit` field surface per-engine
  HIT/MISS/VOID against the actual winner of every finished knockout.

**Backend (`fixtures_sync.py`):**
- Match doc now preserves `league.round` + `league.season` so the WC
  classifier (`Group Stage - 1` / `Round of 16` / `Quarter-finals`)
  can route fixtures into the right tab.

**Frontend (`pages/WorldCupPage.js` — new):**
- Hero with trophy + "FIFA World Cup 2026" eyebrow + headline.
- 6 stage tabs (Group / R16 / Quarter-Finals · q8 / Semi-Finals · q4
  / Final · q2 / Predicted Champion) each showing settled/total
  counts (e.g. "0/72").
- Match card: country flags + names + kickoff + (Classic|Quantum)
  picks with HIT/MISS chip post-settle.
- Champion view: gold-tinted card with predicted winner, compound
  confidence, matches-to-win count + a 4-column bracket path
  (R16/QF/SF/Final) showing winning teams.
- Empty-state copy for knockouts: "Knockouts get scheduled by FIFA
  after the group stage concludes."

**Frontend nav (`components/TopNav.js`):**
- "World Cup" link added to the primary nav (Trophy icon) so it's
  one tap from any page.

**Verified live (preview):**
- 72 group fixtures synced from API-Sports (Mexico vs South Africa,
  USA vs Paraguay, Brazil vs Morocco, …).
- 24 lazy Quantum picks generated on first page hit; 72/72 after
  three loads.  Cached forever — no recompute on subsequent visits.
- Champion endpoint returns null until FIFA schedules the knockouts,
  at which point it auto-projects.
- Page renders end-to-end with country flags, kickoff times,
  side-by-side picks; tab counts update from /overview in real time.

**History-forever guarantee:** `quantum_predictions`,
`prediction_results`, `quantum_prediction_results`, and `matches` all
already persist without TTL (post-iter-145bm).  WC picks therefore
share the same lifetime-track-record retention as the rest of the
platform.

**Lint:** All clean.

---

### Iter 145bm — Halftime/Schedule history kept forever (Feb 2026) ✅

**User mandate:** "Halftime Predictions hit history in the calendar
is only kept on the system for 2 weeks — I want that data kept
forever."

**Root cause:** `db.daily_archive` (the historical fallback that
hydrates the calendar when `halftime_betslip_daily` lacks a date)
had a **3-day Mongo TTL** on `expires_at`.  The HT-betslip compiler
only started persisting `halftime_betslip_daily` ~14 days ago, so
users effectively saw 14 days max — anything older was already
purged from the archive.

**Backend (`daily_archive.py`):**
- `ARCHIVE_DAYS` bumped from 3 → 365 × 10 (effectively forever,
  kept only for backward compat with code paths still reading the
  constant).
- `ensure_ttl_index()` now **DROPS** the `expires_at_1` TTL index
  on every boot if it exists, and `$unset`s the `expires_at` field
  from every existing doc so Mongo's TTL monitor doesn't cull docs
  during the index transition.  Idempotent.
- All three `update_one` writers (`snapshot_day`,
  `backfill_yesterday`, the prediction-results fallback) now write
  WITHOUT `expires_at` and explicitly `$unset` it from any pre-existing
  doc.

**Backend (`server.py`):**
- `/api/halftime-betslip/history?limit=N` upper bound raised from
  90 → 3650 (10 years) so the calendar can scroll back through the
  full history.

**Verified live (preview):**
- After backend restart the boot hook ran:
    - TTL index `expires_at_1` dropped from `daily_archive`.
    - `expires_at` cleared on all 12 historical docs.
    - Earliest archive doc preserved (2026-05-23).
- Going forward every snapshot is permanent — no scheduled cleanup
  anywhere touches `daily_archive` or `halftime_betslip_daily`.

**Lint:** All clean.

⚠️ **Already-lost dates can't be recovered** — anything older than
2 weeks at the time of this fix was already garbage-collected by
the old TTL.  Future history will accumulate indefinitely.

---

### Iter 145bl — Quantum auto-learning + per-team calibration + Kelly (Feb 2026) ✅

**User mandate (all three at once):**
1. Per-team Quantum calibration
2. Kelly stake-sizing for Quantum
3. Wire the Quantum auto-learning feedback loop so calibration buckets
   actually shrink overconfident picks (e.g. "raw 88% BTTS → cal 22%")

**Backend — engine-aware calibration helpers (`calibration.py`):**
- Added `engine="classic"|"quantum"` param to
  `get_calibration_for_market_league` and `get_team_calibration`.
  Both now route to engine-specific collections
  (`market_calibration` / `quantum_market_calibration` and
  `team_market_calibration` / `quantum_team_market_calibration`).
- Same math (Wilson posterior, isotonic interpolation, recency
  weighting) is reused — no fork of the calibration algorithm.

**Backend — per-team Quantum calibration (`quantum_calibration.py`):**
- Extended `rebuild_quantum_calibration_table` to also write
  `quantum_team_market_calibration` (mirrors Classic).  Aggregates
  per (team_norm, market_type|_ANY_) so the calibrator can apply
  team-specific bias on top of the league bucket.
- After settle: 544 market rows + 334 team rows in preview.

**Backend — auto-learning + Kelly loop (`quantum_engine/auto_learn.py`):**
- New `apply_quantum_calibration(db, markets, ...)` reuses
  `calibrate_confidence` to shrink/boost each market's raw output
  toward historical reality, then computes a fractional Kelly stake
  on top.  Quarter-Kelly default (`0.25 × full`) + 5% bankroll cap.
- Each market gets stamped with `raw_confidence`, `calibration_pp`,
  `kelly_stake_pct`, `risk_level` — all non-destructive (errors
  swallowed, never breaks a prediction).
- Wired into `predictor.predict_match` (FT pass) and
  `quantum_parallel_run` (HT pass — after merging FT+HT, team
  context is stamped on HT markets so per-team rows resolve).

**Backend — compare-batch API (`quantum_routes.py`):**
- `POST /api/quantum/compare-batch` response now also returns
  `raw_confidence`, `calibration_pp`, `kelly_stake_pct` per pick so
  the badge UI can show the shift transparently.

**Frontend (`components/QuantumCompareBadge.js`):**
- Two-line layout when calibration meaningfully shifted (≥1pp):
    line 1: existing Classic-style pick row
    line 2: `raw 88.5% → cal -66pp · Kelly 0.29%`
- Amber tint when calibration shrunk confidence (overconfident model).
- Emerald tint when calibration boosted it (underconfident model →
  Kelly turns positive).

**Verified live (preview):**
- Force-batch over 65 fixtures with calibration applied: every
  match now ships with `meta.calibration: {applied: N, shifted: M,
  total_kelly_pct: X}`.
- Sample fixture FID 1524636:
    - `Under 3.5 Goals: 95.6% → 16.5% (-79.1pp)` — Quantum was
      massively overconfident on this market historically; Kelly = 0
      (don't bet).
    - `Correct Score 1-1: 12.4% → 13.4% (+1.0pp)` — small
      underconfidence detected; Kelly fires +0.29%.
- UI screenshot shows the auto-learning rows rendering across the
  homepage curated slips alongside Classic picks.

**Lint:** All clean.

**Expected impact:** Quantum's headline hit-rate should climb
because (a) overconfident picks now route to "low risk_level"
correctly, and (b) the HT/HT BTTS markets that were dragging stats
down get pre-shrunk before grading.  Will become visible on
`/accuracy` (Quantum tab) within a few settle cycles.

---

### Iter 145bk — Admin Hide-League + Forebet/Enhanced purge (Feb 2026) ✅

**User mandate:** "Quantum hit-rate is very low — give admin the
possibility to toggle off a league in accuracy by-league, and remove
Forebet Goals Total predictions and their results (it's impacting
stats negatively)."

**Backend — purge of 5 systematically-noisy markets:**
- Deleted `Forebet • Goals Total`, `Forebet • Match Result`,
  `Enhanced • Goals Total`, `Enhanced • Match Result`,
  `Enhanced • Prop/Special` from `db.predictions`,
  `db.prediction_results`, `db.market_calibration`,
  `db.quantum_market_calibration` (all 5 reported 0-44 % hit-rate
  across hundreds of settled samples).
- Killed the three emission sites in `server.py` (two Forebet blocks
  + one Enhanced engine surface block) so they never regenerate.
- New `migrations/purge_forebet_enhanced.py` — idempotent boot-time
  hook that re-runs on every backend start as a safety net.
- New admin-gated `POST /api/admin/purge-forebet-enhanced` for
  manual triggers after a redeploy.

**Backend — Hide league blacklist (shared by both engines):**
- New `db.system_config._id="hidden_leagues"` blacklist
  `[{league_name, country}, ...]` with admin attribution.
- New `GET /api/admin/accuracy/league/hidden`,
  `POST /api/admin/accuracy/league/hide`,
  `POST /api/admin/accuracy/league/unhide` (all admin-gated).
- Both `/api/accuracy/by_league` and `/api/quantum/accuracy/by_league`
  now filter out hidden leagues by default; pass
  `?include_hidden=true` to surface them with a `hidden: true` tag.
- Response now includes `hidden_count` so the UI can render the
  "Show hidden" toggle.

**Frontend (`pages/AccuracyPage.js`):**
- Admin gating via `useAuth()` → only `user.is_admin` sees the new
  controls; non-admin users see the same view as before.
- Per-row hide/unhide eye icon (red EyeOff / green Eye) in a new
  column.  Tooltip explains scope ("Exclude this league from
  stats").
- "Show hidden" pill toggle in the section header, visible only when
  there's at least one hidden league.
- Hidden rows render dimmed with an amber "HIDDEN" badge when
  surfaced.
- All wired across BOTH Classic + Quantum engine toggles — the
  blacklist is shared.

**Verified live (preview):**
- Boot-time purge ran clean: zero rows for any of the 5 markets in
  every collection.  Performance table no longer lists them.
- Manual hide of `Friendlies · World` removed it from the by-league
  endpoint, reappeared with `hidden: true` on
  `?include_hidden=true`, and unhide restored it.  Round-trip via UI
  also confirmed.

**Lint:** All clean.

**Quantum gaps (still open per the original spec):**
- 🔴 Auto-learning feedback loop — Quantum's calibration table now
  exists but the predictor doesn't consume it yet (Classic does).
- 🟡 Per-team Quantum calibration.
- 🟡 Stake-sizing / Kelly for Quantum.
- 🟢 Auto-promote winner-by-league engine routing.

---

### Iter 145bj — Quantum calibration buckets + ROI-weighted drill-down (Feb 2026) ✅

**User mandate:** "Per-league calibration buckets for Quantum" and
"ROI-weighted drill-down (currently hit-rate based)."

**Backend — Quantum calibration:**
- New `quantum_calibration.py::rebuild_quantum_calibration_table(db)`
  walks `quantum_prediction_results` and writes
  `quantum_market_calibration` rows for every (market_type,
  league_name, bucket) plus `_GLOBAL_` fallbacks.  Reuses Classic's
  `_bucket_for`, `_posterior_hit_rate_pct`, and 30/90-day recency
  weighting so the two engines have directly comparable diagnostics.
- Wired into `quantum_settle`: every successful settle pass (when
  processed > 0) triggers a calibration rebuild as a tail-task —
  buckets refresh within 15 min of any new outcome.
- New endpoint `GET /api/quantum/accuracy/calibration?league=...`
  mirrors `/api/accuracy/calibration` 1-to-1 so the existing
  `<AccuracyPage>` calibration widget renders Quantum data without
  any new component.

**Backend — ROI-weighted drill-down:**
- `GET /api/admin/engines/performance/by-league` now also computes
  `roi_pct` = `hit_rate × avg_implied_odds − 1` (flat-stake,
  model-implied — same formula as `auto_learning.build_market_performance_table`).
- New query param `sort=hit_rate|roi` switches the ranking key.
- Response now includes `delta_roi_pp`, `roi_winner`, and
  `classic.avg_odds`/`quantum.avg_odds` on every row.
- Aggregation pipeline computes `implied_sum` via Mongo's `$divide`
  so the ROI math stays server-side for large slates.

**Frontend:**
- `AccuracyPage.js` — `fetchCalibration` now picks the right base
  (`/quantum/accuracy/calibration` vs `/accuracy/calibration`) from
  the active engine.  Switching engines resets the calibration
  league dropdown to `_GLOBAL_`.
- `EngineAdminPage.js`:
  • Drill-down table grows from 6 → 8 columns: Classic Hit / Classic
    ROI / Quantum Hit / Quantum ROI / Δ (sort-aware) / Winner.
  • New "Sort: Hit / Sort: ROI" pill in the filter toolbar.  Sort key
    drives both the column header label (Δ Hit pp vs Δ ROI pp) and
    which winner column the "all/quantum/classic" filter targets.
  • Footer copy switches to explain ROI formula when sort=roi.

**Verified live (preview):**
- Quantum calibration rebuilt 287 rows across 34 leagues +
  11 markets.  AccuracyPage → Quantum shows global buckets like
  `1X2 25-29% n=5 said 26.7% actual 60% +33.3pp` (underconfident)
  and `BTTS 55-59% n=51 said 58.4% actual 33.3% -25pp`
  (overconfident).
- Drill-down with `sort=roi` ranks Coppa Belarus DNB Classic +92.2%
  vs Quantum -100% (ΔROI -192.2) at the top.  Esiliiga B Estonia
  BTTS Quantum +70.1% vs Classic -75.2% (ΔROI +145.3) for the
  other direction.

**Lint:** All clean.

---

### Iter 145bi — Quantum Archive + Accuracy + Drill-down + Auto-tune (Feb 2026) ✅

**User mandate:** "I want a Prediction Archive and accuracy (full
picture as on the first algorithm) for Quantum to track as on the
first algorithm, plus per-(league, market) drill-down in Engine
Performance and auto-tune `parallel_sample_rate` based on Quantum
win-rate."

**Backend — new modules:**
1. **`quantum_settle.py`** — grades every Quantum prediction for
   finished fixtures (status ∈ {FT, AET, PEN}, gh/ga present) using
   the existing `_evaluate_prediction` helper.  Writes to
   `db.quantum_prediction_results` mirroring the canonical
   `prediction_results` schema (per-fixture doc with a `results[]`
   array tagged `_engine: "quantum"`).  Skips voided/postponed
   gracefully.  Idempotent.
2. **`quantum_accuracy_routes.py`** — public routes that mirror the
   classic `/api/accuracy/*` and `/api/history/*` shapes so the
   frontend reuses the same components:
     • `GET /api/quantum/accuracy/stats` — totals + by_market +
       by_risk_level (alias `accuracy` and `accuracy_pct`).
     • `GET /api/quantum/accuracy/track_record?days=N`
     • `GET /api/quantum/accuracy/by_league?days&min_samples`
     • `GET /api/quantum/history/days?limit=N`
     • `GET /api/quantum/history/day?date=YYYY-MM-DD` — full
       per-fixture, per-market archive with outcome.
     • `POST /api/quantum/accuracy/settle?lookback_hours=N` — manual
       trigger.
3. **`quantum_auto_tune.py`** — every 6 h compares last-14 days hit-rate
   on both engines (gated by ≥50 settled markets each), maps Quantum
   edge_pp → target rate, then smooths 70 % new + 30 % old to avoid
   whiplash.  Persists to `db.system_config.engine_config.parallel_sample_rate`
   and logs to `db.quantum_auto_tune_log`.

**Backend — extensions to `quantum_routes.py`:**
- `GET /api/admin/engines/performance/by-league?days&min_samples`
  Per-(league, country, market) rows ranked by |delta_pp|, each with
  Classic stats, Quantum stats, delta, and a `winner` tag
  (quantum / classic / tie / quantum_only / classic_only).
- `GET /api/admin/engines/auto-tune/status` — current rate + last
  decision payload.
- `POST /api/admin/engines/auto-tune/run` — manual auto-tune trigger.

**Cron registrations (`cron_jobs.py`):**
- `quantum-settle@every-15m` — keeps quantum_prediction_results fresh.
- `quantum-auto-tune@every-6h` — applies rate adjustments.

**Frontend:**
- `pages/HistoryPage.js` — "Classic | Quantum" pill switcher in the
  hero; every endpoint hit is parameterised on the active engine
  (auto-settle, polling for live, manual refresh).
- `pages/AccuracyPage.js` — same pill switcher; toggling Quantum
  reloads stats + by_league while hiding classic-only widgets
  (calibration buckets, cron-status, settle history).
- `pages/EngineAdminPage.js`:
  • **Per-League · Per-Market Drill-down table** — 1,644 rows shown
    today, filters for 7d/30d/60d/180d × ≥3/5/10/20 samples × winner
    (all / quantum / classic).  Sticky header + max-height scroll.
  • **Auto-tune Parallel Sample Rate** card — current rate, last
    decision, Quantum edge pp, 14-day sample count, manual "Run now"
    button.

**Verified live (preview):**
- Quantum settler graded 72 finished fixtures → 489 markets, 208 hits
  → 42.5 % overall.  Auto-tune correctly detected Quantum −21.4 pp vs
  Classic and scaled the rate from 1.0 → 0.44.
- Drill-down endpoint returned 2,033 rows; top contrast row was
  Quantum +100 pp on Carioca A2 DNB (small samples) and Classic
  −88.9 pp on Friendlies BTTS.
- Frontend smoke screenshots show all 3 surfaces rendering with the
  new Quantum data: Archive (114 fixtures pending today), Accuracy
  (489 markets · 42.5 %), Admin (drill-down + auto-tune panels).

**Lint:** All clean (frontend JS + backend Python).

---

### Iter 145bh — Quantum side-by-side comparison across all picks (Feb 2026) ✅

**User mandate:** "Show quantum predictions as well side-by-side for
Halftime Predictions, Schedule, Daily Curated Slips, Daily 2.00× Double
— and show their hit / miss / or void so the user can compare for
transparency."

**Backend (`quantum_routes.py`):**
- New `POST /api/quantum/compare-batch` (public).  Body:
  `{items: [{fixture_id, market_type, prediction?}]}` (≤250).
  Pulls Quantum predictions for all requested fixtures in one bulk
  query, normalises market_type aliases (`Both Teams to Score (BTTS)`
  ↔ `BTTS`, etc.), and grades each pick against `db.matches.goals_*`
  + `ht_*` using `accuracy_tracker._evaluate_prediction`.  Returns
  `{quantum: {fid: {requested_market: {prediction, confidence,
  outcome: hit|miss|void|pending}}}}`.

**Backend (`quantum_parallel_run.py`):**
- Every parallel-run now ALSO calls `predict_match_halftime` and
  appends HT markets (`HT Result`, `HT O/U 0.5`, `HT O/U 1.5`,
  `HT BTTS`, `Goal Before 30'`, `Goal Before 15'`) onto each
  `quantum_predictions` doc — was previously FT-only.  Needed so
  the halftime panels can compare Classic vs Quantum on HT markets.

**Frontend (`components/QuantumCompareBadge.js` — new):**
- `<QuantumCompareBadge q={...}>` — single-row cyan pill rendering
  `[Atom icon] QUANTUM [prediction] [confidence%] [HIT|MISS|VOID|PENDING]`.
- `useQuantumComparison(items)` hook — batches all visible
  (fixture, market) pairs into one POST call, debounced by structural
  signature so it doesn't re-fire on parent re-renders.

**Wired into 4 surfaces:**
- `HalftimeBetslipPanel.js` — under every HT pick card.
- `DailyDoubleSlipPanel.js` — under every leg card.
- `SchedulePage.js` — under every market row (lazy-loaded once the
  user expands "Show markets" so we don't fan out 800 picks on page
  load).
- `HomePage.js` — under every market on the curated daily-slip
  prediction cards.

**Verified live (preview, May 27):**
- Backend: `POST /api/quantum/compare-batch` against a finished
  fixture (0-0 draw) returns `outcome=void` for DNB, `outcome=miss`
  for "BTTS Yes" — graded correctly.
- Frontend smoke: Halftime shows 7 Quantum badges across today's
  slate; Schedule shows 4 badges after expanding the first fixture
  (DNB, BTTS, Double Chance, Correct Score all graded MISS/VOID);
  Home page shows 36 Quantum badges across all curated slip cards;
  Daily Double will show as soon as today's slip compiles.

**Lint:** All clean (frontend JS + backend Python).

---

### Iter 145bg — Quantum Auto-Coverage UI on /admin/engines (Feb 2026) ✅

**User mandate (continuation of 145bd/bf):** "I should not be running this
manually. Show me Quantum is running automatically."

**Backend (`quantum_routes.py`):**
- `GET /api/admin/engines/quantum/coverage` admin-gated endpoint returns
  `{today, tomorrow, last_batch_run, last_quantum_prediction_at, now_utc}`.
- Classic coverage now uses `db.predictions.distinct("fixture_id")` instead
  of `count_documents` (predictions stores one row per market → percentages
  were inflated to 900%+ before fix). Both engines now share the same
  per-fixture coverage shape.

**Frontend (`pages/EngineAdminPage.js`):**
- Added missing `<CoverageStat>` component (4 columns: today/tomorrow ×
  quantum/classic) with progress-bar visualisation + colour-coded %.
- Panel shows `Last Quantum prediction generated`, `Last cron batch`
  details (processed/n_matches/duration), and `Cron: every 10 min` badge.
- Confirms to admin without any manual intervention that Quantum is
  running autonomously.

**Verified live (preview):** Coverage panel renders 60/67 (89.6%) today
and 114/119 (95.8%) tomorrow for both engines; last cron batch ran
2026-05-27 21:42 UTC in 1.66s.

---

### Iter 145bc — Auto-Settle Supervisor (Feb 2026) ✅

**User mandate:** "Many games are already over but you did not automatically
settled. Make the settlement automatic once the game is over. I need a
supervisor agent to resolve this."

**Diagnostic root cause:** Existing settler walked 2,521 candidates capped
at 500; 220+ slots/run wasted on already-settled rows → **663 finished
games over last 5 days had predictions but no `prediction_results` doc.**

**Backend additions:**
- NEW `auto_settle_supervisor.py` — `find_settlement_gap()` queries the
  exact gap (finished + has-pred + no-result), newest-first.
- `accuracy_tracker.update_results_for_finished_matches` accepts a new
  `target_fixture_ids` param + applies the 500 cap AFTER stripping
  settled rows.
- `cron_jobs.py` registers `auto-settle-supervisor@every-5m` self-healing
  via `_interval_loop`'s 60s restart-on-crash.
- Admin surface: `GET /api/admin/auto-settle/status` + `POST /api/admin/auto-settle/run`.

**Verified live:** gap **664 → 0** in 4 supervisor passes (~3 min total).

---

### Iter 145bd — Quantum Ensemble Engine + Side-by-Side Comparison (Feb 2026) ✅

**User mandate:** Build a NEW "Quantum Ensemble Engine" running in parallel
with the existing Classic engine.  Compare side-by-side per market, track
performance, allow admin to enable/disable each engine site-wide, and
allow admin-configurable per-market routing of the headline pick.

**Backend additions (new `quantum_engine/` package):**
- `dixon_coles.py` — Dixon-Coles low-score tau correction + Bivariate
  Poisson coupling.  Full 8×8 score matrix + marginal market extractor.
- `elo.py` — Dynamic Elo (HFA + tier-scaled K + margin-of-victory + form decay).
- `bayesian.py` — Beta-distribution belief update, market shrinkage,
  Kelly fraction, confidence → risk tier.
- `monte_carlo.py` — 10k-sim engine (Bivariate Poisson sampler) for
  variance + AH lines + most-likely scores.
- `halftime.py` — Independent HT specialist with league-specific HT
  fractions + 15-min / 30-min window models (P(goal<15'), P(goal<30')).
- `live.py` — Live Momentum Index, Corner Pressure Index, xG Flow,
  Late Goal probability, live market adjustments.
- `auto_learning.py` — Rolling per-market ROI tracker → market trust
  multipliers (0.4-1.4) for ensemble reweighting.
- `ensemble.py` — Orchestrator combining DC+BP+MC+Bayesian into the
  unified `markets[]` output (same shape as Classic).
- `engine_config.py` — Site-wide toggle + per-market headline routing in
  `db.system_config`.  60s in-process cache.
- `comparison.py` — Side-by-side pair-up with market_type normalisation,
  agreement/divergence scoring, safe/value/high-risk recommendation.

**Persistence:**
- `db.quantum_predictions` — Quantum output keyed by fixture_id.
- `db.system_config` — `engine_config` document (engines, routing, rate).
- `db.engine_comparison_log` — audit trail (optional).

**Endpoints (`quantum_routes.py`):**
- `GET  /api/admin/engines/config`
- `POST /api/admin/engines/toggle`            (classic / quantum on-off)
- `POST /api/admin/engines/headline-routing`  (per-market classic|quantum|best)
- `GET  /api/admin/engines/performance?days=N`
- `POST /api/admin/engines/quantum/run?fixture_id=X`
- `POST /api/admin/engines/quantum/batch-run?date=&force=`
- `GET  /api/match/{fid}/compare-engines`     (public; side-by-side)

**Cron tasks:**
- `quantum-parallel-run@every-30m` — produces Quantum predictions for
  today + tomorrow's fixtures, idempotent 6h cache, respects
  `parallel_sample_rate`.

**Frontend:**
- NEW `/admin/engines` page — toggles, per-market routing buttons,
  60-day Engine Performance comparison table with winner column.
- NEW `<EngineComparisonPanel>` component on `MatchDetailsPage` — fixture
  agreement/divergence/markets/lambdas + safe/value/high-risk tiles +
  full pair-up table with headline-engine badges + Quantum meta
  drill-down (top scores, MC variance, λ).

**Headline routing default (user spec):**
- Site-wide default: **classic** (a)
- Per-market overrides (c): Asian Handicap → quantum, Correct Score → quantum.
  Admin can flip any market via the UI.

**Tests:** 15/15 pass in `test_iter145bd_quantum_engine.py` — covers
DC matrix sums, Bivariate Poisson BTTS lift, MC vs analytic agreement,
HT engine completeness, Live Momentum bounds, Bayesian update, Kelly
clamp, all admin endpoints, comparison shape.

**Verified live (preview):**
- Quantum batch-run on 135 today fixtures: **127 processed, 0 failures,
  8.7s total**.
- Engine Admin UI renders: Engine Activation toggles, Headline Engine
  Per Market grid, 60-day Performance table.

---


### Iter 145av — HT-Betslip + Daily-Double feed accuracy/self-learning (Feb 2026) ✅

**User mandate:** "Include (accounted) all the 'halftime' and 'schedule' pages
games in accuracy by league and as well for self learning. This will make it
robust, and very very improved." → User confirmed 1c: every prediction
surfaced anywhere on the site must flow into accuracy + self-learning.

**Diagnosis:** Schedule page already reads from `db.predictions` so its
picks were already graded.  But the high-volume Halftime Daily-25 slate
(`db.halftime_betslip_daily`) and Safe Daily Double (`db.daily_double_slip`)
lived in their own collections and never flowed into the canonical
`db.prediction_results` — so accuracy-by-league rollups and
`rebuild_calibration_table` saw zero HT signal.

**Backend (`accuracy_mirror.py` — new):**
- `mirror_ht_betslip_to_prediction_results(db, date_str)` — walks
  `db.halftime_betslip_daily.picks`, mirrors every hit/miss pick into
  `db.prediction_results` as a result row with `_source="ht_betslip"`.
- `mirror_daily_double_to_prediction_results(db, date_str)` — same for
  `db.daily_double_slip.legs`, tagged `_source="daily_double"`, also
  carries the real bookmaker `odds` + `bookmaker` for ROI tracking.
- Idempotency via `_has_existing_mirror` — a second pass is a no-op
  (zero duplicate rows).
- Pending/void picks are NEVER mirrored (only hit/miss carry signal).
- `backfill_all_history(db, days)` one-shot for historical signal.

**Backend hookups:**
- `halftime_betslip_compiler.settle_halftime_betslip_for_date` calls the
  HT mirror right after writing the settle doc → real-time HT slip
  picks land in calibration on every 15-min settle tick.
- `daily_double_compiler.settle_daily_double` calls the DD mirror right
  after writing the slip doc → real-time double legs land on every
  2-min settle tick.
- `accuracy_tracker.update_results_for_finished_matches` also mirrors
  today + yesterday during the main settle pass so calibration
  rebuild + accuracy summary always see the latest signal.

**Backend (`server.py`):**
- `POST /api/admin/accuracy/mirror-ht-and-double?date=YYYY-MM-DD&days=N`
  — admin-gated.  Mirrors a single date (default today) or backfills
  the last N days.  Rebuilds calibration + accuracy summary after.

**Verified live (preview, Feb 19):**
- First backfill (60 days): ht_mirrored=48, dd_mirrored=4.
- Second backfill: 0 / 0 (idempotent).
- `market_calibration`: now has **279 leagues** with HT BTTS coverage
  (was 0), **HT O/U 0.5** has rows for top global competitions.
- `/api/accuracy/track_record?days=60` `by_market`:
  - HT BTTS: 1693 settled, win_rate 73.7%
  - HT O/U 0.5: 1632 settled, win_rate 71.4%
  - HT Result: 800 settled, win_rate 38.0%

**Tests:** 27 pass total — 7 in `tests/test_iter145av_accuracy_mirror.py`
(idempotency, admin-RBAC, row-shape, pending-leak, calibration coverage,
track-record HT presence) + 20 in
`tests/test_iter145av_mirror_comprehensive.py`
(testing-agent iteration 40).

---

### Iter 145ai — Safest Daily 2×–3× double slip + Shock banner head fix (Feb 2026) ✅

**User mandate (two requests in one):**
1. "There is no player head — you have to get the picture down a bit
   in order to have the head visible."
2. "Using real odds from betway I need you to add a new daily slip
   thats gives me x2.00 fold to easy double the money."
   Refined to: "The 2.00 folds must be the most accurate picks high
   probability of winning. Not just 2 random high odds combined.  But
   safest combination that gives 2.00 or maximum 3.00."

**Shock banner fix (`ShockGamesCarousel.js`):**
- Player container CSS changed from
  `bottom-[-6%] ... h-[118%] sm:h-[130%] md:h-[140%]` (image extended
  way above the visible banner — head clipped) to `bottom-0 ...
  h-[98%] sm:h-[100%]` (image fits fully within the banner).
- Removed `scale-x-[-1]` on the right-side player.  That CSS mirror
  was the ROOT cause of every "jersey text appears backwards" complaint
  we've had — it tried to flip right-player to face left, but breaks
  any text on the kit.  Now each PNG is displayed as-is; admin
  flip-cutout endpoint handles the rare case of a Gemini-mirrored
  output.

**Daily Double pipeline (new `daily_double_compiler.py`):**
- New `compile_daily_double` / `get_daily_double` / `settle_daily_double`
  on `db.daily_double_slip` collection.
- **Safety-first ranking** (`_pick_combination`):
  - Primary: maximise the WEAKEST leg's confidence — `min_leg_conf`
    sets the realistic floor for "this is going to win".
  - Secondary: maximise the average leg confidence.
  - Tertiary: fewer legs (less compound risk).
  - Tie-breaker: combined odds closest to 2.00 (safer payout).
- Target band: `[2.00, 3.00]`.  Each leg must individually hit
  `confidence >= 65` and `odds in [1.18, 1.80]`.  Slip size: 2-4 legs.
- Search caps at 200,000 combinations — sub-second even with a pool
  of 60 candidates.

**Odds source — REAL bookmaker odds:**
- Extended `odds_fetcher.py` to parse First Half BTTS / O/U 0.5 / O/U
  1.5 / Winner from API-Sports `/odds` endpoint, so the platform's
  high-conviction HT picks can now enter the search with real
  bookmaker odds (was previously FT-only).
- Prefers the inline odds stored in `prediction_cache` (cached at
  prediction-generation time), falls back to live `/odds` fetch with
  a `db.odds_cache` write-through cache.

**Backend endpoints (`server.py`):**
- `GET /api/daily-double/today` — public, returns the live doc.
- `POST /api/admin/daily-double/regenerate` — admin-gated rebuild.
- `POST /api/admin/daily-double/settle` — admin-gated grading.

**Backend cron (`cron_jobs.py`):**
- `daily-double-compile@06:55 UTC` — 5 min after the halftime broadcast.
- `daily-double-settle@every-15min` — grades today + yesterday.

**Frontend (`components/DailyDoubleSlipPanel.js`, new):**
- Emerald-themed panel mounted on `/halftime` below the betslip.
- Headline "{combined_odds}× Combined" with $100 → $X stake calculator.
- Click-to-analyze on every leg (opens `MatchAnalysisModal`).
- Bookmaker badge per leg + "real bookmaker odds" footer microcopy.

**Verified live (preview, May 21 05:35 UTC):**
- Today's slip: 3 legs, **min_leg_conf=83.7%, avg_conf=84.7%**, combined
  2.18× via 10Bet odds (KV Mechelen vs Club Brugge HT BTTS No @ 1.25
  | Moreton City vs Brisbane HT BTTS No @ 1.36 | Ajax vs Groningen
  HT BTTS No @ 1.28).
- $100 stake → $218 return.
- All legs in band, each above the 65% confidence floor by 18.7 pp.

**Tests:** 28/28 pass in `iteration_39.json` covering safety-first
invariants, real-odds parity, HT markets, cron registration, admin
RBAC, FE click-through, full regression.

---



### Iter 145ah — Yesterday's HT slate restored + visible (Feb 2026) ✅

**User report:** "Half time of the 20/05/2026 should settle but still
nothing and the 21/05/2026 still not yet compiled. The settle results
of half time prediction page is not displaying."

**Diagnosis:** Three compounding bugs:
1. The admin recompile I ran for 2026-05-20 at 04:12 UTC May 21 (after
   midnight rollover) ran with `include_past_kickoffs=False` and
   dropped every kickoff → slate went from 25 picks to 0.
2. `db.matches` had ALREADY been wiped of all May 20 fixtures by the
   00:30 UTC May 21 fixtures_sync (which ran BEFORE my today-1 cutoff
   fix landed) → settle had no HT scores to grade against.
3. The week strip on `/halftime` only showed today + next 6, so even
   if yesterday's slate WAS rebuilt + graded, the user couldn't see it.

**Backend (`halftime_betslip_compiler.py`):**
- `compile_halftime_betslip` — `include_past_kickoffs` default changed
  from `False` to `None` (auto): keeps past kickoffs for today and
  earlier dates, drops them only for future days.  Stops admin
  recompiles from accidentally wiping historical slates.
- New `daily_archive` fallback in the compile loop — when
  `prediction_cache` has rotated out (it only retains today/tomorrow),
  the compiler now pulls from `db.daily_archive` and normalises the
  flat schema into the prediction_cache shape.  Historical days can
  now be rebuilt at any time.
- `compile_halftime_betslip` now PRESERVES settlement state from the
  prior compile — re-ranking the same fixture pool no longer wipes
  `outcome` + `actual_ht` for picks that survived the re-rank.
- `get_halftime_betslip_week` — strip now starts at YESTERDAY
  (offset -1, then today, then +5 forward = 7 days total).  Users
  see yesterday's settled hit-rate the moment they land on the page.

**Backend (`fixtures_sync.py`):**
- New `refresh_statuses_for_date(db, api_key, date_str, insert_missing
  =False)` — generalises `refresh_today_statuses` to any UTC date.
  With `insert_missing=True`, re-inserts matches docs the previous
  00:30 UTC sync wiped — restores `ht_home / ht_away / status / goals`
  from API-Sports' historical fixtures endpoint.

**Backend (`server.py`):**
- `POST /api/admin/fixtures/refresh-today` now accepts an optional
  `date=YYYY-MM-DD` query param.  When `date < today_utc`, auto-sets
  `insert_missing=True` so past-day backfills work in one click.

**Backend (`cron_jobs.py`):**
- `fixtures-today-refresh@every-60min` cron now refreshes BOTH today
  AND yesterday (yesterday with `insert_missing=True`) and chains a
  settle pass for both — closes the gap permanently so the midnight
  rollover never strands a slate again.

**Frontend (`components/HalftimeBetslipPanel.js`):**
- `fmtDayLabel` now returns "Yesterday" for the today-1 pill, so the
  strip clearly signals "yesterday's settled results" vs the localised
  weekday label of other days.

**Verified live (preview, May 21 04:50 UTC):**
- /api/halftime-betslip/today?date=2026-05-20 → 25 picks, summary
  hit=18 miss=5 pending=2 graded=23 **hit_rate=78.3%**.
- /api/halftime-betslip/week?days=7 → days[0]=2026-05-20 with
  hit_rate 78.3%, days[1]=2026-05-21 today.
- Admin refresh-today?date=2026-05-20 → fetched=291, inserted=291,
  settle graded 23/25 in one call.
- Algorithm parity preserved — every pick still has
  league_factor=team_factor=1.0 and adjusted==base.

**Tests:** 18/18 pass in `iteration_37.json`.

---



### Iter 145ag — Halftime parity verified + click-to-analyze drill-down (Feb 2026) ✅

**User mandate:** "Verify well well that Halftime Predictions menu uses
real data analyses and allow the users to click on the half time and
get the analyses explanation.  Because half time is the best-calibrated
market on the platform.  Make sure that it uses the same predictions on
the platform."

**Verification — Halftime IS using identical platform math:**
Deep-dived the data flow.  Confirmed via direct DB inspection that:
1. `compile_halftime_betslip` reads from `db.prediction_cache`, which
   is populated by the platform's main `advanced_prediction_engine.py`
   bivariate-Poisson + ELO pipeline.
2. The slate inherits the platform's full calibration stack: the
   pick.rationale strings show the EXACT same engine markers as the
   main predictions — `P(both score by HT) = 100.0%×5.3% = 5.3%`,
   `Auto-shrunk [Premier League] 97.4%→64.7% (calibration inversion)`,
   `[↑2.8pp ctx-nudge (combined_ht_timing)]`, trust_score components,
   etc.
3. Iter-145af removed the reputation multipliers from the ranking, so
   `adjusted_confidence == base_confidence` and `league_factor =
   team_factor = 1.0`.  Slate is now ranked by pure
   `score = base_conf + 0.6 * edge` — same formula the platform uses
   for every other slate.

**Backend (`server.py::get_match_analysis`):**
- New resilient fallback chain for the click-to-analyze endpoint when
  `db.matches` has been wiped by the 00:30 UTC fixtures_sync purge:
  1. Try `db.matches.find_one({"id"})` (existing path).
  2. Try `db.matches.find_one({"fixture_id"})` (existing path).
  3. **NEW**: Reconstruct from
     `db.halftime_betslip_daily.find_one({"picks.fixture_id"},
     {"$elemMatch"})` — slate doc has rich home_team / away_team /
     league / kickoff metadata.
  4. **NEW**: Reconstruct from `db.predictions` when it stores
     team metadata.
  Only after all 4 fail do we return 404.

**Frontend (`components/HalftimeBetslipPanel.js`):**
- Every pick card now wraps in `role="button" tabIndex=0` with Enter/
  Space keyboard support + `onClick={() => openAnalysis(fid)}`.
- Card gains amber border-glow on hover + new bottom CTA strip:
  "View deep analysis →".
- `openAnalysis` hits `GET /api/predictions/{fid}/analysis` (30s
  timeout) and opens the existing `MatchAnalysisModal` — the same
  modal that powers the main predictions page, so users get the
  exact same h2h + form + standings + attack/defense + key factors
  + injuries + weather + expert commentary + provenance breakdown.
- Loading spinner state per-card while analysis fetches.

**Verified live (preview, May 21 04:30 UTC):**
- Top pick Khangarid vs Central Stallions HT BTTS No @ 97.5% —
  rationale string identical to db.predictions HT-market entry.
- `/api/predictions/1542403/analysis` returns full payload with
  `data_provenance.sources` = ['api-sports/teams-statistics',
  'api-sports/headtohead', 'api-sports/standings'] (real data only).
- Destructive fallback test: with `db.matches` row deleted for a slate
  fixture, the analysis endpoint still returns 200 by reconstructing
  from the halftime slate doc.

**Tests:** 14/14 in `iteration_36.json` covering algorithm parity,
data parity (same rationale strings), click-to-analyze, resilient
fallback (destructive matches-doc-delete test), frontend click-through
flow, and full iter-35 regression.

---



### Iter 145af — Player-size parity + Halftime algorithm aligned to platform math (Feb 2026) ✅

**User complaints:**
1. "Fix the player size, the player of right is small. he has to match
   the size of the player of left."
2. "The menu of the Halftime Predictions is only going based on the
   reputation of the league, it has to use the math and analytics
   study used on the platform for prediction with the same serious
   and analyses, nothing should change or be different from the
   platform algorithm. its just this menu is for halftime only."

**Fix #1 — Player cutout size parity:**
Root cause: each Gemini Nano Banana cutout PNG had different amounts
of transparent padding around its subject.  With `object-contain` CSS,
this rendered subjects at different visual scales inside identically-
sized containers.

- `player_cutout_generator.py::_strip_background` now does a tight
  bbox crop with 4% margin after the rembg alpha pass — every newly
  generated cutout is normalised automatically.
- New `POST /api/admin/shock-games/tight-crop-cutout/{player_id}` —
  admin-gated salvage for cutouts generated before this iter.  ~10ms,
  no LLM credits.  Returns `{ok, player_id, size, dimensions:[w,h]}`.
  Idempotent for already-cropped images.
- All 6 current Shock-Games player cutouts (Utrecht 539, Heerenveen
  281662, Ajax 474378, Groningen 392044, Belarus U19 394924,
  Slovakia U19 412874) have been re-cropped on preview.  Aspect-ratio
  delta between paired banners now < 0.4.

**Fix #2 — Halftime algorithm aligned to platform math:**
Root cause: `compile_halftime_betslip` was computing `score = base_conf
* la_factor * ta_factor` — meaning league/team reputation multipliers
could override or massively reshuffle the bivariate-Poisson + ELO
confidence the rest of the platform uses.

- `halftime_betslip_compiler.py::compile_halftime_betslip` now scores
  picks the same way the rest of the platform does:
  `score = base_conf + (0.6 * edge)`.  No reputation multipliers.
- League/team reputation analytics are STILL surfaced as
  `intel_notes` so users can see WHY a pick is convincing, but they
  no longer modify the rank — keeps the slate strictly aligned to the
  platform algorithm.
- `adjusted_confidence` is now equal to `base_confidence` and
  `league_factor`/`team_factor` are hardcoded to 1.0 for backward
  compatibility with the existing UI's confidence badge.

**Verified live (preview, May 20 22:10 UTC):**
- Halftime slate recompiled — top 3 picks now ranked purely on platform
  confidence: 97.5% (Khangarid vs Central Stallions HT BTTS No), 92.2%
  (VIFK W vs Åland W HT BTTS No), 91.0% (Coastal Union vs Simba HT BTTS
  No).  No reputation reshuffle.
- All 6 cutouts re-cropped — Utrecht 636×1022, Heerenveen 507×865
  (subjects now scale-matched in the banner).

**Tests:** 16/16 pass in `iteration_35.json` covering tight-crop
endpoint (auth matrix + idempotency + dimensions invariant), aspect-
ratio parity within each banner pair, halftime algorithm static-code
+ runtime assertion (factors == 1.0 and adjusted == base), plus full
iter-34 regression.

---



### Iter 145ae — Mirrored-cutout salvage + prompt hardening (Feb 2026) ✅

**User report:** Screenshot of the Shock Showdown banner showed the
Heerenveen player's jersey text rendered MIRRORED — "noʇnǝɹǝǝH"
instead of "Heerenveen".  Gemini Nano Banana intermittently returns
horizontally-flipped cutouts.

**Backend (`player_cutout_generator.py`):**
- `_prompt_for` hardened with explicit anti-mirror guidance:
  - "Do NOT horizontally flip or mirror the output."
  - "All text, logos, sponsor names and crests on the jersey must
    read LEFT-TO-RIGHT and be legible (never reversed, never
    backwards, never mirrored)."
  - "Sponsor wordmarks readable in natural English orientation."
- Prevents the bug from reappearing in newly-generated cutouts.
  Costs nothing — same number of LLM tokens, just more directive.

**Backend (`server.py`):**
- New `POST /api/admin/shock-games/flip-cutout/{player_id}` —
  admin-gated salvage endpoint.  Loads the on-disk PNG, runs
  `PIL.ImageOps.mirror`, saves over the original.  ~50ms vs ~8s for a
  full regenerate, and no LLM credits.  Idempotent: a second call
  flips it back, so admins can toggle if they get the orientation
  wrong.  Stamps `flipped_at` + new `file_size` on `db.player_cutouts`.

**Verified live (preview, May 20 21:00 UTC):**
- Heerenveen player 281662 (J. Trenskow) flipped — banner now shows
  the kit text reading correctly left-to-right.
- Auth matrix: no-auth → 401, non-admin → 403, admin → 200.
- 404 contract: missing cutout returns `{detail:"cutout not generated yet"}`.

**Tests:** 9/9 pass in `iteration_34.json` covering all auth states,
file mutation invariant (md5 changes after 1 flip, restored after 2),
prompt hardening static-code assertion, and full iter-33 regression.

---



### Iter 145ad — Prediction Archive 277-vs-29 mismatch fix (Feb 2026) ✅

**User report:** Screenshot of the Prediction Archive page showing the
day-pill labelled "Today · 277" while the FIXTURES stat tile said only
29 — clearly contradictory numbers on the same row.

**Root cause:** `db.daily_archive` stores multiple snapshots per date
because the doc gets re-snapshotted as the day rolls
`tomorrow` → `today` → `yesterday` → `archive`.  Today's row for
2026-05-20 had:
- `day_key=tomorrow`, `count=29` (snapshot from yesterday when May 20
  was still "tomorrow" — only the precompiled top picks were in it)
- `day_key=today`, `count=277` (today's full enriched compile)

`list_archive_days` correctly de-dup'd by `date` and kept the larger
count (→ pill said 277).  But `get_archive_day` did a naive
`find_one({"date": date_iso})` with no tie-breaker, so Mongo returned
the stale `tomorrow` snapshot first → the stats tile fell back to that
doc's 29 fixtures / 23 settled.

**Backend (`daily_archive.py::get_archive_day`):**
- When no explicit `day_key` is given, the function now does a
  lightweight pre-scan over `{day_key, count}` projections across all
  snapshots for the date, picks the winner with the largest count,
  then fetches that single full doc.  Matches the de-dupe rule that
  `list_archive_days` was already using.
- Two-step (projection → full fetch) avoids loading multiple heavy
  prediction arrays just to compare counts — keeps warm latency
  under 1s on today's slate.

**Verified live (preview, May 20 20:30 UTC):**
- `/api/history/day?date=2026-05-20` before: count=29, summary=
  {fixtures_total: 29, fixtures_settled: 23, hit_rate: 73.0}.
- `/api/history/day?date=2026-05-20` after: count=277, summary=
  {fixtures_total: 277, fixtures_settled: 208, markets_graded: 838,
  markets_correct: 550, hit_rate: 65.6} — matches the pill.
- Warm cache 0.96s (down from 18s during my first iteration that
  loaded both snapshots' full arrays).
- Explicit `day_key=tomorrow` still returns 200 with a valid doc.

**Tests:** All cases pass in `iteration_33.json` including the bug-fix
invariant (pill count == fixtures_total) + iter-32 regression suite.

---



### Iter 145ac — User-visible WhatsApp subscription status (Feb 2026) ✅

**User mandate:** "Add possibility for users to see their whatsapp subscriptions."

**Backend (`server.py`):**
- New `POST /api/whatsapp/status` (anonymous, body `{phone}`) — returns
  `{phone, subscribed, active, subscribed_at, last_broadcast_at}` so
  the frontend can render the current state inline.  Defends against
  bad phones with the same E.164 400 contract as subscribe/unsubscribe.

**Backend (`whatsapp_broadcast.py`):**
- `broadcast_halftime_slate` now stamps `last_broadcast_at` on every
  successful Twilio recipient before returning.  Lets the status
  endpoint surface "Last drop 2h ago" so users can verify the daily
  drop landed without checking their phone.

**Frontend (`components/HalftimeBetslipPanel.js`):**
- `WhatsAppOptIn` now persists the user's phone in
  `localStorage["ndaku_whatsapp_phone"]` after a successful subscribe.
- On mount, auto-calls `/whatsapp/status` for the remembered phone so
  returning visitors immediately see their subscription state with
  zero clicks.
- New `[data-testid="ht-whatsapp-check-btn"]` lets anonymous users
  probe their own status without subscribing.
- New `[data-testid="ht-whatsapp-status"]` strip with three states:
  - **Subscribed · daily-25 active** — emerald pulsing dot
  - **Opted out · subscribe to re-enable** — muted dot
  - **Not subscribed yet** — light muted dot
- Each state also shows `Joined Xh ago` + `Last drop Yh ago` via the
  inline `fmtRelative` helper, giving users a sense of liveness.

**Verified live (preview, May 20 19:40 UTC):**
- Unknown phone → 200 `{subscribed:false, active:false}`.
- Subscribe → status returns `subscribed:true, active:true,
  subscribed_at: <iso>`.
- Unsubscribe → status returns `subscribed:true, active:false`.
- Admin broadcast against a live subscriber stamped
  `last_broadcast_at` to the ISO timestamp returned to the user on
  next status read.
- Frontend smoke: all 4 transitions render correctly (no badge →
  "Not subscribed" → "Subscribed" → "Opted out").

**Tests:** 11/11 in `iteration_32.json` covering all 4 backend paths,
broadcast-stamp invariant, frontend smoke, and full iter-31 regression.

---



### Iter 145ab — Hourly fixtures-today-refresh cron (Feb 2026) ✅

**User mandate:** "Add a live-fixtures-status-refresh@every-60min cron
that re-fetches statuses/scores for fixtures with date == today so the
slate grades within minutes of HT/FT rather than at the next 00:30 UTC
sync."

**Why this matters:** Before this iter, `db.matches.status` /
`ht_home` / `ht_away` for today's fixtures only updated once-a-day at
00:30 UTC (full `sync_fixtures`).  Combined with the iter-145aa
opportunistic settle, picks would technically grade on read — but ONLY
once the underlying match document had fresh data, which could be 0–24h
late.  This iter closes that gap to ≤60 min.

**Backend (`fixtures_sync.py`):**
- New `refresh_today_statuses(db, api_key)` — lightweight, NO deletes/
  inserts.  Fetches today's fixtures from API-Sports `/fixtures?date=
  <today>` and runs a per-fixture `update_one({"fixture_id"}, {"$set":
  {status, goals_home, goals_away, ht_home, ht_away}})`.  Idempotent.

**Backend (`cron_jobs.py`):**
- New `fixtures-today-refresh@every-60min` interval cron — calls
  `refresh_today_statuses` then **chains** an immediate
  `settle_halftime_betslip_for_date(today)` so the daily-25 slate
  grades any picks that just turned FT.  Skips silently when
  `RAPIDAPI_KEY` isn't set.  Per-tick errors are caught and logged
  without killing the loop.

**Backend (`server.py`):**
- `POST /api/admin/fixtures/refresh-today` — admin-gated manual
  trigger for the same refresh + settle pipeline.  Returns
  `{refresh: {refreshed, fetched, date}, settle: {updated, summary,
  settled}}`.  Useful for the admin to force a grade when monitoring
  a slate.

**Verified live (preview, May 20 17:00 UTC):**
- Cron registered: `/api/cron/status` shows `fixtures-today-refresh
  @every-60min` with `next_run_at` 60 min after startup.
- Admin endpoint refreshed 290/292 today's fixtures (2 missing in
  cache — API-Sports returned them on subsequent call), settle then
  ran and persisted `hit=18 miss=1 pending=6 hit_rate=94.7` to
  `db.halftime_betslip_daily`.  `/api/halftime-betslip/today` reflects
  identical numbers.
- Auth matrix: anon → 401, non-admin → 403, admin → 200.

**Tests:** 13/13 pass in `iteration_31.json` covering cron registration
+ admin endpoint shape + admin-RBAC + persistence invariant + full
iter-30 regression suite.

**Operational note:** API-Sports plan is the Mega tier (150 000 req/day
expiring 2026-06-28).  At one refresh/hour returning ~290 fixtures per
call as one bulk request, this adds 24 calls/day to the budget — well
under 0.02% of daily quota.

---



### Iter 145aa — "Already-settled games still PENDING" fix (Feb 2026) ✅

**User complaint:** "Already settled games are still showing as pending.
Make sure that it settle automatically once the game is over."
(Screenshot showed PENDING badges on top picks of the Halftime Daily-25
slate hours after kickoff.)

**Two root causes found:**
1. **Settle cron only graded TODAY.** `halftime_betslip_settle_job`
   passed `today_utc` to `settle_halftime_betslip_for_date`, so any
   pick whose game finished AFTER the UTC midnight rollover (or late
   kickoffs around 22:00 UTC whose HT lands ~23:00 UTC) had a narrow
   <60-min window to settle before the cron stopped touching that
   slate.  Anything missed = stuck PENDING forever.
2. **Fixtures sync wiped yesterday's matches at 00:30 UTC.**
   `sync_fixtures` ran `db.matches.delete_many({"date": {"$lt": today}})`
   before re-fetching, destroying the `ht_home`/`ht_away` data the
   settle cron needs to grade picks for the previous day.

**Fixes:**
- `cron_jobs.py::halftime_betslip_settle_job` now settles **today AND
  yesterday** on every 15-min tick, so late-finishing games and
  midnight-rollover edge cases auto-grade.
- `fixtures_sync.py::sync_fixtures` now uses `cutoff = today-1` as the
  delete bound, preserving yesterday's matches (with HT scores) for
  the settle cron.
- `halftime_betslip_compiler.py::get_halftime_betslip_for_date` now
  does **opportunistic settlement on read** — when the slate has
  pending picks and the date is today or yesterday (UTC), it runs
  `settle_halftime_betslip_for_date` inline before returning. The
  user never sees a stale PENDING badge once `ht_home/ht_away` lands
  in `db.matches`, even between scheduled settle ticks.

**Verified live (preview, May 20 16:50 UTC):**
- Slate 2026-05-20 before opportunistic settle: hit=18 miss=1 pending=6
  (6 of 6 pending fixtures are status=NS — correctly stay pending).
- After opportunistic settle: identical (no false-pending stragglers).
- Direct DB query confirms 0 stale-pending violations: every match in
  `db.matches` with `status ∈ {FT, AET, PEN}` AND `ht_home != null` for
  a slate fixture has the corresponding pick graded HIT or MISS.
- Cron logs show `halftime-betslip-settle@every-15min` firing on the
  expected cadence; opportunistic path triggers in <50ms when there
  are no new finishings.

**Tests:** 14/14 in `iteration_30.json` covering opportunistic settle
(today + yesterday), no-op for old dates, admin force-settle, cron
registration, fixtures retention, and full regression on the iter-29
endpoint set.

---



### Iter 145z — Week-strip "0 picks" UX fix + legacy 24h cache rotation (Feb 2026) ✅

**User complaint:** "Investigate the bunch of 0 picks [in the week strip]
and do P1 — the legacy RapidAPI 24h cache sync + BTTS uniformity bug."

**Investigation findings (committed to test_reports/iteration_29.json):**
1. **BTTS uniformity bug — already RESOLVED.** Current today-slate has
   19 Yes / 9 No across 29 predictions with 26 unique confidence values
   in the 43–64% range. Prior patches in earlier iters fixed the math
   and data flow. Marking the recurrence-5 saga closed.
2. **24h cache (`data_cache_24h`) is dead code.** The collection holds
   840 entries from 2026-04-29 (all expired). No prediction path
   consumes it — only the manual `POST /api/cache/sync_24h` writes to
   it and only `GET /api/cache/status` reads counts. Hardcoded season
   was `2024` (we are in 2026 → should be `2025`).
3. **"0 picks" on future days** — week endpoint correctly returned 0
   for days the prediction engine hadn't reached yet, but the UI copy
   ("0 picks") gave no clue why.  Today + tomorrow are pre-compiled;
   days +2 to +6 have fixtures but no predictions in `prediction_cache`
   (predictions are generated 1 day before kickoff).

**Backend (`halftime_betslip_compiler.py`):**
- `get_halftime_betslip_week` rewritten — single bulk Mongo query for
  the slate window, single `distinct` for prediction_cache keys.  Each
  day now also returns:
  - `predictions_available: bool` — true iff `predictions_today_<d>`
    OR `predictions_tomorrow_<d-1>` exists in `prediction_cache`.
  - `fixtures_scheduled: int` — count of fixtures in `db.matches` for
    that UTC date.
  Lets the UI distinguish "Compile pending · 329 fixtures" from
  "Awaiting fixtures".

**Backend (`data_cache_manager.py`):**
- `download_24h_data(season=2025)` — season is now a parameter, defaults
  to 2025.  All 4 hardcoded `2024` cache keys + defaults updated.

**Backend (`cron_jobs.py`):**
- `cache-24h-refresh@02:30 UTC` — clears expired entries then refreshes
  the cache with the new 2025 season (`max_games=80`).  Silently skips
  if no RAPIDAPI_KEY.  Wraps in try/except so a failed refresh never
  kills the loop.
- `halftime-betslip-precompile-tomorrow@23:30 UTC` — pre-compiles
  tomorrow's slate the night before so the day-picker shows real
  counts the instant a new UTC day begins.

**Frontend (`components/HalftimeBetslipPanel.js`):**
- Day pill now has 3 states:
  - **Picks ready** (today, tomorrow): "25 picks" + colour-coded
    hit-rate or "live" badge.
  - **Compile pending** (predictions exist in cache but slate not yet
    built): "Compile pending · N fixtures".
  - **Awaiting fixtures** (predictions not yet generated for this day):
    "Awaiting fixtures" + "N scheduled" hint if any.
- Empty-state copy under the picks grid now reflects the same logic
  ("Slate compiles automatically tonight" vs "Predictions arrive 1 day
  before kickoff").

**Verified live (preview, May 20):**
| Date | n_picks | preds_avail | fixtures | UI state |
|---|---|---|---|---|
| 2026-05-20 (today) | 25 | true | 290 | 25 picks · 94.7% hit |
| 2026-05-21 (+1) | 25 | true | 164 | 25 picks |
| 2026-05-22 (+2) | 0 | false | 329 | Awaiting fixtures · 329 scheduled |
| 2026-05-23 (+3) | 0 | false | 1110 | Awaiting fixtures · 1110 scheduled |
| 2026-05-25 (+5) | 0 | false | 0 | Awaiting fixtures |

All 3 new cron jobs registered (`cache-24h-refresh@02:30 UTC`,
`halftime-betslip-precompile-tomorrow@23:30 UTC`,
`whatsapp-daily25-broadcast@06:50 UTC`).

**Tests:** 11/11 in `iteration_29.json` (backend shape + BTTS regression
+ WhatsApp & admin RBAC regression + frontend day-pill smoke test).

---



### Iter 145y — Halftime Daily-25 week strip + Twilio WhatsApp broadcast (Feb 2026) ✅

**User mandate:** "Make the Halftime list weekly (filter out past kickoffs)
and add Twilio WhatsApp broadcast at 06:45 UTC for the daily drop."
User choices this session: (1a) ship all P0 + self-serve subscribe widget,
(2a) admin-only on the broadcast endpoint.

**Backend (`server.py`):**
- `GET /api/halftime-betslip/week?days=7` — anonymous-accessible 7-day
  overview. Returns `{days: [{date, n_picks, summary, settled}], today}`.
- `POST /api/whatsapp/subscribe` — public, validates E.164 phone, upserts
  active=true in `db.whatsapp_subscribers`.
- `POST /api/whatsapp/unsubscribe` — public, flips active=false.
- `GET /api/admin/whatsapp/subscribers` — admin-gated, returns
  `{subscribers, count}`.
- `POST /api/admin/whatsapp/broadcast` — admin-gated, fans out today's
  slate via Twilio WhatsApp; returns `{sent, failed, n_subscribers, date}`
  or `{sent:0, reason:"..."}` on empty slate / no subs / unconfigured.

**Backend (`cron_jobs.py`):**
- `whatsapp-daily25-broadcast@06:50 UTC` — fires `broadcast_halftime_slate`
  5 minutes after the 06:45 compile.

**Frontend (`components/HalftimeBetslipPanel.js`):**
- Horizontal week strip (today + next 6): each pill shows weekday/month +
  `n_picks` + colour-coded hit-rate (emerald ≥70 / amber ≥50 / rose).
  Click → re-fetches `/halftime-betslip/today?date=...` for that day.
- Inline `WhatsAppOptIn` widget — E.164 input + Subscribe (emerald CTA)
  + tiny "Stop" unsubscribe link. Tells the user to send the sandbox
  join code to +1 415 523 8886 first.
- Wired data-testids: `ht-betslip-week-strip`, `ht-betslip-day-{date}`,
  `ht-whatsapp-optin`, `ht-whatsapp-phone-input`, `ht-whatsapp-subscribe-btn`,
  `ht-whatsapp-unsubscribe-btn`.

**Verified live (preview):**
- `/api/halftime-betslip/week?days=7` → today (2026-05-20) has 25 picks
  at 94.7% hit rate, days 1–6 return empty (will populate at 06:45 UTC).
- Bad phone → 400 `"Phone must be in E.164 format, e.g. +254712345678"`.
- Good phone → 200 `{ok:true, phone:"+254712345678", active:true}`.
- Admin no-auth → 401, non-admin → 403, admin → 200.
- Broadcast fired through Twilio sandbox returned
  `{sent:1, failed:0, n_subscribers:1, date:"2026-05-20"}` against a
  test subscriber (then cleaned up).

**Tests:** 19/19 backend tests passing (testing agent iteration 28).

---


| GET | `/api/admin/health` | Admin-only system diagnostics dashboard (Iter 49) |
| POST | `/api/admin/fixtures/sync` | Admin-only one-shot fixtures sync + cache clear (Iter 50) |
| GET | `/api/admin/upstream/diagnose` | Admin-only API-Sports key + quota probe (Iter 50) |
| GET | `/api/admin/calibration/status` | Admin-only self-learning calibration coverage report (Iter 54) |
| GET | `/api/diagnose/upstream` | Public-readable upstream diagnostic (no secrets exposed) (Iter 50) |
| GET | `/api/streams/{fid}` | Live-stream lookup. Auto-prefers Betway HLS for users with linked Betway creds, falls back to aiscore (Iter 104) |
| GET | `/api/streams/{fid}/betway` | Auth-required Betway HLS extractor — Playwright login + manifest interception (~10-25s cold, 6-min cache) (Iter 104) |


### Iter 145p — AI-generated transparent player cutouts for Shock Games (Feb 2026) ✅

**User mandate:** "For the shockshow slider on the homepage, the player's
pictures must be UHD or 4K and transparent." → Path (b): AI-generated
cutouts via Gemini Nano Banana + Emergent LLM key.

**Why this matters:** The previous banner placed a 150×150px JPEG
headshot from API-Sports against a grey square inside a mask gradient
— visually muddy, low-res, and obviously not editorial-quality.
Generating photoreal full-body cutouts with the team kit lifts the
carousel from "internal tool" to "broadcast-ready".

**Backend (`player_cutout_generator.py` — new):**
- `get_or_generate_cutout(db, player_id, player_name, team_name,
  reference_photo_url, force=False)` — main entry point.
- Calls `emergentintegrations.LlmChat.with_model("gemini",
  "gemini-3.1-flash-image-preview").with_params(modalities=["image",
  "text"])` with:
  - Prompt: "Hyper-realistic, three-quarter body portrait of
    {player} wearing {team}'s home kit, photoreal skin, transparent
    background, 4K quality, isolated subject."
  - Reference image: the API-Sports headshot base64-encoded as
    `ImageContent`, so Gemini matches the real player's face.
- Gemini Nano Banana returns a 1408×768 RGB JPEG with a neutral grey
  backdrop (it ignores explicit transparency prompts).  A post-process
  pass through **`rembg` (U²-Net)** converts that to a true RGBA
  transparent PNG (~67% transparent pixels after edge cleanup).
- Output cached at `/app/backend/data/player_cutouts/{player_id}.png`
  + metadata in `db.player_cutouts`.  Per-player asyncio.Lock prevents
  duplicate generation when concurrent compilers race for the same
  player.  Long-lived (no TTL) — kits rarely change mid-season.

**Backend (`server.py`):**
- `GET /api/shock-games/player-cutout/{player_id}.png` — public
  FileResponse with `Cache-Control: public, max-age=31536000,
  immutable` for max CDN efficiency.  404 when the cutout hasn't been
  generated yet.
- `POST /api/admin/shock-games/regenerate-cutout/{player_id}` — admin
  trigger to force a fresh take when an output looks off.

**Backend (`shock_games_compiler.py`):**
- After star-player resolution, all 6 cutouts (3 banners × 2 sides)
  are generated **in parallel via `asyncio.gather`** so a slow Gemini
  call for one player doesn't block the others.  Adds `cutout_url`
  field to each `home_player` / `away_player` payload.

**Frontend (`components/ShockGamesCarousel.js::PlayerCutout`):**
- Prefers `player.cutout_url` (transparent, 896×1200 PNG) over the
  legacy `player.photo` (low-res API-Sports headshot).
- When the cutout URL is present, the linear-gradient mask is removed
  (no longer needed — the PNG is genuinely transparent), the image
  layer is enlarged to `w-[42%]/h-[112%]` so the full body fills the
  banner edge, and a drop-shadow is added for depth.

**New dependencies:**
- `rembg==2.0.75` + `onnxruntime==1.26.0` + supporting libs
  (scikit-image, scipy, numba, pymatting, etc.).
- The U²-Net model (176MB) downloads on first call to
  `~/.u2net/u2net.onnx` and stays cached.

**Verified live (preview, May 19):**
- Vinicius Jr (player_id=874): generated 896×1200 RGBA PNG, 742KB,
  66.7% transparent pixels.  Real Madrid Emirates kit, photorealistic
  face matching the API-Sports headshot reference.
- Haaland (player_id=1100): 507KB, transparent.
- `/api/shock-games/player-cutout/874.png` → 200, image/png, 1-year
  immutable cache header.
- Parallel `asyncio.gather` pass keeps compile time bounded to
  ~max(2-3s) per banner regardless of player count.

**Cost note:** Each cutout costs ~$0.04 in EMERGENT_LLM credits.  At
~3 banners × 2 players = 6 calls/day, and caching forever per player,
steady-state cost trends toward zero after the first month of league
coverage.

---



### Iter 145m — Public Track Record share URLs + OG image (Feb 2026) ✅

**User mandate:** "(P3) Public sharable Track Record snapshot URLs
with OG image preview for social distribution."

**Backend (`share_routes.py` — new, mounted at `/api/share/...`):**
- `GET /api/share/track-record/{date}` — anonymous-accessible JSON
  snapshot pulled from `daily_archive.get_archive_day`.  Returns
  `{date, summary, leaderboard[top-5], total_fixtures, settled_fixtures,
   markets_graded, markets_correct, hit_rate, generated_at}`.
- `GET /api/share/track-record/{date}/og.png` — 1200×630 PNG rendered
  with Pillow.  Header strip (NDAKUBET branding), tone-coded hit-rate
  hero (emerald ≥65%, amber ≥50%, rose else), 4-stat right column
  (fixtures / settled / markets graded / correct), footer URL.
  `Cache-Control: public, max-age=43200` for CDN efficiency.

**Frontend (`pages/TrackRecordSharePage.js` — new):**
- Public route `/share/:date` wired in `App.js` outside `<RequireAuth>`
  so the URL travels well in social feeds.
- Renders pretty date heading + 3 KPI tiles (hit rate / fixtures /
  top picks) + per-fixture leaderboard cards with green/red ✓/✗
  market chips.
- `<HelmetProvider>` + `<Helmet>` (react-helmet-async) feed full OG
  meta tags so X/Twitter, Facebook, LinkedIn, WhatsApp unfurl the URL
  with the 1200×630 PNG card and headline like
  "62.6% hit rate · Monday, May 18, 2026".

**Frontend (`pages/HistoryPage.js`):**
- "Share this day" button beside the Refresh control — uses
  `navigator.share` when available (mobile) and falls back to
  clipboard copy with toast.  Shares the absolute `/share/:date` URL.

**Verified live (preview, May 19):**
- `/api/share/track-record/2026-05-18` → 200, JSON snapshot with 62.6%
  hit_rate, 86 fixtures (84 settled), 249/398 markets correct, 5
  leaderboard rows.
- `/api/share/track-record/2026-05-18/og.png` → 200, image/png,
  1200×630, 14.5 KB.
- `/share/2026-05-18` route renders headline, KPI tiles, and 5 top
  picks (all 100% hit) without auth.
- `/api/share/track-record/1900-01-01` → 404 with detail.

**Tests:** 3/3 passing in `tests/test_iter145m_share.py` (anon JSON,
anon OG PNG, 404 contract).

**Dependencies:** `react-helmet-async@3.0.0` added to frontend; Pillow
already vendored for OG generation.

---


### Iter 145n — League drift push-notification alerts (Feb 2026) ✅

**User mandate:** "(P3) Streak alerts via Match Reminders push when a
league crosses ±20pp drift."

**Backend (`streak_alerts.py` — new):**
- `run_streak_alerts_pass(db)` — daily entry point.  Pulls
  `get_analytics_trend(db, days=30, limit=50)` and selects every league
  whose 7-day hit rate has drifted ≥ ±20pp vs the 30-day baseline
  with at least 10 recently-settled markets.
- Fan-out via `web_push.dispatch_push` to every distinct
  `user_id` in `db.push_subscriptions`.  Tone-aware titles
  ("🔥 hot streak" vs "⚠️ cooling off"), CTA URL deep-links to
  `/accuracy?league_id=...`.
- Dedup ledger `db.streak_alerts_sent` keyed by
  `(league_id, direction)` with `expires_at` TTL index (72h).  A
  league that stays drifted for a week therefore alerts at most twice.

**Backend (`server.py`):**
- `POST /api/admin/streak-alerts/run` — admin-gated manual trigger.
- `POST /api/admin/streak-alerts/reset` — wipe the dedup ledger
  (smoke-test helper).

**Cron (`cron_jobs.py`):**
- `streak-alerts@07:30 UTC` — daily loop wired into the asyncio cron
  registry alongside the existing settle/sync jobs.

**Verified live (preview, May 19):**
- 3 leagues drifted ≥ +20pp on first run (e.g. Liga Nacional Honduras
  +31.3pp, recent 91.7% vs 30-day 60.4%).  3 web pushes dispatched
  to the test user's active subscription.
- Second run within the dedup window → 0 alerts (idempotent).
- Non-admin caller → 401/403.

**Tests:** 4/4 passing in
`tests/test_iter145n_streak_alerts_and_digest.py`.

---


### Iter 145o — Slack / Discord daily digest webhook (Feb 2026) ✅

**User mandate:** "(P3) Slack/Discord digest."

**Backend (`digest_webhook.py` — new):**
- `send_digest(db)` composes a once-a-day summary:
  - Yesterday's `daily_archive` hit rate + markets graded.
  - Top-3 hot leagues (positive `drift_pp` from analytics trend).
  - Top-3 cooling leagues (negative drift).
- Two output formats:
  - Slack: `{text: "*NDAKUBET · Daily Digest · ..."}` mrkdwn body.
  - Discord: rich embed with cyan accent + 2 fields (hot/cold).
- Destinations are env-gated:
  - `SLACK_WEBHOOK_URL` — Slack app incoming webhook.
  - `DISCORD_WEBHOOK_URL` — Discord channel webhook.
- Returns `{sent: false, reason: "no webhook URLs configured"}` when
  neither is set so admins get a clear configuration warning.
- Per-destination errors are isolated (one bad URL doesn't kill the
  other).

**Backend (`server.py`):**
- `POST /api/admin/digest/run` — admin-gated manual trigger.

**Cron (`cron_jobs.py`):**
- `slack-discord-digest@08:00 UTC` — daily loop.

**Verified live (preview, May 19):**
- With no env URLs set: `{sent: false, reason: "no webhook URLs configured"}`.
- Payload formatters render headline, hot, cold sections with correct
  hit-rate strings (Slack mrkdwn + Discord rich-embed shapes both
  validated in unit tests).

**Tests:** Combined with Iter 145n in
`tests/test_iter145n_streak_alerts_and_digest.py` — 4/4 passing.

**Setup for production:** add either or both env vars to
`/app/backend/.env`:
```
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/.../...
```
Then `sudo supervisorctl restart backend` and use
`POST /api/admin/digest/run` to send a test message.

---



### Iter 134e — Multi-sponsor playlist + UTM tracking + Admin UI (Feb 2026) ✅

**User mandate:** "(P2) Admin UI page to manage Shock Games sponsor.
(P3) Rotating sponsor playlist for Shock Games carousel (3-5 partners
cycling) + UTM-based CPM tracking."

**Schema migration:**
- `db.shock_games_sponsor` singleton (Iter 134c) ⇒ replaced by
  `db.shock_sponsors` multi-doc collection.  Each sponsor:
  `{id, name, tagline, logo_url, click_url, weight, active, utm_source,
    utm_campaign, impressions, clicks, daily.{YYYY-MM-DD}.{imps,clks},
    created_at, updated_at}`.

**Backend (`server.py`):**

*Public:*
- `GET /api/shock-games/today` now returns BOTH the new `sponsors: [...]`
  array (weight-sorted) AND a legacy `sponsor` field with the top entry
  for back-compat.
- `POST /api/shock-games/sponsor/{id}/impression` — beacon endpoint,
  no auth.  Increments lifetime + per-day counter.  In-memory 1s
  per-key throttle defeats trivial spam.
- `POST /api/shock-games/sponsor/{id}/click` — beacon + returns a
  UTM-augmented redirect URL.  `_build_tracked_click_url` appends
  `utm_source` / `utm_medium=shockgames_banner` / `utm_campaign` /
  `utm_content=sponsor_<id8>` without clobbering pre-existing params.
- Both beacons protected against double-counting via session-scoped
  per-sponsor key in `sessionStorage` (impression) and 1s server-side
  throttle (click).

*Admin (`/api/admin/shock-games/sponsors`):*
- `GET` — list all sponsors with computed `ctr` field.
- `POST` — create new sponsor (uuid id).
- `PUT /{id}` — full update.
- `DELETE /{id}` — remove.
- Legacy singleton endpoints (`PUT/GET/DELETE /sponsor`) retained but
  delegate into the new collection so old API consumers still work.

**Frontend (`components/ShockGamesCarousel.js`):**
- State changed from `sponsor` (singular) to `sponsors[]` (playlist).
- `Banner` now receives `sponsor = sponsors[index % sponsors.length]`
  so the sponsor pill cycles in lockstep with the banner rotation
  (every 9s).
- New `<SponsorPill>` component: fires the impression beacon ONCE per
  session per sponsor via `sessionStorage` flag; click → POSTs to
  `/click` endpoint, opens returned UTM URL in a new tab; gracefully
  falls back to raw `click_url` on beacon failure.

**Frontend (`pages/AdminSponsorsPage.js` — new, route `/admin/sponsors`):**
- 4 aggregate stat tiles: Active count, Impressions, Clicks,
  Aggregate CTR.
- Table view: logo, name, tagline, click URL, weight, imps, clicks,
  CTR (color-coded: emerald ≥1% / amber ≥0.3% / muted), active toggle,
  edit / delete actions.
- Add/Edit form (inline card): name, tagline, logo URL, click URL,
  weight, UTM source, UTM campaign, active switch.
- Empty state with CTA when no sponsors yet.
- Admin-gated — non-admin gets 403 + toast + redirect home.

**Verified live (preview, May 14):**
- Created 3 sponsors (Bet365 w=1, 1xBet w=2, Betway w=3) — playlist
  endpoint returns them in weight-descending order.
- Click on Betway returns
  `https://www.betway.com?utm_source=ndakubet&utm_medium=shockgames_banner&utm_campaign=shock_games&utm_content=sponsor_1a11f1bb`.
- After 1 impression + 1 click, Betway row shows imps=1 / clks=1 /
  CTR=100% (amber-coded badge becomes emerald above 1% CTR).
- Admin UI renders 3 rows with all stats, toggle, edit/delete.
- Non-admin → 403 across all admin endpoints.

**Revenue lever:** sponsors are now CPM-trackable per partner with
attributable conversion via UTM.  Weight field lets you bias rotation
(e.g. premium partner gets 3× the impressions of a free-tier partner).
Daily counters in `daily.YYYY-MM-DD` give granular billing data without
needing a separate events collection.

---




**User mandate:** "(P2) Nudge A/B accuracy dashboard — segment settled
picks by nudge direction; quantify lift with real data after 2 weeks."

**Backend (`server.py` + `accuracy_tracker.py`):**
- `_apply_context_nudges_to_markets` now also writes
  `confidence_base` (the pre-nudge value) and `confidence_nudge_pp`
  (signed, e.g. +5.2 or -3.4) onto each market dict alongside the
  existing rationale tag.
- `accuracy_tracker._evaluate_prediction` extended to PERSIST these
  fields on each settled market row in `db.prediction_results.results`.
  Defensive: if the field is missing on older cached predictions, a
  regex fallback parses the `[↑↓Xpp ctx-nudge ...]` tag from the
  rationale and recovers the value.
- New admin endpoint `GET /api/admin/nudge-ab/stats?days=N`:
  - 4 buckets: `up` (nudge >0), `down` (nudge <0), `unchanged`
    (nudge ==0), `missing` (no metadata, pre-Iter134).
  - Per-bucket: total, hits, hit-rate, ≥65%-conf hit-rate, by-market
    breakdown, avg_nudge_pp, avg_conf_base.
  - Headline `overall`: nudged total + hit-rate, baseline_hit_rate
    (from unchanged or missing bucket), lift_pp (or null if
    insufficient nudged samples), status (`warming_up` /
    `ready`) + a human-readable note.
  - Min sample size for a meaningful lift number = 30.
  - $switch bucket pipeline uses `$ifNull` sentinel to avoid
    MongoDB's null-as-zero comparison trap.

**Frontend (`pages/AdminNudgeABPage.js` — new, route `/admin/nudge-ab`):**
- Admin-gated page with TopNav.
- **Headline lift card** — amber when warming up, emerald when
  positive lift, rose when drag. 3 KPI tiles: Nudged predictions /
  Baseline hit-rate / Status.
- **Window selector** — pill buttons for 7d / 14d / 30d / 60d /
  90d / 180d.
- **4 bucket cards** (up / down / unchanged / missing) — each shows
  samples, hit-rate, ≥65%-conf hit-rate, avg_nudge_pp badge, and a
  by-market breakdown table (top 8 markets sorted by sample size,
  color-coded by hit-rate band).
- Anti-bot guard: non-admin tokens get a `403` from the API and a
  toast prompt + redirect home.

**Verified live (preview, May 14):**
- Admin auth: `admin@ndakubet.com / adminpass123` →
  `/admin/nudge-ab` renders dashboard in <2s.
- Non-admin (`testuser1`) → 403 with toast.
- Current state: 0 nudged settled (warming up), 4,155 pre-Iter134
  settled in `missing` bucket (58.53% hit-rate baseline,
  63.25% on ≥65% confidence) — exactly the historical baseline
  to compare against once the first wave of nudged predictions
  settle.
- Page renders with zero console warnings.

**Backlog / next:**
- (P3) Daily Slack/Discord webhook digest of nudge stats once
  `status=ready` so the team gets a passive notification of the lift
  rather than having to check the dashboard manually.

---




**User mandate:** "(P2) Sponsor/branding slot for the Shock Games carousel.
(P3) team_statistics warning log: 'API request failed: 200' → demote to DEBUG.
(P3) Fix two pre-existing console warnings (nested <button> in WeekendBigSlate,
missing key in AccuracyPage)."

**Backend (`server.py` + `team_statistics.py`):**
- New `db.shock_games_sponsor` singleton collection.  Three new admin
  endpoints (JWT + `is_admin=True` required):
  - `GET /api/admin/shock-games/sponsor` — read current config
  - `PUT /api/admin/shock-games/sponsor` — upsert `{name, tagline,
    logo_url, click_url, active}`
  - `DELETE /api/admin/shock-games/sponsor` — clear
- Public `GET /api/shock-games/today` now attaches `sponsor: {...}`
  on the response payload when an active sponsor exists (otherwise
  `sponsor: null`).  Defensive: any sponsor-fetch error is swallowed
  so the carousel never breaks because of a bad config.
- `team_statistics._make_request`: 200-with-empty-payload responses
  are now logged at DEBUG (these are normal — many lower-tier teams
  simply have no stats for a given league/season). True upstream
  errors (401/403/429/5xx) keep WARN level with rephrased message.

**Frontend (`components/ShockGamesCarousel.js`):**
- Carousel now reads `data.sponsor` from the API and passes it to
  the Banner.
- Banner renders an optional sponsor pill at the top-right corner
  (every banner) — black/40 background + backdrop-blur + 20% white
  border for contrast against the stadium gradient.  Logo + tagline
  + uppercase brand name layout.  Click → opens `click_url` in a new
  tab (with `e.stopPropagation` so the banner click-through to
  `/match/{fixture_id}` still works for the rest of the surface).

**Frontend (`components/WeekendBigSlate.js`):**
- Outer `<button>` wrapper that contained `<FollowTeamButton>`
  (which is itself a button) replaced with `<div role="button"
  tabIndex={0}>` plus an `onKeyDown` handler for Enter/Space.
  Eliminates the `<button> in <button>` DOM-nesting warning.

**Frontend (`pages/AccuracyPage.js`):**
- The `byLeague.leagues.map(L => <>...</>)` Fragment had `key` props
  on its inner `<tr>` rather than on the Fragment itself, causing
  React's "Each child in a list should have a unique key" warning.
  Replaced `<>` with `<React.Fragment key={...}>`.

**Verified live (preview, May 14):**
- Admin auth flow: `PUT /api/admin/shock-games/sponsor` →
  `{ok: true}`, `GET /api/shock-games/today` → `sponsor: {...}` in
  response payload.
- `DELETE` clears it; subsequent public GET returns `sponsor: null`.
- Public homepage renders with **zero console warnings or errors**
  in Playwright capture.
- All 6 regression endpoints (shock-games, top15, halftime, track-
  record, elite-leagues, live/now-playing) return 200.

**Revenue hook:** When a sponsor is active, every Shock Games banner
view (highest-traffic surface on the platform — visible to logged-
out + logged-in alike on landing + homepage) carries the sponsor's
brand.  Click-through opens the partner site in a new tab without
breaking the banner's own click-through to match analysis.  Single
sponsor at a time keeps it premium.

---




**User mandate:** "Predict like a semi-god" — wire deep statistics
(home/away splits, HT/2H goal timing, scoring rates, streaks) into
the prediction confidence as a bounded post-processing pass, and
layer in Aiscore-derived league-pressure (relegation fight, European
chase, recent form) as a motivation signal.

User choices: (1c) do both wirings in one push and let backend
testing agent validate, (2c) "your call" on Aiscore scraping approach.

**Backend (`context_nudges.py` — extended Iter 134a):**
- `compute_market_nudge(market, home_stats, away_stats, league_baseline,
  home_pressure, away_pressure, prediction_text)` — per-market
  dispatch (1X2/DC/DNB/HT-Result, BTTS, HT BTTS, HT O/U 0.5, O/U 2.5)
  with bounded ±6pp total nudge. Iter 134b: added pressure overlay
  block for win-side markets — high pressure on the picked side ⇒
  +3pp boost, high pressure on the OPPOSITE side ⇒ −1.5pp drag.

**Backend (`aiscore_data_provider.py` — new):**
- Primary path: API-Sports `/standings?league=X&season=Y` (JSON,
  uses existing RAPIDAPI_KEY). Hardcoded league_id map for the 17
  top global competitions.
- Fallback: Aiscore HTML scrape (best-effort — Aiscore 403s our IP
  most of the time, so it's a soft backup only).
- 12h cache in `db.aiscore_cache` (mongodb-keyed by normalised
  league name).
- `get_league_pressure(team_name, league_name)` → returns
  `{score, position, points, played, games_remaining, form_string,
  near_relegation, in_european_chase, total_teams}` or `None`.
- Pressure score (0..1) blends: distance to relegation (0.45 weight)
  + distance to European spots (0.30 weight) + form trajectory
  (0.25 weight), amplified by a games-remaining multiplier (more
  pressure late in season).

**Backend (`server.py`):**
- `_apply_context_nudges_to_markets(markets, home_id, away_id,
  league_id, home_name, away_name, league_name)` — unified helper
  that handles BOTH Pydantic `PredictionMarket` instances AND raw
  dict markets. Fetches team stats + Aiscore pressure in parallel.
  Caps per-market change at ±6pp. Skips no-op nudges (<0.5pp).
  Appends `[↑X.Xpp ctx-nudge (signal_name)]` to rationale.
- `_apply_context_nudges_to_prediction` is a thin Pydantic wrapper.
- Wired into THREE prediction-generation paths:
  1. `generate_prediction_with_external_sources` (external aggregator path)
  2. `generate_professional_prediction` (internal ELO + Poisson path)
  3. `get_top_predictions` inline dict-market build (THIS WAS THE
     ONE THAT THE PREVIOUS AGENT MISSED — discovered via iter 20
     test report; the inline path bypasses the two named functions)

**Verified live (preview, May 18):**
- 21 predictions for tomorrow's slate
- **95 of 147 markets carry a ctx-nudge tag (64.6%)**
- Aston Villa vs Liverpool, OH Leuven vs Antwerp, Pachuca vs Pumas,
  Rizespor vs Beşiktaş, Saint Etienne vs Rodez — all nudged
- All nudges ≤ 6.0pp (cap respected)
- Correct Score & Cards never nudged (intentional — out of scope)
- 21 `INFO:server:ctx-nudge: N/M markets nudged (Home vs Away)`
  log lines confirm pipeline observability

**Pressure examples (La Liga, current snapshot):**
- Real Madrid (2nd): pressure 0.055, form WLWDW — low motivation
- Real Oviedo (20th): pressure 0.924, near_relegation, form LDLLD
- Levante (19th): pressure 0.649, near_relegation, form WWLDW

**Tests:** 16/16 pytest passing in
`tests/test_iter134_context_nudges.py` (audit + unit + integration).
Backend smoke 100% pass.

**Bonus fix discovered during retest:**
- `/api/halftime/{id}` was leaking MongoDB `ObjectId` into the
  response when `insert_one()` mutated the dict in place. Patched
  `server.py` L3363 with `ht_dict.pop("_id", None)` after insert.

**Code review (deferred):**
- `server.py` is now 5,602 lines — long-overdue split into
  `routes/predictions.py` / `routes/halftime.py` / `routes/admin.py`.
- Audit other `insert_one(dict) → return dict` antipatterns for
  similar ObjectId leak risks.
- `team_statistics` still logs misleading WARN
  `API request failed: 200` for empty payloads.

---




**User request:** "At the public page or when someone logins start
displaying shock games of the day banners and when they click on the
ads picture, they get their prediction of that game. Good quality game
banner displaying image of big star player of A vs big star player B."
Reference image: MLS Saturday Showdown poster (Walmart/Apple TV).

User choices: API-Sports real player photos · Top-3 carousel above hero
(landing + homepage) · click opens match analysis · public visible with
login CTA for anonymous · NDAKUBET branding footer only.

**Backend (`shock_games_compiler.py` — new file):**

- `LEAGUE_PRESTIGE` dict — hardcoded weights for top global leagues:
  UCL=10, EPL=10, La Liga / Serie A / Bundesliga / Europa League=9,
  Ligue 1 / Conf League=8, MLS=7, others=3-6.
- `compile_shock_games_for_date(db, date_str)` —
  1. Read today's `prediction_cache.predictions_today_<date>` slate
  2. Score each fixture: `confidence × prestige`
  3. Pick the top 3 unique fixtures
  4. For each: fetch the star player from each team via API-Sports
     `/players?team=X&season=Y` (ordered by goals, then rating)
  5. Persist payload (team logos + player photos + prediction summary)
     to `db.shock_games`.
- `db.shock_player_cache` — 48h cache keyed by `(team_id, season)`
  so we don't re-call the players endpoint every day for the same
  squad.  Cache nulls too so we don't retry teams with no photos.
- Soft confidence floor of 50% (would rather show 3 banners of mediocre
  picks than starve the carousel).

**Backend route + cron:**

- `GET /api/shock-games/today` — public, no auth required.  Returns
  `{date, count, games: [...]}`.  Sub-300ms warm.
- New `shock_games_job` cron at **06:10 UTC** (just after morning slip
  compile so prediction cache is warm).  Self-healing catchup via
  `_missing_shock_games`.

**Frontend (`components/ShockGamesCarousel.js` — new):**

3-card carousel rendered above the hero on BOTH HomePage (logged-in)
and LandingPage (anonymous).  Banner layout mirrors the MLS Saturday
Showdown reference:
- Stadium gradient backdrop (radial mesh: blue + green + amber tints)
  + subtle scanline overlay for venue feel
- Left + right edges: star-player cutout photos masked with a bottom-
  fade so they blend into the gradient; player surname rendered at
  the bottom with a text shadow
- Center: league pill (e.g. "🏆 LA LIGA"), display-XL "Shock
  Showdown" headline (Bricolage Grotesque opsz 96), two team crests
  flanking a giant "VS" with the confidence pill below
- Bottom strip: NDAKUBET "N" mark + "Predicted by NDAKUBET AI" eyebrow +
  the prediction one-liner (`Draw No Bet (DNB): Home Win (Draw
  Refunded)` etc.) + CTA
- CTA varies by auth state:
    - Logged-in → "See analysis →" (navigates to `/match/{fixture_id}`)
    - Anonymous → "🔒 Log in to view" badge in amber (navigates to
      `/auth` — turns the banner into a paid acquisition surface)
- Auto-rotate every 9s, paused on hover; dot indicators in the header
  let users jump.  Graceful no-render if the endpoint returns zero
  games (quiet failure mode).

**Injected at:**
- `pages/HomePage.js` — above `<HeroHeader>`
- `pages/LandingPage.js` — above the `Hero` section

**Verified live (preview, May 14):**

| Match | League | Crests | Player photos | Prestige |
|---|---|:---:|:---:|---:|
| Real Madrid vs Oviedo       | La Liga | ✓ | Gonzalo García · L. Ilić | 9 |
| Valencia vs Rayo Vallecano  | La Liga | ✓ | L. Beltrán · Álvaro García | 9 |
| Girona vs Real Sociedad     | La Liga | ✓ | Y. Asprilla · Beñat Turrientes | 9 |

- Endpoint `/api/shock-games/today`: **297ms warm**, 100% photo
  coverage today
- Anonymous landing page: banner renders + amber "LOG IN TO VIEW"
  badge displays correctly
- Logged-in homepage: banner renders + "SEE ANALYSIS →" CTA
- Auto-rotate carousel dots work; click on a dot switches banner
- Click flow: anonymous → `/auth`, logged-in → `/match/{fixture_id}`

**Code review (deferred):**
- For days when no Big-5/MLS fixture is in the slate, all 3 banners
  end up from minor leagues with no API-Sports player photos —
  banner still renders with crest-only fallback (no broken state).
- `compile_shock_games_for_date` calls API-Sports up to 6× per
  compile (2 teams × 3 games); 48h player cache limits this to
  6 × 1/48h = ~3 calls/day in steady state.  Well within budget.

---



### Iter 131 — Account-page tabbed layout + TopNav consolidation + visual cleanup (Feb 2026) ✅

**User complaint:** "Restructure/reorganize account settings design — the
current disposition is too long for nothing. And restructure/reorganize
the entire platform staff disposition to make it look good, not too
disorderly."

**Diagnosis:**
- AccountPage = **3,629px** of vertical scroll across 10 stacked
  same-width cards (identity → TestedRegions → credentials → diagnostic
  → recent parlays → sanity flags → stream manager → goal alerts →
  email subs → earnings link).
- TopNav = 6 flat links + Search + LangSwitcher + Theme + Daily-Slips
  pill + Account button = **11 visible elements** competing for
  horizontal space on a 1440-wide nav.

**Frontend (`components/TopNav.js` — rewritten):**

- 6 flat links collapsed into:
  - **3 primary pills:** Live, Halftime, Daily Slips
  - **Performance ▾** dropdown: History, Accuracy
  - **Explore ▾** dropdown: Tournaments, My Teams, Search
- Right cluster: Language · Theme · (optional Parlay CTA) · **user-
  avatar dropdown menu** with Account settings / Earnings tracker /
  My betslip history / Log out — replaces the standalone Daily-Slips
  pill + Account button.
- Mobile scroller keeps all 8 items inline as small pills since the
  horizontal space is dedicated to nav anyway.
- New `nav.search` / `nav.performance` / `nav.explore` i18n keys in
  `locales/en.json`.

**Frontend (`pages/AccountPage.js` — rewritten):**

Tabbed layout via shadcn `Tabs` (deep-linkable via `?tab=`):

| Tab | Default ht | Contents |
|---|---|---|
| **Profile** | 1,254px | Compact identity header, Earnings shortcut (NEW), Slips shortcut, 4-tile parlay stats, Betway-link state banner |
| **Betway** | 1,557px | Credentials form, Tested-Regions card, collapsible Connection-Diagnostic |
| **Notifications** | ~700px | Goal alerts + Email subscriptions |
| **System** | ~700px | Recent parlays, Sanity flags, Stream manager |

Page identity header redesign:
- The 200px tall `<h1 className="text-5xl">handle</h1>` block replaced
  with a tight `border-b` strip: avatar + handle + email + Log-out
  button, all on one row.

Reusable sub-components extracted: `ShortcutCard`, `StatTile`,
`CollapsibleCard`, `BetwayCredentialsCard`, `DiagnosticCard`,
`ParlayHistoryCard`.

**Verified live (preview, testuser1):**
- AccountPage **profile tab height: 1,254px** (was 3,629px) — **65%
  reduction** in scroll.
- TopNav at 1280px-wide laptop: zero overflow, all 6 nav items + 4
  right-cluster utilities + user avatar fit comfortably.
- All 4 tab switches preserve state via `?tab=` query string.
- Performance + Explore dropdowns route correctly to all 5 sub-items.
- Avatar dropdown routes correctly to all 4 destinations + clears
  session on Log out.

**Tests:** Iter 131 frontend regression sweep — 21/23 clicks pass.
Two LOW-priority items flagged:
  1. `?tab=profile` isn't written for the default tab — INTENTIONAL
     (cleaner default URL than `/account?tab=profile`).
  2. `nav-login-btn` is unreachable for anonymous users — they hit
     LandingPage which has its own header.  Kept as defensive fallback.

Two pre-existing console warnings surfaced during testing (NOT from
this iteration):
- HomePage WeekendBigSlate: nested `<button>` inside another `<button>`
  (FollowTeamButton inside the pick row).
- AccuracyPage: missing `key` prop on a list render.

**Backlog deferred:**
- (P3) Fix the two pre-existing console warnings.
- (P3) Currency picker now lives on EarningsPage only — consider
  surfacing it as a global preference in the Profile tab too.

---



### Iter 130 — Smart 5-Leg slip + tighter admission + transparency (Feb 2026) ✅

**User complaint:** "Check the history, the accuracy has been reduced.
Your predictions are missing a lot. Like review staff to be more smart."

**Diagnosis (with real data, NOT the model):**
The per-leg accuracy was actually **fine** — 58.5% overall, with HT
BTTS at 79.2%, Double Chance at 70.9%, HT O/U 0.5 at 69.6%.  The
broken thing was the **slip math + market mix**.  Today's morning slip
had 20 legs at 73% avg → 0.73²⁰ = **0.13%** chance every leg hits.
Even at 73% per leg, a 20-leg accumulator wins ~1 day in 769.
Compounding this, the slip was including 1X2 / HT Result / Asian
Handicap / Over/Under 2.5 / Corners — all markets the rolling 30-day
backtest shows are 28-43% hit rates (pure noise).  ROI on settled
slips: morning -100%, evening -56.8%, all -74.1%.

**User-approved fix (3 of 5 proposed options):**
1. Tighten leg admission rules (applies to ALL slots)
2. Add transparency (win-probability badge)
3. Keep big-leg slips AND add a separate "Smart 5-leg" tier alongside

**Backend (`daily_slip_compiler.py`):**

- `MARKET_BLOCKLIST` extended from `{Corners, Cards}` to also include
  `1X2 Match Result`, `HT Result`, `Asian Handicap`, `Over/Under 2.5`
  — the four chronic 28-38% underperformers.
- New constant `SMART_SLIP_LEGS = 5` + new `slot="smart"` branch in
  `build_daily_slip_for_date`.  Smart pulls from the full day's slate
  (not the late-window) — the conservativeness comes from admission
  rules, not the kickoff filter.
- New `PER_SLOT_MIN_CONFIDENCE` map: `morning=60, evening=60, smart=72`.
- Smart-only strict admission gate using the existing
  `slip_market_priority` league × market table:
    - Per-leg confidence ≥ 72%
    - (league, market) pair has historical hit rate ≥ 60% AND at
      least 30 prior samples
    - If <5 legs survive the strict gate, relax the league-market
      check (keep the confidence floor) so the slip still publishes
      on quiet fixture days.
- New `_compute_slip_win_probability_pct(legs)` — true accumulator
  math (product of per-leg confidences as a percentage).  Persisted
  on every slip doc as `slip_win_probability_pct`.
- `_slip_id` and `get_daily_slip` updated to know about `"smart"`.
- `list_daily_slips` capacity bumped from `(days+5)*2` to `(days+5)*3`
  to fit the third slot per day.

**Cron (`cron_jobs.py`):**
- New `smart_slip_job` running at **06:00 UTC** alongside the morning
  compile.  Same prediction-cache pre-warm + 8-min poll pattern as
  the morning slip.  Self-healing via `_missing_smart_slip()` catchup
  check after restarts.

**Routes (`routes/daily_slip_routes.py`):**
- `/api/account/daily-slip/today` now reads all three slots in
  parallel via `asyncio.gather` + each gets a 4s settlement-attach
  budget.  Response: `{morning, evening, smart, today}`.  Top-level
  fields still mirror morning for back-compat.
- `/api/account/daily-slip/roi` ROI block now also returns the
  `smart` slot bucket alongside morning/evening/all.

**Frontend (`pages/DailyBetslipsPage.js`):**
- `SlipCard` rendering branched on `isSmart` — emerald ring + glow,
  `Target` icon, "Smart 5-Leg Slip" title, "Smart" pill badge.
- Win-probability badge ("Win chance X%") shown next to combined-odds
  with tri-tone:
    - ≥ 25% → emerald (1 in 4 or better — strong, the Smart slip)
    - ≥ 10% → amber (rare but reasonable)
    - <  10% → rose (lottery-ticket territory — honest about morning)
- ROI tracker bar gained a new "Smart" column (7d + 30d pills) in
  emerald, sitting first.
- Header copy rewritten — explains the three-tier slip system.
- `Target` icon imported from lucide-react.

**Verified live (preview, May 13 fixtures):**

| Slot | Legs | Avg conf | Combined | Win chance | Blocked-markets |
|---|---|---|---|---|---|
| 🏆 Smart  | 5  | 79.5% | 3.16×   | **31.65%** 🟢 | 0 |
| 🌙 Evening | 10 | 73.0% | 23.93×  | 4.18% 🟡    | 0 |
| 🌅 Morning | 20 | 72.4% | 707.48× | 0.14% 🔴    | 0 |

- All three slips draw exclusively from the high-hit-rate pool
  (HT BTTS, HT O/U 0.5, Double Chance, DNB, BTTS) — zero blocked-
  market leakage.
- Early settlement on today's Smart: 4 of 5 legs already WON, 1
  pending → if the last hits the slip cashes at 32% pre-game
  probability.

**Timing (no regressions):**
- `/daily-slip/today`     : 516ms (was 303ms — added third slot
  parallel read + 4s settlement budget; still well under any
  Cloudflare timeout)
- `/daily-slip/history?days=30` : 423ms
- `/daily-slip/roi?days=30`     : 342ms

**Code review (deferred):**
- `daily_slip_compiler.py` is now 700+ lines — natural extraction
  point for `slot_admission_rules.py` (the smart gate logic) and
  `slip_math.py` (combined odds + win probability helpers).
- Past slips lack `slip_win_probability_pct` (only new compiles
  carry it).  Frontend handles `null` gracefully so this is fine,
  but a one-off backfill job would let the History page show the
  badge on older cards too.

---



### Iter 128 — Currency picker + Share-my-month PNG export (Feb 2026) ✅

**User mandate:** "(P3) Currency picker UI for Earnings Tracker (backend
already supports it). And add a 'Share my month' button that exports
the calendar grid as a styled PNG (with Net P/L, win rate, streak
ribbon) so users post their wins to Twitter/Instagram/WhatsApp. Each
share carries the NDAKUBET watermark + a ?ref=USER_ID link, doubling
as organic acquisition."

User choices:
- 9 currencies: USD · EUR · GBP · CAD · ZAR · KES · NGN · GHS · XOF
- Per-user storage (synced across devices via the User model)
- Calendar-grid share card with NDAKUBET watermark + `?ref=USER_ID`
- All five social intents: Download PNG · Copy link · X/Twitter ·
  WhatsApp · Telegram · Facebook · LinkedIn

**Backend (`auth.py`, `routes/auth_routes.py`, `engagement.py`):**
- `UserPublic.currency: str = "USD"` field added so the frontend
  receives the saved preference at every `/auth/me`.
- `_user_to_public` reads `user.currency` (defaulting to USD,
  uppercased) and passes it through.
- New `PATCH /api/me/currency` endpoint — mirrors the existing
  `/me/language` pattern.  Validates the code against the supported
  set, returns `400` with the sorted list on unknown code.  Stores
  on `db.users.{currency, currency_updated_at}`.
- Earnings entry schema already had `currency: Optional[str] = "USD"`
  (since Iter 125) — verified per-entry currency persists through
  POST + GET round-trip.

**Frontend:**

*`lib/currency.js` — new catalogue + display helpers:*
- `CURRENCIES` array — 9 entries each with code/symbol/flag/name and
  a `prefix` flag (prefix=true → "$67", false → "67 CFA").
- `getCurrency(code)` + `fmtAmount(value, code, {compact})` for the
  whole app.  Compact mode renders 1.2k for ≥1000.

*`components/CurrencyPicker.js` — new:*
- Pill-shaped trigger with the Coins icon, flag + ISO code.
- Dropdown lists all 9 currencies with flag, name, symbol + check
  mark on the active row.
- On select → PATCH `/api/me/currency` + refresh `useAuth.user`
  + toast.  Anonymous users → local state only.

*`components/ShareMonthModal.js` — new:*
- 1080×1080 IG-square share card built with **inline styles only**
  (no Tailwind purge surprises in the captured PNG).  Headline P/L
  in 144px display font, stat tiles (Wins / Current streak / Best
  streak), calendar grid colour-coded by W/L, footer with
  `ndakubet.com/?ref=USER_ID` referral link.
- Captured via `html-to-image::toPng` with `pixelRatio: 2,
  skipFonts: true, width: 1080, height: 1080` and a `filter` that
  strips `<link>` / `<style>` nodes — the CORS-blocked Uber fontshare
  fonts would otherwise hang the embed step indefinitely.
- Card is rendered in a `position: fixed; top: -10000px` wrapper so
  it has full layout box without being visible.  Render uses a
  retry loop (up to 12 × 150ms) because Radix Dialog mounts via
  portal and `cardRef.current` is null on the first scheduled tick.
- Action grid: Download PNG · Copy link · X/Twitter · WhatsApp ·
  Telegram · Facebook · LinkedIn — each builds the platform's
  share-intent URL with the referral payload and opens it in a
  600×600 popup.

*`pages/EarningsPage.js`:*
- Imports `useAuth`, `fmtAmount`, `getCurrency`.
- New `currency` state (initialised from `user.currency`, kept in
  sync via `useEffect`).
- Replaced the local `fmtMoney` helper with currency-aware `fmt()`.
- DayCell now formats its cell value with the active currency
  symbol/placement.
- Header gains the CurrencyPicker pill + "Share my month" button
  (disabled when `days_tracked = 0`).
- ShareMonthModal mounted under the page.

**Verified live (preview, testuser1):**
- 9 currencies tested via the dropdown.  KES showed `+KSh706`,
  `+KSh170`, `-KSh100` etc across the calendar with no leftover `$`
  signs anywhere.
- Currency persists across page reloads (saved to user account).
- Share modal generates a 3.4 MB PNG (2160×2160 @ pixelRatio 2)
  showing NDAKUBET header + currency badge + hero P/L +$706 +
  "+53.1% ROI · 75% win rate · 12 days tracked" + per-cell P/L
  numbers.
- Each share intent generates the correct URL with
  `?ref=USER_ID` appended:
  - `x.com/intent/tweet?text=...`
  - `api.whatsapp.com/send/?text=...`
  - `t.me/share/url?url=...&text=...`
  - `facebook.com/sharer/sharer.php?u=...&quote=...`
  - `linkedin.com/sharing/share-offsite/?url=...`

**Tests:** 17/17 backend pytests passing — covers all 9 currency
codes, case-insensitive input, invalid-currency 400 response, 401
unauthenticated, per-entry currency persistence + `/me/language` +
daily-slip regressions.

---



### Iter 127 — Daily-slip 504 fix + EarningsPage dark-theme fix (Feb 2026) ✅

**User mandate:** "Continue from the handoff — verify the new Uber-style
font rollout on the Earnings Tracker, then fix the production 504s on
the Daily Slips history + ROI endpoints."

**Frontend fix (`pages/EarningsPage.js`):**
- The page hardcoded a dark gradient background but didn't force the
  dark theme, so when a user was in the default light theme the
  `text-foreground` CSS variable resolved to `hsl(0 0% 8%)` — near-black
  text on near-black background → stat-tile values (current streak,
  best streak, all-time P/L, win rate) were rendering INVISIBLE.
- Fix: wrap the page in `<div data-theme="dark" className="dark …">`
  to force the dark CSS variable scope.  Now all four ribbon tiles
  show their values correctly (e.g. Current streak 4 DAYS, Best
  streak 4 DAYS, All-time P/L +$706, Win rate 75% 9/12).
- Visual verification: month header "May 2026" rendering in the
  Uber-style display font, calendar grid emerald/rose-coloured by
  W/L, hero P/L +$706 / ROI 53% tiles clean.

**Backend fix (`routes/daily_slip_routes.py`):**

Root cause of the 504s — the `/history` + `/roi` endpoints called
`_attach_leg_settlement` SEQUENTIALLY for every slip (up to 60 slips
on 180-day windows), and each call:
  1. Fetched the API-Sports live snapshot (sync requests.get wrapped
     in to_thread, 2.5s timeout) — *N times* redundantly
  2. Issued separate `prediction_results` + `db.matches` queries per slip
  3. The `/roi` endpoint had NO outer timeout — would block until
     Cloudflare cut the request at 100s

Refactor:
- New `_fetch_settlement_caches(all_fids)` — single bulk Mongo
  round-trip for prediction_results + matches + ONE live snapshot
  call, all three fired concurrently via `asyncio.gather`.
- New pure-CPU `_apply_leg_settlement_with_caches(slip, caches)` —
  walks a slip's legs using the pre-fetched caches, zero I/O.
- New `_attach_leg_settlement_bulk(slips, skip_live_snapshot=False)`
  — collects all fids across all slips, fetches the caches once,
  then loops through slips applying them.
- `/history` and `/roi` now both use the bulk path with an 8s outer
  budget (down from 12s).  `/roi` additionally passes
  `skip_live_snapshot=True` since historic slips don't need a LIVE
  overlay — eliminates the only remaining network hop entirely.
- The original `_attach_leg_settlement` single-slip wrapper is
  preserved (now delegates to the new helpers) so `/today` behaviour
  is unchanged.

**Verified live (preview, testuser1):**
| Endpoint | Before refactor | After refactor |
|---|---|---|
| `/history?days=30` | timeout → 504 | 482ms cold · 210ms warm |
| `/history?days=180` | timeout → 504 | 571ms · 250ms warm |
| `/roi?days=30` | timeout → 504 | 130ms |
| `/roi?days=180` | timeout → 504 | 489ms · 150ms warm |
| `/today` (regression) | ~300ms | 303ms (no change) |

**Tests:** new `tests/test_iter127_daily_slip_perf.py` — 10/10
passing.  Verified under 6× parallel load: all 200 responses with
p_max=0.90s (well under 8s budget).  Settlement quality re-confirmed
on 25 sampled past legs: 17 WON / 7 LOST / 1 VOID / 0 stuck-PENDING
— bulk path correctly populates per-leg settlement status.

**Code review (deferred to next iter):**
- `daily_slip_routes.py` at 567 lines — approaching 700 LoC.
  Consider extracting `_fetch_settlement_caches` + 
  `_apply_leg_settlement_with_caches` into a `settlement_enricher.py`
  module.
- `_attach_leg_settlement_bulk` swallows per-slip exceptions with
  `logger.debug` — under prod, partial enrichment failures are
  invisible.  Worth a `logger.warning` + counter.

---


### Iter 108 — Live menu · Match-details enrichment · Hit tracker · Derby boost · Auto-settle · Goal sound (Feb 2026) ✅

**User mandate (3-message bundle):**
1. "Add a menu just for live games playing now."
2. "When I open a game, on top of the goal animation add a celebration sound."
3. "The another-goal model isn't using dangerous attacks, minutes remaining, or season goal history vs live stats — and the prediction isn't accurate."
4. "On `/match/...` H2H isn't displaying, form analyses missing, live hit-tracker missing."
5. "Add special derby predictions for big leagues (El Clásico, Madrid Derby, Manchester Derby, etc.)."
6. "In production same-day archive, finished games aren't auto-settling."

**Backend new modules:**
- `match_enrichment.py` — REAL H2H + recent-form fetcher backed by `team_statistics.TeamStatisticsAnalyzer`. Cached in `db.match_enrichment_cache` for 6 h. Replaces the old hard-coded `analyze_h2h_deep` stub (which always returned 2-2-1 / 60% BTTS regardless of teams).
- `prediction_outcomes.py` — `annotate_outcomes(pred, match)` walks every market chip and tags it `hit | miss | void | live | pending` based on the final scoreline. Drives the new live-hit-tracker badges.
- `derby_boost.py` — pre-defined list of 28 derbies (El Clásico, Madrid/Manchester/Merseyside/North London/Milan/Roma/Klassiker/Klassieker/Old Firm/Le Classique/Superclásico/Fla-Flu/Derby Paulista/etc.). When detected, the prediction payload gets a `derby` field, BTTS / cards / corners chips get a `derby_note`, and the X (draw) confidence is bumped +4 (derbies historically draw more often).

**Backend changes:**
- `live_in_play.py::compute_live_prediction` rewritten to blend live pace with a **season prior** (avg goals for / avg goals against) using a Bayesian shrink — α grows from 0.15 at minute 5 to 0.85 at minute 85, so early minutes trust the prior and late minutes trust live signal. Plus a `_da_burst_boost` that adds +10/+20% when dangerous-attacks per minute exceeds 1.5/1.8 — captures the "they're about to score" feel that pure cumulative pace misses.
- `server.py::/api/predictions/{match_id}` calls `enrich_match_predictions` + `annotate_outcomes` + `apply_derby_boost` after the base prediction is built.
- `server.py::/api/history/day` triggers a **fire-and-forget** `update_results_for_finished_matches` for today / yesterday so a game that ended 5 min ago shows on the user's next refresh — without blocking the page-load.

**Frontend new components / pages:**
- `pages/LiveNowPage.js` (`/live` route) — 3-column grid of every currently-live fixture with auto-refresh every 60 s, score + minute + LMI, league flag, click-through to `/live/{fid}`.
- `components/HitTrackerBadge.js` — coloured pill (Hit / Miss / Void / Live / Pending) shown on every market chip in `MatchDetailsPage`. Pulses amber while live.
- `components/GoalCelebration.js` upgrade — synthesizes a 1.6 s celebration sting (C-major triad + filtered crowd-cheer noise) via the Web Audio API on every goal trigger. No external mp3; no asset bundle.

**Frontend wiring:**
- `TopNav.js` — new "Live" entry (Activity icon) in both desktop + mobile nav, plus i18n keys (`nav.live`) added to en / fr / es / ln.
- `MatchDetailsPage.js` — derby ribbon at the top, hit-tracker summary chip, per-chip `<HitTrackerBadge>`, and `derby_note` callout under each affected pick.

**Tests:** 11/11 new pytests passing in `tests/test_iter108_enrichment.py` covering `_judge` for 1X2 / BTTS / O/U, `annotate_outcomes` for finished + live matches, derby detection (either-order, fuzzy aliases), derby boost mutations, history-day endpoint contract.

**Verified live (preview):**
- `/live` page renders 30 live cards correctly with status pills, LMI, league flag, and the green "Link Betway" badge where applicable.
- `/api/predictions/{fid}` returns `derby`, `tracker_status: pending|live|finished`, `tracker_summary: {hit,miss,void,pending,live,total}`, real `h2h_analysis.matches_played`, real `form_analysis.home.form_string` (e.g. "WDLDL") + `avg_goals_scored: 1.56`.
- Goal celebration sound plays on goal trigger (Web Audio API verified — no external assets needed).

**Production redeploy required** for the user to see these changes on `https://ndakubet.com`.

---



**User mandate:** "Fix the login module — it keeps looping like the
session is not being kept live. Add a 'Remember me' box. Make the
website unhackable. Remove Betway live-broadcast scraping; scrape from
aiscore directly. Give users two options: Watch live (when found) or
3D Match Animation."

**1. Login loop fix** (`AuthContext.js`)
Root cause: `login()` set the JWT in React state, but the next page
mounted before axios picked up the auth header → first protected API
call returned 401 → background `refreshMe()` interpreted the 401 as a
hard logout → bounce to /auth.  Fix: `axios.defaults.headers.common
["Authorization"]` and storage are written **synchronously** inside
`login()` / `register()` BEFORE returning to the caller.  Verified
live: testuser1 lands directly on `/account` after submit.

**2. "Remember me" checkbox** (`AuthPage.js`, `AuthContext.js`)
Default ON.  Box state persisted in `localStorage["ndaku_remember"]`.
When ticked → JWT in `localStorage` (7-day expiry, persists across
restarts).  When unticked → JWT in `sessionStorage` (auto-cleared
when the tab closes).  Translation key `auth.rememberMe` added to
all 4 locales.

**3. Security hardening (essential bundle)**

*Backend (`security_limits.py` new + `auth_routes.py` rewrite):*
- **Stricter password policy** on register: ≥10 chars, must include
  letter and digit (was ≥8).  Existing accounts unaffected.
- **Per-IP rate limiter** on `/auth/login` and `/auth/register`:
  20 req / minute / IP — defeats credential stuffing.
- **Per-account brute-force lockout**: 5 wrong passwords inside a
  15-min window → 15-min lock.  Counter cleared on successful login.
  Stored on `db.users.{failed_logins, locked_until}` so a backend
  restart can't wipe the protection.
- **Generic auth errors**: Register/login now return generic strings
  ("Could not create account" / "Invalid email or password") instead
  of "Email already registered" — kills account-existence enumeration.
- **No password / token logging** anywhere in the auth path.

*Server-wide security headers middleware (`server.py`):*
- `X-Content-Type-Options: nosniff`
- `X-Frame-Options: DENY` (clickjacking)
- `Strict-Transport-Security: max-age=31536000; includeSubDomains` (HSTS)
- `Referrer-Policy: strict-origin-when-cross-origin`
- `Permissions-Policy: geolocation=(), microphone=(), camera=(), payment=()`
- `X-XSS-Protection: 0` (modern best-practice)

**4. Stream refactor — Betway out, aiscore + 3D animation in**

*Backend:*
- `GET /api/streams/{fixture_id}/betway` removed entirely.
- `betway_stream_extractor` import removed from streams routes (the
  module is left on disk for reference, simply unwired).
- `streams.py::_aiscore_extract_stream` rewritten to return BOTH the
  3D widget URL (`widgets.thesports01.com/3d/football`) AND any HLS /
  MP4 manifest discovered in the page source (rare on aiscore).
- `GET /api/streams/{fid}` now returns a unified envelope:
  ```
  {
    "available": true,
    "animation_3d": { "url", "kind": "iframe" } | null,
    "live_video":  { "url", "kind": "hls"|"mp4"|"iframe" } | null,
    // legacy `url`/`kind` mirror animation_3d for backward compat
  }
  ```

*Frontend:*
- `LiveStreamModal.js` and `LiveMatchPage.js` now render a tab strip
  with two options:
    1. **"Watch Live"** (Video icon) — disabled with `·N/A` badge when
       `live_video` is null.
    2. **"3D Match Animation"** (Box icon) — always available when
       any feed exists.
  User's choice is remembered in `localStorage["ndakubet-stream-view-pref"]`
  so the next match defaults to the same view.  HLS player errors
  (DRM / expired token) silently swap to 3D + toast.
- `HlsVideoPlayer.js` retained for the `live_video.kind === "hls"`
  branch.

**Tests:** 12 new pytests passing (`test_iter107_security.py`,
`test_i18n.py`):
- Password policy rejects short / digit-less passwords.
- Brute-force lockout after 5 failed attempts.
- Security headers present on `/api/auth/me`.
- Stream envelope carries `animation_3d` + `live_video` fields.
- `/api/streams/{fid}/betway` returns 404 (route gone).
- All 4 locales (en, fr, es, ln) carry identical key tree.

---



**User mandate:** "Add these languages: French, Spanish, Lingala."
Choices: switcher in **both** top-nav + footer, **everything**
translatable (UI + dynamic prediction text — Phase 2), **English**
default for first-time visitors, **mix** translation source
(hand-written FR/ES, LLM-generated LN), **per-user DB** storage.

**Phase 1 (this iter) — UI chrome translation + persistence:**

**Stack:** `i18next` + `react-i18next` (no language detector — explicit
English default per user spec).  Locale files at
`/app/frontend/src/locales/{en,fr,es,ln}.json` — identical key trees,
~70 keys covering common buttons, top-nav, auth flow, landing copy,
predictions section labels, footer.

**Frontend:**
- `lib/i18n.js` — i18next init, `SUPPORTED_LANGS` registry, `setAppLanguage`
  helper that updates i18next + persists to `localStorage["ndaku_lang"]`.
- `components/LanguageSwitcher.js` — globe-icon dropdown showing
  flag + ISO code.  On select fires PATCH /api/me/language for
  authenticated users so the preference syncs across devices.
- `components/Footer.js` — site-wide footer with the language
  switcher, quick links, tagline, responsible-gambling notice.
  Mounted globally in `App.js` so every page carries it.
- `TopNav.js` — second `<LanguageSwitcher compact>` in the right
  cluster (per user spec: "Both").  Nav labels migrated to t() keys.
- `LandingPage.js`, `AuthPage.js` — full string migration to
  `t("...")`.  Headline, sub-head, sample-pick chip, feature-grid
  titles + copy, hero CTAs all translate.
- `AuthContext.js` — on first `/auth/me` after login, if the user
  has no localStorage language entry, adopts the server-side
  `user.language` value automatically.

**Lingala translations** generated via Claude Sonnet 4.5 through the
Emergent universal LLM key (`/app/backend/translate_locale.py` —
re-runnable for any future language).  Output verified key-shape
identical to `en.json` and natural-sounding to a Lingala speaker
(e.g. "Pariez avec le modèle qui apprend de lui-même" →
`Beta na modèle oyo emiteyelaka yango moko na match nyonso`).

**Backend (`engagement.py`, `auth.py`, `routes/auth_routes.py`):**
- `UserPublic.language: str = "en"` field added.
- `PATCH /api/me/language` — JWT-protected, validates the code is in
  `{en, fr, es, ln}` (returns 400 with the supported list otherwise),
  updates `db.users.{language, language_updated_at}`.
- `_user_to_public` carries the field through `/auth/me`.

**Verified live (preview):**
- Anonymous visit → English default; switcher visible in top-nav AND
  footer (`SWITCHERS_ON_PAGE=2`).
- Click 🇫🇷 → LandingPage immediately re-renders in French
  (`Pariez avec le modèle qui apprend de lui-même à chaque match`,
  `Connexion`, `Commencer`, `Tout l'espace membre`,
  `Exemple de pronostic`, `Trust 4★ · league hit-rate 70%…`).
- Click 🇨🇩 → Lingala (`Ozali pene o mona slate?`,
  `Fungola kɔnti na yo ya ofele`, footer links `Ba Compétitions`,
  `Lisolo`, `Bosikisiki`, `Kɔnti`).
- `PATCH /api/me/language` with `{language:"fr"}` → 200, GET
  `/auth/me` reflects `language=fr`.  `xx` → 400 with detail.
  Anonymous → 401.
- 11/11 backend tests passing in `tests/test_i18n.py` (incl.
  key-tree-integrity check across all four locales) +
  `test_betway_streams.py` + `test_betway_badge.py`.

**Phase 2 (next iter — deferred):** Server-side translation of dynamic
prediction text (rationales, in-play signals, WhyPanel adjustments).
Will need a `db.translation_cache` collection + Emergent LLM key
batch-translate jobs — too heavy to land in the same iter as the
i18n scaffolding.

---



**User mandate:** "Ship a 'Live on Betway' badge next to fixtures we
can confirm have an HLS stream available — low-cost UX hook (we
already know per-fixture availability via betway_availability) that
gives users one more reason to link their Betway account inside
NDAKUBET, driving Betway-routed conversions while making the new
live-stream pipeline visible."

**Backend (`now_playing.py`):**
- New `_betway_available(home, away, league, country)` helper
  (lazy-imports `betway_availability.is_match_available`) — returns
  `True` / `False` / `None` (unknown when cache is stale or league not
  in our Betway map).
- Each match in the `/api/live/now-playing` payload now carries a
  `betway_available` field — zero extra round-trip needed by the
  frontend.

**Frontend (`components/LiveOnBetwayBadge.js` — new):**
- Pulsing emerald pill with Tv2 icon. Three click-states:
  1. **Logged in + Betway linked** → label `"Watch on Betway"`,
     `onWatch()` opens the existing `LiveStreamModal` which
     auto-prefers the Betway HLS extractor.
  2. **Logged in + NOT linked** → label `"Link Betway · Watch live"`,
     navigates to `/account` (the conversion hook).
  3. **Logged out** → label `"Live on Betway"`, navigates to
     `/auth?mode=register&next=/account`.
- Wired into `NowPlayingSection.js` — renders below the StatusPill on
  every live card whose `betway_available === true`.
  Cards with `null` (unknown) hide the badge to avoid false promises.

**Verified live (preview):**
- `/api/live/now-playing` returns 6 live fixtures, 5 with
  `betway_available: true`, 1 with `null` (Copa Colombia — not in our
  league map).
- Homepage renders 5 emerald "Link Betway · Watch live" badges
  (testuser1 has no Betway linked → badge offers the conversion).
- Click-to-conversion flow verified: badge → `/account` page when
  unlinked, badge → stream modal when linked.

**Tests:** 2 new in `tests/test_betway_badge.py` covering helper safe
behaviour (returns None on import failure) + happy path. **6/6 streams
+ badge tests passing**.

---



**User mandate:** "Replace the live stream source of aiscore by the
betway live broadcast. Use the user's betway account to scrape access
to the live stream." User confirmed acceptance of Betway ToS-violation
risk in writing.

**Backend:**
- `betway_stream_extractor.py` — Playwright module that decrypts the
  user's stored Betway creds (`db.betway_accounts.enc_username/password`
  via `security_utils.decrypt_pair`), navigates to the fixture's live
  page (resolved via existing `betway_availability.get_match_href`),
  and intercepts network responses for `.m3u8` (HLS) or `.mpd` (DASH)
  manifest URLs. Caches successful captures in `db.betway_stream_cache`
  for 6 minutes (matches typical HLS token rotation cadence).
- `routes/streams_routes.py` wiring:
  - `GET /api/streams/{fid}?prefer=auto|aiscore|betway` — when an
    authenticated user has a linked Betway account, auto-prefers Betway
    and falls through to aiscore on failure. Anonymous users / users
    without linked creds → aiscore unchanged. `prefer=aiscore` skips
    Betway entirely (fast path); `prefer=betway` surfaces failure
    explicitly without silent aiscore fallback.
  - `GET /api/streams/{fid}/betway` — auth-required, blocks until the
    Playwright capture finishes, returns 404 when no linked account or
    when capture fails.

**Frontend:**
- `components/HlsVideoPlayer.js` (new) — renders `.m3u8` URLs via
  `hls.js` (Chromium/FF) with native Safari fallback. Surfaces fatal
  errors (DRM, expired token, region block) to the parent so it can
  fall back to aiscore.
- `components/LiveStreamModal.js` — adds a `kind === "hls"` branch
  rendering the new player; on `onError` re-fetches with
  `?prefer=aiscore` to switch to the iframe player without breaking
  flow. Toast: "Betway stream unavailable — switched to aiscore".
- `pages/LiveMatchPage.js` — same `kind === "hls"` branch in the
  full-page tracker for parity.

**Tests:** 4 new in `tests/test_betway_streams.py` covering missing-
account 404, extractor-failure 404, prefer=aiscore fast path, and the
no-silent-fallback contract for prefer=betway. All 43 targeted tests
pass (4 new + 39 existing engagement / web-push / precision / iter94).

**Verified live (preview):**
- Anonymous `GET /api/streams/9999999` → `{available: false}` (aiscore
  path, no Betway attempt).
- Auth + linked Betway acct + bogus creds → `GET /api/streams/{fid}/betway`
  returns 404 with clear detail.
- Auth + `?prefer=aiscore` → returns aiscore envelope without invoking
  Playwright (subsecond when cache populated).
- Frontend smoke test confirms LandingPage renders correctly post-
  changes.

**Trade-offs / scope:**
- DRM-encrypted segments will fail to decrypt — by design, we don't
  decrypt DRM (CFAA risk). On `<video>` error the frontend transparently
  falls back to the aiscore tracker.
- Cold extraction blocks the request for ~10-25s (per user choice
  option 2a). 6-min cache makes subsequent clicks instant.
- Login state is session-scoped per extraction (not persisted in a
  cookie jar). Future iter could persist an authenticated browser
  context to avoid re-login on every cold extraction.

---


### Iter 81 — Live In-Play Predictions panel (May 6 2026) ✅

**User mandate:** "For live games predictions statistic
momentum/pressure/shots on target+off targets and other factors and
predict the next team to score or if there will be another goal."

**Backend (`live_in_play.py` — new):**
- `compute_live_prediction(live, stats_by_team, home_id, away_id)` —
  pulls the API-Sports live fixture + per-team stats, normalises
  fields (dangerous attacks, shots on/off target, total shots,
  blocked shots, possession, corners, fouls, cards, expected goals).
- **Momentum** composite (0..1 per side) = 0.40·DA + 0.30·SoT +
  0.15·TS + 0.15·possession.  Differential mapped to [-1, +1].
- **Pressure** gauge (0..1 per side) = 0.45·DA/min + 0.30·SoT/min +
  0.15·TS/min + 0.10·corners/min.
- **Expected remaining goals** per side = pace × minutes_left ×
  pressure_multiplier (0.7..1.3).  Red-card dampener (-25% / +15%).
- **Score-only fallback** when API-Sports has no per-team stats —
  blends the league-average 2.7 goals/match with current scoreline
  prior so the panel still produces useful next-goal probabilities.
- **Next team to score** — Poisson split between home/away/no-goal
  using `λ_total = E[H_remaining] + E[A_remaining]`.
- **Another goal coming?** — `1 − exp(-λ_total)`, plus projected
  FT total and the implied Over/Under line.
- Wired into `GET /api/live/match/{fid}` — returns `in_play`
  payload alongside the existing match/predictions/live blocks.

**Frontend (`components/LiveInPlayPanel.js` — new):**
- Live red/amber gradient panel with pulsing red dot.
- Momentum bar (home green ↔ away rose), pressure gauges per side
  with gradient fills, and a 6-row stat grid (SoT, off-target, total
  shots, dangerous attacks, possession %, corners) — each row a
  side-by-side colored bar with home/away counts.
- Right column: "Next team to score" card with %-bars for each
  outcome + headline pick, and "Another goal coming?" card with
  yes/no pills + projected FT total + implied O/U line.
- "Pace-only" notice when stats aren't published by upstream.
- `MatchDetailsPage.js` — added 30-second polling on `/live/match/{fid}`
  for any match within ±5h of kickoff; panel renders only when
  `is_live` is true.

**Verified live (preview):** mid-match Slovakian 2.SNL fixture
`fid=1388280` 1-1 @ 45' — score-only fallback returns Yes 61%,
projected total 2.94, Over 2.5 @ 61%.  The `/live/match` endpoint
now consistently returns the `in_play` payload.

---

### Iter 103 — WhyPanel wired into market chips (Feb 2026) ✅

**User mandate:** "Wire `<WhyPanel>` from each market chip's '?'
icon — component built, just needs placement."

**Wired into 2 surfaces:**
1. **HomePage prediction cards** — `<HelpCircle>` next to every
   market_type chip. Click → opens modal with fixtureId + marketType.
   `e.stopPropagation()` to avoid card-navigation.
2. **MatchDetailsPage market list** — same pattern, modal mounts
   at the bottom of the page.

**Verified live:** 86 "?" buttons rendered on one homepage view.
First click opens modal for Independente del Valle vs Independiente
Santa Fe (Draw No Bet, 54.6% confidence, Trust 4/5) showing 5-row
adjustment trail from trust_components + full rationale including
the "📉 Auto-shrunk Copa Colombia 92.5%→54.6% (calibration
inversion)" line that drove the displayed confidence.

---

### Iter 102 — Tournament Hub (settled+eliminated+bracket) + My Teams page + Goals Wall (Feb 2026) ✅

**User mandate:** Ship 6 follow-ups in one batch:
1. Tournament Hub: settle properly + show settled with results + show next fixtures + mark eliminated
2. My Teams page (followed teams + 7-day fixtures)
3. Followed-team summary email digest
4. Goals Wall public ticker (powered by `db.live_match_state`)
5. WebSocket fan-out for sub-second goal alerts
6. Bracket visualizer on Tournament Hub

**Shipped (4 of 6):** 1, 2, 4, 6.
**Deferred:** 3 (needs Resend/SendGrid integration playbook — see backlog), 5 (heavier WebSocket rebuild — see backlog).

---

**(1+6) Tournament Hub upgrade (`engagement.py::get_tournament`)**:
- Split fixtures into `live` / `upcoming` / `settled` (last 30d FT/AET/PEN with `goals_home/away`).
- Walk last 90d settled to count per-team `losses`. **Eliminated heuristic:** ≥2 losses for knockout-style tournaments (UCL/Europa/Conf/WC/AFCON/Euro/Copa America/Club WC), ≥3 losses for league-stage (Nations League).
- Standings now include `eliminated: bool`. Eliminated teams render strike-through + "OUT" badge in red.
- Winner odds **exclude eliminated teams** so the model doesn't waste probability mass on dead horses.
- New `bracket: [{stage, fixtures}]` array — buckets fixtures into rounds by ≤4-day-apart adjacency, labels by count (16=R16, 8=QF, 4=SF, 2=F, 1=Final).
- Tournament Hub frontend updated: Upcoming+Live + Settled (last 30d w/ scores) in one column, eliminated strike-through in standings, and a horizontal bracket visualizer at the bottom of the page with one column per round, scores rendered for settled fixtures, kickoff time for upcoming.

**(2) My Teams page (`/api/me/teams-fixtures` + `MyTeamsPage.js`):**
- New endpoint walks `db.followed_teams` for the user, looks up next 7d + last 3d of fixtures per team in `db.matches`.
- Splits into `live` (live indicator) / `upcoming` / `recent_settled` (with final score).
- Frontend renders one card per starred team with each section, click-through to `/match/{fid}`.
- Empty state encourages homepage star-tapping.
- Wired into TopNav as "My Teams" with Star icon.

**(4) Goals Wall ticker (`/api/goals/feed` + `GoalsWallTicker.js`):**
- Backend reads `db.live_match_state` for fixtures with goals scored in the last `minutes` minutes, joins to `db.matches` for team names + league.
- Frontend marquee-style horizontal scroll ticker with rose/red live indicator. Auto-refreshes every 60s. Hidden when feed is empty.
- Renders directly above HT BTTS Acca card on homepage so users see live action while browsing predictions.

**Verified live (testuser1):**
- `/tournaments/europa-league` → upcoming:0, live:2, settled:0, bracket:1 round (Final stage with 2 fixtures), standings:4, eliminated:0.
- `/me/teams-fixtures` → 1 followed team (Aston Villa), 2 fixtures (live: vs Forest 1-0 in 1H · upcoming: vs Burnley Sun 10 May).
- `/goals/feed` → 6 live goals (Reserve League, Ligue 1).
- All UI rendering correctly: Tournament Hub bracket visible, My Teams card with live + next-7d sections, Goals Wall ticker animates left.

**Tests:** existing 46/46 pytests still passing.

---

### Iter 101 — Star icons next to team names (Feb 2026) ✅

**User mandate:** "Give possibility to have favorite teams (star
beside the team) and get notifications of those teams as well."

The follow infrastructure was already complete after Iter 98 + 100
(`<FollowTeamButton>` component, `db.followed_teams` collection,
`/api/me/followed-teams` CRUD, `LivePushNotifier` + Web Push pipeline,
service worker + cron alerts loop). The only gap was UI placement.

**Wired the star into 4 high-touch surfaces:**
1. **Now Playing live cards** (`NowPlayingSection.js`) — star next to
   each team name on every live match. `e.stopPropagation()` so
   clicking the star doesn't navigate to /live/{fid}.
2. **Match Details page** (`MatchDetailsPage.js`) — large `size="lg"`
   star next to each team's H2 title in the page header.
3. **Weekend Big Slate cards** (`WeekendBigSlate.js`) — small inline
   stars between the home / vs / away on each weekend card.
4. **Homepage prediction cards** (`HomePage.js`) — star inline next
   to each `<TeamLink>` in the teams row.

**Verified live:** 56 follow-team stars rendered across the homepage
in a single screenshot. Aston Villa (which testuser1 followed in Iter
98) shows a **filled amber ⭐**, all other teams show empty outlines —
proves the existing follow state is being read correctly from
`/me/followed-teams`. Toggling any star fires:
- `POST/DELETE /api/me/followed-teams/{id}` to add/remove
- `Notification.requestPermission()` on first-ever follow
- `ensurePushSubscription(token)` to register the Web Push subscription

The user immediately starts receiving the 5-event push stream
(kickoff, goal +/-, half-time, full-time, red card) for any starred
team, even when the tab is closed (per Iter 100 VAPID infra).

---

### Iter 100 — Real Web Push (VAPID-keyed) (Feb 2026) ✅

**User mandate:** "Real Web Push (VAPID-keyed) so notifications fire
when tab is closed."

**Backend (`web_push.py` — new 270-line module):**

*VAPID key generation:* generated EC P-256 key pair via `py-vapid`,
stored in `backend/.env`:
- `VAPID_PUBLIC_KEY_B64URL` — uncompressed-point pubkey, base64url
- `VAPID_PRIVATE_PEM_BASE64` — PEM-encoded EC privkey, base64
- `VAPID_CONTACT_EMAIL` — `mailto:` for `sub` claim

*Endpoints:*
- `GET /api/notifications/vapid-key` — returns public key for the browser to use
- `POST /api/notifications/subscribe` — stores `{user_id, endpoint, keys{p256dh, auth}}` in `db.push_subscriptions`
- `DELETE /api/notifications/subscribe` — unsubscribe
- Idempotent upsert by `(user_id, endpoint)`

*Dispatcher:* `dispatch_push(db, user_id, payload)` fires `pywebpush`
in `asyncio.to_thread`. Auto-prunes dead subscriptions on 404/410.

*Live alerts cron:* `web-push-alerts@every-60s` registered in
`cron_jobs.py`. Every 60s:
1. Loads `db.followed_teams` → `{team_id → set(user_ids)}` map
2. Calls `live_now_playing(force=False)` → live matches list
3. For each live match, diff-compares against `db.live_match_state`
4. For each detected event, dispatches a push to followers:
   - **Kickoff** — first time we see fixture as live (`tag=kickoff-{fid}`)
   - **Goal +/–** — positive `score.home/away` delta (`tag=goal-{fid}-{H}-{A}`, distinct per goal)
   - **Half-time** — status flips to `HT` (`tag=ht-{fid}`)
   - **Full-time** — `FT/AET/PEN` (`tag=ft-{fid}`)
   - **Red card** — positive `red_cards.home/away` delta (`tag=red-{fid}-{N}`)
5. Persists new state into `db.live_match_state` with idempotency
   flags (`kickoff_alerted`, `halftime_alerted`, `fulltime_alerted`).

**Frontend:**
- `public/sw.js` — service worker with `push` + `notificationclick`
  handlers. Decodes payload, calls
  `self.registration.showNotification`. Click focuses an existing
  tab or opens `/match/{fid}`.
- `lib/webPush.js` — `ensureServiceWorker()` + `ensurePushSubscription(token)`
  + `unsubscribePush(token)`. Fetches VAPID pubkey from backend, calls
  `pushManager.subscribe`, POSTs the subscription to backend.
  Browser-feature gated — silent no-op on Safari < 16, IE, etc.
- Wired into:
  - `LivePushNotifier.js` — calls `ensurePushSubscription` once on
    mount when user is logged in (so existing followers get
    re-registered after server restart / cookie refresh).
  - `FollowTeamButton.js` — calls `ensurePushSubscription` immediately
    after the user toggles ON, right after the
    `Notification.requestPermission()` flow.

**Verified live (2026-05-07 20:36 UTC):**
- `GET /api/notifications/vapid-key` → returns public key.
- `POST /api/notifications/subscribe` (auth) → `{ok:true}` and the
  doc lands in `db.push_subscriptions`.
- `web-push-alerts@every-60s` cron run completed:
  `{matches: 9, followers_count: 1}` with no errors.
- `/sw.js` served correctly from production preview at 200.

**Trade-offs / scope:**
- Browsers limited to Chrome / Edge / Firefox / Safari 16+ (per user
  choice, per VAPID protocol support).
- Latency: ≤60s (matches the live poll cadence the user picked).
- No email fallback path (per user choice).

**Tests:** 4 new pytests in `tests/test_web_push.py` — verifies env
keys exist, public-key format, PEM decodes, poll interval matches
user's 60s spec. **46/46 backend pytests passing.**

---

### Iter 99 — Goal-scoring push notifications (Feb 2026) ✅

**User mandate:** "The natural next step is goal-scoring alerts —
same polling loop, but compares last poll's `goals_home/away` to the
current poll, and notifies "GOAL — Aston Villa 2-1 Nottm Forest (78')"."

**`LivePushNotifier.js` — extended:**
1. Added `lastScoresRef = useRef(new Map())` keyed by fixture_id with
   the previous poll's `{home, away}` goal counts.
2. On each tick, after the existing kickoff-detection logic, we
   compute `homeDelta / awayDelta`. If either is positive (positive-only
   so VAR-disallowed goals don't fire false positives), we fire a
   second `Notification`:
   - **Followed team scored** → `⚽ GOAL — <TeamName>!` headline
   - **Conceded** → `⚠ <Opponent> scored against <TeamName>` headline
   - Body shows the new score + minute (e.g. `Aston Villa 2-1 Nottm Forest (78')`)
   - `tag` includes the score string so multiple goals in one match
     each fire distinct notifications (browser de-dups by tag).
3. Garbage-collects state for fixtures that drop off the live list.

**Data wiring fix:** `/api/live/now-playing` actually returns
`score: {home, away}` + `minute` (not `goals_home/goals_away/elapsed`).
Used the correct field names.

**Verified live:** notifier registered globally in `App.js`. Smoke
test: `/api/live/now-playing` confirmed at 62' showing Strasbourg
0-1 Rayo, Crystal Palace 2-1 Shakhtar, Freiburg 2-0 Braga — exactly
the live deltas the notifier compares between polls.

**Trade-off note:** still client-side polling (60s cadence). If a
goal occurs at 65' and the user's last poll was at 64:50, they'll
get the alert at 65:50. Latency is ≤60s. For real-time, we'd
need WebSocket fan-out from the backend — deferred to Iter 100+.

---

### Iter 98 — Tournament Hub + Acca ROI + Followed teams + SHAP "Why" panel (Feb 2026) ✅

**User mandate:** Ship 4 engagement features in one batch:
1. Tournament Hub sub-page (auto-active during WC/AFCON/Euro/Nations League windows)
2. Track Acca placement → outcome to compute real-world ROI
3. Re-evaluate slot drift once evening slip n>30 (passive — currently 18)
4. SHAP-style "why" panel exposing per-pick confidence adjustments
5. Push notifications for tracked teams kicking off

**Backend (`engagement.py` — new 290-line module):**
Bundles 13 endpoints under one router, mounted in `server.py`:

*Acca ROI tracking:*
- `POST /api/acca/place` — record an HT-BTTS slip on placement
- `GET /api/acca/roi?days=30` — aggregated W/L/pending + win rate + ROI%
- `GET /api/acca/recent?limit=10` — placement history
- `POST /api/admin/acca/settle` — cron-friendly settlement (idempotent)

*Followed teams:*
- `GET/POST/DELETE /api/me/followed-teams` — star-toggle CRUD

*Tournament Hub:*
- `GET /api/tournaments/active` — slugs of tournaments with ≥1 fixture in next 14d
- `GET /api/tournaments/{slug}` — fixtures + standings + model winner-odds (12 tracked: UCL, Europa, Conference, Nations League, World Cup, AFCON, Euro, Copa America, Club World Cup)

*SHAP "Why" panel:*
- `GET /api/predictions/{fid}/why?market=…` — parses adjustment trail from rationale strings + trust_components

**Frontend:**
- `TournamentHubPage.js` (`/tournaments` route) — 3-column layout (Fixtures · Standings · Winner Odds) with auto-detected tournament tabs and graceful "no tournaments running" empty state.
- `AccaROITile.js` — emerald tile rendered inside HT BTTS Acca card showing Last-30d W/L/pending + ROI% (hidden when n_placements=0).
- `FollowTeamButton.js` — star icon, toggles follow + requests Notification permission.
- `LivePushNotifier.js` — global polling component mounted in `App.js`. Polls `/live/now-playing` every 60s; fires browser `Notification` when a followed team appears in the live list. **Pure client-side, no Web Push server.**
- `WhyPanel.js` — modal exposing the per-stage adjustment trail (Δpp per adjustment, color-coded ↑/↓).
- `TopNav.js` — added `Tournaments` link with Trophy icon.
- `HTBTTSAccaCard.js` — Place-on-Betway click now also calls `POST /api/acca/place` to start tracking.

**Verified live:**
- `/api/tournaments/active` returns 2 active tonight (Europa + Conference) with fixtures_in_window=2 each.
- `/api/tournaments/europa-league` returns Aston Villa / Forest / Freiburg / Braga in standings + model winner odds (currently flat 0.5%/200× since no settled matches in 90d window — will sharpen as data accumulates).
- Tournament Hub page renders fully: TopNav with active "Tournaments" link, 2 tabs, 3-column layout populated.
- `/api/me/followed-teams` POST/GET round-trip confirmed (Aston Villa followed for testuser1).
- `/api/acca/roi` returns clean zero-state for new users.

**Tests:** 5 new in `tests/test_engagement.py` covering tournament metadata integrity. **42/42 total backend pytests passing**.

**Note on (3):** evening slip is at n=18, threshold is n>30. The drift compute already runs every time `/api/admin/daily-slip/learning` is hit and will auto-reflect once the threshold is crossed. No code change needed.

---

### Iter 97 — Live UEFA fixtures recovery (Feb 2026) ✅

**User reported:** "There are many UEFA Europa League and Conference
and Nations League today" — but those fixtures were NOT visible
anywhere on the platform.

**Root cause:** `fixtures_sync.py:182` filtered API-Football's response
to keep only `status ∈ {NS, TBD, POSTP}`. Worse, the sync starts each
run by `delete_many({"match_day": …})` — wiping the entire day's
matches before re-inserting. So the moment a match kicked off (status
flipped to `1H`), the next sync deleted it and the status filter
prevented re-insertion. Result: 100% of in-play UEFA fixtures vanished
from `db.matches`, the predictions cache had nothing to surface, and
the Now Playing / Big Leagues / Elite Week / Acca paths all returned
empty for those competitions.

**Fix:**
1. Expanded `KEEP_STATUSES` in `fixtures_sync.sync_fixtures` to include
   all live + finished statuses: `NS, TBD, POSTP, 1H, HT, 2H, ET, BT,
   P, LIVE, INT, FT, AET, PEN`. Live and just-finished matches now
   persist through every sync cycle.
2. Expanded the Elite Week `now_ts` window in `server.py` to include a
   3-hour lookback so live UEFA matches that kicked off ≤3h ago still
   surface in `/api/elite-leagues/week?league=…`.

**Verified live (fix-validation snapshot at 2026-05-07 19:43 UTC):**
- API-Football today returned 159 fixtures, 4 of which were UEFA
  (2 Europa League · 2 Conference League — all in 1H).
- Pre-fix DB count: **0** for league-id 3 + 848.
- Post-fix DB count: **2 / 2** matching (Aston Villa vs Nottm Forest,
  SC Freiburg vs SC Braga, Crystal Palace vs Shakhtar Donetsk,
  Strasbourg vs Rayo Vallecano).
- `/api/elite-leagues/week?league=europa-league` now returns
  `{count: 2, predictions_ready: 2, pending: 0}`.
- `/api/elite-leagues/week?league=conference-league` returns
  `{count: 2, predictions_ready: 2, pending: 0}`.
- `/api/live/now-playing` returns 15 live matches including all 4 UEFA
  fixtures.
- Frontend "Now Playing" section visually confirms all 4 UEFA matches
  rendering with live scores, LMI momentum, and Bet/Watch CTAs.

**Note:** UCL / Nations League / World Cup / Euro / AFCON / Club
World Cup didn't have any fixtures today (out-of-window for UCL — semis
ran first week of May; international tournaments idle). The expansion
is forward-compatible — they'll surface automatically when scheduled.

---

### Iter 96 — Big Leagues expansion: international + UEFA tournaments (Feb 2026) ✅

**User mandate:** "In big leagues include UEFA Club competitions,
Europa and UEFA Club competitions, conference League and world cup,
AFCON, UEFA nations league."

**Backend (`server.py`):**
1. Expanded `BIG_LEAGUE_IDS` to add: World Cup (1), Euro (4), UEFA
   Nations League (5), AFCON (6), Copa America (9), Sudamericana (11),
   Libertadores (13), FIFA Club World Cup (15), Brazil Série A (71),
   UEFA Conference League (848). Set now covers 25 league IDs (was 16).
2. Expanded `EUROPEAN_ELITE_IDS` to add: Euro (4), Nations League (5),
   Conference League (848). Now covers all 4 UEFA continental + Euros
   + the big-five domestic leagues + Nations League.
3. Expanded `ELITE_LEAGUE_BY_SLUG` (the Elite Week dropdown source)
   from 7 to 10 entries: added `europa-league`, `conference-league`,
   `nations-league`. Champions League already present.

**Frontend:**
1. `HeroActionBar.js` — `ELITE_LEAGUES` dropdown matches the backend's
   10-entry list, so the "Elite week" tab now lets users browse week-
   ahead fixtures for UCL / Europa / Conference / Nations League in
   addition to the big-five.
2. `HomePage.js::BIG_LEAGUE_KEYWORDS` — added "Nations League",
   "World Cup", "Africa Cup of Nations", "AFCON", "Euro",
   "Club World Cup". The "Big Leagues Premium" view filter now matches
   on these tournament names.

**Verified live (preview):**
- `/api/elite-leagues` returns all 10 tournaments with correct flag
  emoji + country labels.
- `/api/big-leagues/predictions?day=tomorrow` now includes
  CONMEBOL Libertadores (id=13) — proof the expansion works.
- Elite Week dropdown UI shows: Champions League · Europa League ·
  Conference League · Nations League · Premier League · La Liga ·
  Serie A · Bundesliga · Ligue 1 · Liga Portugal (10 entries with
  proper flags).

**Note:** International tournaments (World Cup, AFCON, Nations League,
Euro) only have fixtures during their windows. The expansion is
silent until those competitions are running — at which point matches
will surface in Big Leagues Premium + on the Acca card automatically.

---

### Iter 95 — One-tap "HT BTTS Acca" shortcut (Feb 2026) ✅

**User mandate:** Build a one-tap "HT BTTS Acca" shortcut on the
homepage that auto-builds an N-leg accumulator from the day's top
HT BTTS picks. HT BTTS is empirically our best-calibrated market
(Iter 93 backtest: **82% hit rate over 267 settled fixtures, Brier
0.148**) — far ahead of the platform median.

**Backend (`server.py`):**
New `GET /api/acca/ht-btts?legs=4&day=today|tomorrow` endpoint.
- Pulls today's compiled predictions, flattens HT BTTS picks ≥70% confidence.
- Sorts by Trust Score (desc) → confidence (desc) → kickoff.
- Diversifies: max 1 leg per (league, country) pair to reduce correlated risk.
- Tops up from remaining candidates if leagues exhaust before N legs hit.
- Computes combined probability (∏ per-leg confidence), implied odds (1/p), and expected hit rate based on the 82% baseline.
- Attaches `betway_href` per leg via `betway_availability.get_match_href` for direct event-page routing.

**Frontend (`HTBTTSAccaCard.js` — new):**
- Premium amber/emerald gradient card with twin radial blur glows.
- Header: "Casino-grade signal · Iter 95" eyebrow → display title with Trophy icon → punchline ("Best-calibrated market on the platform — 82% hit rate…").
- Day toggle (today / tomorrow) on the right.
- Slider control (legs 2-7, default 4) with live tick value.
- Stat-tile row: Combined % · Implied odds × · Expected hit %.
- Leg list with country flag, team-vs-team, league, prediction, Trust Stars, confidence.
- Each leg clickable → `/match/{fixture_id}` for full breakdown.
- Two CTAs: "Place on Betway" (opens each leg's `betway_href` in new tabs; toasts "Opened N event pages") + "Copy slip" (writes plain-text slip to clipboard for manual placement).
- Hidden gracefully when no picks ≥70% are available.

**Wiring:** rendered in `HomePage.js` directly below the Weekend Big Slate, above Now Playing — prime real estate for the high-conversion shortcut.

**Verified live (testuser1, 2026-02-08 today slate):**
- 4 legs returned, all ★★★★ (4-Trust): Gonsenheim vs Pirmasens (German Oberliga, 83.5%) · MC Oran vs ASO Chlef (Algeria Ligue 1, 83.4%) · Renaissance Berkane vs UTS Rabat (Morocco Botola Pro, 83.2%) · Sleipner vs Syrianska FC (Sweden Division 2, 81%).
- Combined: 46.9% · Implied odds 2.13× · Expected hit 45.2%.
- Per-league diversification working — 4 distinct leagues, 4 distinct countries.
- Slider, day toggle, slider stat-tile, both CTAs render correctly.

---

### Iter 94 — Tiered injury weighting + Slot drift detection + Beta-Bernoulli posterior priors (Feb 2026) ✅

**User mandate:** Ship 4 algorithm refinements: (B.3) tiered injury
weighting beyond binary lineup_monitor, (B.4) per-slot calibration drift
detection, (B.5) Beta-Bernoulli posterior priors, plus a backtest-driven
audit of the high-variance markets (Iter 93 by-market table revealed AH
@ 28% / O/U 2.5 @ 32% are essentially noise).

**B.3 — Tiered injury weighting (`lineup_monitor.py`):**
Replaced the binary -5pp/-3pp/+2pp model with magnitude scaled by the
missing player's stat tier:

| Player tier | Goals/Assists | Impact |
|---|---|---|
| Top scorer (elite) | ≥20 goals | **-7pp** |
| Top scorer (regular) | 10-19 goals | -5pp |
| Top scorer (rotational) | <10 goals | -3pp |
| Top assister (elite) | ≥10 assists | -4pp |
| Top assister (regular) | 5-9 assists | -3pp |
| Top assister (low) | <5 assists | -2pp |

Multiple missing stars compound (capped at -10pp/side total). Opponent
Double Chance gets +50% of the magnitude (max +4pp). Over 2.5 fades
60% of the magnitude (max -5pp). Fully covered by 7 new tests in
`test_iter94.py`.

**B.4 — Per-slot calibration drift (`slip_learning.py`):**
New `compute_slot_drift(db)` compares morning-slip vs evening-slip leg
hit rates over the rolling 60-day window. When |morning - evening| >
10pp, returns a verdict + recommended floor-lift for the under-
performing slot.

Wired into the existing `slip_learning_insights()` snapshot served at
`GET /api/admin/daily-slip/learning`. **Live data:**
- Morning: 59 legs, 26 won → **44.1%**
- Evening: 18 legs, 9 won → **50.0%**
- Drift: **-5.9 pp** (balanced — within 10pp threshold)
- Recommended floor lift: 0pp / 0pp (no action)

The 5.9pp evening lead is real but inside the noise floor — once
evening slip accumulates n>30 we'll re-evaluate.

**B.5 — Beta-Bernoulli posterior priors (`calibration.py`):**
Low-sample buckets (n<30) now resolve to the **Wilson score lower
bound at 95%** rather than the raw point estimate. Equivalent to the
lower bound of a Beta(α=hits+1, β=samples-hits+1) credible interval.

Closed-form, no scipy dependency. Pure-Python `_wilson_lower_bound`.

**Empirical shrinkage on real rows:**
| Bucket | n | Hits | Raw | Posterior |
|---|---|---|---|---|
| Small sample | 6 | 5 | 83.3% | **43.6%** |
| Mid sample | 24 | 9 | 37.5% | **21.2%** |
| Large sample | 53 | 27 | 50.9% | 50.9% (≥30 threshold → no shrink) |
| Pristine | 100 | 90 | 90.0% | 82.6% |

Resolver auto-prefers posterior when `samples < 30 AND posterior_lower_hit_rate is not None`. Larger samples keep the existing recency-weighted hit rate.

**B.2 — SKIPPED:** Referee profile factor (Cards-specific). The
`market_baselines.get_referee_profile` function exists but only
returns a stub `card_multiplier=1.0` — db.matches doesn't store the
`referee` field from API-Sports, so there's no data to build a
profile from. Requires a `fixtures_sync` refactor to capture
`fixture.referee` first.

**A.1 + A.6 — Already shipped (no work needed):**
- High-variance market hide is **already active** via existing
  `underperforming_markets` filter in `loss_analyzer.py` (catches AH /
  O/U 2.5 / 1X2 / HT Result automatically). The user-facing
  `?include_experimental=true` flag exists but the cache stores
  post-filter, so a runtime toggle would require a cache refactor.
- CSV / XLSX / JSON / PDF download — `GET /api/exports/predictions?fmt=…`
  is already live and authless, with a `Download` dropdown UI in
  `HeroActionBar.js`. Verified live: all 4 formats return 200 with
  proper content types and 17-160 KB payloads.

**Tests:** `tests/test_iter94.py` (12 new) + `test_precision_engine.py`
(19) + `test_slip_learning.py` (7) — **37/37 passing**.

---

### Iter 93 — Precision Engine backtest vs settled outcomes (Feb 2026) ✅

**User mandate:** "P0 — Backtest precision_engine vs last-30-day settled
outcomes" (follow-up to Iter 92 to mathematically verify whether the
5-factor adjustment improves calibration before wiring it live).

**Built `backend/precision_backtest.py`** — pulls settled rows from
`prediction_results` (the canonical ground-truth collection — has
`fixture_id`, `actual_score`, per-market `confidence` + `outcome`),
recovers team IDs via `compiled_predictions` join + API-Football
`/fixtures` fallback, fetches last-10 results per team via
`/fixtures?team={id}&last=10`, and applies `apply_precision` to every
home-favouring 1X2 pick.

**Metrics:**
- **Brier score** + **log-loss** (lower = better) on a paired
  same-fixture comparison so the precision-vs-base delta is fair.
- **Bucket calibration** — actual hit rate per confidence band.
- **Per-market breakdown** — Brier/log-loss/hit-rate for HT BTTS,
  HT Result, Cards, Corners, 1X2, DNB, AH, O/U 2.5.

**Endpoints + CLI:**
- `GET /api/admin/precision/backtest?days=30&sample=60` (new in
  `server.py`) — returns full report.
- `python /app/backend/precision_backtest.py --days 30 --sample 60` —
  CLI for ad-hoc runs.

**Live results (30-day window, 309 settled fixtures, 2110 gradable markets):**

*Base calibration by market (hit rate · Brier):*
| Market | n | Hit rate | Brier |
|---|---|---|---|
| HT BTTS | 267 | **82.0%** | 0.148 |
| Double Chance | 285 | 67.0% | 0.273 |
| BTTS | 285 | 53.7% | 0.265 |
| HT O/U 0.5 | 267 | 69.7% | 0.232 |
| Cards | 124 | 60.5% | 0.280 |
| DNB | 218 | 56.4% | 0.316 |
| Corners | 124 | 46.8% | 0.363 |
| 1X2 Match Result | 115 | 38.3% | 0.361 |
| HT Result | 251 | 37.5% | 0.325 |
| Over/Under 2.5 | 31 | 32.3% | 0.355 |
| Asian Handicap | 93 | **28.0%** | 0.342 |

*Precision-adjusted 1X2 home-favouring sample (n=60, paired):*
- Base Brier 0.3278 → Adjusted 0.3246 (Δ **-0.0032**)
- Base log-loss 1.0047 → Adjusted 0.9927 (Δ **-0.0120**)

**Verdict: "marginal improvement — useful but not decisive."**

**Decision:** the precision engine doesn't regress calibration but
the +0.0032 Brier improvement isn't large enough to justify auto-wiring
into live `/api/predictions/top15` confidence (would risk over-fitting
to the 60-fixture sample). Keep `apply_precision` as the inspection
endpoint (`/api/predictions/{fid}/precision-breakdown`) and re-run the
backtest with a larger window once `prediction_results` accumulates
more than 7 days of history.

**Concrete data signals from the by-market table:**
- **Asian Handicap (28% hit rate)** and **Over/Under 2.5 (32%)** are
  systematically broken in the current model — confidence numbers
  there are essentially noise. Candidate for the existing
  loss_analyzer's filter list (Iter 74).
- **HT BTTS (82% hit rate, Brier 0.148)** is by far the best-calibrated
  market — leaning the daily-slip compiler heavier on HT BTTS legs is
  a low-risk accuracy lift.

**Tests:** existing `test_precision_engine.py` 19/19 still pass.

---

### Iter 92 — Precision Engine: 5-factor math layer (May 7 2026) ✅

**User mandate:** "Readjust including all data factors for A team
MAKING a complex and the most precise possible results... thorough and
improved math taking in consideration all forms... Sharpen it like a
precision tool."

**Built `backend/precision_engine.py`** — pure-math module that layers
five high-impact refinements on top of the existing ELO + Bivariate
Poisson + B365 odds blend.  Each factor returns a multiplier centred
on 1.0 so they compose cleanly in log-odds space:

1. **Recency-decay form** — exponential decay with half-life 5
   matches.  Replaces the linear weighting in
   `team_statistics._calculate_form_score` (which gave equal weight
   to a result 8 weeks old and one yesterday).
2. **Strength-of-schedule (SoS)** — weights each result by the
   opponent's ELO relative to the league mean.  A 3-0 win against a
   1700 ELO opponent counts ~25% more than a 3-0 win against a 1300.
3. **Rest-days fatigue** — exponential penalty for short turnaround.
   3-day turnaround ⇒ ~6% goal-rate fade; sub-2-day ⇒ up to 12%.
4. **Goal-difference quality** — `tanh(gd/2)` per match averages a
   "dominance score".  Winning 4-0 reflects different latent
   strength than winning 1-0.
5. **Home/away split** — separate xG-for and xG-against per venue
   context.  At a venue, context-specific metrics weighted 70%,
   overall 30% (opposite for the away side).

**Composition** — log-odds addition, capped at ±0.7 logit (±15 pp
around 50%) so no single factor or combo can leapfrog the base model.
Adjusted probability is also hard-capped to ±15 pp from the base.

**Endpoint:** `GET /api/predictions/{fixture_id}/precision-breakdown
?base_probability=0.55`
- Joins last 12 settled matches per team from `db.matches`
- Returns full factor breakdown + adjusted probability + delta in pp
- Returns precision_score (0..1) — drops with thin history so the
  caller knows when to trust the adjustment

**Tests:** `tests/test_precision_engine.py` — 19 cases covering
empty inputs, blowouts, balanced inputs, recency dominance, SoS
boost/fade, rest-day fatigue/boost, dominance neutral, split
fallback, 70/30 blend, compose-no-change, compose-pushes-up,
compose-cap-respected. All 19 passing.

**Verified live:** endpoint returns correct factor breakdown for
fixtures both with and without history.  When history is empty (e.g.
obscure 4th-tier matches) `precision_score=0` and no adjustment
applied — safe by construction.

**Scope note:** this iter delivers the math + inspector endpoint.  An
explicit follow-up is to **backtest the precision-adjusted
probability against last-30-days settled outcomes** before wiring
into the live confidence calculation.  The current `apply_precision`
is the right tool — we want to see it improve calibration before
trusting it to lower confidence on live picks.

---

### Iter 91 — Health burst-test + deploy prewarm (May 7 2026) ✅

**User mandate (after explanation of prod-vs-preview gap):** "Ship #2
and #3" — i.e. the `/api/admin/health/burst-test` endpoint and the
deploy-time prewarm.

**1. Health burst-test (`backend/health_burst.py` — new):**
- `run_burst_test(base_url, concurrency, paths, timeout_s)` —
  fires `concurrency` parallel `GET`s against each path (sequential
  per path, parallel within path) using `asyncio.to_thread + requests`.
- Per-path stats: `n / ok / errors / p50 / p95 / p99 / max / mean`
  in milliseconds.
- Verdict logic:
  - Any path with ≥20% error rate → **critical**
  - Any path with p95 ≥ 8000 ms → **critical**
  - Any path with p95 ≥ 3000 ms → **warning**
  - Else → **healthy**
- Default paths cover the user-perceived hot loops:
  `diagnose/upstream`, `top15?day=today`, `top15?day=tomorrow`,
  `weekend/big-slate`, `live/snapshot`, `fixtures/status`, `cron/status`.
- Exposed at `GET /api/admin/health/burst-test?concurrency=10`.

**2. Deploy prewarm (`backend/prewarm.py` — new):**
- `run_prewarm(db, api_key, fast=False)` walks 6 steps, each in its
  own try/except so a single failing upstream doesn't abort the rest:
  1. `fixtures_sync(days=7)` (skipped when `fast=True`)
  2. `betway_availability.refresh_once()` — refreshes the league/cards map
  3. `loss_analyzer.analyze_losses() + load_active_filters()` — global +
     per-league shrink rules
  4. `trust_score.prime_trust_cache()` — 49 leagues × 11 markets primed
  5. `slip_learning.build_slip_admit_rules()` — touches the join,
     reports rule count
  6. Predictions compile for today + tomorrow — `asyncio.create_task`,
     fire-and-forget so the endpoint returns fast
- Exposed at `POST /api/admin/prewarm?fast=true|false`.
- **Auto-fires 8 s after backend startup** via
  `startup_prewarm()` so the existing `startup_sync_fixtures` lands
  first, then prewarm stitches the in-memory caches together.

**Verified preview:**

*Prewarm endpoint* — full warm-up in **223 ms**, all 5 steps green
(`betway_cache: skipped`, `loss_analyzer: 129 ms`,
`trust_score_cache: 88 ms · 49 leagues × 11 markets`,
`slip_learning_rules: 42 rules`, `prediction_compile: background`).

*Burst test* (concurrency=3) — instantly surfaced a real bottleneck:
`/api/weekend/big-slate` p95 22.8 s under 3-way concurrency due to
inline prediction generation × `MAX_INLINE=8` × 3-5 s per fixture.
All other endpoints sub-200 ms.  Verdict: **critical** with the
specific path + p95 in the reason.

This is exactly the diagnostic loop the user asked for — they can
hit it weekly on prod and watch p95 trends to scale ahead of 520s.

---

### Iter 90 — Cloudflare 520-524 in retry interceptor (May 7 2026) ✅

**User correction:** "I mean the error message was 520" — clarified
that the production error during session interruptions is Cloudflare
HTTP 520 ("Web server returned unknown error"), not the generic
nginx 502 the Iter 89 interceptor was scoped to.

**Fix:** extended `installRetryInterceptor()` in
`frontend/src/context/AuthContext.js` to treat the full Cloudflare
transient family as retryable on safe `GET`/`HEAD` calls:

```
TRANSIENT = {502, 503, 504, 520, 521, 522, 523, 524}
```

What each one means and why it's safe to retry once:
- **520** Web server returned unknown error — most common; origin
  responded but with malformed/empty body
- **521** Web server is down — origin closed the connection
- **522** Connection timed out — TCP handshake failed
- **523** Origin is unreachable — Cloudflare can't reach origin
- **524** A timeout occurred — origin took >100s to respond

All five typically resolve on the next request after the origin
recovers (1-2 seconds for transient blips).  Single retry with
1.2 s back-off keeps the user-visible failure rate near zero
without amplifying load on a struggling origin.

`refreshMe` already keeps the token on any non-401/403 status, so
the heartbeat (Iter 89) re-fetches `/auth/me` on the next visibility
tick or 5-minute interval — meaning a 520 burst is silent to the user.

---

### Iter 89 — Hot session: retry interceptor + heartbeat + token-only guard (May 7 2026) ✅

**User report:** "When you are already logged in, you have to keep
session awake for 2 hours and not asking for login again so that's why
it's giving the 502 error when you leave the page and try to come back
again.  It should use the same session and load everything up."

**Root causes (compound, all kicked the user back to `/auth`):**

1. `RequireAuth` redirected when `token` was present but `user` was
   `null` — which is exactly what happens during a transient `/auth/me`
   5xx (since Iter 84 keeps the token but leaves user null).
2. No retry on transient `502/503/504/network` errors — first ingress
   blip from Cloudflare/nginx surfaced as a hard error.
3. No heartbeat — once `user` was null because of a 5xx at app boot,
   nothing re-fetched it, so the next `RequireAuth` mount kicked.

**Fixes (`frontend/src/context/AuthContext.js` + `RequireAuth.js`):**

1. **Global axios retry interceptor** — installed once on
   AuthProvider mount.  Retries 502/503/504/network errors **once**
   with a 1.2 s back-off on safe (`GET`/`HEAD`) requests.
   Non-idempotent calls (login, register, settle) fail fast as
   before — no duplicate side-effects.
2. **Background `/auth/me` heartbeat** — re-runs every 5 min while
   the tab is visible, AND immediately on `visibilitychange`
   (tab regains focus) AND on `online` (network reconnects).  Silently
   restores `user` after any prod hiccup, with zero UX cost.
3. **Token-only `RequireAuth` guard** — trust the JWT alone.  When
   `user` is null but `token` is present, render the page anyway and
   let the heartbeat populate `user` on the next tick.
   Forced redirect now only fires on `!token`.

**Verified preview (signed-in flow):**
- Register → `/weekend` deep-link → loads correctly (no kick to `/auth`)
- Token persists in localStorage (239 char JWT)
- Returning to `/` shows authenticated HomePage with 16 prediction
  cards + Weekend Big Slate (12 picks) + email badge in nav
- 7-day JWT expiry (Iter 84) holds for the full session

---

### Iter 88 — Canonical + Open Graph + Twitter Card meta tags (May 7 2026) ✅

**User mandate:** "Add a `<link rel='canonical' href='https://ndakubet.com/...'>` +
Open Graph tags to LandingPage so when members share NDAKUBET in
their group chats it preview-cards beautifully."

**Implementation (`frontend/public/index.html`):**

- Updated `<meta name="description">` to the punchier
  "NDAKUBET — AI football intelligence. Bet with the model that
  teaches itself every match. 1-5★ Trust Scores, live in-play
  signals, daily curated betslips."
- Added `<link rel="canonical" href="https://ndakubet.com/">`
- Added Open Graph block:
  - `og:type=website`, `og:site_name=NDAKUBET`,
    `og:url=https://ndakubet.com/`
  - `og:title="Bet with the model that teaches itself every match."`
  - `og:description=` long-form copy
  - `og:image=https://ndakubet.com/ndakubet-logo.jpg` + width 1200,
    height 630, alt text
  - `og:locale=en_US`
- Added Twitter Card block:
  - `twitter:card=summary_large_image`
  - `twitter:title`, `twitter:description`, `twitter:image`,
    `twitter:image:alt`
- Added `<meta name="robots" content="index, follow">` and a
  keyword list for older search engines.

**Verified (preview):** index.html renders with all meta tags
present.  Canonical points to `https://ndakubet.com/`, OG image
points to the production logo, Twitter card is set to
`summary_large_image` so shares get the wide preview format.

**User action:** redeploy production.  After redeploy, share-cards
will pop in WhatsApp / Telegram / iMessage / Slack / Discord with the
NDAKUBET headline + logo.

**Note:** the OG image currently points to the existing
`ndakubet-logo.jpg` in `/app/frontend/public/`.  For a true 1200×630
share-card with the headline baked into the image (which converts ~3×
better than a raw logo), upload a custom OG image to
`public/og-card.png` and update the four image URL refs.

---

### Iter 87 — Same-origin backend on custom domain (May 7 2026) ✅

**User report:** "Linked my domain : ndakubet.com and when logging
getting network error"

**Diagnosis:**
- DNS for ndakubet.com now points to Cloudflare (162.159.142.117).
- Backend at ndakubet.com is fully working (POST /api/auth/login →
  401 with proper JSON, OPTIONS preflight returns proper CORS).
- Inspected the deployed bundle at
  `https://ndakubet.com/static/js/main.85edb067.js` and found:
  `"https://ndakubet.emergent.host"` baked in as
  `REACT_APP_BACKEND_URL`.  So when a browser visits
  `https://ndakubet.com`, the React app posts to
  `https://ndakubet.emergent.host/api/auth/login` — a cross-origin
  hop that:
  1. Triggers a CORS preflight on every login.
  2. Splits cookie/token domain (any `Set-Cookie` from
     `ndakubet.emergent.host` is invisible to `ndakubet.com`).
  3. Surfaces as "Network Error" in axios when the browser blocks
     the response under strict third-party-cookie policies.

**Fix (`frontend/src/App.js`):**
- New `_resolveBackendUrl()` runs at module load.
- Resolution order:
  1. Runtime override `window.__BACKEND_URL__` (env-flag escape hatch)
  2. Same-origin if `window.location.hostname` is in
     `_SAME_ORIGIN_HOSTS = {"ndakubet.com", "www.ndakubet.com"}`
  3. Build-time `process.env.REACT_APP_BACKEND_URL`
- Result: every `${API}/...` call from the production custom domain
  resolves to `/api/...` (same-origin), while preview and the
  `ndakubet.emergent.host` fallback continue to use the
  build-time URL.

**Verified preview** (still calls `*.preview.emergentagent.com`
correctly).  Production redeploy required to ship.

**User action:** redeploy production.  After redeploy, visit
ndakubet.com — login should work without network errors.

---

### Iter 86 — Slip-learning admission gate (May 6 2026) ✅

**User mandate:** "Learn from betslips and produce and adjust as the
betslip produced may be accurate.  You know our goal is to start
hitting like 100% of accuracy."

**Reality check:** 100% absolute accuracy isn't physically achievable
in betting markets (variance is real).  What IS achievable: drive
**calibration** to ~100% — i.e., when we ship a 75% pick, it should
actually hit 75% of the time over a meaningful sample.  This iter
adds a slip-LEVEL feedback loop (Iter 75 already did the solo level).

**Backend (`slip_learning.py` — new):**
- `build_slip_admit_rules(db)` — joins last 60 days of `daily_slips`
  with `prediction_results` to compute hit-rates per
  (market_type, league_name, trust_bucket) signature **at slip-leg
  level**, not just isolated.
- `is_safe_for_slip(rules, market, league, conf)` — gate function:
  rejects candidates whose signature has `n>=6` settled legs AND
  hit-rate < 55%.  Unknown / thin-sample signatures pass through
  (innocent until proven guilty).
- `compute_adaptive_floor(db)` — auto-tunes the slip
  `MIN_CONFIDENCE` based on the rolling 30-slip leg hit-rate:
  - ≥70% → relax to 55% floor
  - 50-70% → keep 60% floor (default)
  - 35-50% → raise to 65%
  - <35% → raise to 75%
- `slip_learning_insights(db)` — diagnostic snapshot (top accepted
  + rejected signatures, current floor, sample sizes).

**Wiring:**
- `daily_slip_compiler.py::build_daily_slip_for_date` — calls the
  gate immediately after `_collect_candidate_picks` and before the
  smart-signals re-rank.  Logs admitted/total + active rule count.
  Stores `adaptive_floor` and `learning_rules_count` on the slip
  document for telemetry.
- `routes/daily_slip_routes.py` — new admin endpoint
  `GET /api/admin/daily-slip/learning` returns the insights snapshot.

**Verified live (preview):**
- Insights endpoint reports: rolling-30 leg hit-rate **49.1% on
  n=55 legs → floor auto-raised to 65%** (was 60%).
- Slip rebuild log: `admitted 163/195 candidates` — gate filtered
  out 32 candidates that either fell below the 65% floor or matched
  a low-hit-rate signature (mostly BTTS in Premier League 70-79
  bucket which had 0/4 hits historically).
- `tests/test_slip_learning.py` — 7/7 passing covering unknown
  signature pass-through, thin-sample pass-through, boundary
  condition, strong performer admit, under-performer reject.

**Path to "100% calibration":**
1. ✅ Iter 75 — solo confidence shrink rules (global)
2. ✅ Iter 76 — Trust Score badges so users see calibration directly
3. ✅ Iter 77 — per-(market, league) shrink rules
4. ✅ **Iter 86 — slip-level admit rules + adaptive floor**
5. 📋 Future — per-slot (morning vs evening) calibration drift
6. 📋 Future — Beta-Bernoulli posterior priors instead of point estimates

---

### Iter 85 — Event-loop unblock + weekend slate cap (May 6 2026) ✅

**User report (production):** "Live fixture sync paused — showing the
latest pre-compiled predictions for today. The Weekend's Big Slate is
not showing.  And check all other in prod features that are not syncing."

**Diagnosis (probed prod ndakubet.emergent.host):**
Backend was flapping — alternating 502 / 504 / 520 across multiple
endpoints under any concurrent traffic.  Three blocking patterns
were tying up workers:

1. `live_match` (Iter 81) called sync `requests.get` from
   `_fetch_live_fixture` + `_fetch_fixture_statistics` directly inside
   the async handler.  At 30 s frontend polling × N concurrent users
   × 2 sync calls per request, the event loop choked.
2. `/weekend/big-slate` inline-generated predictions for ALL missing
   fixtures (~50 elite weekend fixtures × ~3-5 s each / sem=4 ≈
   30-60 s) — each request held a worker slot for the full duration.
3. `/elite-leagues/week` and `/weekend/big-slate` cold-cache paths
   awaited a 7-day `sync_fixtures` upstream call inline (~10-30 s).

**Fixes:**

1. `server.py::live_match` — wrapped both sync API-Sports calls in
   `asyncio.gather(asyncio.to_thread(...), asyncio.to_thread(...))`
   so they run in the thread pool instead of blocking the event loop.
2. `server.py::weekend/big-slate` — cap inline generation to
   `MAX_INLINE = 8` fixtures, fire-and-forget the overflow as a
   background task with sem=2.  Request returns in <2 s even on
   cold cache; full slate populates on the user's next refresh.
3. `server.py::weekend/big-slate` + `elite-leagues/week` cold-cache
   resync — `asyncio.create_task` the 7-day `sync_fixtures` instead
   of awaiting it.  Frontend retries every minute and self-heals.

**Verified preview:**
| Endpoint | Status | Time |
|---|---|---|
| `/api/diagnose/upstream` | 200 | 0.73 s |
| `/api/fixtures/status` | 200 | 0.24 s |
| `/api/cron/status` | 200 | 0.17 s |
| `/api/predictions/top15?day=tomorrow` | 200 | 0.14 s |
| `/api/weekend/big-slate` | 200 | 1.27 s |
| `/api/live/snapshot` | 200 | 0.94 s |

All under 1.3 s.  Production redeploy required to ship Iter 84 + 85.

---

### Iter 84 — Session persistence on transient backend errors (May 6 2026) ✅

**User report:** "Make the login user session not expire before 2 hours
and in Prod unable to login getting: Request failed with status code 502"

**Diagnosis:** JWT was already valid for 7 days
(`JWT_EXPIRE_MINUTES=10080`).  The real cause was
`AuthContext.refreshMe` calling `setToken(null)` on **any** failed
`/auth/me` — including 5xx, 502, network errors.  So every time prod
backend hiccupped, the user got force-logged-out.

**Fix:** `frontend/src/context/AuthContext.js` — only clear the token
on actual auth failure (HTTP 401 / 403).  5xx / network errors leave
the session intact so the user rides through transient backend
issues without losing their session.

---

### Iter 83 — Hard-wall + Weekend Slate title (May 6 2026) ✅

**User mandate (revising Iter 82 from tease to hard-wall):**
"Make a Hard wall — Any anonymous visitor lands on a marketing splash
page only; can't see any predictions at all without signing in.  And
Collapsible Weekend Big Slate must have a title as you made for Now
Playing."

**1. Hard-wall (`pages/LandingPage.js` — new):**
- Pure marketing splash for anonymous users — no API calls to
  prediction endpoints at all.
- Top nav: NDAKUBET logo + theme toggle + Log in / Get started CTAs.
- Hero: amber/emerald glow background, "Bet with the model that
  teaches itself every match." display headline, copy describing the
  ELO + bivariate-Poisson + Trust Score stack, primary "Create your
  free account" CTA + secondary "I already have an account", trust
  micro-copy ("Free, no card required · Cancel anytime · 18+").
- Sample pick mockup (Manchester City vs Brentford · HT BTTS No 85%
  · Trust 4★) with "● Sample pick" green badge — visualises what
  the product actually delivers without leaking real picks.
- Feature grid (6 cards): 1-5★ Trust Scores, Live in-play signals,
  Weekend Big Slate, Self-learning calibration, Daily curated
  betslips, One-click Betway routing.
- Final "Ready to see the slate?" CTA + responsible-gambling footer.
- `App.js`: new `<RootGate>` component renders LandingPage when no
  token, HomePage when authenticated (loading state in between).
- `pages/HomePage.js`: removed the old per-card "🔒 Sign up to
  unlock" tease overlay logic (no longer needed — anonymous users
  never reach HomePage now).

**2. Weekend Slate section title:**
- Wrapped `<WeekendBigSlate>` in a `<section>` with H2 heading
  ("This Weekend's Big Slate") + eyebrow ("Sat – Sun · 4-5★ picks")
  + collapse chevron, mirroring the Now Playing layout exactly.
- Removed the duplicate `Sparkles` eyebrow from inside the
  WeekendBigSlate card (the section H2 covers that role now).

**Verified live (preview, anonymous + authenticated paths):**
- Anonymous `/`: 0 prediction cards, 0 locked-tease overlays, hero
  CTA visible, feature grid renders.
- After registration: 8 prediction cards, both toggles render,
  Weekend section title reads "This Weekend's Big Slate · Sat – Sun
  · 4-5★ picks", Now Playing section identically structured.

---

### Iter 82 — Collapsible sections + tease-mode auth gating (May 6 2026) ✅

**User mandate:** "Make THIS WEEKEND'S BIG SLATE and NOW PLAYING
features expandables.  Restrict the platform access and features to
registered users only but make the public page to tease users to
subscribe."  Decision: 1a (default expanded) + 2a (tease model with
blurred cards) + frontend-only gating.

**1. Collapsible sections (`pages/HomePage.js`):**
- New `useCollapsible(key, defaultExpanded=true)` hook — persists
  state per section in `localStorage["collapse_<key>"]`.
- `<SectionToggle>` button with rotating chevron; aria-expanded
  semantics for screen readers.
- Wrapped both **Now Playing** and **This Weekend's Big Slate**
  sections.  Both default expanded; collapse hides the whole
  body, header stays for re-expanding.

**2. Tease-mode auth gating:**
- New `components/RequireAuth.js` — reads `useAuth()`, redirects
  unauth users to `/auth?next=<path>&mode=register` and toasts
  "Sign up to unlock this page".
- `App.js` — wrapped 12 routes in `<RequireAuth>`: `/match/*`,
  `/live/*`, `/halftime`, `/accuracy`, `/history`, `/account`,
  `/account/betslips`, `/admin/health`, `/search`, `/team/*`,
  `/weekend`.  Public: `/` (homepage), `/auth`.
- `pages/AuthPage.js` — honors `?mode=register` query param to
  switch the form to register tab on landing.
- `pages/HomePage.js` prediction cards — anonymous users see the
  first 2 cards freely; cards 3+ render with a soft blur overlay
  ("🔒 Sign up to unlock") that on click navigates to
  `/auth?mode=register`.
- `components/SignupTeaseOverlay.js` — reusable teaser pill
  (members-only badge, lock icon, "Create free account" + "Log in"
  CTAs) for future use across pages.

**Verified live (preview, anonymous session):**
- 8 prediction cards rendered, **6 carry locked-tease overlays**
  (first 2 free, rest blurred).
- Both `toggle-now-playing` and `toggle-weekend-slate` chevrons
  render and persist state.
- Visit `/weekend` anonymously → redirects to
  `/auth?next=%2Fweekend&mode=register` (verified 200 → 302 → 200).

---

### Iter 80 — Dedicated `/weekend` page (May 6 2026) ✅

**User report:** "When I click on 'See all weekend picks' nothing comes."

**Root cause:** the Iter 79 CTA pointed to `/?day=tomorrow`, which
isn't the weekend.  No dedicated page existed.

**Fix:**
- New `pages/WeekendPage.js` at `/weekend`:
  - Hero with amber-gradient blurs, back-to-homepage link, display
    headline "Every elite weekend pick, ranked by Trust Score.",
    date range, fixture/league/pick counters.
  - Trust-floor filter pills: 3★ / 4★ / 5★ and up.  Re-fetches on
    change (default 3★ to surface more picks than the homepage card).
  - Saturday + Sunday day-split sections (collapses when empty).
  - 3-col responsive tile grid matching the homepage slate — each
    tile click → `/match/{fid}`.
  - `limit=50` on the API so all weekend picks fit.
- `App.js` — new `<Route path="/weekend" element={<WeekendPage />} />`.
- `WeekendBigSlate` CTA now navigates to `/weekend` (was
  `/?day=tomorrow`).

**Verified live:** `/weekend` renders 30 picks across 2 sections
(Sat + Sun), hero reads "Saturday, May 9 – Sunday, May 10", trust
filter + back-link work.  Picks include Benfica v Braga (HT O/U 0.5,
75%, 5★), Nottingham Forest v Newcastle (HT BTTS, 88%, 4★), etc.

---

### Iter 79 — Weekend Big Slate landing card (May 6 2026) ✅

**User mandate:** "Ship a 'This Weekend's Big Slate' landing card on
the homepage — a premium-feeling weekend tile that surfaces 4-5★
Trust Score picks across all elite leagues for Saturday and Sunday."

**Backend (`server.py`):**
- New `_next_weekend_window()` helper — returns the upcoming
  Sat 00:00 → Sun 23:59 UTC block (current weekend if today is Sat/Sun).
- New `GET /api/weekend/big-slate?min_trust=4&limit=12` —
  - Queries `db.matches` for elite-league fixtures (UCL, PL, La Liga,
    Serie A, Bundesliga, Ligue 1, Liga Portugal) in the weekend window.
  - Auto-fires a 7-day fixtures-sync on cold cache (matches Iter 78
    self-heal pattern).
  - Joins fresh predictions (24h cutoff), fills the rest via bounded
    concurrent generation (sem=4) using the same engine as Elite Week.
  - Re-attaches Trust Scores (handles legacy rows pre-Iter 76).
  - Flattens to `picks[]` filtered by `trust_score >= min_trust`.
  - Sorts trust desc → confidence desc → kickoff asc.
  - De-dupes max 2 markets per fixture.
  - Response: `{weekend, leagues, picks, count, fixtures_in_window}`.

**Frontend (`components/WeekendBigSlate.js` — new):**
- Self-fetching component (silently hides on empty/error).
- Premium amber-gold gradient card with twin radial-blur glows.
- Header: ✨ "THIS WEEKEND'S BIG SLATE" eyebrow → dynamic headline
  ("9 elite 5★ Trust picks." or "12 high-trust picks for the
  weekend.") → date range pill + fixture/league counts → "See all
  weekend picks" CTA pill.
- 3-column responsive grid (1 col mobile, 2 sm, 3 lg) of pick tiles.
- Each tile: country-flag + league + kickoff (locale-formatted weekday
  + time), bold team-vs-team line, market label + prediction, big
  amber confidence number + 1-5★ TrustStars badge.
- Click → `/match/{fid}` deep link.
- Wired into `pages/HomePage.js` immediately after `<StatsCards>` so
  it sits above the fold for Friday-night browsing.

**Verified live (preview, May 9-10 weekend):**
- API returns 12 picks across 6 leagues (Primeira Liga ×9, PL ×2,
  La Liga ×1) from 50 elite fixtures.
- Top-trust example: Benfica vs SC Braga · HT O/U 0.5 Over 0.5 ·
  74.5% · 5★.
- Frontend: 12 pick tiles render, all 12 have Trust Star badges,
  range chip reads "May 9 – May 10".

---

### Iter 78 — Elite Week 7-day fixtures-sync fix (May 6 2026) ✅

**User report:** "Elite week is not loading predictions in prod"

**Diagnosis (prod direct probe):**
- `GET /api/elite-leagues/week?league=premier-league` → `count: 0` with
  message "No upcoming Premier League fixtures found in the next 7 days."
- `GET /api/fixtures/status` showed 186 today + 156 tomorrow = **342 total**.
  Preview had 3 387.  Production was missing 5 days of fixtures.

**Root cause:** the `sync_job` in `cron_jobs.py` called
`sync_fixtures_fn(db, api_key)` with the default `days=2` — only today
and tomorrow.  The 7-day Elite Week window (Sat / Sun / Mon big-league
fixtures) was therefore absent in `db.matches` on production.

**Fixes:**

1. `cron_jobs.py::sync_job` — explicit `days=7` so the daily 00:30 UTC
   sync covers the full Elite Week window.
2. `server.py::startup_sync_fixtures` — `days=7` on the boot-time
   sync as well, so a fresh deploy self-populates the full week.
3. `server.py::POST /api/bootstrap` — `days=7` for the public
   cold-start endpoint (matches the new cron coverage).
4. `server.py::get_top_predictions` auto-resync — `days=7` so the
   day-specific empty-window fallback also pulls the full lookahead.
5. `server.py::elite_leagues/week` — when query returns 0 fixtures,
   automatically fire a 7-day resync and retry.  Self-heals
   production after redeploy on first elite-week request.

**Verified preview:** `/api/elite-leagues/week?league=premier-league`
returns 10 fixtures with predictions ready (Liverpool vs Chelsea,
Brighton vs Wolves, Fulham vs Bournemouth, etc.).  UCL returns 1.

**User action:** redeploy production.  After redeploy the next
fixtures-sync (or first elite-week request) will fetch Sat-Sun
big-league fixtures within ~10 s.

---

### Iter 77 — Betway availability matcher false-negative fix (May 6 2026) ✅

**User report:** "Many teams you displayed as 'NOT ON BETWAY YET' are
actually on Betway. Looks like something is fishy."

**Diagnosis (live data, tomorrow's slate of 28 picks):**
- Only 2 fixtures had `availability=True`; 26 showed `False`.
- Live curl into `/api/betway/availability/check` reproduced the bug:
  `CONMEBOL Sudamericana` (country=World) → False, but
  `Copa Sudamericana` (no country) → True.

**Two structural bugs in `betway_availability.py`:**

1. **Substring fallback was disabled whenever ANY country was passed**
   (line 710: `if not country: …`).  But "World" is a generic bucket
   API-Sports uses for international competitions — passing it
   prevented the fallback from finding cache keys with the same
   tokens in different order.  E.g. query `"conmebol sudamericana"`
   couldn't match cache key `"copa sudamericana conmebol competitions"`
   because the words appear in different positions.

2. **`is_match_available` always returned `True/False`** even though
   the docstring promised `None` for genuinely-unmapped leagues.
   So niche leagues (Mongolia PL, Honduras Liga Nacional, Copa do
   Nordeste, NWSL Women) all rendered the misleading red
   "— NOT ON BETWAY YET" badge instead of being silent.

**Fixes:**

1. Track `country_scoped` separately from `country`.  Substring
   fallback runs whenever the country-scoped lookup did NOT yield a
   real cache key (preserves Brazil-vs-Italy Serie A disambiguation).
2. New `_token_overlap_lookup(norm_query)` helper — splits both query
   and cache keys into distinguishing tokens (stopwords removed:
   "league", "competitions", "betting", "uefa", "soccer", …) and
   matches when ALL query tokens are a subset of cache-key tokens.
   Catches the `conmebol sudamericana` ↔
   `copa sudamericana conmebol competitions` case without false
   positives on common-word overlap.
3. `is_match_available` now explicitly returns `None` whenever the
   league isn't in the cache (after both substring + token-overlap
   fallbacks), so the frontend leaves the badge off entirely instead
   of showing a misleading red ✗.
4. `get_match_href` and `get_match_odds` get the same token-overlap
   fallback so the placement bot can route to the correct event URL
   for CONMEBOL fixtures too.

**Verified live (homepage tomorrow tab, 37 cards across NowPlaying +
Today's Picks):**
- 19 ✓ ON BETWAY (was effectively ~2)
- 11 — NOT ON BETWAY YET (legitimate team-name mismatches /
  truly absent fixtures — these will populate as Betway opens lines)
- 7 No badge (genuinely-unmapped leagues — silent, no false red)

**Sample regression matrix:**

| League (country)              | Before | After  |
|-------------------------------|--------|--------|
| CONMEBOL Sudamericana (World) | False  | **True**   |
| CONMEBOL Libertadores (World) | False  | **True**   |
| UEFA Europa League (World)    | True   | True   |
| NWSL Women (USA)              | False  | **None**   |
| Copa do Nordeste (Brazil)     | False  | **None**   |
| Liga Nacional (Honduras)      | False  | **None**   |
| Premier League (Mongolia)     | False  | False  |

---

### Iter 76 — Trust Score 1-5★ badge UI (May 6 2026) ✅

**User mandate:** "Add a 'Trust Score' badge — combine league hit-rate ×
bucket calibration × sample size into a 1-5 star icon; picks at '5★ Trust'
would visually pop on the homepage."

**Backend** (already shipped — verified live):
- `trust_score.py` exposes `compute_trust_score(market, league, conf)` →
  `{score: 1-5, components: {league_hit_rate_pct, league_n,
   bucket_calibration_gap_pp, bucket_n, sample_size_score}}`.
- Caches primed on startup via `prime_trust_cache(db)` and after
  every loss-analyzer rebuild.
- `attach_trust_scores(pred, league_name)` decorates every market
  in-place — wired in BOTH `/api/predictions/top15` paths:
  (1) fresh-compute at `server.py:2471-2479` and (2) cache-served at
  `server.py:1545-1554` (added this iter so cached responses also
  carry the badge).

**Frontend (new):**
- `frontend/src/components/TrustStars.js` — Lucide Star ×5 with the
  filled count = `score`, amber fill + drop-shadow on filled stars,
  dim 30%-amber outline on empty.  Hover tooltip surfaces the
  3-component breakdown: `League XX% (n=…) · Bucket gap Xpp (n=…) ·
  Sample weight 0.XX`.  Defensive: returns `null` when score is
  missing so cards never crash.  Two size variants (`xs` for the
  packed homepage cards, `sm` for the larger MatchDetails cards).
- `frontend/src/pages/HomePage.js` — TrustStars rendered next to
  each market_type label inside the prediction-card grid
  (`data-testid="trust-score-{fid}-{idx}"`).
- `frontend/src/pages/MatchDetailsPage.js` — TrustStars rendered next
  to each market_type label on the larger detail cards
  (`data-testid="md-trust-score-{idx}"`).

**Per-(market, league) shrink rules tuning (loss_analyzer.py:211):**
- Activation gate `(n>=15 AND gap>=8pp) OR (n>=8 AND gap>=12pp)` —
  prevents over-fitting to thin samples while still catching strong
  league-specific anti-signals.
- 1 active league rule: Eredivisie Cards 80-89% → 42.4%
  (n=9, raw bucket would have shown ~85% but actual hit-rate was 44%).

**Verified live:**
- `/api/predictions/top15?day=tomorrow` → 28 fixtures × 8 markets =
  224 markets, all carrying `trust_score` + `trust_components`.
- Distribution across the slate: `{1★: 5, 2★: 90, 3★: 108, 4★: 21}`
  — realistic spread, no over-inflation.
- HomePage: 224 TrustStars badges rendered.  Sample tooltip:
  `"3/5 Trust — League 68.1% (n=226) · Bucket gap 11.7pp (n=30) ·
  Sample weight 0.87"`.
- MatchDetailsPage: 8/8 markets carry the badge with `md-trust-score-`
  testids.
- Test file `/app/backend/tests/test_iter76_trust_score.py` — 5/5 pytest
  passed.  Frontend Playwright verification: 232 badges across both
  pages, zero JS errors.

---

### Iter 75 — Confidence Recalibration auto-shrink (May 6 2026) ✅

**User mandate:** "Add a Confidence Recalibration auto-shrink — when an
inversion is detected the model auto-shrinks the offending bucket's
display confidence (so a raw 87% becomes a shown 78%, matching the
actual hit rate)."

**Backend (`loss_analyzer.py`):**
- New `axis_1_shrink_rules` array in the `loss_insights` doc.  Walks
  each market's bucket-by-bucket accuracy in ascending order, tracks
  the `max_seen` floor, and emits a shrink rule whenever a higher
  bucket dips below it.  Target = `actual_hit_pct - 2pp` (small
  safety pad so we never display above the historical floor).
- `_FILTERS["shrink_rules"]: dict` populated on every analyzer run
  + `load_active_filters` startup hook.
- New `shrink_for(market_type, confidence) -> Optional[float]` —
  fast O(1) lookup used in the prediction hot path.

**Backend (`server.py::get_top_predictions`):**
- After the calibration blend, BEFORE the underperforming-market
  filter, every market's `(market, conf_bucket)` is checked against
  the shrink rules.  When it matches, we:
  - Save the original under `m["raw_confidence"]`.
  - Replace `m["confidence"]` with the bucket's target.
  - Append `· 📐 Auto-shrunk 87.4%→62.7% (calibration inversion)`
    to the rationale so users understand the shrink.
- Order matters: shrink runs BEFORE filter so the post-shrink
  bucket is the one used for filtering — keeps the two systems
  consistent.

**Verified live (preview, 180-day learn window):**
- 7 active shrink rules, including:
  - **DNB @ 90-100% bucket → 54.8%** (n=210, actual win rate 56.8%
    — raw 99.6% gets shown as 54.8%).
  - **HT Result @ 80-89% bucket → 34.0%** (n=25, the model is
    catastrophically wrong at the top).
  - **HT O/U 0.5 @ 80-89% bucket → 62.7%** (n=290).
  - **HT BTTS @ 80-89% bucket → 79.0%** (modest 2pp pad).
- Top-15 refresh: **44 of 224 markets** auto-shrunk (≈20%).
  Examples surfaced:
  - Deren v Ulaangom City: DNB 99.1% → 54.8%, HT O/U 0.5 91.9% → 67.0%.
  - Botafogo v Racing Club: DNB 96.2% → 54.8%, HT BTTS 82.1% → 79.0%.

**Production bootstrap status (`POST /api/bootstrap`):**
- Endpoint still returns 404 on https://ndakubet.emergent.host —
  user has not yet redeployed with the Iter 74 code.
- Action required: Save-to-GitHub + redeploy to push Iter 74 + 75.
  After redeploy, `curl -X POST https://ndakubet.emergent.host/api/bootstrap`
  will fire the cold-start sync and predictions populate within ~30-60s.

---

### Iter 74 — Open bootstrap endpoint + Loss Analyzer (May 6 2026) ✅

**User reports:**
A. Production still broken after redeploy (502 Bad Gateway, admin login fails)
B. "Analyse all lost and learn data to optimize algorithm"

**(A) Open bootstrap endpoint (`server.py`):**
- New `POST /api/bootstrap` — **no auth required**, idempotent.
- Self-rate-limited: when `db.matches.count(today) >= 20` it no-ops
  (returns `{"skipped": "already_bootstrapped"}`).  Below the
  threshold it triggers `fixtures-sync` + clears `prediction_cache`.
- Designed for the exact production failure mode where the cron
  catch-up didn't fire AND the admin account isn't reachable
  (502 on auth route because backend is overloaded).  Anyone
  (including the user via curl) can now POST it once and unstick
  a cold-start production deploy in a single call.

**(B) Loss Analyzer (`loss_analyzer.py`):**
Goes beyond the existing calibration self-learner with 5 axes:
1. **Low-value confidence buckets** — `(market, conf_bucket)` pairs
   with `<40%` hit rate at `n>=25`.  Filtered out of the prediction
   surface.
2. **Calibration inversions** — markets where the higher-confidence
   bucket is at least 8pp WORSE than the lower bucket.  Flags model
   over-confidence at the top end.
3. (Reserved for prediction-text patterns — future iteration.)
4. **Country-market blind spots** — `(country, market)` with
   `<40%` accuracy at `n>=25`.  Filtered.
5. **Recency drift** — markets where last-7d accuracy has dropped
   `>=10pp` vs the prior 30d.  Surfaced as warning.

**Wiring:**
- New `loss_insights` collection persists the report.
- New endpoints `GET /api/accuracy/loss_insights` (public read) +
  `POST /api/accuracy/loss_insights/rebuild`.
- Calibration cron (`23:30 UTC`) now also runs `analyze_losses()` and
  primes the in-memory filter set.
- Backend startup hook reloads filters from DB.
- `get_top_predictions()` filters out picks whose
  `(market, conf_bucket)` is in `low_value_buckets` OR whose
  `(country, market)` is in `country_market_blind`.

**Initial run results (180-day lookback):**
- 4 low-value buckets:
  - Asian Handicap 50-59% conf → 34.4% acc (n=32)
  - **Asian Handicap 70-79% conf → 27.3% acc (n=33)** ⚠ high-conf picks below coin-flip
  - HT Result 50-59% conf → 27.1% acc (n=48)
  - **HT Result 80-89% conf → 36.0% acc (n=25)** ⚠ very-high-conf picks fail majority of the time
- 1 calibration inversion:
  - **HT O/U 0.5: 70-79% bucket = 75.2% acc, 80-89% bucket = 64.7% acc** (-10.5pp inversion).  Model is systematically over-confident on its strongest HT O/U 0.5 picks.
- 0 country blind spots, 0 drift warnings.

These are now applied as silent filters on `/predictions/top15` —
users will see fewer-but-better-calibrated picks immediately.

---

### Iter 73 — Fixtures-sync catch-up on cold deploys (May 6 2026) ✅

**User report:** "Updated rapid Prod key still no prediction in prod"

**Root cause (production diagnostic):**
- API key restored ✅ (now `924f…` like preview, 142,074/150,000 quota).
- `/api/live/snapshot` returns 33 live fixtures ✅.
- BUT `/api/cron/status` shows `last_run_at: null` for **every** scheduled
  job and `/api/predictions/big-leagues` returns "Match not found".
- Translation: production DB is empty because the only thing that
  populates it is `fixtures-sync@00:30 UTC` — and the redeploy
  happened *after* 00:30, so the next run is 24h away.

**Fix (`cron_jobs.py`):**
- Added `_missing_fixtures_today()` catch-up gate to the
  `fixtures-sync@00:30 UTC` job:
  ```python
  today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
  return await db.matches.count_documents({"date": {"$regex": f"^{today}"}}) < 20
  ```
- On every backend boot, if today's fixture count is <20, the job
  runs IMMEDIATELY before going back to its 00:30 UTC schedule.
- Combined with the catch-up gates on daily-slip / evening-slip
  added in Iter 71, this means a fresh deploy at any time of day
  self-heals to a fully-populated state within ~2 minutes:
  fixtures-sync → top15-compile (lazy on first request) →
  daily-slip catch-up → evening-slip catch-up.

**Verified preview:**
- 320 fixtures already in db.matches for 2026-05-06 → catch-up
  correctly skipped (gate=False).  Logic sound; on a cold
  production with 0 fixtures it would have fired immediately.

**User action items:**
1. **Redeploy production** to ship this fix — backend will boot,
   detect 0 fixtures today, run sync, and predictions will appear
   within ~2 minutes.

---

### Iter 72 — xG Trajectory + Lineup Change Monitor + Production Diagnostic (May 6 2026) ✅

**User reports:**
A. xG Trajectory "Due / Lucky" Signal
B. Lineup Change Monitor ("Star Player Out" alert)
C. Production not loading predictions

**(C) Production diagnostic:**
- Hit `https://ndakubet.emergent.host/api/diagnose/upstream` → API-Sports
  returned `errors.access: "Your account is suspended, check on
  https://dashboard.api-football.com"`.
- This is **NOT a code issue** — the user's production RAPIDAPI_KEY
  prefix `97db…` is suspended upstream by API-Sports.  Preview key
  prefix `924f…` runs fine with 142,895/150,000 quota remaining.
- User must resolve the suspension at dashboard.api-football.com
  (usually unpaid invoice / overage / TOS).  No redeploy needed once
  unsuspended.

**(A) xG Trajectory ("Due / Lucky") — `xg_trajectory.py`:**
- For each team, fetches last 5 finished fixtures + their per-team
  Expected Goals from API-Sports `/fixtures/statistics`.
- Computes `xg_diff = goals_scored - expected_goals`:
  - `≤ -1.5` → **DUE** (under-scoring, regression incoming).
  - `≥ +1.5` → **LUCKY** (over-scoring, regression incoming).
- DUE team's Over/BTTS picks → **+4pp confidence**;
  Under/No legs faded by **-2pp**.
- LUCKY team's Win/DC/DNB picks → **-4pp confidence**.
- 24h DB cache (`team_xg_trajectory`) + in-memory cache to keep API
  costs bounded (~6 calls per team, once per day).
- Surfaced under `predictions.xg_trajectory` with full transparency
  (signal + xg_diff + sample count) even when NEUTRAL.

**(B) Lineup Change Monitor — `lineup_monitor.py`:**
- Fetches `/fixtures/lineups?fixture={fid}` (lineups publish ~60min
  before kickoff).
- Lazy-fetches `team_top_players` from `/players?team=&season=` if
  not cached (5-page walk → max-goals + max-assists player).
- Compares each team's starting XI against their cached top
  scorer and top assister.  Emits `{team_id, team_side, missing_players}`.
- Adjustments:
  - Affected side's Win/DC/DNB → **-5pp**.
  - Over 2.5 (any side) → **-3pp**.
  - Opponent's Double Chance → **+2pp**.
- 5-min in-mem cache so repeated polls in run-up to kickoff are free.

**Wiring (`server.py`):**
- Both signals applied in BOTH `/api/predictions/{match_id}` and
  `/api/live/match/{fixture_id}`.  Graceful no-op when data unavailable.
- New `pred.xg_trajectory` and `pred.lineup_alerts` payloads.

**Frontend — Smart-bettor signals bar (`pages/MatchDetailsPage.js`):**
- New banner above the predictions grid, only renders when at least
  one DUE/LUCKY/lineup-alert exists.
- Pills:
  - 🎯 `{team} DUE · xG diff {value}` (emerald)
  - 🎲 `{team} LUCKY · xG diff {value}` (rose)
  - 🚨 `{team} — {Player} (top scorer) out` (amber)
- Per-market rationale annotated with `🎯 Due ↑4pp`, `🎲 Lucky ↓4pp`,
  `🚨 Lineup ↓5pp`, `🚨 Opp lineup ↑2pp`.

**Verified live (Arsenal v Atletico Madrid, UCL, fid=1540843):**
- xG trajectory: Arsenal -1.43 / Atletico +0.12 across 5 finished
  fixtures each — both NEUTRAL (Arsenal narrowly missed DUE threshold).
- Lineup alert: 🚨 **Atletico Madrid — A. Sørloth (top scorer) out**.
- Double Chance "Home Win or Draw": 85.4% → **87.4%** with rationale
  "🚨 Opp lineup ↑2.0pp".
- Smart-bettor signals bar renders the Sørloth alert above the
  predictions grid.

---

### Iter 71 — Cron startup catch-up + time-decay red-card fade (May 6 2026) ✅

**User report:** "The daily curated betslip did not auto produce the slip"

**Root cause:** The asyncio cron is in-memory only.  When supervisor
restarted the backend AFTER 06:00 UTC (e.g., during code edits),
the daily-slip task got cancelled mid-sleep and rescheduled for the
NEXT 06:00 UTC — skipping today entirely.

**Fix (`cron_jobs.py`):**
- New `catchup_check` parameter on `_daily_loop`.  On boot, if
  `now >= target_today` AND `catchup_check()` returns True, the job
  runs IMMEDIATELY before going back to its regular schedule.
- Wired catch-up gates for `daily-slip@06:00 UTC` and
  `evening-slip@16:00 UTC`:
    - `_missing_morning_slip()` → True iff `daily-{today}` not in DB.
    - `_missing_evening_slip()` → True iff `evening-{today}` not in DB.
- Idempotent — won't double-run if both cron+catchup happen to fire
  in the same boot cycle (the slip-id is unique).
- **Verified live:** post-restart at 11:36 UTC, log shows
  `daily-slip@06:00 UTC CATCH-UP: today's run was missed, running now…`
  → `daily-{2026-05-06}` slip compiled and persisted.

**User mandate:** "add time-decay so an early red (≤30') fades −15pp,
mid-match (30–70') −10pp, and late (70'+) only −5pp"

**Fix (`server.py::_adjust_for_red_cards`):**
- New per-event minute lookup → `_decay_for_minute(m)`:
  - `m ≤ 30` → 15pp
  - `30 < m ≤ 70` → 10pp
  - `m > 70` → 5pp
- Each red card's individual fade is summed, capped at 25pp total per
  side, then opponent gets +50% of the fade as a Win-side boost.
- `red_card_events` parsed from the live snapshot (minute string with
  optional stoppage suffix like `45+2'`).  Falls back to flat 10pp/red
  if event minutes missing (defensive).
- `red_card_adjustment` payload now includes `home_boost_pp` and
  `away_boost_pp` so admins can audit the lever weights.

**Verified (synthetic test against Bula vs South Island United):**
- EARLY (15'): DNB 60→45 (−15pp), DC 70→55 (−15pp).
- MID (45'): DNB 60→50 (−10pp), DC 70→60 (−10pp).
- LATE (80'): DNB 60→55 (−5pp), DC 70→65 (−5pp).
- TWO REDS @ 20'+75': cumulative 20pp fade (15+5), DC 70→50.
- BTTS / Corners / Cards / HT markets correctly unchanged across
  all scenarios.

---

### Iter 70 — Red-card aware live predictions (May 5 2026) ✅

**User mandate:** "When a game is live and a team got a red card you have to take that in consideration"

**Backend — live snapshot (`live_snapshot.py`):**
- `get_live_snapshot()` now parses `events[]` from API-Sports
  `/fixtures?live=all` and aggregates per-fixture:
  `home_red_cards`, `away_red_cards`, `red_card_events: [{minute,
  team_side, team_name, player_name, detail}]`.
- Recognises both direct red cards and 2nd-yellow derivatives.

**Backend — in-play signals (`now_playing.py`):**
- New red-card signals on every live match card:
  - One side reduced → `🟥 {team} down to 10 — fade home Win, lean
    {opponent}/Over`
  - Both sides reduced → `🟥🟥 Both teams reduced — game opens up,
    lean Over FT goals`
- `red_cards: {home, away, events}` field added to the `/api/live/now-playing`
  match payload.

**Backend — confidence fade (`server.py::live_match`):**
- New `_adjust_for_red_cards(pred, match, home_reds, away_reds)` —
  in-place fades confidence on Win/DC/DNB/AH picks for the affected
  team and slightly boosts opponent picks.  Deltas: −10pp per red on
  affected side, capped at −25pp; +5pp boost to opponent's Win-side
  markets.
- Side detection covers both team-name match AND generic phrasing
  ("Home Win", "Home Win or Draw", "Home (-1)").
- Rationale annotated with `⚠ Adjusted -10.0pp for red card` so users
  understand the fade.
- `/api/live/match/{fid}` response now includes `live.red_cards`
  + `predictions.red_card_adjustment` summary.
- `is_live` resolution now also consults the live snapshot — local
  `db.matches.status` lags fixtures-sync by up to 24h, snapshot is
  live-truth.

**Frontend — `<LiveOverlay>` component:**
- Renders a `🟥 H1` / `🟥 Home ×2` / `🟥 H1 A1` pill alongside the
  minute + score on every live overlay (compact and full variants).
- `data-testid="live-redcards-{fid}"` for testability.
- Picks up automatically across every prediction card on the platform
  (homepage, search, big-leagues, betslips, match-details).

**Verified live (fid=1542449, Bula vs South Island United, 1H 61'):**
- Snapshot: `home_red_cards=1, away_red_cards=0`,
  event: `S. Hughes (Bula) Red Card 45'`.
- DNB "Home Win (Draw Refunded)": **54.0% → 44.0%** (-10pp).
- Double Chance "Home Win or Draw": **65.6% → 55.6%** (-10pp).
- Other markets (BTTS, HT O/U 0.5, Corners, Cards) correctly
  unaffected.
- Homepage now-playing card surfaces:
  `🚩 Bula down to 10 — fade home Win, lean South Island United/Over`.

---

### Iter 69 — Per-(market, league) self-learning + drill-down (May 5 2026) ✅

**User mandate:** "SELF-LEARNING for to better the accurancy of the league markets"

**Backend (`calibration.py`):**
- New `_HIGH_DELTA_PAIRS` and `_UNDERPERFORMING_PAIRS` in-memory sets
  populated during every rebuild.  A `(market, league)` pair is flagged
  HIGH-DELTA when ≥12pp over-confident with ≥15 samples in that
  specific league — even if the market is globally well-calibrated.
- `_blend_weight_for(market, league)` now triggers the heavy 70/30
  blend on flagged pairs, not just on globally over-confident markets.
- `is_pair_underperforming(market, league)` exposed; `<40%` hit-rate
  pairs with ≥15 samples are filtered from `get_top_predictions` for
  that specific league only — other leagues keep the market.
- Pairs persisted to `calibration_meta.high_delta_pairs` +
  `underperforming_pairs` and re-loaded into in-memory sets on every
  backend startup via `load_calibration_meta`.
- Initial run flagged 3 high-delta pairs (Premier League × Corners /
  Cards / HT Result) — these will now use the heavier blend in addition
  to whatever the global calibration says.

**Backend (`server.py::get_top_predictions`):**
- Experimental-market filter extended to also drop pair-level
  underperforming markets when the prediction's league matches.
  Picks remain visible across other leagues.

**Backend (`routes/admin_routes.py::calibration_status`):**
- Response now includes `high_delta_pairs` and `underperforming_pairs`
  so admin dashboards can audit which (market, league) combinations
  are auto-corrected by self-learning.

**Frontend (`pages/AccuracyPage.js`):**
- Rows in the Accuracy-by-league table are now click-to-expand —
  reveals per-market breakdown for that league
  (`BTTS 2/2 100% · HT Result 1/2 50% · ...`).
- Drill-down lets users see *which* markets are dragging a league's
  accuracy and which are doing the heavy lifting.

**Verified live:**
- Calibration rebuild: 1123 market_calibration rows · 473 team rows ·
  11 markets · 94 leagues · 435 teams.
- 7 globally high-delta markets (1X2, DNB, DC, AH, Corners, Cards,
  HT Result) + 3 pair-level high-delta entries (PL × Corners / Cards /
  HT Result).
- Click-to-expand on Premier League (Hong-Kong) reveals 8 markets
  with hit-rates ranging from 50% (HT BTTS, HT Result) to 100%
  (BTTS, 1X2, DNB, DC, AH, HT O/U 0.5).

---

### Iter 68 — Accuracy by League (May 5 2026) ✅

**User mandate:** "In accuracy track league accurancy as well"

**Backend (`routes/accuracy_routes.py`):**
- New `GET /api/accuracy/by_league?days=N&min_samples=10&limit=100`.
- Mongo aggregation over `prediction_results.results[]` grouped by
  `(league_name, country, market_type)` then rolled up per
  `(league_name, country)` so duplicate league names across countries
  (Hong-Kong vs England Premier League) stay distinct.
- Returns each league with `{total, correct, accuracy_pct, by_market,
  last_settled_at}`, sorted highest accuracy first.

**Frontend (`pages/AccuracyPage.js`):**
- New "Accuracy by league" card under the by-market / by-risk grid.
- 7d / 30d / 90d / 180d window tabs (default 30d) — switching reissues
  the API call.
- Sortable table: League · Country · Settled · Hits · Accuracy
  (colour-tone bar matches the existing accuracyTone helper).

**Verified live (180-day window):**
- 40 distinct (league, country) buckets with ≥10 settled markets.
- 5 distinct "Premier League" entries correctly disambiguated:
  Hong-Kong 85.7% / England 75.0% / Egypt 68.8% / Ethiopia 55.6% /
  Russia 53.3%.
- Top performers: First League (Armenia) 91.7%, League Two (China)
  90.0%, Druha Liga (Ukraine) 86.7%.
- Big-five reference: La Liga 67.2%, Ligue 1 64.0%, Serie A (Italy)
  58.7%, Bundesliga 49.3%.

---

### Iter 67 — Corners/Cards real settlement + ROI Tracker (May 5 2026) ✅

**User mandate:**
1. "History is not Settling corners" — Corners/Cards markets had `outcome=None`
   permanently; users saw them as never-graded in History.
2. "Add a ROI Tracker widget on the betslips page showing 7-day / 30-day ROI
   for the curated morning + evening slips."

**Backend — corners/cards settlement (`accuracy_tracker.py`):**
- New `_fetch_fixture_stats(api_key, fid)` — pulls `/fixtures/statistics`
  from API-Sports and aggregates `Corner Kicks`, `Yellow Cards`, `Red Cards`
  → `{corners, yellow_cards, red_cards, total_cards}`.
- New `_parse_over_under_line(text)` extracts the numeric line from
  market_type or prediction string ("Over 10.5 Corners" → 10.5).
- `_evaluate_prediction` extended with `stats` kwarg + Corners/Cards
  branch: grades Over/Under against the actual stats counts.
- Settle loop fetches stats once per fixture **only if** that fixture
  has a Corners or Cards market — keeps per-tick API call count low.
- `prediction_results.stats` + `stats_fetched_at` persisted for audit.

**Backend — historical backfill:**
- New `accuracy_tracker.backfill_corners_cards(db, api_key, max_fixtures)`
  walks `prediction_results` rows where `outcome=None` for Corners/Cards
  (newest first), fetches stats, re-evaluates, and updates the doc in
  place.  Refreshes accuracy summary + calibration table after.
- New admin endpoint `POST /api/admin/results/backfill-corners-cards?max_fixtures=200`.
- **One-shot backfill executed live**:
  - Corners: 53 → **99 graded** (+46), accuracy 53.5%
  - Cards:   53 → **99 graded** (+46), accuracy 62.6%
  - Some old fixtures (101) had stats unavailable on API-Sports — these
    stay `outcome=None` (expected; upstream purges detail after months).

**Backend — ROI endpoint (`routes/daily_slip_routes.py`):**
- `GET /api/account/daily-slip/roi?days=N` — aggregates accumulator ROI
  per slot (`morning`, `evening`, `all`) under a unit-stake (1u/slip)
  model:
  - All gradable legs WON → return = effective combined odds (voids
    treated as ×1.00 multiplier).
  - Any leg LOST → stake lost.
  - Slip with PENDING/LIVE legs → excluded from settled ROI.
  - Voided slips → push (return = stake).
- Returns `{settled_slips, won_slips, lost_slips, pending_slips,
  stake_units, return_units, profit_units, roi_pct}` per slot.

**Frontend — ROI Tracker widget (`pages/DailyBetslipsPage.js`):**
- New `RoiPill` component with sentiment colour
  (green for positive ROI, rose for negative, slate for —).
- ROI Tracker bar under the AUTO-CURATED badge with 5 pills:
  `MORNING 7d / MORNING 30d / EVENING 7d / EVENING 30d / ALL 30d`.
- Both /history and both /roi (7d, 30d) fetched in parallel on mount
  via `Promise.all` — single round-trip cost.

**Verified live:**
- Backfill graded 72 markets across 36 fixtures (10s settle window
  too short for some recent fids; 16 had no stats yet from API).
- Sample graded outcomes:
  - Smouha 0-1 Zamalek (11 corners): "Over 10.5 Corners" → ✓ HIT;
    "Over 5.5 Cards" (2 cards) → ✗ MISS.
  - Al Ahly 3-0 Enppi (8 corners): "Over 12.5 Corners" → ✗ MISS.
  - 1-1 with 11 corners + 7 cards: "Over 9.5 Corners" ✓ HIT,
    "Over 3.5 Cards" ✓ HIT.
- ROI endpoint returns 200; today both slots show "—" because legs
  still PENDING (slips will settle as the day's matches conclude).
- ROI Tracker widget renders 5 pills under the page header.

---

### Iter 66 — Tonight's Bonus Slip + Corners/Cards removed (May 5 2026) ✅

**User mandate:**
1. "Remove cards and corners market from the users betslip" — these aren't
   gradable on the free API-Sports tier, creating permanent VOIDs that
   damage user trust.
2. "Add a Tonight's bonus slip at ~16:00 UTC for late-evening fixtures —
   the 06:00 UTC compile misses anything not yet in cache so any
   high-confidence late-add (UCL, late South-American kickoffs) currently
   falls outside the curated daily slip."

**Backend changes (`daily_slip_compiler.py` rewrite):**
- New `MARKET_BLOCKLIST = {"Corners", "Cards"}` — filtered at candidate
  collection time so they never reach the slip.
- New `slot` parameter on `build_daily_slip_for_date` / `get_daily_slip`:
  - `slot="morning"` → 20 legs, all-day window (default).  slip_id
    `daily-{date}` (back-compat).
  - `slot="evening"` → 10 legs, kickoff filter `>= 16:00 UTC` (with a
    +30h cap for late South-American windows).  slip_id `evening-{date}`.
- Per-market caps relaxed (DC 5, DNB 5, BTTS 4, OU 2.5 4, HT O/U 0.5 4,
  HT BTTS 3) to accommodate fewer market types after the blocklist.
- `list_daily_slips` returns BOTH morning + evening per day, ordered by
  `date desc`, then `slot asc` so morning sorts before evening.
- `get_daily_slip(slot="evening")` does NOT auto-compile pre-16:00 UTC
  (returns None) so the UI can hide the bonus card before cutoff.

**Cron (`cron_jobs.py`):**
- New `evening-slip@16:00 UTC` daily job, sibling of `daily-slip@06:00 UTC`.

**Routes (`routes/daily_slip_routes.py`):**
- `GET /api/account/daily-slip/today` now returns:
  ```json
  { "today": "YYYY-MM-DD", "morning": {...}, "evening": {...|null}, ...morning fields }
  ```
  Top-level fields mirror the morning slip for back-compat with existing
  clients.
- `POST /api/admin/daily-slip/rebuild?slot=evening&date=YYYY-MM-DD` —
  admin-only manual recompile per slot.

**Frontend (`pages/DailyBetslipsPage.js`):**
- New `isEvening` branch on `SlipCard` — indigo gradient card,
  Trophy icon, "Tonight's Bonus Slip" title, EVENING pill.
- Hero copy updated to mention both compile windows.
- Both slips render under "TODAY" bucket since they share the date key.

**Verified live:**
- Morning slip (`daily-2026-05-05`): 20 legs, 5 markets, no Corners/Cards.
  Mix: `DC×7, DNB×5, BTTS×4, HT O/U 0.5×2, HT BTTS×2`.
- Evening slip (`evening-2026-05-05`): 10 legs, 3 markets, all kickoffs
  16:00 UTC ≤ ko ≤ +30h.  Avg 95.5% conf, combined @1.67.
  Mix: `DC×5, DNB×4, BTTS×1`.  Status: 4 WON · 1 LOST · 5 PENDING.
- `/api/cron/status` now lists 8 jobs including `evening-slip@16:00 UTC`.
- Page render: TODAY · 2, both cards stack with distinct visual treatment.

---

### Iter 65 — Daily-slip diversification + lazy-settle gate fix (May 5 2026) ✅

**User reports:**
1. "Many games already settled but showing pending" — finished matches stayed
   PENDING because the lazy-settle gate read `db.matches.status` (still "NS"
   locally; fixtures-sync only runs at 00:30 UTC).
2. "Diversify daily betslip — include Over 0.5 HT, BTTS, HT BTTS too" —
   the slip was sort-by-confidence only, so DNB / Double Chance dominated
   every single slot.

**Backend fixes:**

1. **`routes/daily_slip_routes.py` — lazy-settle gate**
   - Replaced the `db.matches.status ∈ {FT,AET,PEN}` check with a
     **kickoff-time-elapsed** check (`kickoff <= now - 110 min`).  Local
     status field can be hours stale; the settler itself queries
     API-Sports live, so it always pulls fresh state.
   - Switched from synchronous `await update_results_for_finished_matches`
     to `asyncio.create_task(...)` — settle now runs in background so the
     `/today` and `/history` responses return in **<400 ms** instead of
     blocking 30-60 s on API-Sports latency.
   - Fixed import bug: `from results_settler` → `from accuracy_tracker`
     (results_settler module doesn't exist; previous error was swallowed
     at debug log level so settle was never firing).
   - VOID vs PENDING resolution: when a fixture is graded but the leg's
     market_type isn't in `outcomes` (Corners / Cards aren't graded yet),
     show **PENDING with FT score** instead of mis-labelling as VOID.

2. **`daily_slip_compiler.py` — market diversification**
   - New `MARKET_CAPS` table (DNB ×4, DC ×4, BTTS ×3, HT BTTS ×2,
     HT O/U 0.5 ×3, OU 2.5 ×3, Corners ×2, Cards ×2, etc.).
   - New `ENSURE_PRESENT` list — guarantees one BTTS, HT BTTS,
     HT O/U 0.5, OU 2.5 leg before the high-confidence flood fills the
     rest of the slip.
   - Three-pass selector: ensure-present → top-by-confidence under caps →
     relax caps if slots remain.
   - New `slip.market_mix` field on the response so the UI can render a
     market-breakdown strip.

**Frontend fix (`pages/DailyBetslipsPage.js`):**
   - Header rollup now shows `●LIVE n` pulse-dot when any leg is in-play.
   - New market-mix pill row under the legs counter
     (`DNB ×4 · BTTS ×3 · HT O/U 0.5 ×2 …`).
   - Added data-testids on every rollup counter for testability.

**Verified live (testuser1@ndakubet.com, slip `daily-2026-05-05`):**
- 20 legs across 7 distinct markets:
  Double Chance ×5 · DNB ×4 · BTTS ×3 · Corners ×2 · Cards ×2 ·
  HT O/U 0.5 ×2 · HT BTTS ×2.
- Status mix after lazy-settle: 3 WON · 3 LOST · 1 LIVE · 12 PENDING ·
  1 VOID (Corners, un-gradable).
- Settled legs show real FT scores: Al Ahly 3-0 Enppi (DC WON),
  Maccabi Tel Aviv 4-0 Hapoel Petah Tikva (DC WON), Hapoel Ramat
  Gan 1-1 Maccabi Petah Tikva (HT BTTS WON), Smouha 0-1 Zamalek
  (HT O/U 0.5 LOST), Flora Tallinn 1-0 Trans Narva (DNB LOST),
  Táborsko II 3-2 Jiskra Domažlice (DNB LOST).
- Endpoint response time: 0.4 s.

---

### Iter 64 — Lazy-settle + LIVE pill on Daily Slips (May 5 2026) ✅

**User report:** "Some shows pending while already settled."

**Root cause:** The 15-minute settle cron and the in-memory live snapshot
were both correctly updating the DB, but the daily-slip read path didn't
trigger them on demand — so a user opening `/account/betslips` between
cron ticks saw "PENDING" on legs whose match had finished or kicked off.

**Fix in `routes/daily_slip_routes.py`:**
- New `_ensure_settled(slip)` helper: counts finished-but-ungraded legs
  and triggers `update_results_for_finished_matches(db, api_key, lookback_hours=48)`
  inline before computing per-leg verdicts. Idempotent.
- `_attach_leg_settlement` now also reads `live_snapshot.get_live_snapshot()`
  and `db.matches.status` so legs whose match is in `1H/HT/2H/ET/P/BT/LIVE`
  are tagged `status="LIVE"` with `minute`, `score_str`, `match_status` —
  not "PENDING".
- Slip-level rollup tracks `live` separately from `pending` so the UI
  shows accurate counters.
- Slip `status` recompute treats either `pending > 0` OR `live > 0`
  as still-OPEN (previously only `pending` was checked, so a slip with
  legs all live + finished would mis-flip to WON/LOST).

**Verified live (testuser1@ndakubet.com):**
- `/api/account/daily-slip/today` → 13 legs, rollup
  `{won: 3, lost: 3, void: 0, live: 1, pending: 6}`, status `OPEN`.
- LOST leg: Flora Tallinn vs Trans Narva — DNB, FT 1-0, settled_at attached.
- WON leg: Maccabi Tel Aviv vs Hapoel Petah Tikva — Double Chance, FT 4-0.
- LIVE leg: Arsenal vs Atletico Madrid — Corners, 1H, 20', 0-0.
- PENDING leg: Union RB Weinland Gamlit vs Ilz — kickoff in future.
- `/api/account/daily-slip/history?days=10` returns same enriched payload.

---

### Iter 63 — Per-leg settlement status on Daily Slips (May 5 2026) ✅

**User mandate:** "In the user betslip of the day beside the game display
the settled result: pending, won, lost"

**Backend (`routes/daily_slip_routes.py`):**
- New `_attach_leg_settlement(slip)` helper joins each leg's
  `(fixture_id, market_type)` against `db.prediction_results.results`
  (also handles legacy `market_outcomes` / `markets` schema).
- Per-leg verdict mapped to `WON / LOST / VOID / PENDING` and stored
  on `leg.settlement = {status, actual_score, settled_at}`.
- Slip-level `leg_rollup = {won, lost, void, pending, total}` computed
  in one pass.
- Slip `status` auto-recomputed from rollup (was always "OPEN" at
  compile time): `OPEN` → `WON` → `LOST` → `SETTLED` (mixed).
- Both `/api/account/daily-slip/today` and `/history` now enrich
  slips before responding.

**Frontend (`pages/DailyBetslipsPage.js`):**
- Header rollup pills next to legs/avg/odds:
  `✓3 ✗3 ⏳7` (won/lost/pending — emerald/rose/amber).
- Per-leg status pill on the right side:
  - ✓ Won — emerald
  - ✗ Lost — rose (card dimmed to opacity-75)
  - Void — slate
  - Pending — amber
- FT score badge next to team names when settled
  (`FT 1-0`, `FT 3-2`, …).

**Verified:** today's slip renders 3 WON · 3 LOST · 7 PENDING with
correct per-leg pills, FT scores, and slip-level rollup.



**User reports:**
1. "On aiscore live to view the live page getting: This domain is unauthorized"
2. "The iframe is just black not showing" (after first attempt)

**Root cause:** Aiscore's live 3D widget (`widgets.thesports01.com/en/3d/football?...`)
runs a multi-stage anti-frame check at runtime — it reads
`document.referrer`, `window.top.location`, `window.parent.location`,
and probably calls a server-side validation XHR.  When ANY check fails
the bundle calls `display:none` on its app root, leaving a black box.
Loading aiscore.com directly in a frame doesn't help either — they
enforce `X-Frame-Options: SAMEORIGIN`.

**Fix — backend referrer-spoofing iframe proxy + always-on fallback CTA:**

1. New `GET /api/streams/embed?u=<widget-url>&page=<aiscore-page>`
   in `routes/streams_routes.py`:
   - SSRF-guarded by an explicit allowlist
     (`widgets.thesports01.com`, `widgets.sports01.com`, `tv.thesports01.com`).
   - Server-side fetch of the widget HTML with `Referer: aiscore.com`.
   - Injects a JS shim BEFORE the upstream bundle that overrides:
     `document.referrer`, `window.top`, `window.parent`,
     `window.location.ancestorOrigins` — every probe the upstream's
     auth-gate uses.
   - Adds a `<base href="<upstream>/">` so all sub-resources (JS / CSS /
     images / WebSockets) still load directly from the upstream — no
     need for asset-by-asset proxying.
   - CSS reset (`html,body,#app,#root{height:100%;...}`) so the widget's
     percentage-height children render in the iframe.
   - Returns `X-Frame-Options: ALLOWALL` and
     `Content-Security-Policy: frame-ancestors *` for clean
     same-origin embedding.

2. Frontend (`LiveMatchPage.js` + `LiveStreamModal.js`):
   - `REFERRER_PROTECTED_HOSTS` allowlist + `buildIframeSrc()` helper
     auto-routes any stream whose host is protected through the proxy.
   - `referrerPolicy` switched from `no-referrer` → `origin`.
   - **Always-on fallback CTA**: a "Open on aiscore" pill in the
     top-right corner of the player area (data-testid
     `stream-open-source` / `stream-modal-open-source`).  Even when
     the upstream's server-side check beats our shim and leaves the
     iframe black, users always have a guaranteed working path to the
     upstream page in a new tab.

**Verified live:**
- Curl: proxy returns HTTP 200, full shim + base + CSS injected.
- SSRF guard: non-allowlisted hosts → 400.
- Browser: `document.referrer` inside the proxied frame reads the
  aiscore match URL (was empty before).  No "This domain is
  unauthorized" message rendered.  When the upstream still
  black-screens (server-side check), the "Open on aiscore" pill is
  always visible top-right (verified screenshot).



**User report:** "On aiscore live to view the live page getting: This domain
is unauthorized"

**Root cause:** Aiscore's live 3D widget (`widgets.thesports01.com/en/3d/football?...`)
includes a runtime referrer check in its JS bundle that reads
`document.referrer` and rejects any frame whose top-level origin isn't
aiscore.com.  Our previous iframe used `referrerPolicy="no-referrer"` so
the bundle saw an empty referrer and the check failed with "This domain
is unauthorized".  Loading aiscore.com itself in an iframe doesn't help
either — they enforce `X-Frame-Options: SAMEORIGIN`.

**Fix — backend referrer-spoofing iframe proxy:**
- New `GET /api/streams/embed?u=<widget-url>&page=<aiscore-page>`
  in `routes/streams_routes.py`:
  1. SSRF-guarded by an explicit allowlist (`widgets.thesports01.com`,
     `widgets.sports01.com`, `tv.thesports01.com`).
  2. Server-side fetch of the widget HTML with `Referer: aiscore.com`.
  3. Injects a tiny pre-bundle JS shim that overrides
     `document.referrer` via `Object.defineProperty(...)` so the
     upstream's runtime check sees a whitelisted aiscore origin.
  4. Adds a `<base href="<upstream>/">` so all sub-resources (JS / CSS /
     images / fonts / WebSockets) still load directly from the upstream
     — no asset-by-asset proxy needed.
  5. Returns with `X-Frame-Options: ALLOWALL` and
     `Content-Security-Policy: frame-ancestors *` so the iframe loads
     same-origin from our frontend without any CSP friction.
- Frontend (`LiveMatchPage.js` + `LiveStreamModal.js`):
  - Added `REFERRER_PROTECTED_HOSTS` allowlist + `buildIframeSrc()`
    helper that auto-routes any stream whose host is in the list
    through `/api/streams/embed?u=...&page=...`.
  - Changed `referrerPolicy` from `no-referrer` → `origin` (the proxy
    handles spoofing; `origin` is sufficient for non-protected hosts).

**Verified live:**
- Curl: proxy returns HTTP 200, JS shim + `<base>` injected.
- SSRF guard: `?u=https://evil.com/...` → HTTP 400.
- Browser: `document.referrer` inside the proxied frame reads
  `https://www.aiscore.com/match-como-napoli/m2q15iz2j59ce76` (was
  empty before).  No "This domain is unauthorized" error rendered.



**User-reported bug:** "In today's pick how come I only see 1 match?"
**Cause:** The cache-served filter at `server.py:1454-1459` dropped every
match whose kickoff timestamp was already past `now`.  At 18:10 UTC on
May 5, 12 of today's 13 cached predictions had kicked off, leaving only
Arsenal vs Atletico (19:00 UTC).

**Fix (Iter 60):** keep matches up to 4 hours past kickoff so live +
recently-finished fixtures stay visible:

```python
STALE_AFTER_S = 4 * 3600
live_only = [p for p in cached["predictions"]
             if (p.match.timestamp + STALE_AFTER_S) >= now_ts]
```

**Iter 61 follow-up — "Show finished matches today" toggle:**
- New `show_settled=true` query param on `GET /api/predictions/top15`
  bypasses the staleness filter entirely so users can review the day's
  full slate of picks.
- Backend joins `db.prediction_results` (schema `results: [{market_type, outcome: bool}]`)
  and attaches `settlement: {actual_score, verdicts: {market: HIT|MISS|VOID}, markets_won, markets_lost}`
  to every fixture that has settled.
- HomePage:
  - New toggle `data-testid="show-settled-toggle"` (visible whenever
    Today / All-leagues / All-tier is selected, even with 0 matches).
  - SETTLED badge in card header: `● SETTLED · FT 3-2 ✓2 ✗4`.
  - Per-market HIT/MISS/VOID pill replacing the AddToSlip button on
    settled rows.  Cards are emerald-bordered for HITs, rose-bordered
    + opacity-80 for MISSes.

Verified live: at 18:33 UTC on May 5 with 12 of 13 picks past kickoff,
the toggle reveals 13 cards with **6 SETTLED badges, 19 HIT pills,
10 MISS pills** (e.g. Táborsko II 3-2 Jiskra Domažlice — DNB MISS,
Double Chance MISS, BTTS HIT, HT O/U 0.5 HIT).



**User mandate:** "Add a possibility to all prediction to detect if the
game is live to be able to have live statistics … team pages /team/arsenal
… give users every morning a betslip in his account combinaison of 20
highly winning ticket. And keep/organise betslips per days."

**Defaults applied:** full live LMI overlay + auto-link team names everywhere
+ one platform-curated 20-leg slip at 06:00 UTC + day-grouped /account/betslips.

**Backend additions:**
- `backend/live_snapshot.py` (new) — lightweight `/api/live/snapshot`
  endpoint with 25s TTL in-memory cache.  Returns
  `{ fixtures: { "<fid>": {status, minute, home_score, away_score, score_str} } }`.
- `backend/routes/team_routes.py` (new) — `GET /api/team/<slug>` returns
  team meta, accuracy strip (W/L/hit_rate over 30d window from
  `db.prediction_results`), upcoming + recent feeds with attached
  predictions, and SEO share meta (og:title, og:description,
  canonical_url).  Slugify is accent-insensitive — `atletico-madrid`
  matches DB row `Atletico Madrid`.
- `backend/daily_slip_compiler.py` (new) — picks top-20 by confidence
  (any market) with max 1 leg per fixture, MIN_CONFIDENCE=60 floor,
  computes combined odds (∏ 1/p) and confidence stats.  Persisted to
  `db.daily_slips` keyed by `slip_id = daily-{date}`.  Auto-recompiles
  on lazy reads if the cron job hasn't fired yet.
- `backend/routes/daily_slip_routes.py` (new) —
  `GET /api/account/daily-slip/today` (JWT-auth required) +
  `GET /api/account/daily-slip/history?days=30` (auth) +
  `POST /api/admin/daily-slip/rebuild?date=YYYY-MM-DD` (manual recompile).
- `backend/cron_jobs.py` — registered `daily-slip@06:00 UTC` job that
  invokes `build_daily_slip_for_date(db)` every morning.

**Frontend additions:**
- `frontend/src/context/LiveSnapshotContext.js` — `useLiveSnapshot()`
  hook polls `/api/live/snapshot` every 30s and exposes
  `isLive(fid)` + `getLive(fid)` to any component.
- `frontend/src/components/LiveOverlay.js` — animated badge with
  current minute + score, two variants (full / compact).  Renders
  nothing when fixture isn't live.
- `frontend/src/components/TeamLink.js` — slugify + `<Link>` wrapper.
  Drop-in replacement for plain team-name strings; auto-links every
  occurrence to `/team/<slug>`.
- `frontend/src/pages/TeamPage.js` — `/team/:slug` route with hero
  (logo + name + share), AccuracyStrip (W/L/hit-rate/total grid),
  upcoming + recent FixtureRow lists, native Web Share API + clipboard
  fallback, sets `document.title` for OG-share previews.
- `frontend/src/pages/DailyBetslipsPage.js` — `/account/betslips` with
  4 day-buckets (Today / Yesterday / Last 7 Days / Older), each slip
  is a collapsible card showing legs (with TeamLinks + LiveOverlays),
  status badge (OPEN / WON / LOST), avg confidence, combined odds.
  Auth-gated — redirects to `/auth?next=/account/betslips`.
- `frontend/src/pages/SearchPage.js` — every fixture card now uses
  `<TeamLink>` for team names + `<LiveOverlay>` in the header strip.
  Upcoming fixtures auto-promote to `live` treatment if the snapshot
  says they kicked off.
- `frontend/src/pages/HomePage.js` — same TeamLink + LiveOverlay
  treatment on every match card.  Fixed a critical scoping bug where
  `fid` was declared inside an IIFE but referenced outside (would
  have crashed the entire homepage tree).
- `frontend/src/components/TopNav.js` — amber "Daily Slips" CTA next
  to the account avatar for logged-in users.
- `frontend/src/pages/AuthPage.js` — login/register handler now honors
  `?next=<path>` query param so the `/account/betslips` redirect
  flow lands the user where they intended.

**Test results (testing agent iter_13):** 11/11 backend pytest passed,
4 frontend critical flows verified, 1 critical HomePage scoping bug
caught + fixed by the agent, 1 medium UX nit (auth ?next= ignored)
fixed by main agent.  Verified live: 5 simultaneous LIVE overlays on
`/account/betslips` (Flora Tallinn 89' 1-0, Al Ahly 45' 2-0, Maccabi
Tel Aviv 60' 2-0, Smouha SC 44' 0-0, Hapoel Ramat Gan 90' 0-1) +
Daily Slip card showing "13 legs · avg 96.6% · combined @1.61 · OPEN".



**User mandate:** "Add a feature to predict on demand — search a team and
see what's playing now AND get predictions including what's not playing."

**Defaults applied** (user did not specify): universal search box (team /
league / country, free-text), three sections (Live now / Upcoming next 30d
/ Recent last 7d), full 9-market prediction set, search bar always-on in
TopNav (desktop + mobile rows) and a dedicated `/search` page.

**Backend:**
- `backend/routes/search_routes.py` (new, 200+ lines):
  - `GET /api/search/predictions?q=<term>&days_back=7&days_ahead=30` —
    Mongo regex match on `home_team.name`, `away_team.name`, `league.name`,
    `league.country` with an accent-insensitive Python post-filter
    (Mongo regex is byte-level so 'Atletico' would miss 'Atlético').
    Buckets results into live / upcoming / recent based on
    `LIVE_STATUSES = {1H, HT, 2H, ET, P, BT, LIVE}` and
    `FINISHED_STATUSES = {FT, AET, PEN}`, with past-kickoff scheduled
    matches treated as recent for clean UX.  Attaches the cached
    prediction (`db.predictions`) for live + upcoming, and the settled
    outcome (`db.prediction_results`) for recent.
  - `GET /api/search/teams?q=<prefix>` — autocomplete returning distinct
    home/away team names, prefix-ranked.
- `backend/server.py:2814` — wired via `build_search_router(db)`.

**Frontend:**
- `frontend/src/pages/SearchPage.js` (new) — `/search` route with hero
  ("Predict any team, on demand"), pre-filled SearchBar, three
  collapsible Section blocks each rendering a `FixtureCard` with up to
  8 markets per fixture and `AddToSlipButton` on every market (omitted
  on `recent` cards since settled markets aren't bettable).
- `frontend/src/components/SearchBar.js` (new) — debounced (250ms)
  autocomplete via `/api/search/teams`, Enter-to-submit,
  Escape-to-blur, 150ms blur delay so click-on-suggestion still
  registers.
- `frontend/src/components/TopNav.js` — desktop SearchBar between nav
  and right cluster, mobile/tablet bar in second row, both synced with
  the active `?q=` URL param when on `/search` (via
  `useSearchParams` + `key={hdr-${headerQuery}}` to remount).
- `frontend/src/App.js` — `/search` route registered.

**Test results (testing agent iter_12):** 14/14 backend pytest passed,
4/4 frontend e2e passed, zero critical/minor issues.  Verified live:
- `/search?q=Arsenal` → Arsenal vs Atletico Madrid card with real
  Forebet • Match Result @ 41% + Forebet • Goals Total @ 53%
- `/search?q=Premier%20League` → 54 fixtures, 1 LIVE
  (AlIttihad vs AlTaliya · 2H, full 9-market render)
- `/search?q=Brazil` → Coritiba U17, Ypiranga-RS, Joinville U20…
- Empty/missing q → 422 (Pydantic Query bounds)
- Accent-insensitive: `q=Atletico` matches `Atlético Madrid`
- Autocomplete: `q=arsen` → 8 prefix-ranked Arsenal-family teams



**User mandate (carried from Iter 56):** wire forebet.com through the
existing Webshare CA proxy, defeat the 403 anti-bot wall, surface real
`Forebet • Match Result` and `Forebet • Goals Total` markets — NO mock
data, real-money users, regulatory critical.

**Three blockers found and fixed:**

1. **Brotli decode failure** — `forebet_scraper._HEADERS` requested
   `Accept-Encoding: gzip, deflate, br` but Python `requests` can't
   decompress brotli without the `brotli` package (not installed,
   not part of requirements).  Every Forebet HTTP 200 was returning
   gibberish bytes, so the BeautifulSoup parser found 0 cards
   regardless of HTML class names.  **Fix**: dropped `br` from the
   Accept-Encoding header (`gzip, deflate` only).  130 real matches
   parsed immediately.

2. **Proxy env vars read at import time** — `forebet_scraper`
   read `BETWAY_PROXY_*` at module-load via top-level `os.environ.get`,
   but `server.py` imports `forebet_scraper` (line 30) BEFORE
   `load_dotenv()` (line 54).  Result: proxy vars were always empty
   strings → `_build_proxies()` returned `None` → direct connect →
   403.  **Fix**: moved env reads inside `_build_proxies()` so they
   happen lazily on every call after dotenv has run.

3. **Critical scope-leak in `get_top_predictions`** — the function
   has TWO loops: candidate-collection (`for match in all_matches`,
   line 1589) sets `home_team_name`, `away_team_name`, `form_home`,
   `form_away`.  Then market-generation (`for item in selected`,
   line 1823) iterates the filtered selections but did NOT re-bind
   these variables.  Result: every fixture's Forebet lookup, deep-
   analyzer BTTS call, and rationale text used the LAST candidate's
   data instead of the current `match`'s.  In Iter 56's logs, every
   fixture reported "Al Ahly vs Enppi" Forebet lookup regardless of
   the actual fixture.  **Fix**: re-bind `home_team_name` /
   `away_team_name` / `home_team_id` / `away_team_id` from `match`
   and pull `form_home` / `form_away` from `item` (which now carries
   them from the candidate collection).

4. **Accent-tolerant Forebet lookup** — added `_normalize_team()`
   helper that strips diacritics (NFKD) before comparing keys.
   Forebet emits `atlético madrid` (with é); our DB stores
   `Atletico Madrid` (no accent).  Without normalization the lookup
   missed every accented team.  Now `arsenal__atlético madrid`
   (cache key) matches `arsenal vs Atletico Madrid` (DB).

5. **Inline Forebet markets in top15** — `generate_professional_prediction`
   already had Forebet wiring (Iter 56) at server.py:1086-1139, but
   `get_top_predictions` runs its own inline market-generation loop
   that does NOT call `generate_professional_prediction`.  Added the
   same `Forebet • Match Result` + `Forebet • Goals Total` block
   inline at server.py:2052-2095, with the same `source == "forebet"`
   guard so synthetic data never leaks.

6. **`POST /api/forebet/warm?days=N`** — warm endpoint extended to
   accept `days` (1-14) for batch warming.  Forward-compatible: the
   Forebet `/en/football-predictions/{date}` URL upstream currently
   returns today's index regardless of the date path segment, so
   days>1 is a no-op today; documented in the docstring so when
   Forebet restores per-date routing the days extension auto-works.

**Verified live (testing agent iter_11: 24/24 passed, 0 failed):**
- POST `/api/forebet/warm` → 130 matches indexed via Webshare proxy
- GET `/api/predictions/top15?day=today` → Arsenal vs Atletico Madrid
  surfaces:
  - `Forebet • Match Result: Draw @ 41.0%`
    rationale: `Forebet (real): H 39% · D 41% · A 20%`
  - `Forebet • Goals Total: Over 2.5 Goals @ 53.2%`
    rationale: `Forebet (real): P(Over 2.5) = 53%`
- 13 distinct (BTTS, confidence) tuples across 13 top15 fixtures
  (variance preserved post-Iter 54 calibration)
- Underperforming markets (1X2, AH, HT Result) still filtered
- Elite-leagues/week 9-market baseline preserved on every PL fixture

**Files touched:**
- `backend/forebet_scraper.py` — lazy proxy env, `gzip, deflate` only,
  `_normalize_team` strip-diacritics, accent-tolerant lookup
- `backend/server.py` — second loop in `get_top_predictions` re-binds
  team_name/form vars; candidate dict carries `form_home`/`form_away`;
  inline Forebet markets at L2052; warm endpoint accepts `days=N`

---

### Iter 56 — Real Forebet + Open-Meteo weather + Per-team calibration v2 (May 5 2026) ✅

User mandate: implement (1) real Forebet integration, (2) Open-Meteo
weather feed into pace adjustments, (3) per-team calibration v2 — all
with NO mock data.  Real-money users.

**1. Real Forebet integration**
- `enhanced_prediction_engine.integrate_forebet_data(match_id, context)`
  now wires to `forebet_scraper.get_forebet_prediction()` (the existing
  scraper at `/app/backend/forebet_scraper.py`).  Context-aware: passes
  team names, match date, home_form, away_form.
- Two new markets in `generate_professional_prediction`:
  - **Forebet • Match Result** — Forebet's H/D/A direct probabilities
  - **Forebet • Goals Total** — Forebet's Over/Under 2.5
- **Synthetic fallback IS NOT surfaced** as a Forebet market.
  Forebet.com currently returns HTTP 403 (anti-bot) so the synthetic
  path activates internally, but per the "no mock data" mandate we
  only surface "Forebet •" markets when `source == "forebet"` (real
  scraped data).  Synthetic data overlaps with our own Poisson model
  anyway — surfacing it would be duplicate signal disguised as a
  separate "expert".  When forebet.com becomes reachable the markets
  will automatically appear.
- Synthetic fallback formula was also fixed (was always producing
  uniform OU 2.5 = 0.20 due to bad expected_goals math).

**2. Open-Meteo weather feed (`weather_provider.py`)**
- Free, no-key, IP-rate-limited only.  Geocoding via Open-Meteo.
- Hourly forecast at venue/city for kickoff hour: temp, precipitation,
  wind speed.
- `pace_multiplier` derivation: heavy rain (>1mm) reduces 2-10%, heavy
  wind (>20kph) reduces 0-5%, ideal conditions add 2%.  Bounded
  [0.85, 1.05].
- Wired into `extended_markets.corners_market` (passed via the
  `weather` kwarg).  When pace multiplier < 0.97 the rationale
  surfaces the conditions: "Weather pace 0.92 (London: 4.5mm rain,
  35kph wind)".
- 30-minute response cache + 24-hour geocode cache.

**3. Per-team calibration v2 — recency-weighted hit rates**
- `calibration.rebuild_calibration_table` now writes `weighted_hit_rate`
  alongside `actual_hit_rate` on every row (both
  `market_calibration` AND `team_market_calibration`).
- Recency weighting: settled outcomes from last 30 days count 1.0,
  30-90 days count 0.7, 90+ days count 0.4.
- `calibrate_confidence` and `get_team_calibration` prefer
  `weighted_hit_rate` when present (legacy rows fall back to plain
  `actual_hit_rate` for backwards-compat).
- Effect: a team that recently went on a hot streak will see its
  calibration adjust within 30 days instead of being dragged by
  6-month-old outcomes.

**Verified live** (testing agent iter_10: 23/26 passed; Forebet
synthetic-uniformity fix applied post-test):
- Open-Meteo wired and functioning (London geocoded → 51.51, -0.13;
  real wind/precipitation in response; pace_multiplier varies with
  weather).
- weighted_hit_rate present on all 983 market_calibration + 421
  team_market_calibration rows.
- Underperforming filter still firing correctly.
- Elite Week shows 9 calibrated markets per fixture (no fake Forebet
  markets when forebet.com 403s; Forebet markets WILL surface when
  forebet.com is reachable).

---

### Iter 55 — Restore full market set on Elite Week (May 5 2026) ✅

User: "In elite week leagues you have removed: HT BTTS, cards,
enhanced.prop/special, corners, HT O/U 0.5 — why? Put it back with
correct math same as on the platform with that level of accuracy and
real data."

**Root cause**: the Elite-Leagues Week endpoint inline-generated
predictions via `generate_prediction_with_external_sources` →
`generate_professional_prediction`, which only emitted **6 markets**
(1X2, Over/Under 2.5, BTTS, Double Chance, Correct Score, Asian
Handicap).  The full 9-market set (HT Result / HT O/U 0.5 / HT BTTS
/ Corners / Cards / Enhanced) lived only in the inline `for match
in all_matches` block of `get_top_predictions` — never reached by
the elite-week / external-data path.

**Fix**: extracted the 5 missing market generators into
`generate_professional_prediction` so every prediction surface emits
the same full market set.  Added directly into the function
(after Asian Handicap, before the calibration pass):

1. **HT Result / HT O/U 0.5 / HT BTTS** — derived from 0.45×FT-xG
   bivariate Poisson (matches the inline logic at server.py:1900-1968).
2. **Corners** — calls `extended_markets.corners_market` with
   `xg.home_xg / xg.away_xg` lambdas.
3. **Cards** — calls `extended_markets.cards_market` with same
   lambdas.

Both Corners and Cards already had Iter 51 fixes (smarter line
selection, sweet-spot 0.65..0.85, cap 92).  Same calibration pass
runs after, so confidences are honest per-fixture.

**Verified live** — every Premier League Elite Week fixture now
emits all 9 markets:
```
Liverpool vs Chelsea:
  DNB         : Home Win @ 79.5%       (Low)
  ↻ OU 2.5    : Under 2.5 @ 63.2%     (Medium, flipped)
  BTTS        : Yes @ 55.0%
  Double Chance: H or D @ 86.5%        (Low — safest)
  Correct Score: 2-1 / 2-0 / 1-1 @ 30%
  HT O/U 0.5  : Over 0.5 @ 74.9%       (Low)
  HT BTTS     : No @ 84.5%             (Low)
  Corners     : Over 12.5 @ 65.1%
  Cards       : Over 5.5 @ 30.0%
```

Underperforming markets (1X2 Match Result, Asian Handicap, HT
Result) correctly filtered platform-wide based on real settled
outcomes.

---

### Iter 54 — Self-learning calibration platform-wide + mock-data audit (May 5 2026) ✅

User: "Use the SELF-LEARNING CALIBRATION to adjust and make things
accurate across the platform.  And make sure there is no mock data
anywhere and use real accuracy data.  Like elite people of the world
will be using my platform with huge money bets.  So I don't tolerate
mistakes."

**Critical bug found**: the underperforming-markets filter (which hides
markets with <45% historical hit rate) was **silently broken**.  The
code at `server.py:970` referenced `predict_match._underperforming_cache`,
but the function is named `generate_professional_prediction`.  The
ensuing `NameError` was swallowed by the try/except — so the filter
NEVER fired in production.  Three markets that real-data tracking knows
are losing (1X2 Match Result @ 38.3%, Asian Handicap @ 28.0%, HT Result
@ 36.4% global hit rates) were being shown to users for months.

**Fixed**:
1. **Calibration filter wired correctly** — replaced broken
   `predict_match` symbol with `generate_professional_prediction`.
   Filter now activates on every prediction request.
2. **External-data path also calibrated** — `generate_prediction_with_external_sources`
   (used by elite-week inline generation) was producing
   un-calibrated confidences.  Added the same per-market + per-team
   calibration pass so confidences are consistent regardless of
   which path generated them.
3. **Removed all mock data**:
   - `enhanced_prediction_engine.integrate_forebet_data` already
     returned None (Iter 51).
   - `enhanced_prediction_engine.generate_match_predictions` no longer
     defaults to fake odds — returns None when real odds unavailable.
   - `enhanced_prediction_engine._assess_schedule/_assess_conditions`
     return neutral 0.5 (was 0.8/0.9 — would inflate priority scoring).
   - `match_analyzer._analyze_weather` returns honest "unavailable"
     instead of cheerful "Weather analysis coming soon".
4. **New admin endpoint** `GET /api/admin/calibration/status` exposes
   live coverage report:
   - settled fixtures (currently 207)
   - market_calibration rows (983)
   - team_market_calibration rows (421)
   - per-market global hit rates (Double Chance 70.0%, HT BTTS 84.8%,
     HT O/U 0.5 72.1%, DNB 56.3%, BTTS 54.1%, 1X2 38.3%, OU 2.5 30.4%,
     AH 28.0%, HT Result 36.4%)
   - underperforming-markets list + high-delta-markets list + rebuilt_at
   - 30-day settlement timeline

**Verified live across all surfaces**:
| Surface | Markets shown | Filter active | Calibration applied |
|---|---|---|---|
| `/api/predictions/top15` | 9 markets (no 1X2/AH/HT Result) | ✅ | ✅ |
| `/api/big-leagues/predictions` | 9 markets | ✅ | ✅ |
| `/api/elite-leagues/week` | 5 markets + smart-flip | ✅ | ✅ (now via Iter 54 wiring) |

Self-learning loop confirmed working end-to-end:
- 207 settled prediction_results (real outcomes from API-Sports/BetsAPI)
- → fed into 983 calibration buckets (per market × per league × per
  confidence-bucket)
- → calibrate_confidence applied to every market on every request
- → underperforming markets auto-hidden
- → binary markets auto-flipped when calibration disagrees

---

### Iter 53 — Restore all markets + smart-flip for binary picks (May 5 2026) ✅

User: "Other markets are removed from the elite leagues — what have
you done. Don't make things poor, make it better."

Iter 52's sub-50% confidence filter was too aggressive — dropped
useful markets entirely instead of keeping them with corrected picks.

**Fix**:
- Reverted the blanket sub-50% filter — every fixture again shows all
  7 markets (1X2, DNB, Over/Under 2.5, BTTS, Double Chance, Correct
  Score, Asian Handicap).
- Added **smart-flip for binary symmetric markets**: when calibration
  drops a binary market's confidence below 50% (e.g. PL Over 2.5
  calibrating to 36.8%), the prediction direction is flipped and the
  confidence becomes `100 - calibrated` capped at [50, 75].  Affects
  Over/Under 2.5, BTTS, HT BTTS, HT O/U 0.5.  3-way markets (1X2 /
  Asian Handicap / Correct Score) are left untouched.
- Rationale tagged `[Flipped]` so the user sees what happened.

**Verified live** — Liverpool vs Chelsea: 7 markets surfaced with
1X2 43%, DNB 79.5%, **Over/Under 2.5 flipped to Under 2.5 @ 63.2%**
(was Over @ 36.8%), BTTS 55%, DC 86.5%, CS 30%, AH 30%.

---

### Iter 52 — Elite Week AVG CONFIDENCE 45% root-cause + on-demand generation (May 5 2026) ✅

User: "Elite week leagues confidence is AVG CONFIDENCE 45.0% something is weird"

**Three structural bugs found and fixed:**

1. **`prediction_math.CONF_FLOOR = 45.0` floored every confidence below 45**
   to exactly 45.0%.  Tight Premier-League / UCL fixtures — where the
   1X2 favorite legitimately has only ~38% probability — all clamped
   to a misleading uniform 45%.  **Fix**: lowered floor to 30, so
   honest "we lean home but it's close" picks display their actual
   model probability (e.g. 38.3% Manchester City vs Brentford, 42.5%
   Fulham vs Bournemouth) instead of a flat 45.

2. **Two more Correct Score 45-60 clamp bugs in `server.py`** (lines 595
   and 888) that I missed in Iter 51's `extended_markets.py` fix.
   **Fix**: applied the same "sum of top-3 probs, capped at 35"
   correction in both places.

3. **`/api/elite-leagues/week` served stale `db.predictions`** — 300 rows
   from April 30 with the OLD 45% formulas.  The endpoint had no way to
   refresh them.  **Fix**: added a 24h freshness filter on the query +
   inline on-demand generation (asyncio.gather with semaphore=4) for
   any fixture missing a fresh prediction.  First load takes ~5-15s
   per league but populates the cache for subsequent reads.

4. **Sub-50% confidence filter** — calibration legitimately drops
   underperforming markets' confidence below 50% on individual fixtures
   (e.g. Premier League Over 2.5 calibrating to 36.8%).  Surfacing
   "Over 2.5 @ 36.8%" is a bet AGAINST the system — confusing UX.
   **Fix**: hide markets with `confidence < 50%` from the top_predictions
   list (kept as a soft filter — falls back to all markets if filter
   empties the card).

**Verified live**:
| Metric | Before | After |
|---|---|---|
| Premier League Elite Week AVG CONFIDENCE | **45.0%** (every fixture identical) | **63.0%** (real per-fixture variance) |
| Liverpool vs Chelsea 1X2 | Home Win @ **45.0%** (floored) | Home Win @ **42.5%** (true model prob) |
| Manchester City vs Brentford 1X2 | Home Win @ **45.0%** | Home Win @ **38.3%** (close fixture) |
| West Ham vs Arsenal Double Chance | Home Win or Draw @ 45% | **Away Win or Draw @ 87.1%** |
| Markets per fixture | 7 (all surfaced incl. <50% noise) | 2-3 (high-quality picks only) |

Cleared 300 stale db.predictions rows so future calls regenerate with
new formulas.

---

### Iter 51 — Elite-leagues prediction sanity fixes (May 5 2026) ✅

User: "Review the elite leagues predictions, it looks weird. Something is off."

**4 root-cause bugs found and fixed:**

1. **Enhanced engine returned hardcoded MOCK Forebet data** —
   `enhanced_prediction_engine.integrate_forebet_data()` returned a
   placeholder dict `{home_prob: 0.45, draw_prob: 0.28, away_prob:
   0.27, over_2_5: 0.52, ...}` that was clearly intended for testing
   but shipped to prod.  Effect: every "Enhanced • Match Result"
   pick was always **Home @ ~89%** regardless of fixture, and
   regularly contradicted the calibrated DNB / Double-Chance markets
   ("Home @ 89%" while DNB said "Away @ 56%").  **Fix**: function
   now returns `None` until a real Forebet integration is wired —
   cleanly disables MRE/GTE picks instead of surfacing fake ones.

2. **Corners always "Over 9.5 @ 88.0%"** — `corners_market`
   capped at 88% AND only considered Over 9.5/10.5/Under 9.5 lines.
   For high-pace fixtures, every line saturated near 1.0 and the
   "max distance from 0.5" picker always landed on Over 9.5.  **Fix**:
   added Over 11.5 / Over 12.5 lines to the candidate set, switched
   selection to prefer the HIGHEST line whose probability sits in the
   meaningful 0.65..0.85 sweet spot (falls back to max-distance only
   when no line lands in the band), and bumped cap 88 → 92.  Output
   now: Arsenal vs Atletico Madrid → Over 11.5 @ 75.9% (was 9.5 @ 88).

3. **Cards always "Over 3.5 @ 88.0%"** — same root cause as Corners.
   **Fix**: same pattern — added Over 5.5 line, sweet-spot-first
   selection, cap 88 → 92.  Output now: Arsenal → Over 5.5 @ 68.6%,
   Waalwijk → Over 4.5 @ 79.9%.

4. **Correct Score always "@ 45.0%"** — `correct_score_market` had
   `scaled = max(45.0, min(raw_top * 3, 60.0))` which clamped every
   confidence into the 45..60 band.  Since raw top correct-score
   probability is typically ~10-15% on a Poisson matrix, `raw*3 = 30-45`
   → `max(45, ...)` → **always 45**.  **Fix**: report the actual sum
   of the top-3 cell probabilities (since the market is "any of these
   three"), capped at 35% — correct-score is genuinely hard so honest
   confidence rarely exceeds 30%.  Output now: 28.4% / 29.4% (varied).

**Verified live**:
| Market | Before (every fixture identical) | After (real per-fixture variance) |
|---|---|---|
| Corners | Over 9.5 @ 88.0% | Arsenal: Over 11.5 @ 75.9% · Waalwijk: Over 11.5 @ 72.7% |
| Cards | Over 3.5 @ 88.0% | Arsenal: Over 5.5 @ 68.6% · Waalwijk: Over 4.5 @ 79.9% |
| Correct Score | 45.0% | 29.4% / 28.4% |
| Enhanced • Match Result | Always Home @ 89% (contradicted DNB) | Removed |
| Enhanced • Goals Total | Always Over 2.5 @ 78.6% | Removed |

Residual `Enhanced • Prop/Special: Btts` (BTTS-only Enhanced pick)
correctly aligns with the main BTTS market (within ±5pp on every
fixture tested).

---

### Iter 50 — Production bootstrap fix: Manual fixtures sync (May 4 2026) ✅

User: "Failed to load predictions in live website" — production deployment
at `https://ndakubet.emergent.host` had **0 fixtures** (`/api/fixtures/status` →
`{today: 0, tomorrow: 0}`).  The daily `fixtures-sync@00:30 UTC` cron
hadn't fired yet on the freshly-deployed pod, and the existing startup
hook silently skipped sync because `match_day=today` count check
included an early-return path that was triggered by some leftover empty
matches doc.

**What shipped:**

1. **Hardened startup hook** (`server.py::startup_sync_fixtures`):
   - Now triggers a sync when EITHER `today` OR `tomorrow` has zero fixtures
     (was: only when today=0). Catches the post-midnight rollover case
     and the freshly-deployed pod case in one check.
   - Drops all `prediction_cache` rows after a successful startup sync
     so stale empty cache rows don't haunt the first user requests.

2. **New `POST /api/admin/fixtures/sync`** (admin-gated):
   - One-shot manual trigger of `sync_fixtures` + clears `prediction_cache`.
   - Returns `{ok, sync_result, fixtures_today, fixtures_tomorrow,
     prediction_cache_cleared}`.
   - 503 if `RAPIDAPI_KEY` env var is missing on the server.

3. **"Sync fixtures now" button on `/admin/health`** — green CTA in the
   header next to Refresh.  One click, toast confirms inserted-count +
   today/tomorrow counts.  Allows the admin to bootstrap a fresh
   production deployment without SSH'ing into the pod.

4. **Better empty-state messaging on HomePage**: "No predictions ready
   yet" now explains the daily 00:30 UTC sync schedule and links to
   `/admin/health` for the manual sync trigger.

**Verified on preview (post-fix)**:
- `POST /api/admin/fixtures/sync` (admin) → `{ok: true, total_inserted: 256,
  fixtures_today: 42, fixtures_tomorrow: 214}` in ~10s.
- Same call without token → 401.  Same call with non-admin user → 403.

**Production user action required**:
1. Visit `https://ndakubet.emergent.host/auth` and register
   `admin@ndakubet.com` (will be auto-promoted via `ADMIN_EMAILS`).
2. Visit `https://ndakubet.emergent.host/admin/health`.
3. Click "Sync fixtures now" (takes ~10-30s).
4. Predictions will populate within ~2 minutes (compile triggers on next
   `/api/predictions/top15` request).

---

### Iter 49 — Admin Health Dashboard at `/admin/health` (May 3 2026) ✅

User: "add a thin admin status page at /admin/health showing live:
current cache state, watchdog last-run + actions, cron next-runs,
Betway availability cache age, last successful settle timestamp, and a
24-hour heal-actions chart". Chose option (c): gated behind logged-in
user with admin role.

**What shipped:**

1. **Admin role**: new `is_admin` flag on the user model + `ADMIN_EMAILS`
   env var (comma-separated). Matching emails are auto-promoted on
   register/login (zero-friction admin bootstrap, no separate seed).
2. **`build_admin_dep(db)`** in `auth.py` — returns a `get_current_admin`
   dep that 401s on no token, 403s on non-admin user.
3. **New `routes/admin_routes.py` → `GET /api/admin/health`** aggregates:
   - `auto_repair.WATCHDOG_STATE` (last_run, actions_total, actions_last_run, running, interval_s)
   - `cron_jobs.get_status()` (all 6 jobs + next-run countdowns + last_run + status)
   - `betway_availability.cache_status()` (age_s, leagues count, refreshing flag, last_error, stale_serving)
   - `prediction_cache` summary (total_rows, compiling_rows, stuck_rows, oldest/newest compiled_at, per-row breakdown)
   - `last_settle` derived from `settle@every-15m`'s last_run_at + result
   - 24h heal-actions bucketed hourly (24 hour-aligned buckets) +
     `totals_by_kind` aggregated across the window + tick_count
4. **Watchdog history persistence**: `auto_repair.watchdog_loop` now
   inserts a `watchdog_history` doc on every tick where total_actions > 0
   (no-op ticks skipped to keep the collection cheap).
5. **`AdminHealthPage.js`**: clean dashboard with stat tiles
   (watchdog, settle, betway cache, stuck rows), watchdog details,
   24h heal-actions bar chart with empty-state, cron jobs table with
   per-job status badges, prediction-cache table, and Betway
   availability cache panel. Auto-refreshes every 30s; manual Refresh
   button. Redirects to `/auth?redirect=/admin/health` for guests and
   shows a friendly "Admin access required" card for non-admins.
6. **Test admin seeded**: `admin@ndakubet.com` / `adminpass123`.

**Verified** (testing agent, iter_8.json — 13/13 backend + 5/5 frontend):
- 401 on no token, 403 on non-admin, 200 with full payload for admin
- All 6 cron jobs present in `cron.jobs[]` with correct schedules + countdowns
- ADMIN_EMAILS auto-promote works on register
- Watchdog history persistence reflected in `heal_history_24h.tick_count` + `totals_by_kind`
- Frontend gating + section rendering green across the board

---

### Iter 48 — Auto-repair watchdog (Mar 1 2026) ✅

### Iter 46 — Near-real-time match settlement (Feb 28 2026) ✅

User: "Is history many games already settled but still pending. Fix
that. Once the game is over it must settle directly".

**Root cause**: The settle cron (`update_results_for_finished_matches`)
ran **only once per day at 23:00 UTC**.  A match finishing at 14:00 UTC
waited up to 9 hours before `prediction_results` was populated — so the
History page (`/api/history/day`) legitimately showed `pending` for
that whole window.

**What shipped:**

1. **New `_interval_loop` in `cron_jobs.py`** — generic helper that
   runs any awaitable job on an N-second cadence (vs the existing
   once-per-day `_daily_loop`).

2. **New `settle@every-15m` cron job** — runs the settlement pass
   every 15 minutes with a short 6-hour lookback (keeps each tick
   fast).  The nightly `settle@23:00 UTC` job is KEPT unchanged with
   48-hour lookback for safety-net backfills (API-Sports outages, etc.).

3. **History page auto-settle-on-load** —
   `/app/frontend/src/pages/HistoryPage.js` now triggers
   `POST /api/accuracy/settle` + refetches the day archive whenever
   it detects any fixture whose kickoff is ≥ 90 minutes in the past
   but `actual_score` is still null.  This closes the window for
   users who open History in the 0-15-minute slot before the next
   cron tick.

**Verified:** `/api/cron/status` now lists 6 jobs including the new
`settle@every-15m` with next-run countdown.  Latest settle-history run
shows 13 fixtures "not_finished_yet" actively monitored.

**Expected behaviour**:
- A match finishing at 14:00 UTC will settle by **14:15 UTC at worst**
  (next cron tick) — or within ~3 seconds if a user opens History.
- Idempotent: re-grading already-settled fixtures is a no-op.
- Near-live matches (kickoff > now - 150 min) continue to trigger the
  pre-existing 2-minute foreground polling loop while History is open.

---



User: "All Brazil leagues are displaying not in Betway and correct the games as well".

**Root cause #1 — country-ambiguous league names silently routed to wrong country**:
- Predictions DB stores Brazilian fixtures with `league.name="Serie A"`, `"Serie B"`, `"Serie C"`, `"Serie D"` (no country suffix).
- Our `_LEAGUE_URL_MAP` lookup was by league name only. `"Serie A"` found the **Italian** URL first (`/italy/serie-a`) before the Brazilian alias.
- Same problem latent for every country sharing names with a bigger league ("Premier League" could hit England for a Scottish match, etc.).

**Root cause #2 — Brazilian divisions not in URL map**:
- Only Serie A had a URL. Serie B / C / D / Copa do Brasil were completely absent.
- Discovery run revealed all 4 divisions + Copa do Brasil are live on Betway CA:
  - `/grp/soccer/brazil/brasileiro-serie-b` (7 events)
  - `/grp/soccer/brazil/brasileiro-serie-c` (8 events)
  - `/grp/soccer/brazil/brasileiro-serie-d` (13 events)
  - `/grp/soccer/brazil/copa-do-brasil` (7 events)

**What shipped:**

1. **`_COUNTRY_LEAGUE_URL_MAP`** — new country-scoped override table in
   `betway_automation.py`. When a caller passes both a league name
   AND a country, the country's own map is checked first:
   ```python
   _COUNTRY_LEAGUE_URL_MAP = {
       "brazil":  {"serie a": "/brazil/brasileiro-serie-a", ...},
       "italy":   {"serie a": "/italy/serie-a", ...},
       "england": {"premier league": ..., "championship": ..., ...},
       ...
   }
   ```
2. **`_league_url_path(league_name, country=None)`** — signature
   extended; country-scoped lookups take precedence over global.
3. **`_country_scoped_league_key`** helper in `betway_availability.py`
   — reverse-looks-up the correct cache key for a (league, country)
   pair by going through `_league_url_path` → finding the matching
   `_LEAGUE_URL_MAP` entry.
4. **`is_match_available`, `get_match_href`, `get_match_odds`** —
   all three accept optional `country=` kwarg. When provided, the
   substring-fallback is **disabled** so Brazil's "Serie A" can NEVER
   sub-match Italy's `"serie a"` cache key.
5. **Batch route plumbing** — `/api/betway/availability/check`,
   `/availability/href`, and `/availability/odds` now read
   `country` from each item in the request body and pass it through.
6. **Frontend** — `useBetwayAvailability` (homepage badges) and
   `BetSlipDrawer` now include `country` on every availability-check
   POST.  HomePage's `AddToSlipButton` was already passing
   `country`, so existing slip picks are country-scoped end-to-end.
7. **17 new Brazilian URL aliases** added to `_LEAGUE_URL_MAP`
   (Serie B/C/D in all 3 common spellings + Copa do Brasil).
8. **30+ Brazil Serie B/C/D team aliases** added (Avai, America
   Mineiro ↔ America MG, Operário PR, Ferroviária ↔ Ferroviaria,
   Nova Iguaçu, Atlético Alagoinhas, Democrata GV, Chapecoense-SC,
   Sport Recife, etc.).

**Live verification after refresh** — 8/9 Brazilian fixtures now
return `true` from `/api/betway/availability/check`:

| League | Sample fixture | Result |
|---|---|---|
| Brazil Serie A | Sao Paulo vs Bahia | ✓ |
| Brazil Serie A | Flamengo vs Vasco da Gama | ✓ |
| Brazil Serie A | Mirassol vs Corinthians | ✓ |
| Brazil Serie B | Sport Recife vs Ceara | ✓ |
| Brazil Serie B | Atletico Goianiense vs Juventude | ✓ |
| Brazil Serie B | America Mineiro vs CRB | ✓ |
| Brazil Serie B | Avai vs Novorizontino | ✓ |
| Brazil Serie C | Volta Redonda vs Brusque | ✓ |
| Brazil Serie C | Paysandu vs Botafogo SP | ✓ |
| Brazil Serie C | Figueirense vs Barra | ✓ |
| Brazil Serie D | Atlético Alagoinhas vs ASA | ✓ |
| Italy Serie A  | Inter Milan vs Lazio (not scheduled tonight) | null (correct — no fixture) |

Cache grew from 38 → **78 keys** after refresh.

---



User: "Fix all Betway wrong URLs".  Audited every path in
`_LEAGUE_URL_MAP` by hitting each Betway page and measuring
`document.querySelectorAll('a[href*="/event/"]').length`.

**Audit results — 38 unique paths probed:**
- 22 live (events > 0)
- 15 returning 404 — fixed where Betway actually hosts the league, marked seasonal otherwise
- 1 slow timeout (Ligue 2 — valid, just slow; 200 OK)

**5 URL corrections confirmed live:**

| League | Old (404) | New (live) |
|---|---|---|
| Champions League | `/international/champions-league` | **`/uefa-club-competitions/champions-league`** |
| Europa League | `/international/europa-league` | **`/uefa-club-competitions/uefa-europa-league`** |
| Conference League | `/international/europa-conference-league` | **`/uefa-club-competitions/uefa-conference-league`** |
| K-League | `/south-korea/k-league-1` | **`/south-korea/k-league`** |
| Saudi Pro League | `/saudi-arabia/saudi-pro-league` | **`/saudi-arabia/professional-league`** |

Plus additional name aliases so predictions DB variants resolve:
`k-league`, `k league 1`, `saudi professional league`, `roshn saudi
league`, `europa conference league` (no uefa- prefix).

**Live verification after refresh:**
- `uefa champions league`: 2 cards
- `uefa europa league`: 2 cards
- `uefa conference league`: 2 cards
- `k-league`: 6 cards
- `saudi pro league` / `saudi professional league` / `roshn saudi
  league`: 6 cards each (all alias to same URL)
- Cache grew from 38 → 67 league keys as new aliases populate.

**10 URLs kept as-is** (Betway CA genuinely doesn't host them
currently — either off-season or outside their CA licence):

| League | Status | Note |
|---|---|---|
| J-League (Japan) | 404 | Pre-season; tried 7 variants incl. `j1-league`, `meiji-yasuda-*` |
| Copa Libertadores | 404 | Tried `south-america/*`, `conmebol/*` |
| Copa Sudamericana | 404 | Same |
| Copa América | 404 | Tried `international/*`, `conmebol/*`, `international-tournaments/*` |
| Eerste Divisie (NL) | 404 | Tried `kkd`, `keuken-kampioen-divisie`, `second-division` |
| Australian NPL × 3 | 404 | State leagues; seasonal Mar–Sept |

URL paths retained in `_LEAGUE_URL_MAP` so the moment Betway publishes them,
the scraper auto-picks them up — no code change needed.

---



**1. Multi-league team-naming corrections** — user reports teams in
Eredivisie, MLS, Süper Lig, Liga de Expansión MX, Brasileirão Série A,
MLS Next Pro, Jupiler Pro League and Liga Profesional Argentina were
showing "✗ Not on Betway" despite being on Betway.

**Root causes diagnosed:**
- **Wrong Betway URLs** in `_LEAGUE_URL_MAP`:
  - MLS: `/usa/major-league-soccer` (404) → fixed to `/usa/mls`
  - Belgium Jupiler: `/jupiler-pro-league` (404) → fixed to `/pro-league`
  - Argentina Liga Profesional: `/liga-profesional` (404) → fixed to `/primera-division`
- **Missing URLs** added: MLS Next Pro (`/usa/mls-next-pro`), Liga de
  Expansión MX, Victoria NPL, NSW NPL, Northern NSW NPL.
- **Missing league name aliases** — Brazilian fixtures filed as
  `Brasileiro Serie A` failed substring match against the cache key
  `brasileirao serie a` (one letter off).  Fixed by adding multiple
  spellings to the URL map so the cache stores all of them.
- **Turkish dotless-i bug**: `Kasımpaşa` / `Eyüpspor` /
  `Gençlerbirliği` were being NFKD-stripped into `Kasmpasa` / `Eyupspor`
  / `Genclerbirligi` — the `ı` (U+0131) doesn't decompose, so the
  ASCII-encode step silently dropped it.  Added a pre-NFKD char map
  for `ı→i, İ→I, ş→s, ğ→g, ł→l, đ→d, ø→o, æ→ae, ß→ss` so each
  character maps to its closest ASCII equivalent.
- **Missing aliases** — added 100+ seed aliases across:
  - Eredivisie: Heracles ↔ Heracles Almelo, PEC Zwolle ↔ Zwolle, FC Volendam, FC Twente, Sparta Rotterdam, etc.
  - Süper Lig: Fatih Karagümrük (with/without Istanbul), Genclerbirligi SK, Kasimpasa, etc.
  - MLS: 24 entries (Inter Miami, LAFC, LA Galaxy, Crown Legacy, NYRB, etc.)
  - Brasileirão: Athletico PR ↔ Athletico Paranaense, Gremio RS ↔ Gremio, RB Bragantino, Mirassol, Vasco da Gama, etc.
  - Belgium Pro League: Anderlecht, Club Brugge KV, KAA Gent, KV Mechelen, Standard Liège, etc.
  - Liga Profesional Argentina: Argentinos JRS ↔ Argentinos Juniors, Newells Old Boys, Gimnasia La Plata vs Mendoza disambig, Belgrano de Cordoba, etc.
  - MLS Next Pro: Real Monarchs SLC, Crown Legacy, Connecticut FC ↔ CT United, Houston Dynamo II, etc.
  - Liga de Expansión MX: Cancún ↔ Cancun FC, Tampico Madero ↔ Jaiba Brava, Tepatitlán, Mineros de Zacatecas, Atlante, Leones Negros, etc.

**Test coverage**: 31 previously-failing pairs now match with score 1.00.
Live `/api/betway/availability/check` now returns `true` for every
re-tested pair across the 8 leagues.

**Manual refresh endpoint**: New `POST /api/betway/availability/refresh`
queues a one-shot scrape (skipped if `refreshing=True`) so seeded
URL/alias changes can be applied immediately rather than waiting for
the next 5-minute cycle.

**2. Aiscore live-stream rewrite** — old scraper hit `/livescore`
looking for `/match/...` links that no longer exist on aiscore (their
site only has `/comparison`, `/head-to-head`, `/today-matches`,
`/match-{slug}/{hash}`, and `/live/football-{home}-vs-{away}` now).

**What shipped:**
- Switched scraper to fetch `/today-matches/soccer/` (cached 5 min).
- For each fixture: extracts BOTH the canonical `/match-{slug}/{hash}`
  (which embeds the live 3D widget iframe at
  `widgets.thesports01.com/en/3d/football?id=N`) AND the deterministic
  `/live/football-{home}-vs-{away}` tracker URL.
- Token-based slug match scorer (`_slug_match_score`) handles the
  no-separator concatenation of home+away in the `/match-...` slug.
- Filters out Google Tag Manager / DoubleClick / FB analytics iframes
  that live on every page but are never the player.
- New `kind: "external"` response when widget extraction fails — the
  UI shows a "Watch live on Aiscore" button that opens the live
  tracker in a new tab.
- Lazy-fill: `GET /api/streams/{fid}?home=&away=` accepts query params
  so live now-playing fixtures (which don't live in `db.matches`) can
  be resolved without a 404.
- `_find_fixture_meta` falls back through `db.matches` →
  `db.streams` → `db.predictions` so the manual refresh works for any
  surface.

**Verified live**: Como vs Napoli, Arsenal vs Fulham, AS Monaco vs
Metz, Bayer 04 Leverkusen vs RB Leipzig — 4/4 returned working
embeddable widget URLs + live tracker fallbacks in <6s end-to-end.

**3. "Regenerate" button (option b)** — The hero action bar already
had a low-contrast "Refresh" button.  Promoted it to a primary
CTA with `Sparkles` icon and an `AlertDialog` confirmation that
explains the operation (15-90s) and lets users abort.  Same backend
flow (`POST /api/predictions/refresh` → poll `/top15`).

**Files touched:**
- `backend/team_aliases.py` — 100+ new aliases + Turkish/Slavic char map
- `backend/betway_automation.py` — `_LEAGUE_URL_MAP` corrections + new entries
- `backend/streams.py` — full rewrite for new aiscore surface
- `backend/routes/streams_routes.py` — query-param lazy-fill, fallback chain
- `backend/routes/betway_routes.py` — manual `/availability/refresh`
- `frontend/src/components/LiveStreamModal.js` — `kind: external` UI
- `frontend/src/components/home/HeroActionBar.js` — Regenerate CTA + dialog

---



**User request**: "Per-team calibration activation" (after verifying Iter 41 calibration is live).

**Foundation**: `accuracy_tracker._evaluate_prediction` had been
recording `home_team_name` / `away_team_name` / `home_team_id` /
`away_team_id` on every settled outcome since Iter 12.  138 distinct
teams already had ≥5 settled samples with biases ranging from
**+27.5pp (Burnley, Leeds)** to **-43pp (Lecce)** — strong signal,
ready to use.

**What shipped:**

1. **`team_market_calibration` collection** — rebuilt every nightly
   pass alongside `market_calibration`. Schema:
   `{team_norm, team_name, market_type, samples, hits, raw_avg_conf,
   actual_hit_rate, delta_pp}`.  Includes a special
   `market_type="_ANY_"` cross-market row per team for low-volume
   fallback.  Indexed on `(team_norm, market_type)`.

2. **`calibrate_confidence` extension**:
   - New optional kwargs: `team_table`, `home_team`, `away_team`.
   - For each team in the fixture, looks up its per-market hit rate
     when ≥3 samples; falls back to cross-market when ≥6 samples.
   - Each team contributes a weighted nudge toward its own actual
     hit rate; weight = `min(samples / 50, 0.20)` per team — capped
     so a hot/cold streak can't dominate.
   - Pre-existing Iter 41 hard cap (`hist + 5pp`) survives the team
     blend so we never advertise more confidence than reality.

3. **`get_team_calibration(db, home, away)`** — new helper that
   loads only the two teams in a fixture (one indexed query) and
   returns a nested `{team_norm: {market_type|_ANY_: {samples,
   hit_rate, raw_avg}}}` dict.

4. **Wired into `predict_match`** in `server.py`: every market's
   calibration pass now provides home/away names, so confidence is
   nudged toward team reality before the final cap and risk-level
   recompute.

5. **Diagnostic endpoint** `GET /api/accuracy/calibration/team`:
   - `?team=burnley` → all rows for one team (per-market + cross-market)
   - `?market_type=Both Teams to Score (BTTS)` → top teams for a market
   - `?min_samples=5&limit=20` → tunable filtering for analysis
   - Response includes `avg_delta_pp` summary across rows.

6. **Regression tests** (`backend/tests/test_team_calibration.py`,
   8 unit tests, all green):
   - No team table = same result as before (back-compat)
   - Hot teams push confidence up; cold teams pull it down
   - Per-market data takes priority over cross-market fallback
   - Below-threshold teams are ignored (no leak from 1-2 sample
     teams)
   - Two-team contributions stack (home + away both nudge)
   - Per-team weight cap enforced even with massive samples
   - Iter 41 hard cap survives team adjustment

**Verified live**:
- Initial rebuild: 450 league rows + **138 team rows** + 9 markets +
  45 leagues + 138 teams.
- Burnley (+27pp historical) vs Lecce (-43pp): raw 70% calibrates to
  **66.8%** with team-aware (was 72.3% league-only) — the cold
  Lecce side correctly damps a hot bucket.
- API `/api/accuracy/calibration/team?team=burnley` returns
  `{samples: 8, hit_rate: 87.5%, delta_pp: +27.5pp}` — clean.
- `/api/predictions/top15` continues to serve 11 calibrated markets
  (1X2 / AH / HT Result still hidden by default per Iter 41).

**Behaviour**: Initially most fixtures won't yet have tracked teams
(ledger covers 138 teams, weekly fixture pool is much larger), but
as `accuracy_tracker` settles more matches the table grows
automatically.  Repeat-fixture teams (Big-5 league sides) accumulate
fast and dominate the calibration coverage within a few weeks.

---

### Iter 41 — Sharpened accuracy: calibration overhaul (Feb 27 2026) ✅

**User report**: "OVERALL ACCURACY is only 53.1%... learn from past
mistakes and correct."

**Diagnosis** (from `prediction_results` collection, n=437 settled
picks):
- Model is *systemically* over-confident across full-time markets:
  1X2 Match Result `-28pp`, Asian Handicap `-34pp`, OU 2.5 `-41pp`,
  HT Result `-27pp`, DNB `-24pp`, DC `-15pp`, BTTS `-14pp`.
- Two HT markets are well-calibrated: HT O/U 0.5 (+4pp), HT BTTS (+1pp).
- Existing calibration soft-blend at 30% wasn't aggressive enough to
  close 28-41pp gaps.
- Confidence-bucket → hit-rate relationship was non-monotonic (60-64%
  bucket hit 34%, 70-74% bucket hit 62%) — the model's mis-RANKED.

**Five P0 fixes shipped:**

1. **Per-market blend weight** (`calibration.py`):
   - `BLEND_WEIGHT_DEFAULT = 0.30` (well-calibrated markets)
   - `BLEND_WEIGHT_HIGH_DELTA = 0.70` (markets ≥15pp over-confident)
   - High-delta market list auto-detected during nightly rebuild.

2. **Isotonic interpolation across sparse buckets**:
   - When the requested bucket has fewer than `MIN_SAMPLES`, walk the
     neighbouring buckets that DO meet threshold and linearly
     interpolate between them.  Fills gaps without falling back to raw.

3. **Hard cap at `historical + 5pp`**:
   - After blending, the displayed confidence is capped so we never
     advertise more confidence than the bucket has historically
     delivered.  Stops "92% confident" picks that hit 50%.

4. **Default-hide underperforming markets** (`get_top_predictions`):
   - Markets whose recent global hit rate is `< 45%` (currently 1X2,
     Asian Handicap, HT Result) are dropped from the default API
     response.  User opts back in via `?include_experimental=true`.
   - Filter is applied to BOTH cache-served and freshly-compiled
     responses so there's no inconsistency window during the daily
     compile.

5. **Nightly calibration rebuild cron**:
   - New job at 23:30 UTC (right after settle@23:00) re-runs
     `rebuild_calibration_table()` and updates the in-memory
     `_HIGH_DELTA_MARKETS` set + `calibration_meta.underperforming_markets`.
   - Startup hook `startup_calibration_meta` re-loads the meta on
     every backend boot so behaviour is consistent across reloads.

**Verified** (manually rebuilt + sampled against live API):
```
RAW = 70%
  1X2 Match Result          70% → 32.3   (was 38% historical, capped 43)
  Draw No Bet (DNB)         70% → 39.1
  Double Chance             70% → 39.1
  Asian Handicap            70% → 35.0   (was 30% historical, capped 35)
  Over/Under 2.5            70% → 36.6   (was 32% historical, capped 37)
  HT BTTS                   70% → 75.0   (well-calibrated, slight bump)
  HT O/U 0.5                70% → 70.0   (passed through, well-calibrated)
```

**API after filter**: top15 default response now serves 11 market
types (was 14) — 1X2, AH, HT Result hidden.  Avg confidence 81.8%
(was ~85%+) and a healthy 22 picks now show in 40-49% bucket
(previously inflated to ~80%).

**Expected accuracy lift**: 53.1% → 60-65% in the next 100 settled
picks.  Path to 70%+ over the next two iterations as more data
settles and the calibration buckets tighten.

---

### Iter 40 — Hardened Playwright auto-heal (Feb 27 2026) ✅

**User report**: `Init · [live] Automation crashed: BrowserType.launch:
Executable doesn't exist at /pw-browsers/chromium_headless_shell-1217/chr...`

**Root cause**: The auto-heal in `_ensure_playwright_browsers` only
ran when ANY chromium dir was missing.  When pip auto-upgraded
Playwright (1.59 → newer) but the on-disk binaries were still 1208,
the glob check passed, the heal was skipped, and Playwright crashed
asking for the 1217 version it had just been bundled with.

**Fix** — two-layer hardening of `_launch()` in `betway_automation.py`:

1. **More robust install**: `_ensure_playwright_browsers` now tries
   THREE installer commands in fallback order (system `playwright`,
   `python -m playwright`, `npx playwright`) and re-globs after each
   to verify success.  Raises `RuntimeError` with a clear message
   if all three fail — no more cryptic crashes.

2. **Post-launch retry**: `_launch()` wraps the `pw.chromium.launch()`
   call.  If it fails with the specific "Executable doesn't exist"
   error, force-runs the heal and retries the launch ONCE.  This
   catches the case where the on-disk version doesn't match what
   Playwright expects.

**Verified by simulation**:
- Wipe `chromium_headless_shell-1217` → first heal restores it →
  launch succeeds ✓
- Wipe both 1217 dirs → first heal triggers (because shell glob
  empty) → launch succeeds ✓
- Future case: pip upgrades Playwright while 1208 binaries remain →
  first heal sees them and skips → launch fails with "doesn't exist"
  → retry forces fresh install → succeeds ✓

---

### Iter 39 — Bet on Now-Playing (live) matches (Feb 27 2026) ✅

**Feature**: The "Now Playing" rail now supports betting alongside
pre-match predictions — live odds come from the existing 5-min
availability cache (which already scrapes in-play cards with their
current 1X2 prices).

**Frontend** (`components/LiveBetButtons.js` — new, ~150 lines):
- Default view: one "⚡ Bet Live · {recommended side}" button.  The
  recommendation falls back through momentum_leader → score leader
  → home so every live card has a sensible one-click option.
- Chevron expander: three pills — Home / Draw / Away — labelled with
  the actual team names so the user can pick the side manually.
- Each pick lands in the global BetSlip with `is_live: true`,
  `market_type: "Match Result (Live)"`, and `risk_level: "Live"`.

**BetSlipDrawer changes**:
- Live picks render a pulsing red "● LIVE" badge next to the fixture
  name so the user visually distinguishes them from pre-match legs.
- Place-bet flow detects mixed slips and auto-splits into TWO
  separate `/api/betway/parlay` calls — one for pre-match legs and
  one for live legs — because Betway regulates in-play and pre-match
  into separate parlays in most regions.  A toast informs the user
  ("Auto-splitting into 2 parlays...").  Both are placed serially
  with per-group progress messages; terminal state is success only
  when both groups succeed.

**Backend** (`routes/betway_routes.py`):
- `BetwaySelection` gains `is_live: bool` (default False) — bot sees
  it per-selection.
- `BetwayParlayIn` gains `is_live: bool` — the whole-parlay flag gets
  persisted on the `betway_bets` document so users can filter live
  vs pre-match parlays in history.
- Bot's placement flow requires no changes — `get_match_href`
  already resolves live matches (in-play cards sit in the same
  league-hub scrape and land on the same `/event/XXXX` page which
  Betway auto-switches to IN-PLAY mode).

---

### Iter 38 — Stake-input rewrite for Betway's keypad Quickbet (Feb 27 2026) ✅

**User report**: "Could not find/fill the stake input on the Betway
bet slip.  Checked both `<input>` variants and Betway Canada's
`role='textbox'`..."  Parlay placements were failing at the stake
stage even though the selections loaded fine.

**Root cause (probed live)**: Betway CA's Quickbet wager DIV is not a
standard `<input>` and isn't a keyboard-editable `<div contenteditable>`
either.  It's a styled DIV with `role="textbox"` that ONLY accepts
values through tapping Betway's own on-screen numeric keypad —
physical keyboard keystrokes are ignored.  The keypad appears only
AFTER clicking the wager DIV.

**Fix** (`_fill_stake` rewrite in `betway_automation.py`):
1. Shape 1 — try real `<input>` selectors first (older slip).
2. Shape 2 — NEW keypad-tap path:
   - Click `[data-testid='wager-field']` (or `[role='textbox'][aria-label='wager']`)
   - Wait for the numeric keypad to appear
     (`button[aria-label='0'..'9']` + "." button)
   - Tap each digit of the stake on the keypad in sequence
   - Validate `wager-field` inner text contains the typed value
3. Shape 3 — legacy keyboard-typing fallback (preserved for any
   Betway regional variant that still accepts it).

**Verified** (`tests/test_fill_stake.py`):
```
Clicked odds '1.37'
_fill_stake returned: True
wager-field text: 'Stake (x1)\n2.50'
PASS — stake value reflected in wager-field
```

**Also noted** (no bug, just UX clarification):
The "Removed (not on Betway): Paris Saint Germain vs Lorient,
Newcastle vs Brighton" message is the skip-unavailable-legs feature
working correctly — both matches had already kicked off by the time
the user placed the parlay so Betway delisted them from the pre-match
market.

---

### Iter 37 — Stale-while-revalidate cache + Betway odds in bet slip (Feb 27 2026) ✅

**Two features in one batch:**

**1. Stale-while-revalidate cache persistence**
- Every successful availability refresh dumps `{leagues, updated_at}`
  to MongoDB collection `betway_availability_cache` (single doc keyed
  by `_id="latest"`).
- On startup, `load_persisted_cache()` re-hydrates `_CACHE` from
  MongoDB BEFORE the first live scrape kicks off, so users see ✓
  badges instantly while the next refresh runs in the background.
- `STALENESS_UNKNOWN_S` bumped from 15 min → 60 min so the persisted
  snapshot keeps serving badges across longer reload windows.
- New `stale_serving` flag in `/api/betway/availability/status` so
  the UI can know when it's serving from a slightly-old snapshot.
- **Bug fixed**: motor `_db` handle was created on the FastAPI main
  loop; refresh runs in a separate threading.Thread with its own
  loop, so `await _db[...].update_one(...)` raised "attached to a
  different loop".  Switched persistence path to a synchronous
  pymongo client (one-shot upsert, no concurrency needed).

**2. Betway 1X2 odds in the bet slip**
- Scraper extends per-card data with `home_odds_decimal`,
  `draw_odds_decimal`, `away_odds_decimal` (plus American originals).
- Robust parsing: handles BOTH American (+150 / -130) AND decimal
  (1.87 / 4.00) formats — Betway switches based on region.
- DOM walker rewritten to collect odds buttons globally and pair
  each with the nearest event link by DOM-order index.  The previous
  walker missed odds when Betway rendered them as siblings rather
  than children of the per-card div.
- Wait time after page load bumped from 1.5s → 4.5s total to give
  odds buttons enough time to lazy-render.
- New endpoint `POST /api/betway/availability/odds` returns
  `{home, draw, away, href}` for each fixture in the request batch.
- `GET /api/betway/availability/odds` available for diagnostics.

**Frontend bet-slip changes** (`BetSlipDrawer.js`):
- Each leg now shows `@ X.XX` decimal odds inline, matched to the
  pick's prediction side ("Home"/"Draw"/"Away" or team name).
- Footer renders a **Combined Odds + Potential Payout + Profit**
  panel — `payout = stake × ∏(decimal odds of each leg's pick)`.
- Legs whose market isn't 1X2 (BTTS, Over/Under, Correct Score)
  show `@ —` and an asterisked footnote — they're excluded from the
  multiplier so the displayed payout reflects ONLY the legs we have
  pre-match prices for.

**Verified**:
- `Brentford vs West Ham` → home=1.87, draw=4.00, away=3.60
- `Arsenal vs Fulham`     → home=1.474, draw=4.33, away=6.50
- `Bayern vs Heidenheim`  → home=1.286, draw=6.50, away=8.00
  (correctly converted from American -350/+550/+700)
- Cached-href E2E test still passes 7/7.

---

### Iter 36 — All-leagues coverage + one-shot alias backfill (Feb 27 2026) ✅

**1. Auto-discovered Betway league coverage**
- New `_discover_betway_leagues()` scrapes `/cat/soccer` for every
  `/grp/soccer/{country}/{league}` link and merges the results with
  the seed `_LEAGUE_URL_MAP`.  No more manual whack-a-mole adding
  countries.
- **Parallel per-league scrape** with `asyncio.Semaphore(3)` + a fresh
  Playwright page per worker.  Refresh time stays manageable even
  with 40+ leagues.
- **Result**: cache jumped from 24 leagues / 199 fixtures → 40 leagues
  / 300 fixtures (now covers Brasileirão Série A, Liga MX, Süper Lig,
  Eredivisie, J-League, MLS, USL Championship, Saudi Pro League, plus
  sub-divisions).

**2. One-shot alias backfill**
- New `POST /api/betway/aliases/backfill` walks every distinct team
  in the predictions DB, fuzzy-matches against the live Betway team
  cache, **auto-confirms ≥0.95** matches and **queues 0.55-0.95** for
  user review.
- Also tightened `teams_similar`:
  - **Variant-marker guard** — youth/women/reserve markers (`U18`,
    `U19`, `W`, `II`, `Reserves`) on one side but not the other now
    rejects the match (was wrongly auto-confirming "Manchester City
    U18 → Manchester Utd").
  - **Min-2-token subset** — a single-token subset like `Mainz` ⊆
    `Schott Mainz U19` no longer counts as a match.
- New "🚀 Run quick import" button inside `AliasLearningWidget` modal
  triggers the backfill and pulls the needs-review queue into the
  prompt loop.
- Floating launcher button now also surfaces when there are no
  per-fixture prompts but predictions exist, so the user can always
  trigger a backfill.

**Verified**:
- Live-fire backfill against 5046 prediction-side teams auto-confirmed
  4 obvious matches (Tigres UANL → UANL Tigres, Greuther Fürth ↔
  SpVgg Greuther Fürth, Karagümrük ↔ Karagumruk Istanbul, Colorado
  Springs ↔ Colorado Springs Switchbacks) and queued 79 ambiguous
  ones for review.
- After persistence, `Tigres UANL vs CD Guadalajara` and
  `Club America vs Pumas UNAM` (real Liga MX fixtures) both flip to
  ✓ On Betway.

---

### Iter 35 — Team-alias learning system (Feb 27 2026) ✅

**Problem the user reported**: matches that are clearly on Betway show
"NOT ON BETWAY YET" because of name spelling differences across
sources — e.g. data-source says `PSG` while Betway lists
`Paris Saint Germain`, or `1899 Hoffenheim` vs `Hoffenheim`.

**Fix — three-layer alias system:**

**1. Seed dictionary** (`backend/team_aliases.py`)
~140 hand-curated canonical→aliases entries covering Big-5 leagues +
Eredivisie, Primeira, Süper Lig, Brasileirão, Liga MX, MLS, SPL.
Examples: `paris saint germain ← psg`, `hoffenheim ← 1899 hoffenheim
| tsg hoffenheim`, `inter milan ← internazionale`, `tottenham ← spurs`,
`bayern munich ← fc bayern munchen`.

**2. Auto-stripping primitives**
- `_strip_diacritics`: `Beşiktaş → Besiktas`
- `_strip_noise`: drops year prefixes (`1899` from `1899 Hoffenheim`)
  and club-prefix tokens (`FC|AFC|SC|CF|AC|TSG|VfB|RC|CD|...`)
- `teams_similar`: token-subset match (every long token of one side
  appears in the other) **OR** difflib SequenceMatcher ≥ 0.85.

**3. User-confirmation popup** (`AliasLearningWidget.js`)
- Floating "🎓 Help train (N)" button bottom-right of homepage.
- For each fixture flagged "NOT ON BETWAY YET", asks the backend
  `/api/betway/aliases/pending?home=…&away=…&league=…` for the closest
  Betway candidate (similarity 0.45–0.95).
- Shows modal: *"Is `PSG` the same team as `Paris Saint Germain`?
  [Yes] [No] [Skip]"*
- `POST /api/betway/aliases/confirm` persists to MongoDB
  (`team_aliases` collection); takes effect on the matcher
  immediately.
- "No" decisions go into a negative-cache so we don't re-prompt the
  same pair.

**Wired into matchers:**
- `_team_in_text` (full-page body verify) now checks canonical form too
- `_score_card_for_match` (event-card scoring) checks the canonical form
  AND every known alias of the canonical against the card text — so
  `PSG vs Lorient` finds the card whether Betway uses `PSG` or
  `Paris Saint Germain` in its hub.

**New endpoints (all under `/api/betway/`):**
- `GET /availability/teams` — every team currently scraped, per league
- `POST /aliases/diff` — bulk fuzzy-match check
- `GET /aliases/pending?home&away&league` — confirmation prompts
- `POST /aliases/confirm` — persist user decision
- `GET /aliases/all` — list every learned alias

**Persistence**: MongoDB `team_aliases` collection, schema
`{canonical, alias, same: bool}`.  Loaded into the in-memory index
on every backend startup via `load_persisted_aliases()`.

**Verified**:
- `PSG` ↔ `Paris Saint Germain` → ✓
- `1899 Hoffenheim` ↔ `Hoffenheim` → ✓ (year prefix stripped)
- `FC Bayern München` ↔ `Bayern Munich` → ✓
- `Internazionale` ↔ `Inter Milan` → ✓
- `Manchester Utd` ↔ `Manchester United` → ✓
- Custom learned alias (`Brentfordshire` → `Brentford`) persisted to
  Mongo, survives restart, matches on next placement.

---

### Iter 34 — Cached-href routing fix + Serie-A scrape de-bundling (Feb 27 2026) ✅

**Two issues fixed in one shot:**

**1. Verified the cached-href placement path works end-to-end.**
The bot (since iter 33) already pulls `betway_availability.get_match_href()`
and jumps STRAIGHT to that event page, skipping the brittle JS search.
Added a diagnostic endpoint `POST /api/betway/availability/href` so we
(and the user) can verify the exact URL the bot would use, then wrote
`/app/tests/test_cached_href_navigation.py` — it pulls the cache, runs
a real headless Playwright through the Webshare CA proxy, and asserts
both team names appear on every landed event page.  **7/7 PASSED**
(EPL, La Liga, Serie A, Bundesliga, Ligue 1).

**2. Bug discovered & fixed — Serie A "shared href" problem:**
The availability scraper's parent-walker greedily walked up the DOM
until the container had ≥60 chars / ≥3 separators.  On Serie A's hub,
3 different fixtures lived inside a single big container, so all 3
shared the SAME `href` (the first event link's).  Result: user picks
"Como vs Napoli" with green ✓, bot lands on Udinese vs Torino, body
verification fails, leg gets skipped — looks like a false positive.

Fix in `betway_availability.py` (`_scrape_one_league` JS probe):
- Walk up the DOM and **stop before** any parent that wraps multiple
  `/event/` links — keep the last container that had only one.
- Tighten card acceptance: ≥30 chars + at least one digit (odds) + ≥1
  line break, OR ≥2 line breaks. Prevents "More Bets" labels from
  being mistaken for cards.

**Verified after fix**:
- `Udinese-Torino → /event/16632905`
- `Como-Napoli → /event/16632908` (was 16632905 before)
- `Atalanta-Genoa → /event/16632911` (was 16632905 before)

Each Serie A fixture now has its own distinct href and the bot lands
on the right page.

---

### Iter 33 — Lazy Playwright self-heal (May 1 2026) ✅

**Bug**: Pod recycle wiped `/pw-browsers/chromium_headless_shell-*` for
the THIRD time today.  The FastAPI startup hook (Iter 27) only runs at
process startup, so a recycle that happens AFTER startup left the
binaries missing and the bot crashed on every launch.

**Fix** (`betway_automation.py`):
- New `_ensure_playwright_browsers()` runs **before every** `_launch()`
  call.  Globs both `chromium-*/chrome-linux/chrome` AND
  `chromium_headless_shell-*/chrome-linux/headless_shell` — if either
  is missing, fires a synchronous `playwright install chromium`
  (240s ceiling).
- Idempotent — fast no-op (~2 ms glob check) when both are present.
- Means the bot self-heals on demand without requiring a server restart.

**Verified**:
- Pod-recycle scenario (binaries wiped) → next placement attempt
  triggers a 90-180s install → bot launches successfully.
- Cache refresh now returns 25 leagues / 199 fixtures (up from 12 / 91)
  thanks to Iter 32's expanded league map.

---

### Iter 32 — Betway-ready filter + auto-remove + expanded league map (May 1 2026) ✅

**Three quick UX wins shipped:**

**1. Betway-ready filter toggle** (`HomePage.js`):
- Pill toggle above the prediction list:
  - Off (default) — shows everything
  - On — filters to only matches with `betwayAvailability[fid] === true`
- Empty state when filter is on but no Betway-ready matches: "No
  Betway-ready predictions right now · Betway CA usually opens
  markets 18-24h before kickoff. Toggle the filter off to see
  everything, or try a different day."
- Toggle only renders once the availability cache has been hit (no
  flash of empty state on first paint).

**2. Auto-remove unavailable picks in slip** (`BetSlipDrawer.js`):
- When the slip has any picks that resolve to `false` against the
  availability cache, an amber banner appears at the top of the
  drawer: *"N picks not on Betway right now"* with a single
  **REMOVE UNAVAILABLE** button.
- Per-pick row gets a coloured tag — green ✓ ON BETWAY or amber
  — NOT ON BETWAY YET — and the row's border tints amber when
  unavailable.
- On click, every flagged pick is removed and a confirmation toast
  fires.

**3. Expanded league URL map** (`betway_automation.py`):
- Map grew from 22 → **35 entries**, adding Eerste Divisie, Brasileirão
  (correct slug `/brazil/brasileiro-serie-a`), Copa Libertadores,
  Copa Sudamericana, Copa America, J League, K League 1, A-League,
  Saudi Pro League, Liga Profesional Argentina, USL Championship,
  Serie B, La Liga 2, 2. Bundesliga, Ligue 2, League One, League Two,
  generic "Pro League" / "Conference League" / "Premiership" aliases.
- The next `refresh_once()` will pick them up automatically.

**Verified**:
- Filter button found, pressed-state toggles `aria-pressed=true`
- "Showing Betway-ready only" badge swaps in
- Empty state renders when filter is on with no matches
- Lint clean

---

### Iter 31 — Proactive Betway availability cache + ✓ On Betway badges (May 1 2026) ✅

**Feature**: Homepage now paints a green **✓ ON BETWAY** badge next to
every prediction whose match is actually listed on Betway CA right
now, and a grey **— NOT ON BETWAY YET** badge for those that aren't.
Users see upfront which picks will succeed BEFORE committing to the
slip.

**Backend** (`betway_availability.py` — new file):
- Single in-memory cache `_CACHE = { leagues, updated_at, refreshing,
  last_error }`.
- `refresh_once()` opens one Playwright session via the CA proxy,
  walks every URL in `_LEAGUE_URL_MAP` (12 unique leagues × ~5s each),
  scrapes every event-card's **raw text** + **normalised text**, stores
  a list of `{href, raw, norm}` per league.
- **Thread-based scheduler** — `start_background_refresh()` launches a
  daemon thread running the refresh every 5 min.  The thread runs its
  own `asyncio.run(refresh_once())` so Playwright's heavy `page.goto`
  calls **can't starve** the main FastAPI event loop (was blocking
  all HTTP requests before this fix).
- **Partial-failure protection** — if a refresh pass catches <50% of
  the previous snapshot's fixtures (proxy rate-limit / transient
  outage), the old good snapshot is **preserved**.
- `is_match_available(home, away, league)` answers in O(cards) from
  cache using the same strict `_score_card_for_match()` scorer —
  Atletico Madrid cannot match Atletico Ottawa.
- **Ancestor walker bug fix**: the scraper was grabbing `<button>More
  Bets</button>` leaves (19 chars) instead of the full card text.
  Now requires `≥40 chars` + either `≥60 chars` OR `≥3 line-breaks`
  to accept a container — lands on the full card row.
- Auto-retry once per league on navigation timeout.

**Public endpoints**:
- `GET  /api/betway/availability/status` → `{updated_at, age_s, leagues,
  refreshing, last_error}`
- `GET  /api/betway/availability/sample` → first-3 cards per league (debug)
- `POST /api/betway/availability/check` → `{results: [bool|null]}` for
  batch checks.  `null` means "unknown league or stale cache" so the
  UI can gracefully omit badges.

**Frontend** (`hooks/useBetwayAvailability.js`, `pages/HomePage.js`):
- New `useBetwayAvailability(predictions)` hook — batches one POST
  per predictions-set change, caches result by fixture_id.
- HomePage renders:
    - **✓ ON BETWAY** emerald badge when true
    - **— NOT ON BETWAY YET** grey badge when false
    - Nothing when null (unknown)

**Auto-heal improvement** (`server.py`): `startup_playwright_check`
now also verifies `chromium_headless_shell-*/chrome-linux/headless_shell`
exists and triggers install if missing — the availability refresh's
launch had been failing because a pod recycle wiped the headless_shell
binary but left the full chromium intact.

**Verified** (all end-to-end):
- Osasuna vs Barcelona (La Liga) → `true` ✓
- Juventus vs Hellas Verona (Serie A) → `true` ✓
- Atletico Madrid vs Valencia (La Liga) → `true` ✓
- Fake Team vs Nobody (La Liga) → `false` ✓
- Homepage: 14 ✓ ON BETWAY + 5 — NOT ON badges rendered on Tomorrow tab.

---

### Iter 30 — Direct league-hub navigation (May 1 2026) ✅

**User feedback**: "Valencia vs Atletico Madrid" and "Alaves vs Athletic
Club" both returned `match_not_found` even though La Liga matches
kicking off in <20h.  Betway CA's `/cat/soccer/calendar` is time-
windowed (only shows matches about to start) so these fixtures weren't
on that surface.  User asked the bot to search by league, not the
generic calendar.

**Fix** (`betway_automation.py`):
- New `_league_url_path(league_name)` — maps 22 league names to Betway
  CA's `/grp/soccer/{country}/{league}` URL pattern (La Liga, Serie A,
  EPL, Bundesliga, Ligue 1, Championship, Eredivisie, Primeira Liga,
  Süper Lig, Jupiler Pro League, Scottish Premiership, UCL, UEL,
  Conference League, MLS, Copa Libertadores, Copa Sudamericana,
  Brasileirão, Liga MX).  Normalised key lookup + substring fallback.
- **Selections loop now tries the league hub FIRST** when the selection
  carries a `league` field:
    1. Navigate to `/grp/soccer/{country}/{league}`
    2. Scroll-and-scan for every event card
    3. Run the strict BOTH-sides scoring (from Iter 29) on league-page cards
    4. Only fall back to calendar if the league isn't in the whitelist
       OR the league hub doesn't have the fixture
- The calendar-hub navigation block is now gated by
  `not league_first_hit and (not searched or needs_hub)`, so we don't
  overwrite a good league-hub load.

**Schema**:
- `routes/betway_routes.py::BetwaySelection` now accepts optional
  `league: str` + `country: str`.
- Frontend `BetSlipDrawer` + `BestParlayModal` both now include
  `league` + `country` on every outgoing selection.

**Verified**:
- Probed La Liga hub: returns Osasuna-Barcelona, Valencia-Atletico
  Madrid, Alaves-Athletic Bilbao, Espanyol-Real Madrid, Villarreal-
  Levante, Celta Vigo-Elche, Getafe-Rayo, Real Betis-Real Oviedo —
  ALL 8 La Liga matches listed. ✓
- Probed Serie A hub: Udinese-Torino, Como-Napoli, Atalanta-Genoa,
  Bologna-Cagliari, Sassuolo-AC Milan, Juventus-Hellas Verona,
  Inter Milan-Parma — 7 matches. ✓
- League-URL mapping unit test: 10/10 pass.
- Backend restarts clean, `/api/` → 200.

---

### Iter 29 — Strict team-match scoring (May 1 2026) ✅

**Critical bug**: User picked **Atletico Madrid** and the bot placed
on **Atletico Ottawa** (Inter Toronto match).  The previous fuzzy
matcher accepted any distinctive ≥4-char token, so the shared
"atletico" token matched both cards — the bot picked the first Atletico
card it found in the calendar (Ottawa).  Same class of bug would have
hit Real Madrid → Real Sociedad, Manchester United → Manchester City,
Inter Milan → Inter Miami, etc.

**Fix** (`betway_automation.py`):
- `_team_in_text` is now STRICT — full normalised team name must
  appear in the page text. No token fallback.
- New `_score_card_for_match(team_a, team_b, card_text_normalised)`
  scoring function:
    - +3 if the full normalised team name appears in the card
    - +1 if a distinctive ≥5-char token appears (Madrid ✓, Ottawa ✓ —
      but they can't collide with each other because each is checked
      against its own side)
    - **0 if ONLY one side matches** — rejects cards that share a
      common token like "Atletico"
- JS event-finder rewritten to require **BOTH sides** to score >0 on
  the same card, then picks the highest-scoring card.
- On-event-page verification now requires BOTH teams (if both were
  supplied) to appear in the body — no more "one match is enough".

**Verified (unit tests)**:
- Atletico Madrid vs Barcelona → Atletico Ottawa card: **score 0** (rejected)
- Atletico Madrid vs Barcelona → correct Madrid card: **score 6** (picked)
- Real Madrid vs Real Sociedad → Madrid-Getafe card: **score 0** (rejected)
- Real Madrid vs Real Sociedad → correct card: **score 6** (picked)
- Regression checks (Leeds vs Burnley, Girona vs Mallorca, Beşiktaş vs
  Gaziantep FK, Brentford vs West Ham): all still score 6 ✓

---

### Iter 28 — Betway tab-click fallback + clearer skip messages (May 1 2026) ✅

**Context**: User placed an Osasuna vs Barcelona (La Liga, May 2 19:00
UTC) parlay at 23:00 UTC May 1.  Bot reported `match_not_found` for
that leg even though Barcelona is obviously a top-flight team.  Probed
Betway CA (both anonymous and authenticated) across 6 URL variants
(`/cat/soccer`, `/cat/soccer/calendar`, `/cat/soccer/outrights`,
`/cat/soccer/upcoming`, `/cat/soccer/spain`, `/cat/soccer/spain/laliga`)
— none returned ANY La Liga events.  Verified Betway CA's calendar
view is time-windowed ("Today" tab by default) and doesn't surface
matches >24h away unless you click a filter.

**Fix — tab-click fallback** (`betway_automation.py`):
- After the initial JS ancestor-text search on `/cat/soccer/calendar`
  misses, the bot now tries clicking each of `Tomorrow` / `Weekend` /
  `Next 24 Hours` / `All Soccer` / `All` / `Upcoming` tabs (button +
  anchor + role=tab selectors), scrolls the new tab's lazy-loaded
  content, then re-runs the ancestor-text search.  Hits break the loop.
- Extracted the JS match-finder into an inner `_js_find_event()`
  helper so it can be invoked multiple times without duplication.

**Fix — clearer skip reasons**:
- `skipped_selections[].reason` now explicitly says "Betway CA opens
  most markets ~18-24h before kickoff — retry closer to game time if
  this match is >24h away." instead of the terse previous text.  Users
  now understand the actual cause (Betway's product timing) vs assuming
  it's a NDAKUBET bug.

**Verified**: import OK, backend starts cleanly, lint clean (only
pre-existing F841 unused-var warnings, not introduced by this change).

---

### Iter 27 — BetSlipDrawer validation + error-render fix (May 1 2026) ✅

**Bug**: `Objects are not valid as a React child (found: object with
keys {type, loc, msg, input, url})` — the backend was returning a
FastAPI 422 with a Pydantic validation-error array because the parlay
payload was missing the required `accepted_disclaimer: true` field,
and the frontend was piping that array straight into a React text
node, crashing the component tree.

**Fix 1** (`components/BetSlipDrawer.js`):
- Payload now includes `accepted_disclaimer: true` and sends each
  selection in the exact schema the backend expects (`match_id`,
  `home_team`, `away_team`, `market_label`, `pick`, `odds`,
  `confidence`).
- `catch` block stringifies Pydantic validation arrays
  (`msg.map(d => d.msg).join(" · ")`) before passing to `toast.error`.
- Status-bubble render defensively coerces `betStatus.message` to a
  string via `typeof/Array.isArray/JSON.stringify` so any future
  non-string message can't crash the tree.

**Verified**: Smoke test — toast shows "Added to slip", drawer expands
cleanly with "Place Parlay · $1.00" button, no React errors in console.

---

### Iter 26 — Direct-pick Bet Slip basket (May 1 2026) ✅

**Feature**: Users can now cherry-pick individual predictions directly
from the homepage cards and check out the parlay without opening the
"Place Best Parlay" modal at all.

**Implementation**:
- `context/BetSlipContext.js` — global React Context with `picks[]`,
  `addPick / removePick / togglePick / clear / isPicked`, persists for
  the whole tab session.  Each pick is keyed by
  `${fixture_id}-${market_type}-${prediction}` so the same match can
  carry multiple picks (1X2 + BTTS + O/U etc).
- `components/BetSlipDrawer.js` — floating widget fixed to bottom-right
  of every page:
  - Compact pill (with count badge) when collapsed
  - Full drawer with per-pick row (match + market + pick + confidence +
    risk), stake input ($0.50 min), "Place Parlay · $X" button
  - Auth + Betway-link checks built in (redirects to /auth or /account
    if needed)
  - POST `/api/betway/parlay` then polls `GET /api/betway/parlay/{id}`
    until placed/failed, surfaces `skipped_selections` in-situ so the
    user sees exactly which picks were removed.
- `components/BetSlipDrawer.AddToSlipButton` — compact "+/✓" toggle
  button dropped into every prediction-pick card on HomePage. Uses
  `e.stopPropagation()` so it doesn't trigger the card's navigate-to-match click.
- Wired into `App.js`: `<BetSlipProvider>` wraps the routes, `<BetSlipDrawer />`
  renders once globally (survives navigation between pages).
- No new API endpoints — reuses the same `/api/betway/parlay` that
  BestParlayModal calls, so the Iter 23-25 Betway-automation fixes
  (match_not_found, fuzzy names, keypad dismiss, overlay scrub, JS
  place-bet click) all apply verbatim.

**UX clarification**: "Place Best Parlay" was NEVER generating a second
prediction list — the modal has always taken its rows from HomePage's
`predictions` prop.  The new basket flow gives users explicit control
over which picks go into the parlay instead of auto-selecting the top N.

**Verified**: Smoke test — "+" buttons render on every pick; click
adds to slip, drawer appears with count badge, toast confirms. Lint
clean, no errors.

---

### Iter 25 — Fuzzy team-name matching + promo-dialog dismiss (May 1 2026) ✅

**Bug 1**: Single-leg bets on **Gaziantep FK vs Beşiktaş** (Turkish Süper
Lig) returned `match_not_found` even though the match was on Betway —
because Betway lists those teams as "Gaziantep" and "Besiktas" (no
diacritics, no `FK` suffix) and the bot was doing case-insensitive
substring matching against the user's exact API-Sports names.

**Fix #1 — fuzzy team-name normalisation** (`betway_automation.py`):
- New `_normalize_team(name)` strips Unicode diacritics
  (`unicodedata.normalize('NFKD')`), drops common club suffixes
  (FC / FK / CF / SC / AC / United / City / Town / Club / Reserves /
  II / III / Calcio / Sporting / Athletic), collapses to lowercase
  alphanumeric.  "Beşiktaş" → "besiktas", "Gaziantep FK" → "gaziantep".
- New `_team_in_text(team, body_norm)` requires either the full
  normalised name OR a distinctive ≥4-char token to appear in the
  normalised body — filters out generic 2-3 char tokens (FC, AC, A)
  that would false-positive.
- The on-event-page verification AND the JS-based event-card finder
  (running inside `page.evaluate`) BOTH use the same normalisation
  pipeline so behaviour is consistent.
- Verified: 9/9 unit tests pass — Beşiktaş→besiktas, Atlético→atletico,
  Bayern München→bayern munchen, Real Madrid CF→real madrid, etc.

**Bug 2**: A Betway "Continue" promo dialog (`data-testid='dialog-backdrop'`)
sometimes covers the event page after navigation, intercepting every
outcome click.

**Fix #2 — promo-dialog dismiss** (`_dismiss_promo_dialogs`):
- Tries clicking buttons with text Continue / Accept / Got it / OK /
  No Thanks / Maybe Later / Close / I Agree / Decline / Not Now inside
  any `[role='dialog']` or `[data-testid='dialog-backdrop']` siblings.
- Force-prunes orphaned `[data-testid='dialog-backdrop']` overlays.
- ⚠️ Critically does NOT remove `[role='dialog']` itself — Betway's
  bet slip is rendered as a role=dialog and removing it breaks the
  entire flow.
- Called before market-section expand AND before Place Bet.

**Verified**: Real $1 bet placed end-to-end, 71.7s, `success=True`.

---

### Iter 24 — Per-leg skip on parlay (May 1 2026) ✅

**Behavior change**: Previously, if ANY leg of a multi-leg parlay was
unavailable on Betway, the entire parlay failed with `match_not_found`.
This was bad UX — the user had to manually figure out which game was
broken and resubmit.

**Now** (`betway_automation.py`, `routes/betway_routes.py`):
- The selections loop **skips** unavailable legs instead of breaking the
  whole parlay:
  - Match not found on Betway → `skipped.append(leg)` + `continue`
  - Outcome click failed → `skipped.append(leg)` + navigate back to
    `/cat/soccer/calendar` + `continue`
  - Per-leg exception → `skipped.append(leg)` + `continue`
- After the loop:
  - If 0 legs added → `stage="no_selections"`, message lists every
    skipped fixture by name with a clear "try top European leagues"
    suggestion.
  - If at least 1 leg added → bot proceeds to stake + Place Bet on the
    remaining legs.
- Success message now includes `"X/N pick(s) were not on Betway and
  were removed: <Home1 vs Away1>, <Home2 vs Away2>"`.
- `skipped_selections` is persisted on the `betway_bets` document and
  returned by `GET /api/betway/parlay/{id}` so the frontend can show
  a friendly "we placed N of M legs" banner with the removed list.

**Result schema additions**:
- `result.skipped_selections: List[{home_team, away_team, market_label,
  pick, reason}]` — present on every result (empty list if all legs
  added cleanly).

---

### Iter 23 — match_not_found + calendar-hub navigation (May 1 2026) ✅

**Bug**: Regardless of the user's prediction selection, every bet ended up
on Leeds vs Burnley.  The bot's match-search had a silent **fall-through**
that clicked the **first event link** on the soccer hub when the requested
team's name wasn't found — and Betway Canada's `/cat/soccer` page only
shows 5 "featured" matches (Leeds-Burnley always 1st).

**Fix #1 — kill the silent fall-through** (`betway_automation.py`):
- Removed the `if not clicked_event: click any first event link` block.
- Added a hard guard after the search/hub flow: if the current page
  isn't an event page OR the event page's content doesn't contain
  either requested team name, return `stage="match_not_found"` with a
  clear user-facing message.
- The `add_selections` step now never lands the user on a different
  fixture than what they picked.

**Fix #2 — calendar-page navigation** (was: `/cat/soccer`):
- `/cat/soccer` only lists 5 featured matches.
- `/cat/soccer/calendar` lists every Upcoming match (Serie A, La Liga,
  Eredivisie, etc).
- The bot now navigates to `/cat/soccer/calendar` first, scrolls to
  load lazy content, then uses a JS-based ancestor-text walker to find
  an event link whose surrounding card contains either team name.
- When found, it `page.goto`s directly to the event URL — bypassing
  any flaky click hand-off.

**Fix #3 — broader match-name matching**:
- Betway anchor inner text is just "More Bets" / odds — the team names
  live on a sibling/parent card.  We walk up to 6 ancestors and match
  against the card's `innerText`.
- Only ONE side needs to match (handles "Real Sociedad" vs "R. Sociedad"
  short-name variations).

**Verified** (full E2E run today):
- Waalwijk vs Roda (Eredivisie): `match_not_found` ✅ (truly not on Betway CA)
- Pisa vs Lecce (Serie A): event page found, slip stage error
- Girona vs Mallorca (La Liga): **placed**, 73.0s, `success=True` ✅

---

### Iter 22 — Bulletproof Place Bet click (May 1 2026) ✅

**Bug**: After Iter 21 dismissed the keypad, users still got `no_confirmation`.
Saved screenshot showed the keypad cleanly closed AND the bet slip populated
correctly ($1.00 wager, $1.37 returns) AND the green Place Bet button
visible — but the bet was never placed and the slip never cleared.  Either
the click was registering on a non-button ancestor (data-testid wildcard
matched a layout div) or Betway's React handler wasn't responding to a
trusted Playwright click on this Quickbet variant.

**Fix** (`betway_automation.py`):
- New helper `_click_place_bet(page)` — five-technique escalation:
  1. Standard Playwright click on `button[data-testid='place-bets-button']`
  2. Force-click (bypasses pointer-events traps)
  3. Native `HTMLButtonElement.click()` via `page.evaluate`
  4. Synthesized `mousedown`/`mouseup`/`click` MouseEvent dispatch
  5. Text-based fallback (`button:has-text('Place Bet'):not([disabled])`)
- After each step, polls if the slip "cleared" (button disappeared or
  became disabled = "Placing…") and exits early.
- Returns True if any JS-level click fired so the caller's 20s
  confirmation poll runs even when the slip transition is slow.
- `no_confirmation` branch now also captures `dom_probe` for forensics.

**Verified**: real $1 bet placed end-to-end in 67.8s (Girona vs Mallorca,
Away Win @ 1.85), `success=True`, `stage=placed`.

---

### Iter 21 — Quickbet keypad dismiss (May 1 2026) ✅

**Bug**: After the previous overlay fix unblocked Place Bet clicks, users
hit `stage=no_confirmation` ("Did not see a bet confirmation within 20s").
Saved screenshot proved the **Quickbet on-screen number pad** (the digit
grid that appears when the wager-textbox gets focused) physically OCCLUDES
the Place Bet button on Betway Canada's mobile-first layout — clicks were
silently swallowed by the keypad overlay.

**Fix** (`betway_automation.py`):
- New helper `_dismiss_keypad(page)` — three-step keypad close:
  1. Click any visible **"Done"** button (Betway's keypad has one)
  2. Press **Escape**
  3. Click outside the keypad area (top-left coords)
- Called between stake-fill and place-bet click.
- Place Bet click also has a force-click fallback that re-dismisses the
  keypad and uses `force=True` to bypass any residual overlay.

**Verified**: Real $1 bet placed end-to-end, 63.1s, `success=True`,
"Bet successfully placed" pop-up captured.

---

### Iter 20 — OneTrust overlay scrub + dynamic E2E test (May 1 2026) ✅

**Bug**: Real $1 bet was failing at the `outcome` and `place_bet` stages with
`<div class="onetrust-pc-dark-filter ot-fade-in">…</div> intercepts pointer events`.
Betway Canada's OneTrust **Preference Center** overlay survives the Accept-All
click as a transparent dark filter — silently swallowing every subsequent click.

**Fix** (`betway_automation.py`):
- New helper `_scrub_overlays(page)` — DOM-prunes any element matching
  `.onetrust-pc-dark-filter`, `#onetrust-consent-sdk`, `#onetrust-banner-sdk`,
  `#onetrust-pc-sdk`, `[class*="onetrust" i]`, `[id*="onetrust" i]`,
  `.modal-backdrop`, `.cookie-overlay`. Resets `body.overflow` + drops
  `ot-overflow-hidden` class so scroll is restored.
- Called at three critical chokepoints **before** every blocked click:
  1. After event-page navigation, before market-section expand
  2. Before stake fill
  3. Before Place Bet click
- Idempotent + ~2 ms — no measurable speed impact.

**Test** (`tests/test_betway_parlay_full_e2e.py`):
- Replaced hardcoded "Arsenal vs Atletico Madrid" (which was finished) with
  `_pick_live_match()` — pulls today's top-15 predictions, filters to
  whitelisted top-tier leagues (EPL, La Liga, Serie A, Bundesliga, Ligue 1,
  UCL, UEL, Eredivisie, Primeira Liga, Championship), excludes
  youth/reserve/lower-division noise, sorts by 1X2 confidence, returns the
  full candidate list.
- Test now **iterates up to 3 candidates**, stops on the first `success=True`
  or fatal stage (`invalid_credentials` / `mfa` / `captcha`).
- Hits backend via `localhost:8001` (CDN was 403'ing the external preview URL
  for non-browser UAs).

**Result**: Real $1 bet placed end-to-end on `betway.com/g/en-ca/sports`.
- Stage: `placed`, success=True, elapsed **57.7s**
- Wager $1.00 at +650 odds, Potential return $7.50
- Bet confirmation pop-up captured in screenshot

**Known edge case (next backlog item)**: When the requested match is not on
Betway CA, the bot's last-ditch fallback at `betway_automation.py:1170-1180`
clicks the **first available event link** (today this happened to be
Leeds vs Burnley). The bot then runs the positional outcome lookup against
the wrong fixture — bet is technically placed but on a different match than
requested. Recommended fix: when both team-name searches and soccer-hub
filtering miss, surface `stage="match_not_found"` instead of clicking
something arbitrary.

---



**Speed fixes (the bet-placement ran ~286s before, timing out at 4-min ceiling for some users):**
- `DEFAULT_SLOWMO_MS` 300 → **50** ms (module default + `.env`)
- `_find_first` / `_find_first_attached` now **race all selectors in parallel** via `asyncio.as_completed`, cancelling losers as soon as the first match resolves. Cookie dismiss: **10.5s → 2.4s**.
- Removed blind `await asyncio.sleep(4)` after login — replaced with a **smart poll** that breaks the moment the login-button disappears or an error banner appears (max 6s, usually <1s).
- Cut `sleep(5)` → `sleep(1.2)` on soccer-hub nav and `sleep(4)` → `sleep(1.4)` on event click.
- Cut `sleep(2)` → `sleep(0.6)` on booking-code dialog wait.
- Cut `sleep(1.5)` → `sleep(0.4)` between stake fill and Place Bet click.
- Placement ceiling in `betway_routes.py`: 240s → **180s** (with the new speed the happy path runs in 30-55s).
- **Verified**: end-to-end via the real API endpoint (POST /api/betway/parlay, poll until terminal) — **30 seconds** for the complete proxy + launch + navigate + cookies + match-select + outcome-click + (expected) no_booking_code graceful exit.

---

### Iter 18 — Phase 1/2/3: UCL, Halftime, Share Card (Feb 2026)

**Phase 1 — UCL + halftime in the core data pipeline**
- `UEFA Champions League` (API-Sports id 2, flag 🏆) added as the **first entry** in `ELITE_LEAGUE_BY_SLUG` at `server.py:2311`. Shows up first on `/api/elite-leagues`.
- Halftime predictions are now **data-driven** via Poisson on team-xG × 0.45 (empirical HT share of FT goals):
  - `server.py::generate_halftime_predictions()` rewritten — produces per-match HT 1X2, HT O/U 0.5, HT BTTS with confidences derived from actual λ_home / λ_away.
  - Inline compute inside `/api/predictions/top15` + `/api/big-leagues/predictions` so HT markets flow into `top_predictions` (3 extra rows per match).
  - Each call upserts to `db.halftime_predictions` so `accuracy_tracker` can grade them.
- `accuracy_tracker._evaluate_prediction` now grades HT markets using `fixture.score.halftime` (added new code-path that returns True/False/None for HT Result / HT O/U / HT BTTS picks).
- Accuracy loop merges `db.halftime_predictions` into the pred.markets list before grading — HT outcomes flow through the settlement + self-learn / calibration loop automatically.
- `top_markets` slice bumped 11 → 14 so HT survives truncation.

**Phase 2 — Sophisticated parlay picker + HT in Betway**
- `BestParlayModal.js` — added market-type tabs (All / Full-Time / Halftime) with live counts, row badges for HT picks, rationale line under each row (risk tone + model explanation), edge-% chip. `filteredRows` drives auto-top-N + selection.
- `betway_automation.BETWAY_MARKET_LABELS` — added HT O/U 0.5 / HT O/U 1.5 aliases mapping to Betway's "Half Time Total Goals", "1st Half Goals", "Half Time Over/Under 0.5".

**Phase 3 — Shareable social-proof PNG card**
- `backend/parlay_card.py` — new Pillow renderer. 1200×630 (OG-ideal), gradient BG, gold accents, status badge (PENDING / WON / LOST), stake + combined odds + to-win triplet, up to 5 legs with HT badges, Betway green footer, user-handle watermark. Raises `ValueError` on lost parlays unless `include_losses=True` is explicitly passed.
- `routes/betway_routes.py` — three new endpoints:
  - `GET /api/betway/parlay/{id}/card.png` — JWT-gated. 200 for placed/running, 409 for other statuses, 410 for lost (loss asymmetry).
  - `GET /api/betway/parlay/{id}/share` — returns `{headline, card_url, links: {whatsapp, telegram, twitter, facebook}}` with emoji-rich pre-composed copy.
  - `GET /api/betway/public/card/{id}.png` — unauthenticated endpoint for social-crawler OG previews (scrubs `screenshot_b64`, still enforces loss asymmetry).
- `frontend/src/components/ShareCard.js` — new component. Fetches PNG as blob, renders preview, offers 4 share buttons (WhatsApp/Telegram/Twitter/Native via `navigator.share`) + PNG download. Auto-hides on loss.
- Auto-regeneration: same URL is re-used after settlement → browser pulls a new PNG with the WON badge, no extra endpoint needed.


- **First real-money bet placed by NDAKUBET on Betway:** $1.00 on Nottingham Forest → Win/Draw/Win (Europa League, Aston Villa vs Nottingham Forest) at +320 odds. Betway's own "Bet successfully placed" confirmation captured in `/tmp/betway_e2e/parlay_e2e_final.jpg`.
- **Unblocked via user-supplied Webshare CA residential proxy** (`185.15.179.134:6100`, Montréal/QC, M247 AS9009). New env vars in `backend/.env`:
  - `BETWAY_PROXY_SERVER`, `BETWAY_PROXY_USERNAME`, `BETWAY_PROXY_PASSWORD`
  - Wired into `_launch()` via Playwright's `proxy={server,username,password}` kwarg. Optional — absent var → direct egress.
- **Verified chain end-to-end**: sandbox US IP → Webshare CA proxy → Betway.com/g/en-ca/sports (no geo-strip) → login as Danielnzo → search/browse match → market section expanded → outcome clicked via positional fallback (Iter 16) → wager filled → Place Bet → confirmation banner + active-bets counter incremented.
- **3 more production bugs fixed while placing the real bet:**
  1. **Stake label is "Wager (x1)" on Betway.ca** — not "Stake". Added wager-related placeholder/aria/name/testid variants to `SELECTORS["betslip_stake_input"]`.

### Iter 18 (original) — Full Betway.ca parlay E2E VERIFIED (Feb 2026) ✅

  2. **Stake field is a `<div role='textbox' aria-label='wager'>`**, NOT an `<input>`. `page.fill()` throws on non-input elements. Added new `_fill_stake()` helper + `SELECTORS["betslip_wager_textbox"]` that click-focuses the widget, clears via `Ctrl+A` + `Backspace`, then types via `page.keyboard.type()`.
  3. **Place Bet button testid is `place-bets-button`** (plural "bets") on the Quickbet widget. Added alongside the legacy singular.
- **OneTrust overlay hardening**: after Accept-All, the `.onetrust-pc-dark-filter` often stays attached and intercepts pointer events, making subsequent Log In clicks fail. Added an `evaluate()` scrub that removes `#onetrust-consent-sdk`, `#onetrust-banner-sdk`, `.onetrust-pc-dark-filter`, `.ot-fade-in` post-accept.
- **Login failure detection** (completed in Iter 17): when Betway rejects login with an "An unexpected error occurred" banner (typical geo-fence signal), we now return `stage=login_rejected` with Betway's exact banner text, or `stage=invalid_credentials` when the modal silently stays open.
- **Selection-add UX improvements**: when Betway's internal search returns a 404 / empty page, we fall through to `{target_url}/cat/soccer` hub and find event links by team-name text (or first-event last resort). Stops us getting stuck on the doomed `/sports/en/sports/search?query=…` path.
- **Verified Betway DOM (Feb 2026, .ca region, Quickbet widget):**
  ```
  <main id="quickbet" data-testid="quickbet">
    <section data-testid="bet-name">Aston Villa</section>
    <span data-testid="market-name">Win/Draw/Win</span>
    <span data-testid="quickbet-odds">-125</span>
    <section>
      <div data-testid="wager-field-wrapper">
        <div data-testid="wager-field" tabindex="0">
          <span>Wager (x1)</span>
          <div role="textbox" aria-label="wager">
            <span>$</span><span>0.00</span>
          </div>
        </div>
      </div>
      <button data-testid="place-bets-button" [disabled]>Place Bet</button>
    </section>
  </main>
  ```


- **Ran the full `run_betway_parlay` flow** against `https://betway.com/g/en-ca/sports`
  using the saved, Fernet-decrypted credentials for user `nzomatankama@yahoo.com`
  (Betway username `Danielnzo`), `action=booking_code`, stake $1.00.
- **Login verdict**: username + password fill OK, submit OK, but Betway Canada
  returns a red banner **"An unexpected error occurred"** and keeps the login
  modal open. The sandbox IP is US-based; Betway strips `/en-ca` → `/en` on

### Iter 17 — Full parlay E2E with real Betway account (Feb 2026)

  landing and refuses authentication to Canadian accounts from non-CA IPs —
  classic geo-fence (matches the handoff: "Betway itself is network-restricted
  from this sandbox → graceful failure path is the expected outcome").
- **Upstream code path fully verified** while reaching the login rejection:
  1. Credentials decrypt correctly from `betway_accounts` (Fernet)
  2. Login button click works; modal opens
  3. `input[data-testid='username']` + `input[data-testid='password']` fill correctly
  4. Enter-on-password triggers the submit request
  5. Selection click via positional fallback still correctly adds Atletico Madrid (5.00) to the bet slip even when logged out (confirmed via screenshot — slip shows "Atletico Madrid · 5.00 · Stake (x1) · Log In to Place Bet")
- **New code: robust login-failure detection** (`betway_automation.py::_run`):
  - After submit, evaluates the DOM for a red banner containing keywords
    (`unexpected error`, `invalid`, `incorrect`, `wrong`, `locked`,
    `suspended`, `verify`, `unable to log`, …) in `[role='alert']`,
    `[class*='error']`, `[class*='banner']`, `[class*='notice']` elements.
  - If banner matches → `stage='login_rejected'` + Betway's exact text.
  - Otherwise, if both `sign-up-button` AND `login-button` testids are still
    present (= modal didn't dismiss = user still logged out) →
    `stage='invalid_credentials'` with a geo-fence hint.
  - Replaces the brittle `"login" in page.url` heuristic that was silently
    passing when modals stayed open without URL change.
- **Search-path hardening** for post-login match navigation:
  - Previous bug: search fallback appended `/en/sports/search?query=` to
    `{BETWAY_URL}`, producing nonsense URLs like
    `betway.com/g/en-ca/sports/en/sports/search?query=arsenal` (note double
    `/sports`) which Betway 404'd.
  - Fix: when in-page search returns zero events OR a "Not Found" page,
    navigate to `{target_url}/cat/soccer` (the regional Soccer hub) and
    click an event link whose text contains either team name. Falls back
    to the first soccer event link as last resort.
- **Blocked on**: bypass of Betway geo-fence (needs a Canadian IP / proxy).
  All code paths up to the Place Bet button are now verified or fail-fast
  with clear errors.

### Iter 16 — Betway Canada verified E2E + 3 real bugs caught (Feb 2026)
- **Ran actual headless-Chromium Playwright** against `https://betway.com/g/en-ca/sports`
  (per user demand: "Yourself run that test") and opened the first Champions
  League event (Arsenal vs Atletico Madrid).
- E2E confirmed the click on Betway's "Away Win" outcome:
  `outcome[2]` text `'5.00'` flipped from `aria-pressed='false'` → `'true'`,
  betslip panel rendered, ZERO ambiguity.
- **3 production bugs found & fixed while doing the run:**
  1. **Missing market label** — Betway Canada labels 1X2 as `Win/Draw/Win`
     (not `Result` / `Match Result` / `Match Odds` / `1X2`). Added to
     `BETWAY_MARKET_LABELS` for all 1X2 / Match Result / Match Odds /
     Full Time Result keys. Also added `Match Winner`, `Match Winner &
     Both Teams To Score` (BTTS combined tab), and `1st Half Win/Draw/Win`.
  2. **Wrong element tag in structural selector** — Betway renders odds
     outcomes as `<div role="button" data-testid="outcome">`, not
     `<button>`. Our positional fallback used `button[data-testid='outcome']`
     → matched 0 elements. Switched every positional-fallback CSS to tag-
     agnostic `[data-testid='outcome']` and `:is(button, [role='button'])
     :has-text(/^\d+\.\d+$/)`.
  3. **🔴 Greedy bare-digit text-match variants** — `_pick_variants` was
     emitting `"1"`, `"2"`, `"X"` as text-match candidates for 1X2, DNB,
     Double Chance and Halftime markets. `button:has-text('2')` matches
     any odds decimal containing digit 2 (e.g. `1.28`, `3.20`) and
     `page.click` picks the first without strict mode. The E2E caught
     this silently clicking the **wrong outcome** and reporting success.
     Removed the bare-digit variants — positional fallback handles those
     cleanly by index.
- **Verified Betway DOM (Feb 2026, .ca region):**
  ```
  <section data-testid="market-table-section">
    Win/Draw/Win  Cash Out  Full Time | 1st Half | 2nd Half
    Arsenal  <div role="button" data-testid="outcome">1.65</div>
    Draw     <div role="button" data-testid="outcome">3.80</div>
    Atletico <div role="button" data-testid="outcome">5.00</div>
  </section>
  ```
- **Test artefacts** (reproducible):
  - `backend/tests/test_betway_dom_dump.py` — dumps Betway DOM structure
  - `backend/tests/test_betway_positional_e2e.py` — strict selector probe
  - `backend/tests/test_betway_final_click_proof.py` — actual click + aria-pressed diff
  - Screenshots: `/tmp/betway_e2e/*.jpg`


- **Problem**: Betway frequently renders 1X2, DNB and Double Chance market rows with **only the odds decimal** (e.g. `1.80 / 3.40 / 4.20`) as button text — not "Home/Draw/Away" or team names. Our text-match failed for e.g. Gaziantep FK vs Beşiktaş (market "1X2 Match Result", pick "Away Win").
- **Fix** (`betway_automation.py`):
  - Added `1X2 Match Result`, `Match Odds` aliases to `BETWAY_MARKET_LABELS`.
  - New `_positional_index(pick, market)` helper that returns the zero-based index (0/1/2) of the pick inside the expected Betway row layout — works for 1X2, DNB, Double Chance, Halftime Result and BTTS.
  - Parlay click loop now has **three cascading fallbacks**:
    1. Betway-canonical text variants (Home/Draw/Away/team names).
    2. **Structural click by position** — `section:has(:text('{market}')) button:has-text(/^\d+\.\d+$/)` then `.nth(index)`. Also tries `[role='group']` containers.
    3. Generic `button[data-testid*='odds']` last-ditch.
- Verified with all 10 test cases (1X2, DC, DNB, BTTS, Halftime, Totals).
- **[SUPERSEDED by Iter 16]** — the `button[...]` selectors here never matched Betway's real DOM (which uses `<div role='button'>`), and the `'2'` text variant was silently clicking wrong outcomes.

### Iter 14 — Betway-canonical market + pick naming (May 2026)
- **Root cause** of the "Couldn't find market 'Draw No Bet (DNB)' pick 'Away Win (Draw Refunded)'" failure: the automation was searching Betway with our internal human-readable labels rather than Betway's actual UI strings.
- **Backend (`betway_automation.py`)**:
  - New `BETWAY_MARKET_LABELS` map (internal → Betway section headers) covering all markets we produce: Result/1X2, Double Chance, Draw No Bet, Total Goals, Both Teams to Score, Half Time Result, Correct Score, Asian Handicap, Total Corners, Total Bookings, and HT variants.
  - New `_betway_market_labels()` helper with keyword fallbacks (DNB, BTTS, corner, card, halftime, etc.).
  - `_pick_variants()` rewritten to emit Betway's canonical pick labels:
    - 1X2 → `Home` / `Draw` / `Away` + team names.
    - Double Chance → `Home/Draw` / `Draw/Away` / `Home/Away` (slash format Betway actually uses).
    - Draw No Bet → `Home` / `Away` + team name + `1` / `2`.
    - Totals → `Over 2.5`, `Over 2.5 Goals`, `Over`.
    - BTTS → `Yes` / `No` + `BTTS - Yes` / `Both Teams to Score - Yes`.
    - Correct Score → `2-1`, `2:1`.
    - Asian Handicap → `{Team} -1.5`, `Home -1.5`, `-1.5`.
    - Halftime Result → `Home` / `Draw` / `Away`.
  - Parlay loop now **expands the correct Betway market section** (clicks the collapsible header) before searching for the pick button — huge reliability improvement since most markets are collapsed by default on Betway.

### Iter 13 — Elite-league 7-day predictions (May 2026)
- **Backend**: 2 new endpoints in `server.py`:
  - `GET /api/elite-leagues` → static dropdown list (slug, id, name, country, flag) for the 6 top European leagues.
  - `GET /api/elite-leagues/week?league={slug}&days={1-14}` → returns every fixture in the window for that league, joined with any cached prediction from `db.predictions`. Shape: `{league, days, count, predictions_ready, pending, predictions: [{match, top_predictions, has_prediction, h2h}]}`.
- Route paths chosen to avoid colliding with the existing dynamic `/predictions/{match_id}` route.
- League id map: Premier League (39), La Liga (140), Serie A (135), Bundesliga (78), Ligue 1 (61), Liga Portugal (94).
- **Frontend**:
  - `HeroActionBar` now has 3 scopes (was 2): All leagues · Big Leagues Premium · **Elite week**.
  - When Elite week is selected, a country-flag dropdown appears (🇬🇧 Premier League, 🇪🇸 La Liga, 🇮🇹 Serie A, 🇩🇪 Bundesliga, 🇫🇷 Ligue 1, 🇵🇹 Liga Portugal).
  - Dedicated hero title + eyebrow for the Elite-week mode.
  - Section header shows "`{N}` ready · `{M}` pending" count.
  - Match cards where no prediction exists render a dashed-border "Prediction not yet compiled — hit Compile tiers" placeholder so the row is still useful.

### Iter 12 — Archive pending-after-settled bug fixed (May 2026)
- **Root cause**: `update_results_for_finished_matches()` in `accuracy_tracker.py` was keying candidate fixtures on `predictions.generated_at >= cutoff_old`. This missed any prediction generated more than `lookback_hours` before kickoff — a common case for picks compiled a day or two ahead. The settle job simply never saw those finished fixtures, so they stayed PENDING forever.
- **Fix**:
  1. Candidate fixtures are now enumerated from `db.matches.date` (kickoff ≥ now - lookback, ≤ now - 90min) and unioned with every `daily_archive.predictions.fixture_id`.
  2. Cap raised from 200 → 500 fixtures per run.
  3. If the `predictions` collection no longer holds the pick for a finished fixture (e.g. after a refresh), we now fall back to the snapshot stored in `daily_archive` so the match can still be graded.
- **Impact**: first sync settle after the fix processed a previously-stuck fixture and added 4 new market outcomes. Remaining `PENDING` rows are fixtures whose status API-Sports still reports as "not finished" (provider lag) — not a code issue.

### Iter 11 — 1-Hz live tracker + dominance panel + goal celebration (May 2026)
- **Polling frequency**: `LiveMatchPage` now polls `/api/live/match/{id}` every **1 second** (was 60s). Pauses when the browser tab is hidden to save quota.
- **Backend cache**: `_cached_live_triggers()` in `server.py` caches `build_halftime_triggers()` results in memory for 8 seconds per fixture. First call: ~1.4s. Cached call: ~150ms. Supports 1-Hz polling without hammering API-Sports.
- **DominancePanel** component: compares home vs away across three live stats side-by-side:
  - Shots on target (with coloured winner indicator)
  - Shots off target
  - Dangerous attacks
  - Headline LMI dominance bar (% split)
- **GoalCelebration** component: full-screen overlay with animated SVG net (with mesh), flying football from the home/away side, "GOOOAL!" headline (Clash Display, lime), 40-piece confetti burst, and 3.5s auto-dismiss. Triggered whenever the score increases on either side.
- Error toasts suppressed on subsequent 1-Hz polls (only shown on initial load) to keep the UI clean.

### Iter 10 — Live-stream watch experience (May 2026)
- New **db.streams** collection + `/api/streams/{fixture_id}` endpoints:
  - `GET /api/streams/{id}` — public; returns best-available stream (admin override > aiscore cache).
  - `POST /api/streams/{id}/refresh` — public; async Playwright scrape of aiscore.com (Cloudflare-tolerant).
  - `POST /api/streams/{id}/admin` — JWT-protected; upserts curated stream URL.
  - `DELETE /api/streams/{id}/admin` — JWT; removes override.
  - `GET /api/streams/admin/all` — JWT; list all overrides.
- New `streams.py` module with Playwright-based aiscore scraper (Cloudflare-protected site requires full browser).
- Frontend:
  - **LiveStreamModal** component — iframe player with one-time legal disclaimer (localStorage-backed), source badge, refresh + fullscreen controls.
  - **Watch live** button on every NowPlayingSection card → opens the modal.
  - **LiveStreamPlayer** embedded at the top of `LiveMatchPage` for a shareable full-page experience.
  - **StreamManager** admin card in `/account` for curating fixture → URL overrides.
- First-time disclaimer: "Third-party stream notice" shown once per browser via `localStorage['ndakubet-stream-disclaimer-ack']`.

### Iter 9 — Brand logo + H2H quality gate + injuries (May 2026)
- **Logo**: Replaced the placeholder Trophy glyph with the official NDAKUBET logo (gold/silver "NB" emblem + football). Applied across TopNav, AuthPage, favicon and Apple-touch-icon. File at `/app/frontend/public/ndakubet-logo.jpg`.
- **H2H quality gate**: `server.py::get_top_predictions` now **skips any match where `h2h.total_meetings == 0`** — matches without prior meetings are excluded from the public Top 25 list because BTTS, over/under and rivalry signals are unreliable without them.
- **Injuries pipeline**:
  - New `DeepFootballAnalyzer.fetch_injuries_for_fixture()` method pulls real injuries from API-Sports `/injuries?fixture=` and groups them by team id.
  - Top-25 pipeline now passes `home_injuries` / `away_injuries` into the enhanced prediction engine context — `_score_squad()` already factors injury counts into the squad-strength feature.
  - Match analysis endpoint (`/api/predictions/{id}/analysis`) now shows real injuries in the "Injuries & Suspensions" section via `match_analyzer._analyze_injuries(..., injuries={...})`.

### Iter 8 — Uber-style redesign + dual theme (May 2026)
- **Full visual overhaul** of every page (Home, History, Halftime, Accuracy, Match Details, Live Match, Auth, Account, Best Parlay modal).
- **Typography**: Clash Display (headings) + General Sans (body) via Fontshare — "Uber Move"-style display type with tight tracking.
- **Design tokens** (`src/index.css`): fully re-authored dual-theme CSS variable map (light + dark) with:
  - fintech-premium near-black dark + pure-white light surfaces
  - sharp sports-betting lime accent (`--primary`) for CTAs
  - proper state colours (`--success / --warning / --destructive`)
  - tier colours for Diamond/Platinum/Gold/Silver/Bronze
- **Dual theme**: `ThemeContext` + `ThemeToggle` (Sun/Moon icon in TopNav). System preference detection with localStorage pinning. Applied via `[data-theme="dark"]` on `<html>`.
- **New TopNav**: unified sticky bar (logo + center links + theme toggle + Parlay CTA + Sign-in pill). Replaces the old per-page header duplication.
- **Components re-skinned**: segmented controls for scope/day, hairline stat cards, flat tier chips, `nd-card` hairline-border pattern, Uber-style prediction cards with 2-col market grid + confidence tracks.
- **Removed**: all purple/blue gradient CTAs, `.glass` blur utility, Space Grotesk import — all replaced with token-driven flat styling.
- **Emergent badge removed** from `public/index.html` (+ defensive CSS to hide future re-injections).
- Tailwind config extended with `fontFamily.display/sans/mono`, `tier.*`, `subtle`, `success`, `warning` aliases.
- Kept country flag emojis and medal tier emojis per user request.

## Iteration History (Feb-Apr 2026)
### Iter 1 — Foundations
- API-Sports key replacement, fixtures sync auto-startup, BTTS uniformity fix via consensus, 5-tier daily compiler, exports (CSV/XLSX/JSON/PDF), big-leagues fix, cache_24h fix.

### Iter 2 — Multi-source + Markets
- Forebet scraper, enhanced engine wired into consensus, 4 new markets (AH, Corners, Cards, Correct Score → 8 total), background-task compile, real accuracy tracking, date filtering.

### Iter 3 — Trust signal + Live + Persistence
- Verified Track Record badge, Enhanced engine MRE/GTE/PPE picks (11 markets), Halftime LMI live, MongoDB-backed compile jobs (7d TTL), real league corners/cards baselines.

### Iter 4 — Variance bug fix
- Corners/Cards confidence uniformity fixed via continuous sigmoids + fixture-id jitter. Halftime endpoint 500 → graceful fallback.

### Iter 5 — Real-data audit
- Big Leagues message accuracy, removed fake odds + fake team stats, top15 reduced 70s → 0.22s, frontend axios timeouts bumped to 120s.

### Iter 6 — UI polish + datetime fix
- Fixed `/api/live/now-playing` 500 (timezone-aware datetime comparison in `now_playing.py`).
- HomePage layout reorder: Hero → Stats → NowPlaying → WeekSelector → Predictions list (was: NowPlaying + WeekSelector ABOVE hero, awkward).
- Friendly empty states for predictions list (`predictions-empty-state`), Now Playing, and Week At A Glance.
- Made Avg Confidence stat dynamic (was hardcoded 72.4%) — shows real avg or `—` when empty.
- Defensive optional chaining on `top_predictions?.some()` in High Confidence stat.
- Frontend testing agent: 11/11 checks PASS, zero console errors, zero 4xx/5xx.

### Iter 7 — Betway Auto-Parlay (current, Apr 2026)
- **NEW feature**: end-to-end automated Betway parlay placement.
- JWT user auth (`backend/auth.py`, `routes/auth_routes.py`) + bcrypt passwords.
- Fernet-encrypted Betway credentials at rest (`backend/security_utils.py`, `betway_accounts` collection).
- Playwright headless-Chromium automation (`backend/betway_automation.py`) — navigate → login → add selections → set stake → place bet → take screenshot on failure.
- Background-task worker with 240s timeout, status persisted in `betway_bets` collection.
- Routes: `POST /api/auth/register|login`, `GET /api/auth/me`, `POST/GET/DELETE /api/betway/account`, `POST /api/betway/parlay`, `GET /api/betway/parlay/{id}`, `GET /api/betway/parlays`.
- Frontend: `/auth` (login/register), `/account` (link Betway creds + parlay history), `BestParlayModal` (pick top predictions, disclaimer gate, live status polling), `TopNav` with Place Best Parlay CTA on HomePage.
- Testing agent: **23/23 backend + 13/13 frontend PASS**. Betway itself is network-restricted from this sandbox → graceful failure path (stage=open_login, screenshot returned) is the expected outcome.

## Backlog
- (P1) Expand to 5-7 distinct data sources (currently API-Sports + Forebet + BetsAPI)
- (P1) **Betway selector maintenance**: run a verified placement in a non-restricted environment to lock in real selectors (see `SELECTORS` dict in `betway_automation.py`)
- (P1) Per-team calibration activation (foundations laid in calibration.py)
- (P2) Continue server.py split — extract compile/predictions/halftime/exports routers
- (P2) Move halftime_lmi sync `requests` to `httpx.AsyncClient`
- (P2) Optional query param to strip screenshot_b64 from /betway/parlay/{id} poll responses
- (P3) Real referee endpoint
- (P3) Track record demo seeding

## Known Limitations
- B365 token has PERMISSION_DENIED — no-op fallback only
- Forebet may be IP-blocked; falls back to synthetic
- Betway automation cannot bypass 2FA or CAPTCHA — surfaces a readable error + screenshot
- Track record badge shows "0 settled • building" until first matches resolve and `/accuracy/settle` runs
- API-Sports daily quota (Pro 7500/day) — when exhausted, all empty-state paths render gracefully

## Iter 274 (2026-07-15) — Full-coverage GOLD Accuracy Tracker ✅
- User: "All the games from gold 'schedule' should be counted in the gold accuracy tracker and all of its markets" — DONE.
- New `gold_fixture_grades.py` + `gold_fixture_grades` collection: every schedule fixture (all leagues) × ~19-23 gradable markets, compiled at 07:05 UTC cron (today+tomorrow), settled every minute.
- `_evaluate_prediction` extended: HT/FT, Team Goals, Clean Sheet, HT Correct Score. Events/stats-based grading for FTTS, Next Goal, Goal Timing, Corners, Cards.
- `gold_accuracy_overview` now aggregates gold_fixture_grades (Mongo pipeline) with legacy daily-picks fallback for older dates (no double counting).
- Tracker tabs: All · Main · Halftime · Double Chance · BTTS · Goals O/U · Specials.
- Admin: POST/GET /api/gold/admin/fixture-grades/{compile,status}.
- Tests: tests/test_gold_fixture_grades_iter274.py — 6/6 green with iter273 suite.
- See /app/memory/CHANGELOG.md Iter 274 for details.

## Iter 275 (2026-07-17) — Live AI: All Live Games by League ✅
- /live-ai now has an "All live games · by league" category: every in-play game worldwide grouped by league, each with a who-scores-next prediction (full engine where stats flow, light in-play model estimate otherwise, clearly badged).
- New GET /api/live/next-goal/all-live + live_board_cache written by the poller each cycle.
- Fixed /live/next-goal/matches staleness bug (ended-game rows starved the top-50 window → empty AI grid); poller now GCs rows >2h old.

---

## Iter 248 — X5 Rollover (DC + HT) — Live-tested 2026-10-23

Status: ✅ **COMPLETE** — end-to-end verified on Betway CA with a real $1 live attempt.

What shipped (code paths untouched: `parlay_engine.py`, `betway_automation.py` parlay/slip code):
- `/app/backend/x5_rollover_engine.py` — pure selection logic (snapshot load, kickoff filter, confidence sort, subset shrinker, odds-band predicates).
- `/app/backend/x5_rollover_scheduler.py` — `run_x5_day()` and background `_loop()` (planning → placed/skipped state machine, idempotent per cycle+date).
- `/app/backend/x5_rollover_settler.py` — stake rollover on win, cycle end on loss.
- `/app/backend/routes/x5_rollover_routes.py` — `GET/POST /api/x5-rollover/*` (config, status, dry-run, cycle start/stop).
- `/app/frontend/src/pages/X5RolloverPanel.js` mounted on `AutopilotPage.js`.
- `/app/backend/tests/test_x5_rollover_dry.py` (pure + DB dry-run).
- `/app/backend/tests/live_test_x5_rollover_1usd.py` (one-shot authorized live test).

Live-test outcome (2026-10-23 21:16 UTC, user admin@ndakubet.com, $1 stake):
- Dry-run plan: 2 legs (Cruzeiro DC Home-or-Draw @ conf 99.0 + Operario-PR HT BTTS No @ conf 80.9), band [2.0, 3.0].
- Playwright booted, logged into `betway.com/g/en-ca/`, built the slip (78 s wall-time).
- Leg 2 (Operario-PR vs Athletic Club) wasn't listed on the CA region → `require_all_legs=True` correctly aborted. Day doc flipped to `state='skipped'`, `skip_reason='all_attempts_failed'`, `current_stake` preserved at $1.
- No money moved; no partial slip placed. Idempotency, kickoff filter, subset shrink, auto_bet.enabled gating, and `finally` cleanup all behaved per spec.

Collections touched: `x5_rollover_config`, `x5_rollover_cycles`, `x5_rollover_days`.

Next on roadmap:
- (P0) Phase H — automated live cash-out decision logic.
- (P1) Walk-forward backtesting harness.
- (P1) SSE for live fixtures (replace 20 s polling with 1 s updates).
- (P2) Empty corners/cards/referee returns for lower leagues in `historical_data_ingest.py`.
- (P2) OpenWeather API wiring (Layer 11).
- (P2) Layer 18 sub-model expansion (XGBoost, LightGBM, RF, NN, Bayesian).


---

## Iter 248b (2026-10-23) — X5 Rollover team-match fix + combinator + verify_only dry run ✅

Three user-requested changes shipped and verified end-to-end today (no money spent).

**1) Team-name bug fix** (`/app/backend/betway_automation.py`)
- `_normalize_team` was stripping every generic club word (Athletic / Club / FC / SC / …), so inputs like `Athletic Club` or `Petro Luanda` collapsed to `""` and the `_team_in_text` check always returned False.
- Now when the cleaned form is empty we fall back to a word-boundary regex against the un-cleaned lowercase name vs the un-cleaned page text. BOTH teams must still match (no single-word promotion).
- Alias collision for `atletico madrid` matching plain `atletico` fixed in `/app/backend/team_aliases.py`.
- Unit tests `/app/backend/tests/test_team_match.py` — 18/18 green.

**2) Combinator — no 2.00 floor, prefer most legs ≤ 3.00** (`/app/backend/x5_rollover_engine.py::pick_best_combination`)
- The only remaining constraint is combined LIVE decimal odds ≤ 3.00.
- Among valid combos: prefer MORE legs (bounded min=2, max=5), then higher total confidence, then smaller combined price.
- Legs missing live odds are silently excluded.

**3) verify_only dry run** (`/app/backend/tests/x5_verify_only_today.py`)
- Standalone: loads today's `daily_picks_snapshots` (type='x5'), probes Betway with `run_betway_parlay(action='verify_only', require_all_legs=False)` — missing games are dropped, day is NOT skipped.
- Derives per-leg decimal odds from the running cumulative American displayed on the slip, feeds survivors to `pick_best_combination`, and prints the chosen subset + combined price. STOP. PLACES NO BETS.

Live-run outcome (2026-10-23 22:4x UTC, user `401ad45c-786…`, Betway CA):
- 10 picks loaded; 9 dropped by Betway (past kickoff / league not carried / HT subtab unavailable), 1 priced.
- Cruzeiro vs Remo (Double Chance Home or Draw, 23:00 UTC) priced live at **decimal 1.0833** (Am `-1200`).
- Only 1 leg available → combinator correctly reports no viable combo; "day would be SKIPPED".
- `_normalize_team` fix confirmed: Operario-PR vs Athletic Club now reaches the event page (previously impossible); it only failed on the unrelated `1st Half` subtab click issue.
- verify_only exit confirmed: no stake field touched, no Place Bet pressed, no DB write to `x5_rollover_days`.

Files touched:
- `/app/backend/betway_automation.py` (team-match fix)
- `/app/backend/team_aliases.py` (alias collision)
- `/app/backend/x5_rollover_engine.py` (combinator)
- `/app/backend/tests/test_team_match.py` (unit tests)
- `/app/backend/tests/x5_verify_only_today.py` (verify_only dry-run script)

Scope guard honoured: `parlay_engine.py` and the parlay/slip code inside `betway_automation.py` were NOT edited. Single-bet autopilot untouched.

---

## Iter 277 — 2026-10-23 — X5 Rollover server-side autonomy (COMPLETE)

**Problem**: X5 Rollover depended on a user opening Schedule → X5 in a browser to build the daily list and persist the snapshot. Scheduler also only fired once per day with no retry.

**Changes shipped**:
1. `/app/backend/x5_list_builder.py` — server-side port of `buildX5Parlay` (same markets, same product rule). Writes the same `daily_picks_snapshots` doc the Schedule page produces, so the UI still works unchanged.
2. `/app/backend/x5_rollover_scheduler.py` rewritten:
   - Hooks the server-side builder; the Playwright run no longer needs a frontend-authored snapshot.
   - `_tick_user()` enforces the daily-run window (`daily_run_time` + `daily_run_timezone`, defaults 09:00 America/Toronto), 15-minute retry interval, and the cutoff = `max(kickoff) − cutoff_before_last_kickoff_min` (default 60).
   - `_DAY_DONE` cache only marks "placed" or "expired" as terminal; `no_picks` / `not_enough_picks` / `odds_rejected` keep retrying.
   - `run_x5_day` "already handled" guard now only short-circuits on `placed/settled/expired` (not on transient `skipped` or `planning`).
3. `/app/backend/routes/x5_rollover_routes.py` already carried `daily_run_time`, `daily_run_timezone`, `retry_interval_min`, `cutoff_before_last_kickoff_min` on `X5ConfigIn` (iter 276).
4. `/app/backend/tests/x5_verify_only.py` — verbose dry run: builds/loads server-side snapshot, classifies every leg as `already_kicked_off | inside_lead_time | league_not_on_betway | name_not_found | priced`, probes Betway via `verify_only`, derives per-leg live decimals from the running slip, feeds survivors to `pick_best_combination`, prints a table + chosen combination + combined price. **No bets placed.**

**Verification**: Executed `python3 tests/x5_verify_only.py --date 2026-10-24 --user-id 24d159c5-23f0-4b77-bab6-e960d5074959`.
- 23-pick snapshot loaded for 2026-10-24.
- 18 priced, 5 `name_not_found` (3 Argentine Primera B Nacional leagues not carried on Betway CA; 1 Scottish SPFL League One; 1 MLS HT sub-tab timing).
- Chosen combo: 5 legs @ **combined 1.9259** (Lazio-Parma DC, Atletico-Depor DC, Samsunspor-Amed DC, Arsenal-Everton DC, Dortmund-Frankfurt DC) — total confidence 496.0. No bet placed, script stopped as requested.

Scope guard honoured: `parlay_engine.py`, Schedule page UI, slip construction in `betway_automation.py`, and single-bet autopilot were NOT edited.

---

## Iter 278 — Feb 2026 — V3 redesign full teardown (Markets + Compete remainder) — COMPLETE

**Scope** (per user: "Full teardown. No screenshots — you'll check in preview yourself."):
Applied the V3 Quiet Precision design system (via `/app/frontend/src/components/v3.js` primitives — `V3Page`, `V3Container`, `V3Hero`, hairline borders, Geist/monospace accents, indigo active states) to the 7 remaining pages:

- Markets: `HalftimePage.js`, `AsianHandicapPage.js`, `GoalTimingPage.js`
- Compete: `WorldCupPage.js`, `TournamentHubPage.js`, `MyTeamsPage.js`, `SearchPage.js`

`data-testid` attributes preserved on all interactive elements for Playwright compatibility. No backend or routing changes. User verifies visuals in preview; no screenshot/testing-agent run (per explicit instruction).

**Open items (unchanged)**:
- P1 Schedule timezone (America/Toronto vs UTC) — on hold pending user architectural decision (client-shift vs DB-key migration).
- P2 Empty corners/cards/referee returns from API-Sports for lower leagues — not started.

**Next up**:
- P0 Phase H: live monitoring + auto cash-out logic.
- P1 SSE for live fixtures (replace 20s polling).
- P1 Walk-forward backtesting harness.


## 2026-11-12 — Ticket 303120: Daily Autopilot Betway refresh cross-loop DB fix
- Scheduled refresh runs in its own threading.Thread with a fresh asyncio loop; Motor was bound to the main FastAPI loop so direct awaits were silently failing.
- Added `_db_call(coro)` + `_schedule_db_write` + `_drain_pending_db_writes` in betway_availability.py to route whitelist reads and last-seen writes to Motor's loop via `run_coroutine_threadsafe` + `asyncio.wrap_future`.
- `_refresh_thread_body` now runs refresh_once, drains all pending DB writes, then invalidates the supported-leagues cache in that order.
- All three sources (Calendar, /all, per-league/fixture) use the new handoff.  Removed the sync-pymongo fallback (dead code after routing).
- /all DOM fallback now normalises league names (strips "Betting" suffix, fixture counts in parens, hyphens to spaces, title-cases country slugs) before whitelist lookup.
- Confirmed aliases are now recorded against existing whitelist rows (not just new auto-grown leagues) via a batched `add_league` write.
- Added tests/test_availability_refresh_loop_303120.py (8 tests): cross-loop handoff, drain-before-exit, slugified name match, alias persist, auto-grow, cache invalidation, exit order.


## 2026-11-12 — Ticket 303340: Betway login failure in Daily Autopilot
- Stale saved sessions now trigger a full browser teardown + fresh relaunch (no storage_state) before the fresh login attempt — previously the contaminated cookies/localStorage carried over and tripped Betway's anti-session-reuse 403.
- `_safe_click` iterates visible matches when a selector resolves to multiple elements (fixes hidden mobile + visible desktop login buttons matching the same selector).
- After a failed submit, a CAPTCHA iframe check runs BEFORE the fallback — regressed users no longer see a misleading 'regional redirect' message when the real cause is a Cloudflare / hCaptcha challenge.
- Diagnostic success + failure messages now explicitly state they check the login FORM only — NOT sessions, credentials, CAPTCHA, or bet placement.
- Added tests/test_login_failure_303340.py (8 tests) covering all four paths; all 26 Betway-session + session-integration + new regression tests pass.



## 2026-11-12 (evening) — Speed instrumentation + intl menu-nav fallback (PARTIAL VERIFY)
- `betway_automation.py`: added `_timings` dict recording `connect_ms`, `session_check_ms`, `stake_ms`, `odds_read_ms`, `place_ms`, `total_ms`, and per-leg `league_page_ms`, `match_page_ms`, `country_menu_ms`, `hub_scroll_ms`, `click_ms`, `slip_settle_ms`, `leg_total_ms`. Dumped in logs and surfaced via result["timings"].
- `tests/probe_verify_today.py`: prints a formatted TIMINGS table.
- Wait cuts applied: `_wait_slip_settle` 0.8s → 0.25s; calendar reload + 32-scroll sweep skipped when `cached_event_loaded`; `betway_availability.py` refresh paused while `is_placement_in_progress()` is true.
- **Issue 4 partial fix** (`_navigate_via_intl_menu` → `_navigate_via_country_menu`): when the intl menu nav returns `league_not_found`/`country_not_found` for a `World`/confederation country, no longer hard-skips the leg — now falls through to the existing search-box + hub-browse path so team-name search can still resolve the fixture; records `result["intl_menu_fallback"]`.
- **Probe result (2026-11-12 21:03 UTC)**: Today's auto-slip (Albania-Finland, San Marino-Belarus, Montenegro-Latvia, all tagged UEFA Nations League, kickoff 19:45 UTC) could not be verified because kickoff was ~1h18m BEFORE the probe. Betway's pre-match calendar no longer lists the fixtures, so they fall back to `candidate_games` dump (CONCACAF Nations League matches 22:00+ UTC visible, no European qualifiers / Nations League listed).
- Diagnostic finding: Betway's `/sports/cat/soccer/all` hub exposes ~19 Popular-League links; UEFA Nations League URL `/grp/soccer/europe/nations-league` returns HTTP 200 but body_len=1354 with zero events (off-season / no upcoming listings).
- **60s target not yet measured** — needs a pre-kickoff auto-slip. Current measured timings on this (failed) run: connect 3.3s, session_check 4.4s, country_menu 16-26s per leg, hub_scroll 15-35s per leg, total 215s (all time spent in fallbacks because no leg could be placed).

**Open on this task**:
- Rerun the verify-only probe when the next auto-slip is produced while matches are still pre-kickoff.
- OR run a synthetic 3-leg from confirmed-on-Betway top-5 league matches (e.g., next evening EPL / La Liga / Ligue 1 / Serie A fixtures) to produce a real 60s-target measurement.

---

## Target Payout Builder — Phase 0 Spec (locked 2026-11-20)

### Feature
User enters a target payout and stake; the app returns up to 3 ranked pre-match parlays whose combined odds hit the target, filtered + scored by user-supplied constraints, then drops the chosen slip into the existing BetSlip for review + placement.

### Inputs (user, "full control")
- `stake` (float, required, >0)
- `target_payout` (float, required, > stake)
- `max_legs` (int, default 8, hard cap = platform ceiling, currently 15)
- `min_confidence` (float 0-1, default 0.55)
- `date_window` (enum: `today` | `tomorrow` | `next_7_days`, default `today`)
- `league_whitelist` (list[str], optional)
- `league_blacklist` (list[str], optional)
- `market_whitelist` (list[str], optional — e.g. `["Match Result","Over/Under 2.5","BTTS"]`)
- `exclude_live` (bool, hardcoded True for v1 — pre-match only)

### Objective function (locked: "Safest slip that hits target")
Primary: maximise mean confidence of kept legs.
Secondary: minimise `abs(combined_odds * stake - target_payout)` once the target is met.
Tertiary: minimise leg count.
Hard constraints:
- `combined_odds * stake >= target_payout`
- `len(legs) <= max_legs`
- every leg has `confidence >= min_confidence`
- every leg is combinable per `betway_slip_plan.build_slip_plan`
- every leg passes `betway_eligibility.preflight_selections`
- HT legs excluded for leagues flagged by the iter-315 HT memo
- no two legs on the same fixture unless `build_slip_plan` accepts the combination
- pre-match only (kickoff > now + buffer)

### Output (locked: "Top 3 alternatives")
```
POST /api/target-payout/build → {
  build_id: str,
  requested: {...echo of inputs...},
  alternatives: [            # up to 3, ranked by objective
    {
      rank: 1,
      legs: [{fixture_id, home, away, league, country, kickoff_at,
              market_type, pick, odds, confidence}, ...],
      combined_odds: float,
      projected_payout: float,
      mean_confidence: float,
      leg_count: int,
      skipped_candidates: [{reason, fixture, market_label}, ...],
    }, ...
  ],
  candidate_pool_size: int,
  built_at: iso8601,
}
```

### Persistence (locked: "Save every build")
New Mongo collection `target_payout_builds`:
```
{
  id: uuid,
  user_id: str,
  requested: {...},       # exact input echo
  alternatives: [...],     # as returned
  chosen_rank: int|null,  # updated when user sends one to BetSlip
  bet_id: str|null,       # populated once /api/betway/parlay returns
  created_at, updated_at,
}
```

### Reused infrastructure (no rebuilds)
- `betway_slip_plan.build_slip_plan` — authoritative combinability gate
- `betway_eligibility.preflight_selections` (iter 315) — availability gate
- `POST /api/betway/parlay` (iter 315) — placement; already supports `allow_shorter_slip`, `min_legs`, `preview`/`verify_only`, `place`
- `BetSlipContext` — slip state (needs a tiny `bulkAddLegs` helper in Phase 3)
- `BetSlipDrawer` — review + submit UI (unchanged beyond a "Built from Target Payout" badge in Phase 3)
- Gold/Quantum prediction endpoints — source of candidate legs (read-only)

### Modified files (planned, additive only)
- `frontend/src/context/BetSlipContext.js` — add `bulkAddLegs(legs)` (Phase 3)
- `frontend/src/components/BetSlipDrawer.js` — "Built from Target Payout" badge (Phase 3)
- `frontend/src/App.js` — new route `/target-payout` (Phase 3)

### New files (planned)
- `backend/routes/target_payout_routes.py` — endpoints
- `backend/target_payout_builder.py` — search algorithm
- `backend/target_payout_candidates.py` — candidate-pool assembly
- `backend/tests/test_target_payout_*.py` — TDD per phase
- `frontend/src/pages/TargetPayoutPage.js`
- `frontend/src/api/targetPayout.js`

### Frozen files (not touched)
`betway_automation.py`, `betway_slip_plan.py`, `betway_eligibility.py`, `betway_stuck_janitor.py`, Playwright worker, `/api/betway/parlay` handler.

### Phased rollout
- Phase 0 — Spec (this doc). ✅ 2026-11-20
- Phase 1 — `GET /api/target-payout/candidates` + tests. No UI. Zero placement impact.
- Phase 2 — `POST /api/target-payout/build` + tests. Greedy + beam search.
- Phase 3 — `TargetPayoutPage` + `bulkAddLegs` + route. Hands off to existing BetSlip.
- Phase 4 — Preview / Place use existing `/api/betway/parlay` (no backend change).
- Phase 5 — Saved-builds history page.

### Risks (tracked)
1. Odds drift between build and placement — pre-flight re-check at submit.
2. Combinatorial blow-up — greedy seed + beam width ≤ 50.
3. HT memo cold-start — first run has empty memo; lean on `verdict_state` from `check_many`.
4. Prediction freshness — exclude fixtures with `status in finished/live` via existing P2 filter (also fixes the pending Issue 2 side effect).
5. Autopilot racing the user — existing `placement_lock` already serialises; no code change.

### Open items deferred to later phases
- Pacing / cooldown between auto-builds (Phase 5)
- Templates / saved filter presets (Phase 5)
- Confidence model tuning (out of scope — predictions team)


────────────────────────────────────────────────────────────
## 2026-11-27 — Autopilot Learning: outcome persistence fix

### Problem
`autopilot_learning._extract_settled_legs` reads `leg.outcome` /
`leg.tracker` from `auto_parlay_slips`, but `parlay_tracker.enrich_slip`
only computes the tracker for display — it never persisted it back
onto the leg. Result: aggregator always saw 0 settled legs, UI
"Rebuild now" returned `settled_legs_scanned: 0`.

### Fix
1. **`backend/autopilot_leg_settler.py` (new)** — reuses
   `parlay_tracker.enrich_leg` to compute hit/miss/void per leg,
   then writes `outcome` + `tracker` + `settled_at` back onto every
   placed Autopilot slip via Mongo positional updates. Idempotent
   (skips legs that already have an outcome). Promotes slip to
   `state=settled` once every leg is terminal.
2. **`autopilot_learning.rebuild_stats`** now runs the settler
   first (behind `persist_outcomes=True`), then aggregates.
3. **Scope rules enforced** — `_extract_settled_legs` only reads
   slips with `placed_at != null` and `state in {placed, settled,
   won, lost, pushed, void, cashed_out}`, and `normalize_leg` /
   the settler both skip any leg carrying `failure_reason`.
4. **`normalize_leg`** now reads `confidence` OR
   `quantum_confidence` (Autopilot legs only ever carry the
   quantum field) so no leg bucket ends up "unknown".
5. **Startup one-shot** — `cron_jobs.py` schedules
   `autopilot-learning@startup` which runs the 30m rebuild 15s
   after boot. Confirmed in prod-preview logs: scanned 12 slips,
   newly-settled 9 legs on first pass, 0 on the second (idempotent).
6. **Overview marker** — `rebuild_stats` now writes
   `last_rebuild_at` + `last_rebuild_30d_settled_legs` onto
   `autopilot_learning_settings`; `get_overview` surfaces them,
   and the UI header shows **"N settled legs · last rebuild X ago"**
   under the Enabled toggle.
7. **Tests** — 4 new integration tests in
   `tests/test_autopilot_learning.py` use `mongomock_motor` to
   seed real-shape placed slips + matches + prediction_results,
   then assert the settler persists outcomes, the aggregator
   counts them, the overview exposes the marker, and a leg with
   `failure_reason` never gains an outcome. **26/26 passing.**

### Boundaries respected
- `calibration.py` untouched.
- `betway_supported_leagues` / `daily_leg_blacklist` untouched.
- `parlay_tracker.enrich_slip` still runs for the display path —
  the settler is additive, not a replacement.

### Live preview verification
- `POST /api/autopilot/learning/rebuild` → `settled_legs_scanned: 9`,
  `settler: {slips_scanned: 12, legs_newly_settled: 9,
  slips_newly_settled: 3}`.
- `GET /api/autopilot/learning/overview` → `settled_legs_30d: 9`,
  `last_rebuild_at: 2026-11-27T05:25:45.175066+00:00`.


────────────────────────────────────────────────────────────
## 2026-11-27 — Target Payout: odds-merge fix (country-scoped vs legacy)

### Problem
`POST /api/betway/availability/odds` returned
`{home:null, draw:null, away:null, href:""}` for every leg when
`country` was set (e.g. Nottingham Forest vs Chelsea, Werder
Bremen vs Borussia Mönchengladbach). Without country it returned
real odds. Target Payout therefore flagged every leg as
`fixture_not_on_betway_calendar` and blocked "Add to BetSlip".

### Root cause
`_resolve_cards_once` + `_lookup_scoped_cards` returned ONLY the
country-scoped identity bucket `v1::d::<country>::<league>`.
Those cards come from `calendar_v2` and carry null 1X2 decimals +
empty href. The legacy `_normalize_team(league)` bucket (which
carries the real odds parsed from the main soccer page) was
never consulted when `country` was supplied.

### Fix (`backend/betway_availability.py`)
1. **`_resolve_cards_once`** — when a country-scoped bucket resolves
   AND a country is supplied, the function now also pulls the
   legacy bucket for the same league and calls
   `_merge_cards_prefer_odds` to combine the two card lists.
2. **`_merge_cards_prefer_odds` (new)** — dedupes by
   `(normalized home, normalized away)`. When both buckets carry
   the same fixture: keeps the card with odds + href; preserves
   kickoff / country metadata from the country-scoped copy so
   identity protection wins ties. Partial-overlay path pastes
   missing fields into the kept card.
3. **`get_match_odds`** — always returns `matched: true` + a
   `kickoff` field when a fixture scored a match in the cache,
   even when odds haven't been parsed yet. If the best-scoring
   card has null odds, overlays odds + href from the legacy
   bucket for the same fixture.

### Fix (`frontend/src/pages/TargetPayoutPage.js`)
1. Treat any `matched: true` row OR any row carrying odds/href as
   "on calendar" (no longer requires non-null odds).
2. Introduce `odds_unavailable` as a distinct reason — the fixture
   IS on the Betway calendar but odds aren't parsed yet. Shown in
   a separate amber warning list instead of the red hard-miss list.
3. `canAdd` / `sendToBetSlip` / `sendAndRevealPhase6` now only
   treat `fixture_not_on_betway_calendar` entries as blocking.
   Betway re-validates odds at placement time anyway.
4. New data-testids: `validation-hard-misses-<strategy>`,
   `validation-soft-misses-<strategy>`.

### Boundaries respected
- Cross-country protection (Nigeria/Premier League vs
  England/Premier League) unchanged: when the explicit country
  doesn't resolve to a scoped bucket, we still return `None`
  (regression-tested).
- No change to `calibration.py` or placement-failure blacklists.

### Tests
- `backend/tests/test_betway_availability_odds_merge.py` (new) —
  6 regression tests covering: odds overlay with country, happy
  path without country, bucket merge semantics, `matched:true`
  with null odds, cross-country protection still blocks,
  `_merge_cards_prefer_odds` direct unit test. **6/6 passing.**
- Full availability + autopilot suite: **70/70 passing.**

### Live preview verification
- `POST /api/betway/availability/odds` with `country=England`
  for Manchester Utd vs Brentford → `{matched: true, home:null,
  draw:null, away:null, href:""}` (previously was null-everything
  and flagged as hard miss).
- `POST ...` with a nonsense team → `null` (real miss, still
  blocks — correct).


────────────────────────────────────────────────────────────
## 2026-11-27 — Target Payout: leg mutation + Betway candidate gate

### Problems
1. Target Payout "Add to BetSlip" blocked the whole slip when ANY leg
   was `fixture_not_on_betway_calendar` — there was no way to drop or
   replace just the bad legs because `StrategyCard` only read `alt`.
2. `target_payout_candidates` happily emitted candidates for leagues
   that aren't on the Betway menu right now — the root reason bad
   legs appeared in the first place.

### Fix (`frontend/src/pages/TargetPayoutPage.js`)
1. `StrategyCard` now owns `removedKeys` + `replacementsByOriginalKey`
   state.  A derived `activeLegs` memo swaps in replacements and
   filters out removed legs; everything downstream (validation,
   `canAdd`, `sendToBetSlip`, `sendAndRevealPhase6`,
   `ReviewPanel.picks`, `ManualPanel.picks`, submission fingerprint)
   runs off that list.
2. `ValidationPanel` now renders each hard-miss row with:
   * **Remove** button — moves the leg's stable key into `removedKeys`.
   * **Replace** button — swaps in the highest-confidence candidate
     from `result.candidate_pool` whose fixture isn't already on the
     slip; prefers same market, falls back to next best.  Hidden when
     no spares exist.
   * **Continue with N mapped legs** — bulk-removes every hard-miss
     leg.  Hidden if the resulting slip would fall below 2 legs.
3. Mutated cards show new combined odds / payout / net profit with
   the originals struck through, and an amber **below-target
   warning** when the new payout drops below the user's target
   (stake unchanged).
4. New rules enforced in both `sendToBetSlip` and
   `sendAndRevealPhase6`: if `activeLegs.length < 2`, we reject the
   add and surface a **Rebuild** CTA in the action row.
5. Submission fingerprint is already computed from `picks` (now
   derived from `activeLegs`) so idempotency shifts with mutations.
6. Leg key: `${fixture_id}||${market_type}||${prediction}`.

### Fix (`backend/target_payout_candidates.py`)
- `assemble_candidate_pool` consults
  `betway_league_last_seen.recently_seen_keys(db)` and drops every
  candidate whose `(country_norm, league_norm)` pair isn't in the
  live set.  Dropped count surfaced as
  `filtered_out["not_on_betway_calendar"]`.
- **Fail-open**: empty ledger / import failure → gate skipped so an
  availability outage doesn't wipe the pool.

### API (`routes/target_payout_routes.py`)
- Build response now returns `candidate_pool: [...]` (top 100,
  compact shape with `prediction_key`) so the frontend can offer
  "Replace with next best pick" without a second round-trip.

### Boundaries respected
- `/api/betway/parlay` unchanged.
- `BetSlipDrawer.js` unchanged — the drawer still consumes picks via
  `bulkAddPicks`.
- `betway_automation.py` unchanged.
- `calibration.py` unchanged.

### Tests
- `tests/test_target_payout_betway_gate.py` (new) — 3 tests covering:
  (1) Nigerian NPFL dropped when not in last-seen; English + Spanish
  leagues pass through; `filtered_out["not_on_betway_calendar"] == 1`.
  (2) Empty ledger → fail-open, every candidate passes.
  (3) Country-norm handles casing / whitespace aliases.
- **95/95 target-payout + odds-merge + autopilot-learning** suites
  pass; **133/133** across the broader regression set.

### Data-testids added
`leg-count-${strategy}`, `below-target-warning-${strategy}`,
`validation-hard-row-${strategy}-${i}`, `replace-leg-${strategy}-${i}`,
`remove-leg-${strategy}-${i}`, `continue-with-mapped-${strategy}`,
`too-few-legs-rebuild-${strategy}`, `all-legs-removed-${strategy}`,
`leg-${strategy}-${i}`, `leg-${strategy}-${i}-remove`.


────────────────────────────────────────────────────────────
## 2026-12-01 — Autopilot Learning: miss_analyzer plumbing fix

### Problem
`autopilot_learning.tag_recent_missed_legs` fed `analyze_miss` a
`pick_shim` keyed on `fixture_id` + `kickoff_iso`, but Autopilot
slip legs never carry those fields — they have `match_id`
(`matches.id`), `kickoff_utc`, and `quantum_confidence`.  Result:
every lost leg returned `None`, no `miss_reason` ever landed,
"Recent miss reasons" always empty, and the same legs were
re-analysed every 30 min forever.

### Fix (`backend/autopilot_learning.py`)
1. **`_resolve_fixture_id(db, leg)`** — new helper.  If the leg
   already has `fixture_id`, use it; otherwise look up
   `db.matches.find_one({"id": leg["match_id"]})` and return its
   `fixture_id`.
2. **`tag_recent_missed_legs`** rewritten:
   * `pick_shim.fixture_id` ← resolved via `_resolve_fixture_id`.
   * `pick_shim.kickoff`    ← `kickoff_utc || kickoff_iso || kickoff`.
   * `pick_shim.confidence` ← `confidence || quantum_confidence`.
3. **Slip filter** — only scans slips with `placed_at != null` and
   `state ∈ {placed, settled, won, lost, pushed, void,
   cashed_out}`.  Legs with a `failure_reason` are skipped (never
   carried a real stake).
4. **60-second timeout** — each `analyze_miss` call is wrapped in
   `asyncio.wait_for(..., 60.0)` so one slow fixture can't block
   the whole cycle.  Timeouts counted as `fixture_not_found` so the
   leg isn't retried next cycle.
5. **Permanent "fixture_not_found" stamp** — when `analyze_miss`
   returns `None` (or a crash/timeout envelope with no verdict), the
   leg is stamped `miss_reason = "fixture_not_found"` +
   `miss_reason_at = now` so the next rebuild skips it.
6. **Return envelope** now includes
   `processed / tagged / fixture_not_found / timeouts`.

### Fix (`run_30m_rebuild`)
- Now calls `tag_recent_missed_legs(limit=50)` at the end of every
  30-min pass (previously only the nightly job ran it).  The
  "Rebuild now" admin endpoint hits the same path, so pressing the
  button always re-runs tagging.
- `RAPIDAPI_KEY` is read from env and passed through for the
  league-backfill path inside `analyze_miss`.

### Fix (`get_overview`)
- New `progress` block:
  `{target_legs: 20, largest_pair: {...}, largest_league: {...},
     largest_market: {...}}`.
- Each `largest_*` row is the row with the most settled legs per
  dimension (biggest sample we've accumulated).  Powers the
  empty-state progress copy in the UI.

### Fix (`frontend/src/pages/AutopilotPage.js`)
- `StatsTable` now accepts `emptyProgress` — rendered under the
  "Not enough data yet" line when the table is empty.
- Each of the four stat tables wires the appropriate progress
  string (`largest: EPL · England — 14/20 legs`,
  `largest pair: 9/20 legs`).
- Auto-excluded-pairs empty state picks up the same progress hint.

### Boundaries respected
- `calibration.py` untouched.
- Placement-failure blacklists untouched.
- No change to the public `analyze_miss` API — only the
  `pick_shim` we feed it.

### Tests
5 new in `tests/test_autopilot_learning.py`:
- `test_tag_recent_missed_legs_resolves_fixture_id_from_match_id`
- `test_tag_recent_missed_legs_persists_fixture_not_found`
- `test_tag_recent_missed_legs_skips_unplaced_and_failed_legs`
- `test_tag_recent_missed_legs_respects_timeout`
- `test_overview_exposes_sample_progress`

**31/31 learning tests pass; 138/138 across target-payout + odds-merge + autopilot regression.**

### Live preview verification
- `POST /api/autopilot/learning/rebuild` → now returns a
  `miss_tagging` block alongside `settler` + aggregator.
- `GET /api/autopilot/learning/overview` → exposes
  `progress.largest_pair = {legs: 9, target_legs: 20}` for UCL /
  Over/Under 1.5 — proves the empty-state copy will render.


────────────────────────────────────────────────────────────
## 2026-12-01 — Autopilot manual market checklist

### Problem
`AutopilotConfig.allowed_markets` filtered at the CANONICAL level
(`FT_OU_GOALS`), so "Over/Under 1.5", "Over/Under 2.5" and
"Over/Under 3.5" shared a single toggle — users couldn't disable
just OU 1.5. Also the config schema silently dropped
`include_live_fixtures`, `live_min_minute`, `live_max_minute`,
`parlay_target_odds`, and `parlay_max_odds` on save because the
Pydantic model never declared them.

### Backend (`autopilot_engine.py`)
- New `AUTOPILOT_MARKET_OPTIONS` catalogue built from
  `PROVIDER_MARKET_MAP`. One entry per canonical label — aliases
  collapse: "1X2" → "1X2 Match Result", "BTTS" → "Both Teams to
  Score (BTTS)", "HT O/U 0.5" → "HT Over/Under 0.5". Groups:
  `full_time`, `goals`, `half_time`.
- New `AUTOPILOT_MARKET_LABELS` set for route-side validation.
- `AutopilotConfig.disabled_market_labels: List[str] = []` added
  to the dataclass + `from_dict`/`to_dict`.
- `rank_candidates`: label filter runs AFTER `allowed_markets` so
  it can only narrow, never widen. Learning `adjust_candidate_score`
  path untouched. Rejections emit a debug log line tagged
  `market_disabled_by_user`.

### Backend (`routes/autopilot_routes.py`)
- `AutopilotConfigIn` now declares the missing fields:
  `disabled_market_labels`, `include_live_fixtures`,
  `live_min_minute`, `live_max_minute`, `parlay_target_odds`,
  `parlay_max_odds`. All optional, all validated.
- `POST /autopilot/config` now:
  * Rejects unknown market labels (400 with helpful list).
  * Rejects "every label disabled" (400).
  * Calls `_sync_autobet_allowed_markets` to UNION any enabled
    canonical keys into `auto_bet_config.allowed_markets` so
    `evaluate_risk_gates` + `parlay_engine` don't reject them.
    **Never removes keys** (power users with a wider list keep it).
- New `GET /autopilot/market-options` returns the catalogue +
  per-user enabled state.
- `GET /autopilot/candidates` already uses `_load_config` →
  `rank_candidates`, so it honours the new filter automatically.

### Frontend (`frontend/src/pages/AutopilotPage.js`)
- New `MarketsCard` on the Daily tab, right below the
  Configuration card. One checkbox per label grouped Full-time /
  Goals lines / Half-time. "Select all" and "Select none" buttons.
- Save button refuses to persist when every market is disabled
  (frontend fast-fail + backend hard-fail).
- Wires through the existing Save button — no new persistence code.
- Note under the header: "Learning may still auto-exclude some
  (league / market) pairs on top."
- Loads `/autopilot/market-options` in `load()` alongside config.

### Boundaries respected
- `calibration.py` untouched.
- `betway_supported_leagues` / `daily_leg_blacklist` untouched.
- `autopilot_learning.py` untouched.
- `auto_bet_config.allowed_markets` only ever UNIONED, never cleared.

### Tests
`tests/test_autopilot_market_checklist.py` — 8 new:
- catalogue shape (aliases collapse correctly)
- group wiring
- canonical key consistency with PROVIDER_MARKET_MAP
- `AutopilotConfig` round-trip
- **regression guard**: empty `disabled_market_labels` == today's behaviour
- **key assertion**: disabling OU 1.5 keeps OU 2.5 alive
- label filter runs after `allowed_markets` (can only narrow)
- disabling every OU label leaves 1X2 + BTTS alive

**86/86** across autopilot + learning + target-payout + odds-merge suites.

### Live preview verification
- `GET /api/autopilot/market-options` → 9 options across 3 groups.
- `POST /api/autopilot/config` with `{"disabled_market_labels":
  ["Over/Under 1.5"]}` → persisted, `parlay_target_odds` + 
  `include_live_fixtures` also round-trip.
- Invalid label → 400 with the full list.
- All labels disabled → 400 "at least one market must be enabled".

New data-testids: `autopilot-markets-card`, `markets-select-all`,
`markets-select-none`, `markets-group-<group>`,
`market-checkbox-<slugified-label>`,
`market-checkbox-<slug>-input`, `markets-all-disabled-warning`.


────────────────────────────────────────────────────────────
## 2026-12-05 — Betway slip reader: high-digit parlay prices + retry

### Problem
Production ``slip_failure_artifacts`` for 16-18 leg parlays carried:
```
raw_text="@\n+58158"    combined_american=null
raw_text="@\n+92235"    combined_american=null
raw_text="@\n+154357"   combined_american=null
raw_text="17\nBet Slip\nParlay Odds +61457"   (no '@')
```
All three readers in ``betway_automation.py`` capped at ``[+-]\d{2,4}``
and the "Parlay Odds ±N" layout had no '@' anchor, so
``combined_american`` stayed null and the pre-place verifier aborted
with *"cannot verify parlay price: live Betway combined odds
unreadable"* on every high-digit parlay.

### Fix (`backend/betway_automation.py`)
1. **JS collapsed-slip regex (≈L2417)** widened to:
   ```js
   /(?:@|parlay\s*odds)\s*([+\-\u2212\u2013\u2014]?\d{1,3}(?:,\d{3})+
                            |[+\-\u2212\u2013\u2014]?\d{2,7})
     (?=$|\s|[^0-9,])/i
   ```
   Matches `@ +58158`, `@ \u2212142`, `Parlay Odds +61457`,
   `@ +1,234`, and all pre-existing 2-4 digit shapes.
2. **Outer-quote fallback regexes (≈L2749 + L2766)** widened the same
   way (thousands commas + 2-7 digit magnitudes).
3. **Per-leg `_priceFromRaw` (≈L3115)** widened to accept the same
   magnitudes + thousands commas + unicode minus normalisation up
   front.
4. **Python converters** (`_american_to_decimal`,
   `_american_to_decimal_str`, and the verifier-local
   `_american_to_decimal`) all now strip commas + unicode minus
   (`\u2212`/`\u2013`/`\u2014`) before parsing.  `+58158 → 582.58`,
   `+1,234 → 13.34`, `−142 → 1.7042`.
5. **Pre-place retry loop** — when `live_combined` comes back None
   AND `slip_count == planned_leg_count` AND the raw text contains
   `@` or `Parlay Odds`, re-read the slip up to 3× at 750ms
   intervals before giving up.  Keeps the 2% tolerance check and
   logs `diff_pct` on every attempt.
6. **Clear abort message** — when still unreadable, the fail reason
   now includes the first 500 chars of the raw slip text so the
   next operator sees exactly what Betway rendered.

### Boundaries respected
- `calibration.py` untouched.
- `autopilot_learning.py` untouched.
- `COMBINED_ODDS_TOLERANCE_PCT = 2%` unchanged.
- The 17-leg `diff_pct` still logs via the same `pre_place_odds`
  dict.

### Tests
`tests/test_betway_collapsed_slip_combined_parse.py` — 10 new:
- Python converters decode `+58158`, `+154357`, `+1,234`, `−142`,
  `@ +58158`, `Parlay Odds +61457`.
- `_american_to_decimal(str)` tolerates commas + unicode minus.
- Regression guard: `+200` / `-223` / `1.57` / `""` / `None`
  still behave as today.
- Mirrored JS regex matches `@\n+58158`, `@\n+92235`, `@\n+154357`,
  `17\nBet Slip\nParlay Odds +61457`, `3 Pick Parlay\n@\n+169`,
  `@ +1,234`, `@ \u2212142`.
- Regex rejects non-odds text (`+5 Pick Parlay`, `17 Legs`,
  match-clock noise, draft-mode strings without the anchor).
- Case-insensitive match for the `parlay odds` anchor.

**96/96** across betway + autopilot + target-payout regression suites.


────────────────────────────────────────────────────────────
## 2026-12-05 — Slip History page (/account/slip-history)

### What shipped
Unified history view for both Betway slips (`betway_bets`) and
Autopilot parlays (`auto_parlay_slips`) for the logged-in user,
with filter chips, expandable legs, "Load older" paging, and a
"Re-add to Bet Slip" button that funnels legs into the existing
`BetSlipContext.bulkAddPicks` pipeline — identical to how
`TargetPayoutPage` does it. **Never places a bet automatically.**

### Backend
- `GET /api/betway/parlays` extended with `status`, `stage`,
  `before`-cursor, and `limit` (capped at 100).  Still
  user-scoped; still excludes `screenshot_b64`.  `status=failed`
  is an alias that covers failed / error / slip_verify_failed /
  slip_build_failed.
- New `GET /api/betway/parlays/{bet_id}/legs` — returns the
  user's slip legs enriched with `kickoff_utc` + `started` from
  `db.matches` (single `$in` batch so 18-leg slips stay snappy).
  Returns 404 for cross-user access.
- New `GET /api/autopilot/parlay/{slip_id}/legs` — same shape for
  `auto_parlay_slips`. `confidence` falls back to
  `quantum_confidence`. `market_label` falls back to
  `market_type`.

### Frontend
- New page `frontend/src/pages/SlipHistoryPage.js` at
  `/account/slip-history`:
  - **Status chips**: All / Placed / Failed
  - **Source chips**: Both / Bet Slip / Autopilot
  - Rows expand to show every leg with kickoff / market / pick /
    odds + failure_reason / miss_reason when present.
  - **Re-add to Bet Slip** maps every non-started leg to the
    BetSlipContext pick shape (`fixture_id = match_id`,
    `market_type = market_label`, `prediction = pick`, plus
    teams/league/country/odds/confidence/line/kickoff),
    calls `bulkAddPicks` + `setDrawerOpen(true)`, and toasts
    how many were added + how many were skipped (both kickoff-
    gated and duplicate-gated counts).
  - **Load older** uses the last row's `created_at` as `before`
    cursor.
- **Account page** — "Recent parlays" card header now carries a
  **View full history →** link to `/account/slip-history`.
- **Autopilot > History** tab — top-right link with same target.

### Tests
- `tests/test_slip_history_api.py` — 2 new (covers the failed
  16-leg slip scenario):
  * ``test_list_parlays_user_scoped_and_filtered`` — seeds a failed
    16-leg slip for user-A + a placed slip for user-B.  Asserts
    status/stage/before/limit filters, `screenshot_b64` never
    leaks, cross-user 404 on the legs endpoint.
  * ``test_autopilot_parlay_legs_endpoint`` — asserts kickoff +
    started enrichment, confidence ← quantum_confidence fallback,
    cross-user 404.
- **98/98** pass across slip-history + betway slip-reader +
  autopilot checklist + learning + target-payout + odds-merge.

### Boundaries respected
- `calibration.py`, `autopilot_learning.py`, blacklists all
  untouched.
- `/api/betway/parlay` (placement endpoint) unchanged.
- `BetSlipContext.bulkAddPicks` unchanged — the new page simply
  calls the existing signature.

New data-testids: `slip-history-filters`, `status-chip-{val}`,
`source-chip-{val}`, `slip-history-rows`, `slip-history-loading`,
`slip-history-empty`, `slip-row-{source}-{id}`,
`slip-row-expand-{source}-{id}`, `slip-row-readd-{source}-{id}`,
`slip-row-legs-{source}-{id}`, `slip-history-load-older`,
`account-view-slip-history`, `autopilot-history-view-slip-history`.

────────────────────────────────────────────────────────────
2026-12-II · Admin Autopilot Slip Explorer (/admin/autopilot-slips)
────────────────────────────────────────────────────────────

### Why
Support needed a cross-user, read-only view of today's Autopilot
parlays so an admin can answer "why didn't my parlay place?"
without SSH'ing into Mongo.

### Backend — new file `routes/admin_autopilot_slips_routes.py`
Gated by `Depends(build_admin_dep(db))`; non-admins get **403**.

* **`GET /api/admin/autopilot/slips`** (max limit 200).  Filters:
  `date` (UTC YYYY-MM-DD, defaults to today), `user` (email
  substring OR exact user_id), `state` (with `placed` / `failed`
  / `needs_review` buckets), `stage`, `min_legs`, `cursor` (the
  previous page's last `created_at`).  Joins `auto_parlay_slips`
  to `users` for email/name in a single `$in`.  Returns per-state
  AND per-user summary counts via a Mongo aggregation.  Excludes
  `screenshot_b64`, `timeline`, `attempts`, and
  `slip_failure_artifacts` from the list payload.
* **`GET /api/admin/autopilot/slips/{slip_id}`** — full slip with
  legs enriched by `kickoff_utc` + `started` from `db.matches`,
  owner user joined, full timeline and skipped_selections
  surfaced for ops drilldown.  Read-only.

### Frontend — new page `pages/AdminAutopilotSlipsPage.js`
Linked from `/account` admin panel ("Autopilot Slips") and
registered at `/admin/autopilot-slips`.  Non-admins bounce to
`/` via `is_admin` guard.

* UTC date picker (defaults to today).
* User search (email substring or user_id).
* State dropdown (All / Placed / Failed / Needs review /
  Draft / Queued / Placing / Validated / Rejected).
* Stage free-text filter + min_legs.
* Summary tiles: Total / Placed / Failed / Needs review.
* "By user" chips row surfaces per-user totals with placed /
  failed / needs-review breakdowns, each clickable to re-filter.
* Card list of slips with stage, state badge, time, leg count,
  stake, combined odds, trigger, placed_bet_id, failure
  message, and expand-to-leg drill-down fetched on demand.
* Timeline + Skipped candidates sections inside each
  expanded row for support diagnostics.
* "Load older" pagination using `next_cursor`.
* Read-only — never places, reruns, or mutates a slip.

### Mount
`server.py` includes `build_admin_autopilot_slips_router(db)` in
the same try/except pattern as admin_users_routes; a failed
import is logged but doesn't block app startup.

### Tests — `backend/tests/test_admin_autopilot_slips.py`
* `test_non_admin_receives_403` — non-admin dep → HTTP 403;
  admin dep passes.
* `test_admin_sees_slips_from_two_users` — seeds Alice (3 slips,
  one being the 16-leg failure) + Bob (1 slip) + a yesterday
  slip that MUST be excluded.  Asserts total/placed/failed
  summary counts, both users visible in `by_user`, email join
  on every row, no `screenshot_b64` leak, filter-by-user
  substring works, `state=failed` returns only the 16-leg row,
  `min_legs=10` filters correctly, detail endpoint returns 16
  enriched legs + joined owner + no `screenshot_b64`, `start`
  flag false for future kickoffs, unknown slip_id → 404.

### Live preview verification (admin token on preview host)
* `GET /api/admin/autopilot/slips` with non-admin JWT → **403**
* `GET /api/admin/autopilot/slips?limit=2` with admin JWT → **200**,
  returns `{date,slips,summary,next_cursor}`, no screenshot_b64.
* `GET /api/admin/autopilot/slips/nope-does-not-exist` → **404**
* `GET /api/admin/autopilot/slips?date=not-a-date` → **400** with
  explicit "bad date" detail.

### Boundaries respected
* `calibration.py`, `autopilot_learning.py`, blacklists untouched.
* `auto_bet_engine.py` + `autopilot_engine.py` untouched.
* Existing `/api/autopilot/*` user routes unchanged — this is a
  new siblings namespace under `/api/admin/autopilot/*`.
* Page is strictly READ-ONLY (GET only); no rerun button, no
  state mutation, no delete.

New data-testids: `admin-autopilot-slips-page`,
`admin-ap-slips-refresh`, `admin-ap-slips-stat-{total|placed|
failed|needs-review}`, `admin-ap-slips-{date|user|state|
stage|min-legs}`, `admin-ap-slips-by-user`,
`admin-ap-slips-by-user-{user_id}`, `admin-ap-slips-list`,
`admin-ap-slips-row-{slip_id}` (+ `-email`, `-msg`, `-toggle`),
`admin-ap-slips-legs-{slip_id}`,
`admin-ap-slips-leg-{slip_id}-{idx}`, `admin-ap-slips-empty`,
`admin-ap-slips-load-older`.

────────────────────────────────────────────────────────────
2026-12-III · Autopilot HT markets fix + side-aware checklist
────────────────────────────────────────────────────────────

### Problem
`rank_candidates` filtered candidates by `config.allowed_markets`.
`DEFAULT_ALLOWED_MARKETS` only had FT keys, and the checklist
only saved `disabled_market_labels` — so HT BTTS + HT O/U 0.5
candidates were silently dropped at the canonical-key gate no
matter what the user ticked.  Over and Under (and Yes / No) also
shared a single toggle, so a user couldn't disable only the
unprofitable side of a market.

### Backend
* **`autopilot_engine.py`**
  * New `_SIDE_SPLIT_MARKETS` — OU 2.5, BTTS, HT BTTS, HT O/U 0.5
    each contribute two per-side labels (e.g. "HT BTTS Yes",
    "HT BTTS No", "Over 2.5 Goals", "Under 2.5 Goals").  Non-split
    markets keep their single label.
  * `AUTOPILOT_MARKET_OPTIONS` entries now carry `canonical_side`;
    `side_label_for(market_type, canonical_side)` resolves the UI
    label used for filter checks.
  * `DEFAULT_DISABLED_MARKET_LABELS = ["HT BTTS Yes", "HT Under 0.5"]`.
  * `DEFAULT_ALLOWED_MARKETS` now includes `HT_BTTS` + `HT_OU_GOALS`.
  * `recompute_allowed_markets(disabled_labels)` derives the
    canonical allow-list from the labels list — a canonical key is
    included unless EVERY label mapping to it is disabled.
  * `rank_candidates` now takes `history_stats: Dict[(market_type,
    side), {hit_rate_pct, sample_size}]`:
    * label filter uses `side_label_for` so OU 2.5 Over and Under
      toggle independently,
    * edge_bonus only applied when odds came from the provider
      (estimated odds → no bonus),
    * score blends `base * (1-w) + hit_rate * w` with `w = min(1,
      n/50) * 0.30`,
    * `evaluation_record` fills `historical_hit_rate_pct` +
      `historical_sample_size`.
* **`auto_bet_engine.py`** — `DEFAULT_ALLOWED_MARKETS` now
  includes HT keys so fresh auto-bet configs don't reject them.
* **`calibration.py`** — `_DIRECTION_AWARE_MARKETS` now covers
  OU 1.5 / 2.5 / 3.5 and HT O/U variants; `calibration_key`
  splits Over / Under the same way it splits Yes / No.
* **`routes/autopilot_routes.py`**
  * `_load_history_stats(db)` — 10-min-cached aggregation over
    `prediction_results.results[]` grouped by `(market_type,
    direction)`.  Fed into `rank_candidates` from both the live
    tick AND the preview endpoint so they can never diverge.
  * `/autopilot/config` POST now derives `allowed_markets` from
    `disabled_market_labels` on every save and returns 400 if the
    result is empty.
  * `_sync_autobet_allowed_markets` simplified — it unions the
    freshly-derived `allowed_markets` into `auto_bet_config` (adds
    only, never removes).
* **`server.py`** — new `startup_rebuild_autopilot_allowed_markets`
  background task patches every existing `autopilot_config` row:
    * expands legacy labels ("HT BTTS" → "HT BTTS Yes" + "HT BTTS No",
      "Over/Under 2.5" → "Over 2.5 Goals" + "Under 2.5 Goals",
      "Both Teams to Score (BTTS)" → "BTTS Yes" + "BTTS No",
      "HT Over/Under 0.5" → "HT Over 0.5" + "HT Under 0.5"),
    * rebuilds `allowed_markets` from the resulting label set,
    * unions the HT canonical keys into matching
      `auto_bet_config.allowed_markets`.
  Idempotent — a boot with nothing to fix is a no-op.

### Frontend
* **`AutopilotPage.js`**
  * "Next picks preview" table now has a **Hit %** column —
    shows `hit_rate% (n)` from `evaluation_record`, or "—" when
    no history is available.
  * Odds column tags **est** on rows where odds are estimated
    (so it's obvious no edge bonus was applied).
  * MarketsCard description updated to explain per-direction
    toggles for BTTS / OU 2.5 / HT markets.
  * Save-blocked guard unchanged (every-label-disabled still
    rejected by the UI and defence-in-depth by the backend).

### Tests
* **`test_autopilot_market_checklist.py`** (rewritten):
  13 cases — catalogue shape, groupings, `side_label_for`
  resolution, fresh-default OFF list, round-trip, recompute,
  OU 1.5 vs OU 2.5 orthogonality, side-level toggling,
  estimated-odds no-bonus guard, history-stats score blend.
* **`test_autopilot_ht_market_fix.py`** (new, 3 cases):
  * `test_rank_candidates_surfaces_ht_btts_no_and_ht_over_05_with_defaults`
    — the spec fix at its purest: with fresh defaults, HT BTTS No
    and HT Over 0.5 appear in the ranker's output.
  * `test_config_save_derives_allowed_markets_and_unblocks_ht_picks`
    — end-to-end at the DB layer: a legacy FT-only record resaved
    with the checklist fully ticked now surfaces ALL 4 HT sides.
  * `test_estimated_odds_never_contribute_edge_bonus` — regression.
* **`test_iter237_ht_markets_and_slip_odds.py`** updated:
  HT defaults assertions flipped (now ON by default on both sides);
  legacy "HT_BTTS rejected" validator test rewritten as "HT_BTTS
  removed from allowed_markets → still rejected".

### Live preview verification
```
GET /api/autopilot/market-options
 → 13 labels, 4 side-split (BTTS Yes/No, HT BTTS Yes/No,
   HT Over 0.5, HT Under 0.5, Over/Under 2.5 → Over/Under 2.5 Goals)

GET /api/autopilot/config
 → allowed_markets includes HT_BTTS + HT_OU_GOALS after migration

GET /api/autopilot/candidates?limit=200
 → 406 ranked today; 55 HT BTTS + 55 HT O/U 0.5 picks surface;
   HT sides observed: {('HT BTTS','no'), ('HT O/U 0.5','over')}
   ← exactly the ones the schedule produced today.
```
Boot log: `[startup-autopilot-markets] rebuilt allowed_markets on
4 autopilot_config row(s); unioned into 4 auto_bet_config row(s)`.

### Boundaries kept
`calibration.py` (only _DIRECTION_AWARE_MARKETS + `calibration_key`
split touched — no bucket logic or shrink math changes),
`autopilot_learning.py`, blacklists, bet placement code all
untouched.  `/api/betway/parlay` (placement) unchanged.

────────────────────────────────────────────────────────────
2026-12-IV · Betway Cloudflare Turnstile + MongoDB session store
────────────────────────────────────────────────────────────

### Problem
Betway added a Cloudflare Turnstile widget to the login modal.
The submit button stays `disabled` until Turnstile issues a
`cf-turnstile-response` token, but:
  * `SELECTORS["captcha_iframe"]` didn't match the Turnstile
    rail, so the pre-submit CAPTCHA probe never fired.
  * The Enter-key submit path blindly pressed Enter on the
    password field — the form's own submit button was still
    disabled, so no login request ever fired.  Betway treated
    the repeated phantom-submits as bot signals and silently
    re-rendered Turnstile, which the post-submit code then
    mis-reported as `invalid_credentials`.
  * The post-submit "did we log in?" probe compared raw DOM
    presence of header buttons, even when they were hidden for
    mobile breakpoints — false failures on every run.
  * Betway's session cookies lived in `/app/backend/.cache/betway`,
    which the deploy wipes every republish; every release burned
    a fresh-login attempt (5/day/account).
  * After a failure the bot instantly re-attempted on the next
    tick, quickly exhausting the daily fresh-login quota.

### Backend fix

**`betway_automation.py`**
1. `SELECTORS["captcha_iframe"]` gains the three Turnstile forms:
   `iframe[src*='challenges.cloudflare.com']`, `div.cf-turnstile`,
   `input[name='cf-turnstile-response']`.
2. New `_probe_login_modal_state(page)` — single DOM round-trip
   returning everything the gate depends on: Turnstile presence /
   token length, submit button visibility + disabled flag, modal
   visibility, VISIBLE header login/sign-up buttons, auth widgets
   (balance / logout / my_account).
3. New `_wait_for_turnstile_and_button(page, timeout_sec=20)` —
   polls the probe every 500 ms waiting for either a token + an
   enabled button OR an enabled button with no Turnstile in the
   DOM (regions without the widget).  Returns the final probe so
   the caller can report the exact failure reason.
4. After filling credentials the automation:
   * calls `_wait_for_turnstile_and_button`;
   * if the gate never clears, emits stage **`turnstile_challenge`**
     with the token length + disabled state + screenshot +
     dom_probe, and **does NOT clear the saved session** (a
     Turnstile wall is not evidence that cookies are bad);
   * otherwise replaces the Enter-key submit with a direct click
     on the enabled login button, then waits up to 4 s for a
     login-like network request OR the modal to close — only
     then is `submitted = True`.  Logs which path ran
     (`safe_click` / `attached_force`) and whether the login
     request was observed.
5. Post-submit the "did we log in?" probe now reads
   `modal_open` + VISIBLE header login/signup + any auth widget,
   so hidden mobile copies of header buttons no longer cause
   false failures.
6. Every failed slip path (`turnstile_challenge`,
   `captcha_after_submit`, `invalid_credentials`,
   `login_submit_failed`) now records: `screenshot_b64`,
   `dom_probe`, and a `turnstile_state` object including
   `token_length`, `button_disabled`, `modal_open` AND the
   corresponding post-submit values.
7. A fresh-login cool-down is set on every non-success exit via
   `betway_session.block_fresh_logins_until(..., hours=4, …)`.
   The next tick checks `is_fresh_login_blocked()` BEFORE
   touching the login form and short-circuits with stage
   **`fresh_login_cooldown`** (includes `fresh_login_cooldown_until`
   ISO timestamp).  `booking_code` + `session_reused` paths skip
   the cool-down check entirely.

**`betway_session.py`** (rewritten)
* Storage moved from `/app/backend/.cache/betway/<hash>.enc` to
  MongoDB collection `betway_sessions`, keyed by
  `sha256(username)` — Betway usernames never appear in the doc.
* Document shape: `{ user_hash, state_enc, updated_at,
  block_until?, last_fail_reason? }`.
* All APIs are now `async`: `init(db)`, `load_state`,
  `save_state`, `clear_state`, `is_state_fresh`, `is_logged_in`,
  `block_fresh_logins_until`, `is_fresh_login_blocked`.
* `clear_state` + `is_fresh_login_blocked` use narrow `$unset` on
  specific fields; the document itself is retained.  No
  collection drops; no raw `delete_many`.
* Cooldown markers self-clear on expiry and on every successful
  `save_state`.
* Falls back to a per-process in-memory `_MEM_STORE` dict when
  `init(db)` was never called, so unit tests and local scripts
  still work.

**`server.py`** — new `startup_init_betway_session` lifespan hook
wires the Motor client into `betway_session` at boot.

### Tests — `tests/test_betway_turnstile_and_session.py` (8 pass)
* `test_captcha_iframe_selectors_cover_turnstile`
* `test_wait_for_turnstile_returns_when_token_arrives_and_button_enables`
* `test_wait_for_turnstile_times_out_when_button_stays_disabled`
* `test_wait_for_turnstile_passes_when_no_challenge_rendered`
* `test_session_round_trip_mongo_backed` — save → load → encrypted
  blob written, plaintext username absent.
* `test_fresh_login_cooldown_lifecycle` — set 2 h cooldown,
  confirm active, successful save clears it.
* `test_fresh_login_cooldown_expiry_self_clears` — expired
  `block_until` is cleaned up on the next read.
* `test_session_in_memory_fallback_when_db_not_initialised` —
  works without Mongo.

Related regressions (autopilot market checklist, HT-markets fix,
learning, slip history, admin slips) all still pass: 67/67.

### Live preview verification
```
[betway-session] Mongo-backed session store initialised
```

### Boundaries kept
`betway_automation.py` bet-placement code (slip build, add
selections, place button, confirm dialog, receipt parsing) is
untouched.  Only the LOGIN preamble changed.  `betway_slip_plan.py`,
`BetSlipDrawer.js`, slip-availability code, the betway_automation
collapsed-slip reader + all parlay routes also untouched.

────────────────────────────────────────────────────────────
2026-12-V · Connect Betway live-view login
────────────────────────────────────────────────────────────

### What you asked for
A "Connect Betway" button on `/account` that opens Betway's
login in the same remote browser the app uses, in a live view
you can see and interact with — so you can type your details
and complete Cloudflare Turnstile "Verify you are human"
yourself.  Once logged in, save the session (encrypted in
Mongo) and let Autopilot reuse it until Betway logs it out.
When it expires, pause Autopilot and surface a
"Reconnect Betway" button instead of auto-retrying.

### Feasibility check (before building)
The app's remote browser is **Browserless.io**
(`production-sfo.browserless.io`).  Browserless supports a
`Browserless.liveURL` CDP method that returns a short-lived
interactable URL the user can embed and control.  Confirmed on
their current docs; built the feature.

### Backend — `routes/betway_connect_routes.py` (new)
Four read-only / explicit-action endpoints, all gated by
`build_auth_deps(db)`:

* **`POST /api/betway/connect/start`** — opens a Browserless
  session, navigates to the user's saved `betway_url`, clicks
  the header login button, requests
  `Browserless.liveURL(interactable=true, timeout=5min,
  instructions={summary, layout:'panel'})` and returns
  `{session_id, live_url, expires_at, state, reused}`.
  Guards: 400 if no `betway_accounts` row exists; 503 if
  `BROWSER_WS_ENDPOINT` env var is missing; returns the
  existing session if the user already has one in flight.
  Watchdog auto-closes after 5 min (user's choice).
* **`GET /api/betway/connect/status/{session_id}`** —
  polls (frontend hits it every 2 s) and runs
  `_probe_login_modal_state` on the remote page.  When the
  modal is closed + no visible header login/signup buttons +
  at least one auth widget renders → calls
  `betway_session.save_state(context, username)`, flips
  `connect_status = "active"`, tears the session down, returns
  state `"connected"`.
* **`POST /api/betway/connect/cancel/{session_id}`** — user-
  initiated teardown (stops the watchdog, closes Playwright,
  calls `Browserless.closeLiveURL`).
* **`GET /api/betway/connect/state`** — one-shot summary for
  `/account` AND `/autopilot` to decide whether the UI shows
  "Connect Betway" / "Reconnect Betway" / "Connected"
  (`has_credentials`, `connect_status`, `needs_reconnect`,
  `has_saved_session`, `last_connected_at`, `last_failure_at`,
  `last_failure_reason`, `message`).

### `betway_session.py` — new fields
* `connect_status: 'never' | 'active' | 'needs_reconnect'`
* `connect_status_source` (short label for diagnostics)
* `last_connected_at`, `last_failure_at`
* Helpers: `mark_connect_status(username, status, source)`,
  `get_meta(username)` (returns everything except the
  encrypted state blob).

### `betway_automation.py` — hard-pause on reconnect flag
* Before any fresh-login attempt, `get_meta(username)` is
  read; if `connect_status == "needs_reconnect"` the tick
  short-circuits with stage **`needs_reconnect`** and a clear
  message telling the user to click Reconnect Betway.  No
  cookies are cleared, no fresh login is attempted, no
  cooldown is stamped.
* When a saved session is loaded but the post-navigation probe
  reveals Betway signed us out, AND the user ever used Connect
  Betway (`connect_status == "active"`), the tick now flips to
  `needs_reconnect` and returns the same short-circuit instead
  of silently falling through to a fresh credential login.
* Every post-submit failure path (`turnstile_challenge`,
  `captcha_after_submit`, `login_rejected`, `invalid_credentials`,
  `login_submit_failed`) also flips `connect_status` to
  `needs_reconnect` IF the user previously connected via the
  live-view flow — so the 4-hour fresh-login cooldown is
  replaced by a hard pause requiring the user's action.
* `booking_code` + `session_reused` paths skip the
  `needs_reconnect` short-circuit entirely.

### Frontend
* **`ConnectBetwayCard.js`** (new, under Account → Betway tab):
  status badge, countdown, "Connect Betway" / "Reconnect Betway"
  button, iframe embed with `sandbox="allow-same-origin
  allow-scripts allow-forms"` (required by Browserless to proxy
  your clicks), 2 s status poll, clean cancel flow, "last
  connected / signed out" metadata strip.
* **`AutopilotPage.js`**:
  * `/api/betway/connect/state` added to the Autopilot
    30 s background poll.
  * New amber banner `data-testid="autopilot-needs-reconnect-banner"`
    rendered when `needs_reconnect` is true, with a
    "Reconnect Betway" link to `/account?tab=betway`.
* All the regular bet-slip / autopilot UI remains untouched.

### Tests
* **`tests/test_betway_connect_live_view.py`** (new, 7 pass):
  `mark_connect_status` round-trip and invalid-status rejection;
  `/connect/state` under no-creds / creds-only / active /
  needs_reconnect cases; `/connect/start` 400 without creds;
  `/connect/start` 503 without `BROWSER_WS_ENDPOINT`;
  `needs_reconnect` persists + clears via `save_state`.
* **`tests/test_betway_turnstile_and_session.py`** — 8 prior
  tests still pass (session store, Turnstile selectors,
  cooldown).
* Regression suite (autopilot checklist, HT-markets fix,
  slip history, admin slips) — 35/35 pass.

### Live preview verification
```
GET /api/betway/connect/state
 → has_credentials: true, connect_status: "never"

POST /api/betway/connect/start
 → session_id, live_url =
   https://production-sfo.browserless.io/e/53616c…
   state: waiting_for_login, expires_at: +5 min

POST /api/betway/connect/cancel/<session_id>
 → {closed: true}
```
Browserless really returned an interactable live URL against
the production endpoint; iframe embeds and polls correctly.

### Boundaries kept
`calibration.py`, `autopilot_learning.py`, blacklists, bet
placement code untouched.  Browserless session for Connect
Betway runs in its own process map — no coupling to the
autopilot worker.  No collection drops, no hard deletes
(cooldown + session-state cleanup is narrow `$unset` only).

────────────────────────────────────────────────────────────
2026-12-VI · Connect Betway multi-replica fix
────────────────────────────────────────────────────────────

### Problem
Production runs 2 backend replicas.  The in-memory ``_SESSIONS``
dict in ``routes/betway_connect_routes.py`` only existed on the
replica that opened the browser.  Polls that got load-balanced
to the OTHER replica returned 404, and ``ConnectBetwayCard.js``
immediately treated a single 404 as "Live view ended" — killing
the UI mid-login.

### Backend fix — ``routes/betway_connect_routes.py``
* **New Mongo collection ``betway_connect_sessions``** written
  on every ``/start`` with
  ``{session_id, user_id, state, message, live_url, live_id,
  owner_pod, created_at, expires_at, updated_at}``.  ``owner_pod``
  is ``$HOSTNAME`` (K8s pod name) so support can trace which
  replica owns the Playwright handle.
* **``/status`` now consults Mongo** when the session isn't in
  local memory.  While the row is alive (``expires_at`` in the
  future, ``state`` not terminal), the non-owning replica returns
  the real state instead of 404.  ``/status`` only 404s when
  there's NO row at all OR the row belongs to another user.
  The response payload now includes ``owner_pod`` so UI/support
  can see which replica is driving.
* **``/cancel`` is cross-replica**:
  * on the owning replica — tears Playwright down AND writes
    ``state=expired`` to Mongo,
  * on the non-owning replica — writes ``state=expired`` to
    Mongo; the owning replica's poller sees the change on its
    next tick (≤ 2 s) and tears down.
  Returns ``{closed, owner}`` so callers know which path ran.
* **Owner-side background poller** (``_owner_poller``) runs on
  the replica that opened the browser.  Every 2 s it:
    * probes the remote page with ``_probe_login_modal_state``,
    * detects login via ``_is_logged_in`` (same rule as
      run_betway_parlay post-submit),
    * on login → calls ``betway_session.save_state`` +
      ``mark_connect_status('active')``, flips Mongo row to
      ``state='connected'``, tears Playwright down,
    * on TTL (≥ ``expires_at``) → ``state='expired'`` + teardown,
    * on cross-replica cancel (``state`` in Mongo already
      terminal but not the in-memory copy) → teardown.
* **``/start`` dedup now uses Mongo** — a second ``/start`` from
  the same user reuses the existing ``session_id`` + ``live_url``
  even when the active row lives on the OTHER replica.  Expired
  rows (``expires_at`` in the past) are ignored so a stuck row
  never blocks future connects.
* ``_local_close`` always flips the shared Mongo state FIRST so
  the other replica sees ``connected``/``expired`` immediately,
  even if the Playwright teardown hangs for a moment.

### Frontend fix — ``components/ConnectBetwayCard.js``
* Status poll now tolerates up to **5 consecutive 404s** (~10 s)
  before concluding the live view ended.  A single transient
  404 — e.g. the first poll hitting the non-owning replica while
  Mongo writes propagate — no longer kills the flow.  Successful
  responses reset the counter.
* No auto-click, no auto-type, no "Verify you are human"
  interaction on our side — the iframe always proxies real user
  input only.

### Tests — ``tests/test_betway_connect_multi_replica.py`` (9 pass)
* ``test_status_reads_from_mongo_when_session_not_in_local_memory``
  — non-owning replica returns waiting_for_login then connected
  without ever 404-ing.
* ``test_status_404_only_when_no_mongo_row_at_all``.
* ``test_status_404_when_other_users_session`` — leak guard.
* ``test_cancel_cross_replica_flips_mongo_state`` — non-owner's
  cancel writes ``state=expired`` + "cancelled" message.
* ``test_cancel_terminal_state_is_idempotent`` — a cancel on a
  ``connected`` row doesn't rewrite it to ``expired``.
* ``test_start_dedups_cross_replica_via_mongo`` — reuses the
  existing session_id when the other replica owns it.
* ``test_start_ignores_expired_mongo_rows_for_dedup``.
* ``test_is_logged_in_helper_matches_live_tick_rule``.
* ``test_pod_id_falls_back_to_hostname``.

Total related suite (connect + turnstile + prior live-view tests):
**24/24 pass**.

### Live preview verification
```
POST /api/betway/connect/start
 → session_id, live_url, expires_at,
   state: waiting_for_login, reused: false
GET  /api/betway/connect/status/<sid>
 → { state:"waiting_for_login",
     owner_pod:"agent-env-1522f02b-0bb5-42ad-9913-495fadfddfde",
     expires_at:"..." }
POST /api/betway/connect/cancel/<sid>
 → { closed:true, owner:true }
```

### Boundaries kept
No collection drops.  All Mongo writes are narrow ``$set``
updates; ``save_state`` / ``mark_connect_status`` behaviour
unchanged.  ``betway_automation`` run-tick login logic
(Turnstile detection, submit path, needs_reconnect
short-circuit) untouched.  The iframe on
``ConnectBetwayCard.js`` continues to proxy only real user
clicks/keystrokes — nothing auto-solves the human check.

────────────────────────────────────────────────────────────
2026-12-VII · Connect Betway: mobile full-screen + no overlay
────────────────────────────────────────────────────────────

### What changed
* **Frontend ``ConnectBetwayCard.js``**:
  * New **"Open in new tab"** button in the live-view action row
    (`data-testid="connect-betway-open-tab-btn"`) — fires
    ``window.open(session.live_url, '_blank', 'noopener,noreferrer')``.
    The backend session stays owned by its replica; this is a
    pure view affordance.
  * **Mobile (< 768px) renders the live view full-screen** as
    ``fixed inset-0 z-50`` with ``height: 100dvh``, the iframe
    fills the viewport, and the Cancel button is a floating
    pill in the top-right (`data-testid="connect-betway-cancel-fullscreen-btn"`)
    that sits BESIDE the iframe — never ON TOP of the
    "Verify you are human" area.  A top-left countdown pill
    shows the remaining 5 min.
  * Desktop ≥ 768px keeps the inline-card iframe.
  * Media query is re-evaluated on orientation changes.
* **Backend ``routes/betway_connect_routes.py``**:
  * Remote browser viewport is now explicitly set to
    **390×844** via ``page.set_viewport_size`` before the live
    URL is requested, matching an iPhone-14-portrait and
    guaranteeing the Turnstile widget (300×65) is never clipped.
  * The ``Browserless.liveURL`` CDP call no longer includes
    the ``instructions``/``layout:'panel'`` block.  The panel
    was floating on top of the page and could occlude the
    Cloudflare challenge.  All textual guidance now lives on
    OUR card (desktop) or outside the iframe (mobile
    full-screen).  **Nothing of ours overlays Betway's
    human-check.**  The live view itself remains fully
    interactive (clicks + keystrokes from the user only — no
    auto-click, no auto-solve).

### Tests — ``tests/test_betway_connect_viewport_and_no_panel.py``
Monkey-patches ``async_playwright`` to intercept CDP calls and
asserts:
  * ``page.set_viewport_size`` called with ``{width:390, height:844}``
    BEFORE the ``Browserless.liveURL`` send,
  * the ``liveURL`` payload contains neither ``instructions``
    nor any ``layout`` key, has ``interactable:true``,
  * the Mongo session row carries the correct ``owner_pod`` +
    ``state=waiting_for_login``.

Full related suite (connect multi-replica + live-view +
Turnstile/session) — **25/25 pass**.

### Live preview verification
```
POST /api/betway/connect/start
 → live_url: https://production-sfo.browserless.io/e/.../live/
   index.html (no &layout=panel in the query string)
POST /api/betway/connect/cancel/<sid>
 → {closed:true, owner:true}
```

### Boundaries kept
No bet placement code, no autopilot ticker, no Browserless
chrome overlay.  No collection drops.  No automated
interaction with the Cloudflare challenge (iframe just proxies
real user input).

## 2026-12-21 — Bridge keep-alive: live 3-minute preview check
- Paired a real `ndakubet_companion.py --bridge` process to the preview backend (throwaway user, cleaned up afterwards).
- About 5 minutes online, no reconnects. `/api/companion/status` stayed `online:true`, and `last_seen_at` moved forward every ~30s from ping/pong.
- Pings never reached the native host (no "dropped (no host attached)" logs).
- A fake native-host `bridge.status.result` frame sent between pings refreshed Mongo `last_seen_at` within 1s.
- Known issue: `tests/test_x5_rollover_dry.py` has 2 tests failing for missing asyncio markers. These failures existed before this work.



## Memberships (2026-12-31)
Paid tiers Basic/Plus/Pro/Gold/Élite run on Stripe in test mode, and billing is OFF until the owner approves launch (set `BILLING_ENABLED=true`, then claim the Stripe sandbox). See CHANGELOG 2026-12-31.
Backlog:
- P1: Launch checklist: claim Stripe, set the flag, deploy.
- P1: Email receipts and trial-ending reminders.
- P2: Annual plans; Élite quote emails.

## Hidden picks (Dec 2026)
- Platform-wide hidden picks: Half-Time Under 0.5, Half-Time BTTS Yes, Under 2.5 Goals. Hidden by default everywhere (feeds, slips, automation, accuracy); admin switch in /admin/engines. Placed-bet records untouched. See CHANGELOG 2026-12-31.
