// Iter 204b — Goal Timing & Quarter Analysis dashboard at /goal-timing.

import React, { useEffect, useMemo, useState } from "react";
import axios from "axios";
import { Link } from "react-router-dom";
import { API } from "../App";
import { useAuth } from "../context/AuthContext";
import TopNav from "../components/TopNav";
import DailyValueSlateCard from "../components/DailyValueSlateCard";

const TIER_TONE = {
  "A+": "text-emerald-300 border-emerald-500/40 bg-emerald-500/10",
  "A":  "text-emerald-300 border-emerald-500/30 bg-emerald-500/5",
  "B+": "text-amber-300 border-amber-500/40 bg-amber-500/10",
  "B":  "text-amber-300 border-amber-500/30 bg-amber-500/5",
  "C":  "text-muted-foreground border-border bg-card/70",
  "NO BET": "text-rose-300 border-rose-500/40 bg-rose-500/5",
};

const STYLE_OPTIONS = [
  { value: "balanced", label: "Balanced" },
  { value: "fast_starter", label: "Fast Starter" },
  { value: "slow_starter", label: "Slow Starter" },
  { value: "first_half_dominant", label: "1H Dominant" },
  { value: "second_half_dominant", label: "2H Dominant" },
  { value: "late_scorer", label: "Late Scorer" },
  { value: "defensive_opener", label: "Defensive Opener" },
  { value: "aggressive_press", label: "Aggressive Press" },
  { value: "counterattacking", label: "Counterattacking" },
];

const SURVIVAL_LABELS = {
  goal_before_15: "Goal before 15'",
  goal_before_30: "Goal before 30'",
  goal_before_ht: "Goal before HT",
  goal_after_75: "Goal after 75'",
  no_goal_first_30: "No goal first 30'",
  no_goal_first_half: "No goal first half",
};


export default function GoalTimingPage() {
  return (
    <div className="min-h-screen bg-background text-foreground" data-testid="gt-page">
      <TopNav />
      <header className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 pt-10 pb-6 nd-fade-up">
        <span className="eyebrow flex items-center gap-2">
          <Link to="/" className="text-muted-foreground hover:text-foreground" data-testid="gt-back-home">← Home</Link>
          <span className="opacity-50">·</span>
          Hazard model · Quarter probabilities · HT &amp; SH markets · 50k MC
        </span>
        <h1 className="font-display text-4xl sm:text-5xl lg:text-6xl font-bold tracking-[-0.03em] mt-2 max-w-3xl">
          Goal Timing &amp; Quarters.
        </h1>
        <p className="text-muted-foreground mt-3 max-w-2xl">
          Predict when goals land, not just how many.  Survival/hazard model
          across six 15-minute quarters with first-half / second-half
          markets, late-goal probabilities, and team timing styles.
        </p>
      </header>
      <main className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 pb-24 space-y-10">
        <DailyValueSlateCard variant="goal_timing" testidPrefix="gt-slate" />
        <AnalyseCard />
        <PerformanceCard />
      </main>
    </div>
  );
}


