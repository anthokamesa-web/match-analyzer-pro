// Iter 279 — Shared outcome-merge helper for Schedule sub-views.
//
// Rules (apply uniformly to every snapshot type — x5, top20, easywin,
// top20elite, x5elite, top20master):
//
//   • If the live payload has NO entry for the pick's identity key →
//     ABSENT EVIDENCE.  Never erase the archived outcome; keep the
//     snapshot value verbatim.
//   • If the live payload has an entry and it is strictly `true` or
//     `false` → AUTHORITATIVE CORRECTION.  Overwrite the archived
//     outcome with the live value.  This is how a real mis-settlement
//     gets fixed after the cron catches up.
//   • If the live payload has an entry but it is `null` / `undefined`
//     → ABSENT EVIDENCE (the fixture hasn't been settled yet).
//     Never erase a known archived result with pending evidence.
//
// Pick identity, confidence and every other field are preserved — we
// only ever return a shallow clone with `outcome` substituted.
//
// Written as plain CommonJS so the backend-side Node unit test can
// require it directly without a Babel toolchain.  CRA/Webpack treats
// it as a normal JS module via the named `export`.

function _identityKey(obj) {
  // Same identity tuple the Schedule page uses for lookups.
  return `${obj.match_id}|${obj.market_type}|${obj.prediction}`;
}

function refreshOutcomesFromLive(snapshotPicks, liveMarkets) {
  const liveByKey = new Map();
  for (const m of liveMarkets || []) {
    liveByKey.set(_identityKey(m), m.outcome);
  }
  return (snapshotPicks || []).map((p) => {
    const k = _identityKey(p);
    if (!liveByKey.has(k)) return p;              // absent evidence
    const live = liveByKey.get(k);
    if (live === true || live === false) {
      return { ...p, outcome: live };             // authoritative correction
    }
    return p;                                     // null / undefined → absent
  });
}

// Overlay a snapshot-derived outcome map (key → true | false | null)
// onto a canonical list of picks using the same three-state semantics.
// Used by the Elite / Master / x5-Elite views whose outcome source is
// a secondary snapshot fetch rather than the live-day payload.
function overlayOutcomeMap(canonicalPicks, outcomeMap) {
  if (!outcomeMap) return canonicalPicks || [];
  return (canonicalPicks || []).map((p) => {
    const k = _identityKey(p);
    if (!(k in outcomeMap)) return p;             // no overlay entry
    const next = outcomeMap[k];
    if (next === true || next === false) {
      return { ...p, outcome: next };             // authoritative correction
    }
    return p;                                     // null → absent evidence
  });
}

module.exports = {
  refreshOutcomesFromLive,
  overlayOutcomeMap,
  _identityKey,
};
