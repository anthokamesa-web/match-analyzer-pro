// Iter 293 — AddToSlipButton parity across dossiers / Today's Picks.
//
// Pure-logic tests exercising the BetSlip context behaviours the
// AddToSlipButton relies on: duplicate detection by
// (fixture_id, market_type, prediction), toggle removal, and
// cross-source co-existence (two different fixtures OR two different
// markets on the same fixture → two basket entries).
//
// Run with:  node /app/frontend/tests/iter293_bet_slip_dossiers.mjs
// (No React / jsdom required — we simulate the store state model.)

import assert from "node:assert/strict";

// ---- miniature store that mirrors BetSlipContext's pick logic -----
const pickId = (fid, market, prediction) => `${fid}-${market}-${prediction}`;

function createStore() {
  const picks = [];
  return {
    picks,
    isPicked(fid, market, prediction) {
      return picks.some((p) => p.id === pickId(fid, market, prediction));
    },
    addPick(pick) {
      const id = pickId(pick.fixture_id, pick.market_type, pick.prediction);
      if (picks.some((p) => p.id === id)) return false;
      picks.push({ ...pick, id });
      return true;
    },
    togglePick(pick) {
      const id = pickId(pick.fixture_id, pick.market_type, pick.prediction);
      const existingIndex = picks.findIndex((p) => p.id === id);
      if (existingIndex >= 0) {
        picks.splice(existingIndex, 1);
        return "removed";
      }
      picks.push({ ...pick, id });
      return "added";
    },
    removeById(id) {
      const i = picks.findIndex((p) => p.id === id);
      if (i >= 0) picks.splice(i, 1);
    },
  };
}

// Payload builders that mirror what HomePage (Today's Picks),
// MatchDetailsPage dossier, SchedulePage dossier and LiveMatchPage
// dossier pass into AddToSlipButton.
const homeTodaysPicks = (match, pred) => ({
  fixture_id: match.fixture_id || match.id,
  home_team: match.home_team.name,
  away_team: match.away_team.name,
  league: match.league?.name,
  country: match.league?.country,
  kickoff: match.date,
  market_type: pred.market_type,
  prediction: pred.prediction,
  confidence: pred.confidence,
  risk_level: pred.risk_level,
  odds: pred.odds,
});

const matchDossier = (match, pred) => ({
  fixture_id: match.fixture_id || match.id,
  home_team: match.home_team?.name,
  away_team: match.away_team?.name,
  league: match.league?.name,
  country: match.league?.country,
  kickoff: match.date,
  market_type: pred.market_type,
  prediction: pred.prediction,
  confidence: pred.confidence,
  risk_level: pred.risk_level,
  odds: pred.odds,
});

const scheduleDossier = (fixture, m, leagueName, leagueCountry) => ({
  fixture_id: fixture.fixture_id ?? fixture.match_id,
  home_team: fixture.home_team?.name,
  away_team: fixture.away_team?.name,
  league: leagueName,
  country: leagueCountry,
  kickoff: fixture.kickoff_iso,
  market_type: m.market_type,
  prediction: m.prediction,
  confidence: m.confidence,
  risk_level: m.risk_level,
  odds: m.odds,
});

const liveDossier = (match, m, trulyLive) => ({
  fixture_id: match.fixture_id || match.id,
  home_team: match.home_team?.name,
  away_team: match.away_team?.name,
  league: match.league?.name,
  country: match.league?.country,
  kickoff: match.date,
  market_type: m.market_type,
  prediction: m.prediction,
  confidence: m.confidence,
  risk_level: m.risk_level,
  odds: m.odds,
  is_live: trulyLive,
});