function AnalyseCard() {
  const [form, setForm] = useState({
    home_team: "Brentford",
    away_team: "Liverpool",
    league: "Premier League",
    lambda_home: "1.2",
    lambda_away: "2.1",
    home_style: "balanced",
    away_style: "fast_starter",
  });
  const [marketLines, setMarketLines] = useState([
    { market: "Over 1.5 HT", selection: "Over", odds: "" },
    { market: "HT BTTS", selection: "Yes", odds: "" },
    { market: "Late goal (76+)", selection: "Yes", odds: "" },
  ]);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);

  const setField = (k, v) => setForm((s) => ({ ...s, [k]: v }));
  const setLine = (i, k, v) => setMarketLines((rows) => rows.map((r, j) => (j === i ? { ...r, [k]: v } : r)));

  async function run() {
    setLoading(true);
    setError(null);
    try {
      const market_lines = Object.fromEntries(
        marketLines
          .filter((r) => r.odds)
          .map((r) => [`${r.market}|${r.selection}`, { odds: parseFloat(r.odds) }]),
      );
      const res = await axios.post(`${API}/goal-timing/analyze`, {
        home_team: form.home_team, away_team: form.away_team, league: form.league,
        lambda_home: parseFloat(form.lambda_home),
        lambda_away: parseFloat(form.lambda_away),
        home_style: form.home_style, away_style: form.away_style,
        market_lines, mc_iterations: 5000,
      });
      setResult(res.data);
    } catch (e) { setError(e?.response?.data?.detail || e.message || "Analyse failed"); }
    finally { setLoading(false); }
  }

  return (
    <section className="bg-card/50 border border-border rounded-2xl p-6">
      <h2 className="text-lg font-semibold mb-1">Analyse fixture</h2>
      <p className="text-sm text-muted-foreground mb-4">
        Provide expected goal rates + a team-style hint per side.  We&apos;ll
        compute quarter probabilities, HT &amp; SH market fair odds, survival
        probabilities, and run 5 000 Monte Carlo paths.
      </p>

      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
        <Field label="Home team" testId="gt-home-team" value={form.home_team}
               onChange={(v) => setField("home_team", v)} />
        <Field label="Away team" testId="gt-away-team" value={form.away_team}
               onChange={(v) => setField("away_team", v)} />
        <Field label="League" testId="gt-league" value={form.league}
               onChange={(v) => setField("league", v)} />
        <Field label="λ home" testId="gt-lambda-home" type="number"
               value={form.lambda_home} onChange={(v) => setField("lambda_home", v)} />
        <Field label="λ away" testId="gt-lambda-away" type="number"
               value={form.lambda_away} onChange={(v) => setField("lambda_away", v)} />
        <div /> {/* spacer */}
        <Select label="Home style" testId="gt-home-style" value={form.home_style}
                onChange={(v) => setField("home_style", v)} options={STYLE_OPTIONS} />
        <Select label="Away style" testId="gt-away-style" value={form.away_style}
                onChange={(v) => setField("away_style", v)} options={STYLE_OPTIONS} />
      </div>

      <div className="mt-6">
        <div className="text-xs uppercase tracking-wide font-semibold text-muted-foreground mb-2">
          Bookmaker odds (optional)
        </div>
        <div className="space-y-2">
          {marketLines.map((r, i) => (
            <div key={i} className="flex gap-2 items-center" data-testid={`gt-market-row-${i}`}>
              <input className="border border-border bg-background rounded px-2 py-1 text-sm w-44" value={r.market}
                     onChange={(e) => setLine(i, "market", e.target.value)}
                     data-testid={`gt-market-${i}`} />
              <input className="border border-border bg-background rounded px-2 py-1 text-sm w-28" value={r.selection}
                     onChange={(e) => setLine(i, "selection", e.target.value)}
                     data-testid={`gt-selection-${i}`} />
              <input className="border border-border bg-background rounded px-2 py-1 text-sm w-24" type="number" step="0.01"
                     placeholder="odds" value={r.odds}
                     onChange={(e) => setLine(i, "odds", e.target.value)}
                     data-testid={`gt-odds-${i}`} />
            </div>
          ))}
        </div>
      </div>

      <div className="mt-6 flex items-center gap-3">
        <button onClick={run} disabled={loading} data-testid="gt-run-analysis"
                className="px-4 py-2 rounded bg-foreground text-background text-sm hover:opacity-90 disabled:opacity-50">
          {loading ? "Analysing…" : "Run analysis"}
        </button>
        {error && <span className="text-rose-300 text-sm" data-testid="gt-error">{error}</span>}
      </div>

      {result && <AnalysisResult data={result} />}
    </section>
  );
}


