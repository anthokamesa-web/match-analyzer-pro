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
//     outcome with the live value.
//   • If the live payload has an entry but it is `null` / `undefined`
//     → ABSENT EVIDENCE (the fixture hasn't been settled yet).  Never
//     erase a known archived result with pending evidence.
//
// Pick identity, confidence and every other field are preserved — we
// only ever return a shallow clone with `outcome` substituted.
//
// ES module (ESM) — CRA/webpack resolves named imports from here.

export function _identityKey(obj) {
  return `${obj.match_id}|${obj.market_type}|${obj.prediction}`;
}

export function refreshOutcomesFromLive(snapshotPicks, liveMarkets) {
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

export function overlayOutcomeMap(canonicalPicks, outcomeMap) {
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