// ---- fixtures ----------------------------------------------------
const matchA = {
  fixture_id: 100,
  home_team: { name: "Arsenal" },
  away_team: { name: "Chelsea" },
  league: { name: "Premier League", country: "England" },
  date: "2026-02-10T18:00:00+00:00",
};
const predMR = {
  market_type: "Match Result",
  prediction: "Home",
  confidence: 72,
  risk_level: "Medium",
  odds: 1.9,
};
const predBTTS = {
  market_type: "Both Teams To Score",
  prediction: "Yes",
  confidence: 67,
  risk_level: "Medium",
  odds: 1.72,
};
const matchB_fixture = {
  match_id: "d9f06bf0-uuid-schedule-row",
  fixture_id: 200,
  home_team: { name: "Juventus" },
  away_team: { name: "Milan" },
  kickoff_iso: "2026-02-11T20:00:00+00:00",
};

// ---- Test 1 — Today's Picks + Match dossier add same (fixture,
//               market, prediction) → ONE entry, not two.
{
  const s = createStore();
  const p1 = homeTodaysPicks(matchA, predMR);
  const p2 = matchDossier(matchA, predMR);
  assert.equal(s.addPick(p1), true, "home add returns true");
  assert.equal(s.addPick(p2), false, "duplicate dossier add returns false (dedup)");
  assert.equal(s.picks.length, 1, "basket has exactly one entry");
  console.log("ok 1 — duplicate dedup across sources");
}

// ---- Test 2 — Same match, DIFFERENT markets = two basket entries
{
  const s = createStore();
  s.addPick(homeTodaysPicks(matchA, predMR));
  s.addPick(matchDossier(matchA, predBTTS));
  assert.equal(s.picks.length, 2, "two distinct markets allowed");
  assert.deepEqual(
    s.picks.map((p) => p.market_type).sort(),
    ["Both Teams To Score", "Match Result"],
  );
  console.log("ok 2 — distinct markets on same fixture coexist");
}

// ---- Test 3 — togglePick() removes an existing selection
{
  const s = createStore();
  s.togglePick(matchDossier(matchA, predMR));
  assert.equal(s.picks.length, 1);
  const r = s.togglePick(matchDossier(matchA, predMR));
  assert.equal(r, "removed");
  assert.equal(s.picks.length, 0, "toggle removed the entry");
  console.log("ok 3 — togglePick removes");
}

// ---- Test 4 — Schedule dossier + Live dossier both target the
//               same (fid, market, prediction) → still one entry;
//               is_live flag follows the FIRST add (no silent
//               overwrite).
{
  const s = createStore();
  s.addPick(scheduleDossier(matchB_fixture, predMR, "Serie A", "Italy"));
  s.addPick(liveDossier(
    { fixture_id: 200, home_team: { name: "Juventus" }, away_team: { name: "Milan" }, league: { name: "Serie A", country: "Italy" }, date: matchB_fixture.kickoff_iso },
    predMR, true,
  ));
  assert.equal(s.picks.length, 1, "same match+market+pick = 1 entry");
  assert.equal(s.picks[0].league, "Serie A");
  console.log("ok 4 — schedule+live dedup");
}

// ---- Test 5 — picks across TWO different fixtures build a 2-leg
//               basket, each with correct fields.
{
  const s = createStore();
  s.addPick(homeTodaysPicks(matchA, predMR));  // Arsenal/Chelsea MR Home
  s.addPick(scheduleDossier(matchB_fixture, predMR, "Serie A", "Italy")); // Juve/Milan MR Home
  assert.equal(s.picks.length, 2);
  const f_ids = s.picks.map((p) => p.fixture_id).sort((a, b) => a - b);
  assert.deepEqual(f_ids, [100, 200], "both fixtures tracked");
  console.log("ok 5 — 2-leg basket from two dossiers");
}

// ---- Test 6 — isPicked() returns the right state across all
//               AddToSlipButton call sites.
{
  const s = createStore();
  const payload = matchDossier(matchA, predMR);
  assert.equal(s.isPicked(payload.fixture_id, payload.market_type, payload.prediction), false);
  s.addPick(payload);
  assert.equal(s.isPicked(payload.fixture_id, payload.market_type, payload.prediction), true);
  // Different prediction → not picked.
  assert.equal(s.isPicked(payload.fixture_id, payload.market_type, "Away"), false);
  console.log("ok 6 — isPicked reflects basket");
}

console.log("\nAll 6 iter293 parity tests passed.");