function AnalysisResult({ data }) {
  const tone = TIER_TONE[data.risk_tier] || TIER_TONE.C;
  const quarters = useMemo(() =>
    Object.entries(data.quarter_probabilities), [data.quarter_probabilities]);
  return (
    <div className="mt-8 grid grid-cols-1 lg:grid-cols-3 gap-6" data-testid="gt-analysis-result">
      <div className={`rounded-2xl border-2 p-5 ${tone}`}>
        <div className="text-xs uppercase tracking-wide font-semibold opacity-80">Verdict</div>
        <div className="mt-1 text-3xl font-bold" data-testid="gt-verdict-tier">{data.risk_tier}</div>
        {data.best_timing_market ? (
          <>
            <div className="mt-3 text-sm">
              <span className="font-semibold">{data.best_timing_market.market}</span> · {data.best_timing_market.selection}
            </div>
            <div className="text-2xl font-semibold mt-1" data-testid="gt-edge">
              +{data.best_timing_market.edge_pct.toFixed(2)}% edge
            </div>
            <div className="text-xs mt-2">
              Market {data.best_timing_market.market_odds} · Fair {data.best_timing_market.fair_odds}
            </div>
            <div className="text-xs">Fair prob {(data.best_timing_market.fair_probability * 100).toFixed(1)}%</div>
          </>
        ) : (
          <div className="mt-2 text-sm" data-testid="gt-no-bet">{data.no_bet_reason || "Add bookmaker odds to score edges."}</div>
        )}
        <div className="mt-3 text-xs">Confidence: <strong>{data.confidence_pct}%</strong></div>
      </div>

      <div className="rounded-2xl border border-border p-5 bg-card/50">
        <div className="text-xs uppercase tracking-wide font-semibold text-muted-foreground">Half splits</div>
        <div className="mt-2 grid grid-cols-2 gap-3 text-center">
          <div>
            <div className="text-2xl font-semibold">{data.first_half_expected_goals}</div>
            <div className="text-xs text-muted-foreground">1H expected goals</div>
          </div>
          <div>
            <div className="text-2xl font-semibold">{data.second_half_expected_goals}</div>
            <div className="text-xs text-muted-foreground">2H expected goals</div>
          </div>
        </div>
        <div className="mt-3 text-sm space-y-1">
          <div className="flex justify-between"><span className="text-muted-foreground">Highest scoring half</span>
            <strong className="capitalize">{data.highest_scoring_half}</strong></div>
          <div className="flex justify-between"><span className="text-muted-foreground">Most dangerous</span>
            <strong data-testid="gt-most-dangerous">{data.quarter_ranking[0]}</strong></div>
          <div className="flex justify-between"><span className="text-muted-foreground">2nd most dangerous</span>
            <strong>{data.quarter_ranking[1]}</strong></div>
          <div className="flex justify-between"><span className="text-muted-foreground">Home style</span>
            <strong>{data.home_style}</strong></div>
          <div className="flex justify-between"><span className="text-muted-foreground">Away style</span>
            <strong>{data.away_style}</strong></div>
        </div>
      </div>

      <div className="rounded-2xl border border-border p-5 bg-card/50">
        <div className="text-xs uppercase tracking-wide font-semibold text-muted-foreground mb-2">Quarter probabilities</div>
        <div className="space-y-1">
          {quarters.map(([q, pct]) => (
            <QuarterBar key={q} label={q} pct={pct} dangerous={q === data.quarter_ranking[0]} />
          ))}
        </div>
      </div>

      <div className="lg:col-span-3 rounded-2xl border border-border p-5 bg-card/50">
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          <div>
            <div className="text-xs uppercase tracking-wide font-semibold text-muted-foreground mb-2">Survival probabilities</div>
            <div className="space-y-1">
              {Object.entries(data.survival_probabilities).map(([k, pct]) => (
                <div key={k} className="flex items-center gap-2 text-xs">
                  <div className="w-44 text-muted-foreground">{SURVIVAL_LABELS[k] || k}</div>
                  <div className="flex-1 h-3 bg-card/40 rounded overflow-hidden">
                    <div className="h-full bg-indigo-500" style={{ width: `${Math.min(100, pct)}%` }} />
                  </div>
                  <div className="w-14 text-right font-mono">{pct.toFixed(1)}%</div>
                </div>
              ))}
            </div>
          </div>
          <MarketsTable title="HT markets" rows={data.ht_markets} />
        </div>
        <MarketsTable title="SH markets" rows={data.sh_markets} />
      </div>
    </div>
  );
}


