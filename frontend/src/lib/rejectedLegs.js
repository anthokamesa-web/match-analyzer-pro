// Display helpers for skipped_selections ("Rejected legs").

export function legName(x) {
  const home = x?.home_team;
  const away = x?.away_team;
  if (home || away) return `${home || "?"} vs ${away || "?"}`;
  return x?.pick || x?.market_label || "?";
}

export function legReason(x) {
  const r = x?.reason;
  return r == null || r === "" ? "" : String(r);
}