function MarketsTable({ title, rows }) {
  return (
    <div className="mt-2">
      <div className="text-xs uppercase tracking-wide font-semibold text-muted-foreground mb-2">{title}</div>
      <table className="w-full text-sm">
        <thead>
          <tr className="text-left text-xs text-muted-foreground border-b">
            <th className="py-1.5">Market</th><th>Selection</th>
            <th>Fair prob</th><th>Fair odds</th>
            <th>Market</th><th>Edge</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((e, i) => (
            <tr key={`${e.market}-${e.selection}-${i}`} className="border-b last:border-0 hover:bg-card/40"
                data-testid={`gt-row-${title.replace(/\s/g, '-')}-${i}`}>
              <td className="py-1.5">{e.market}</td>
              <td>{e.selection}</td>
              <td>{(e.fair_probability * 100).toFixed(1)}%</td>
              <td>{e.fair_odds}</td>
              <td>{e.market_odds ?? "—"}</td>
              <td className={
                e.edge_pct == null ? "text-muted-foreground/60" :
                e.edge_pct >= 3 ? "text-emerald-300 font-semibold" :
                e.edge_pct >= 0 ? "text-foreground" : "text-rose-300"
              }>
                {e.edge_pct == null ? "—" : `${e.edge_pct >= 0 ? "+" : ""}${e.edge_pct.toFixed(2)}%`}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}


function PerformanceCard() {
  const { user, token } = useAuth();
  const [data, setData] = useState(null);
  const [range, setRange] = useState(0);

  useEffect(() => {
    if (!user) return;
    let cancel = false;
    (async () => {
      try {
        const res = await axios.get(`${API}/goal-timing/performance?range_days=${range}`,
          { headers: { Authorization: `Bearer ${token}` } });
        if (!cancel) setData(res.data);
      } catch (_e) { /* silent */ }
    })();
    return () => { cancel = true; };
  }, [user, token, range]);

  if (!user) {
    return (
      <section className="bg-card/50 border border-border rounded-2xl p-6" data-testid="gt-perf-signed-out">
        <h2 className="text-lg font-semibold mb-1">Performance tracking</h2>
        <p className="text-sm text-muted-foreground">Sign in to record goal-timing value bets and track ROI / CLV / calibration.</p>
      </section>
    );
  }

  return (
    <section className="bg-card/50 border border-border rounded-2xl p-6">
      <div className="flex flex-wrap items-baseline justify-between mb-4 gap-3">
        <h2 className="text-lg font-semibold">Performance tracking</h2>
        <div className="flex gap-2 text-xs">
          {[{ k: 0, l: "Lifetime" }, { k: 7, l: "7d" }, { k: 30, l: "30d" }, { k: 90, l: "90d" }].map((o) => (
            <button key={o.k} onClick={() => setRange(o.k)} data-testid={`gt-range-${o.k}`}
                    className={`px-3 py-1 rounded border ${range === o.k
                      ? "bg-foreground text-background border-foreground"
                      : "bg-card/40 text-muted-foreground border-border hover:border-foreground/40"}`}>{o.l}</button>
          ))}
        </div>
      </div>
      {!data ? <div className="text-sm text-muted-foreground/60" data-testid="gt-perf-loading">Loading…</div>
        : data.summary.total_settled_bets === 0 ? (
          <div className="rounded-lg border border-dashed border-border p-4 text-sm text-muted-foreground"
               data-testid="gt-perf-empty">
            No settled goal-timing bets yet for this range.  Record value bets from the analyse panel and settle once the match ends.
          </div>
        ) : <PerfBody d={data} />}
    </section>
  );
}


function PerfBody({ d }) {
  const cards = [
    { l: "Total bets", v: d.summary.total_settled_bets },
    { l: "Hit rate", v: `${d.summary.hit_rate_pct.toFixed(1)}%` },
    { l: "ROI", v: `${d.summary.roi_pct >= 0 ? "+" : ""}${d.summary.roi_pct.toFixed(2)}%`,
      tone: d.summary.roi_pct >= 0 ? "text-emerald-300" : "text-rose-300" },
    { l: "P&L", v: `${d.summary.gross_pnl >= 0 ? "+" : ""}${d.summary.gross_pnl.toFixed(2)}`,
      tone: d.summary.gross_pnl >= 0 ? "text-emerald-300" : "text-rose-300" },
    { l: "Avg CLV", v: d.summary.avg_clv_pct == null ? "—"
        : `${d.summary.avg_clv_pct >= 0 ? "+" : ""}${d.summary.avg_clv_pct.toFixed(2)}%` },
  ];
  return (
    <>
      <div className="grid grid-cols-2 sm:grid-cols-5 gap-3 mb-6">
        {cards.map((c) => (
          <div key={c.l} className="rounded-xl bg-card/40 border border-border p-3">
            <div className="text-xs uppercase tracking-wide text-muted-foreground">{c.l}</div>
            <div className={`text-xl font-semibold mt-1 ${c.tone || ""}`}>{c.v}</div>
          </div>
        ))}
      </div>
      <RollupTable title="By market" rows={d.by_market} />
      <RollupTable title="By league" rows={d.by_league} />
      <RollupTable title="By tier" rows={d.by_tier} />
    </>
  );
}


function RollupTable({ title, rows }) {
  const items = Object.entries(rows || {});
  if (!items.length) return null;
  return (
    <div className="mt-4">
      <div className="text-xs uppercase tracking-wide font-semibold text-muted-foreground mb-2">{title}</div>
      <div className="rounded-xl border overflow-hidden">
        <table className="w-full text-sm">
          <thead><tr className="bg-card/50 text-left text-xs text-muted-foreground">
            <th className="px-3 py-2">Name</th><th className="px-3 py-2">Bets</th>
            <th className="px-3 py-2">Hit rate</th><th className="px-3 py-2">ROI</th><th className="px-3 py-2">P&amp;L</th>
          </tr></thead>
          <tbody>
            {items.sort((a, b) => b[1].bets - a[1].bets).map(([n, r]) => (
              <tr key={n} className="border-t">
                <td className="px-3 py-2 font-medium">{n}</td>
                <td className="px-3 py-2">{r.bets}</td>
                <td className="px-3 py-2">{r.hit_rate_pct.toFixed(1)}%</td>
                <td className={`px-3 py-2 ${r.roi_pct >= 0 ? "text-emerald-300" : "text-rose-300"}`}>
                  {r.roi_pct >= 0 ? "+" : ""}{r.roi_pct.toFixed(2)}%
                </td>
                <td className={`px-3 py-2 ${r.pnl >= 0 ? "text-emerald-300" : "text-rose-300"}`}>
                  {r.pnl >= 0 ? "+" : ""}{r.pnl.toFixed(2)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}


function Field({ label, value, onChange, type = "text", testId }) {
  return (
    <label className="text-xs text-muted-foreground flex flex-col gap-1">
      <span>{label}</span>
      <input className="border border-border bg-background rounded px-2 py-1.5 text-sm text-foreground"
             type={type} step={type === "number" ? "0.01" : undefined}
             value={value} onChange={(e) => onChange(e.target.value)}
             data-testid={testId} />
    </label>
  );
}


function Select({ label, value, onChange, options, testId }) {
  return (
    <label className="text-xs text-muted-foreground flex flex-col gap-1">
      <span>{label}</span>
      <select className="border border-border bg-background rounded px-2 py-1.5 text-sm text-foreground"
              value={value} onChange={(e) => onChange(e.target.value)}
              data-testid={testId}>
        {options.map((o) => (
          <option key={o.value} value={o.value}>{o.label}</option>
        ))}
      </select>
    </label>
  );
}


function QuarterBar({ label, pct, dangerous }) {
  return (
    <div className="flex items-center gap-2 text-xs">
      <div className="w-16 text-right text-muted-foreground">{label}</div>
      <div className="flex-1 h-3 bg-card/40 rounded overflow-hidden">
        <div className={`h-full ${dangerous ? "bg-rose-500" : "bg-indigo-500"}`}
             style={{ width: `${Math.min(100, pct)}%` }} />
      </div>
      <div className="w-12 text-right font-mono">{pct.toFixed(1)}%</div>
    </div>
  );
}
