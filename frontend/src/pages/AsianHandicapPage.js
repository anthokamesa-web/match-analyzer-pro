// Iter 204a — Asian Handicap Value Dashboard.
//
// Lives at /asian-handicap.  Three sections:
//   1. Analyse — paste a fixture's λ_home / λ_away and (optionally) the
//      market lines to see a full AH value report.
//   2. My value bets — open bets the user has recorded + lifetime
//      performance (hit rate, ROI, CLV, league breakdown, tier breakdown).
//   3. Calibration — confidence buckets vs realised hit rate.
//
// Every interactive element has a `data-testid` so the testing agent
// can drive precise flows.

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

const MARGIN_LABELS = {
  lose_by_2_plus: "Lose 2+",
  lose_by_1: "Lose 1",
  draw: "Draw",
  win_by_1: "Win 1",
  win_by_2: "Win 2",
  win_by_3_plus: "Win 3+",
};

export default function AsianHandicapPage() {
  return (
    <div className="min-h-screen bg-background text-foreground" data-testid="ah-page">
      <TopNav />
      <header className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 pt-10 pb-6 nd-fade-up">
        <span className="eyebrow flex items-center gap-2">
          <Link to="/" className="text-muted-foreground hover:text-foreground" data-testid="ah-back-home">← Home</Link>
          <span className="opacity-50">·</span>
          xGD · Monte Carlo · Edge · ROI
        </span>
        <h1 className="font-display text-4xl sm:text-5xl lg:text-6xl font-bold tracking-[-0.03em] mt-2 max-w-3xl">
          Asian Handicap Value Engine.
        </h1>
        <p className="text-muted-foreground mt-3 max-w-2xl">
          Bivariate-Poisson + 50 000 Monte Carlo paths over every standard AH
          line.  Plain-English daily picks above; per-fixture deep-dive
          analyser, performance tracker, and confidence calibration below.
        </p>
      </header>
      <main className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 pb-24 space-y-10">
        <DailyValueSlateCard variant="ah" testidPrefix="ah-slate" />
        <AnalyseCard />
        <PerformanceCard />
        <CalibrationCard />
      </main>
    </div>
  );
}


// ── Analyse one fixture ────────────────────────────────────────────────

function AnalyseCard() {
  const [form, setForm] = useState({
    home_team: "Manchester City",
    away_team: "Sheffield United",
    league: "Premier League",
    lambda_home: "2.4",
    lambda_away: "0.6",
    rho: "0.10",
  });
  const [marketLines, setMarketLines] = useState([
    { line: "-1.0", home_odds: "1.50", away_odds: "2.65" },
    { line: "0", home_odds: "1.20", away_odds: "4.50" },
    { line: "1.0", home_odds: "1.05", away_odds: "8.50" },
  ]);
  const [loading, setLoading] = useState(false);
  const [analysis, setAnalysis] = useState(null);
  const [error, setError] = useState(null);

  const setField = (k, v) => setForm((s) => ({ ...s, [k]: v }));
  const setLine = (i, k, v) =>
    setMarketLines((rows) => rows.map((r, j) => (j === i ? { ...r, [k]: v } : r)));
  const addLine = () =>
    setMarketLines((rows) => [...rows, { line: "0.5", home_odds: "1.90", away_odds: "1.95" }]);
  const removeLine = (i) =>
    setMarketLines((rows) => rows.filter((_, j) => j !== i));

  async function runAnalysis() {
    setLoading(true);
    setError(null);
    setAnalysis(null);
    try {
      const body = {
        home_team: form.home_team,
        away_team: form.away_team,
        league: form.league,
        lambda_home: parseFloat(form.lambda_home),
        lambda_away: parseFloat(form.lambda_away),
        rho: parseFloat(form.rho || "0.10"),
        market_lines: Object.fromEntries(
          marketLines
            .filter((r) => r.home_odds && r.away_odds)
            .map((r) => [String(parseFloat(r.line)),
              { home_odds: parseFloat(r.home_odds), away_odds: parseFloat(r.away_odds) }]),
        ),
        mc_iterations: 5000,
      };
      const res = await axios.post(`${API}/asian-handicap/analyze`, body);
      setAnalysis(res.data);
    } catch (e) {
      setError(e?.response?.data?.detail || e.message || "Analyse failed");
    } finally {
      setLoading(false);
    }
  }

  return (
    <section className="bg-card/50 border border-border rounded-2xl p-6">
      <h2 className="text-lg font-semibold mb-1">Analyse fixture</h2>
      <p className="text-sm text-muted-foreground mb-4">
        Provide the expected goal rates (λ) and the bookmaker&apos;s AH lines.
        We&apos;ll run 5 000 Monte Carlo paths + bivariate-Poisson analysis to
        score every line and flag mispriced ones.
      </p>
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
        <Field label="Home team" testId="ah-home-team"
               value={form.home_team} onChange={(v) => setField("home_team", v)} />
        <Field label="Away team" testId="ah-away-team"
               value={form.away_team} onChange={(v) => setField("away_team", v)} />
        <Field label="League" testId="ah-league"
               value={form.league} onChange={(v) => setField("league", v)} />
        <Field label="λ home (expected home goals)" testId="ah-lambda-home" type="number"
               value={form.lambda_home} onChange={(v) => setField("lambda_home", v)} />
        <Field label="λ away (expected away goals)" testId="ah-lambda-away" type="number"
               value={form.lambda_away} onChange={(v) => setField("lambda_away", v)} />
        <Field label="ρ (goal correlation, 0–0.6)" testId="ah-rho" type="number"
               value={form.rho} onChange={(v) => setField("rho", v)} />
      </div>

      <div className="mt-6">
        <div className="flex items-baseline justify-between mb-2">
          <h3 className="text-sm font-semibold text-foreground">Bookmaker AH lines</h3>
          <button onClick={addLine} data-testid="ah-add-line"
                  className="text-xs text-emerald-300 hover:opacity-80">+ Add line</button>
        </div>
        <div className="space-y-2">
          {marketLines.map((r, i) => (
            <div key={i} className="flex gap-2 items-center" data-testid={`ah-market-row-${i}`}>
              <input className="border border-border bg-background rounded px-2 py-1 text-sm w-24" placeholder="Line"
                     value={r.line} onChange={(e) => setLine(i, "line", e.target.value)}
                     data-testid={`ah-market-line-${i}`} />
              <input className="border border-border bg-background rounded px-2 py-1 text-sm w-28" placeholder="Home odds"
                     type="number" step="0.01"
                     value={r.home_odds} onChange={(e) => setLine(i, "home_odds", e.target.value)}
                     data-testid={`ah-market-home-${i}`} />
              <input className="border border-border bg-background rounded px-2 py-1 text-sm w-28" placeholder="Away odds"
                     type="number" step="0.01"
                     value={r.away_odds} onChange={(e) => setLine(i, "away_odds", e.target.value)}
                     data-testid={`ah-market-away-${i}`} />
              <button onClick={() => removeLine(i)} className="text-rose-300 hover:opacity-80 text-sm"
                      data-testid={`ah-market-remove-${i}`}>✕</button>
            </div>
          ))}
        </div>
      </div>

      <div className="mt-6 flex items-center gap-3">
        <button onClick={runAnalysis} disabled={loading}
                data-testid="ah-run-analysis"
                className="px-4 py-2 rounded bg-foreground text-background text-sm hover:opacity-90 disabled:opacity-50">
          {loading ? "Analysing…" : "Run analysis"}
        </button>
        {error && <span className="text-rose-300 text-sm" data-testid="ah-error">{error}</span>}
      </div>

      {analysis && <AnalysisResult data={analysis} />}
    </section>
  );
}


function AnalysisResult({ data }) {
  const tone = TIER_TONE[data.risk_tier] || TIER_TONE.C;
  const sortedLines = useMemo(
    () => [...data.line_evaluations].sort((a, b) => {
      // Push positive edges to top.
      const ea = a.edge_pct ?? -999, eb = b.edge_pct ?? -999;
      return eb - ea;
    }),
    [data.line_evaluations],
  );

  return (
    <div className="mt-8 grid grid-cols-1 lg:grid-cols-3 gap-6" data-testid="ah-analysis-result">
      <div className={`rounded-2xl border-2 p-5 ${tone}`}>
        <div className="text-xs uppercase tracking-wide font-semibold opacity-80">Verdict</div>
        <div className="mt-1 text-3xl font-bold" data-testid="ah-verdict-tier">{data.risk_tier}</div>
        {data.best_bet ? (
          <>
            <div className="mt-3 text-sm">
              <span className="font-semibold">{data.best_bet.side === "home" ? data.home_team : data.away_team}</span>
              {" "}AH {data.best_bet.line >= 0 ? `+${data.best_bet.line}` : data.best_bet.line}
            </div>
            <div className="text-2xl font-semibold mt-1" data-testid="ah-edge">
              +{data.best_bet.edge_pct.toFixed(2)}% edge
            </div>
            <div className="text-xs mt-2">
              Market odds {data.best_bet.market_odds} · Fair {data.best_bet.fair_odds}
            </div>
            <div className="text-xs">Cover prob {(data.best_bet.cover_probability * 100).toFixed(1)}%</div>
          </>
        ) : (
          <div className="mt-2 text-sm" data-testid="ah-no-bet">
            {data.no_bet_reason || "No value detected."}
          </div>
        )}
        <div className="mt-3 text-xs">Confidence: <strong>{data.confidence_pct}%</strong></div>
      </div>

      <div className="rounded-2xl border border-border p-5 bg-card/50">
        <div className="text-xs uppercase tracking-wide font-semibold text-muted-foreground">Expected Goals</div>
        <div className="mt-2 grid grid-cols-3 gap-3 text-center">
          <div>
            <div className="text-2xl font-semibold">{data.lambda_home}</div>
            <div className="text-xs text-muted-foreground">{data.home_team}</div>
          </div>
          <div>
            <div className="text-2xl font-semibold text-muted-foreground/60">vs</div>
          </div>
          <div>
            <div className="text-2xl font-semibold">{data.lambda_away}</div>
            <div className="text-xs text-muted-foreground">{data.away_team}</div>
          </div>
        </div>
        <div className="mt-4 text-sm space-y-1">
          <div className="flex justify-between"><span className="text-muted-foreground">xGD</span>
            <strong data-testid="ah-xgd">{data.expected_goal_difference}</strong></div>
          <div className="flex justify-between"><span className="text-muted-foreground">MC xGD (50k)</span>
            <span>{data.monte_carlo_xgd}</span></div>
          <div className="flex justify-between"><span className="text-muted-foreground">Fair handicap</span>
            <strong>{data.fair_handicap_line >= 0 ? `+${data.fair_handicap_line}` : data.fair_handicap_line}</strong></div>
          <div className="flex justify-between"><span className="text-muted-foreground">Most likely</span>
            <strong>{MARGIN_LABELS[data.most_likely_margin]} ({data.most_likely_margin_pct}%)</strong></div>
        </div>
      </div>

      <div className="rounded-2xl border border-border p-5 bg-card/50">
        <div className="text-xs uppercase tracking-wide font-semibold text-muted-foreground mb-2">Margin distribution</div>
        <div className="space-y-1">
          {Object.entries(data.margin_probabilities).map(([k, pct]) => (
            <MarginBar key={k} label={MARGIN_LABELS[k] || k} pct={pct} />
          ))}
        </div>
      </div>

      <div className="lg:col-span-3 rounded-2xl border border-border p-5 bg-card/50 overflow-x-auto">
        <div className="text-xs uppercase tracking-wide font-semibold text-muted-foreground mb-3">Every line (sorted by edge)</div>
        <table className="w-full text-sm">
          <thead>
            <tr className="text-left text-xs text-muted-foreground border-b border-border">
              <th className="py-2">Line</th><th>Side</th><th>Cover</th>
              <th>Fair</th><th>Market</th><th>Edge</th><th>Push</th>
            </tr>
          </thead>
          <tbody>
            {sortedLines.map((e, i) => (
              <tr key={i} className="border-b border-border last:border-0 hover:bg-card/40"
                  data-testid={`ah-eval-row-${i}`}>
                <td className="py-1.5 font-mono">{e.line >= 0 ? `+${e.line}` : e.line}</td>
                <td className="capitalize">{e.side}</td>
                <td>{(e.cover_probability * 100).toFixed(1)}%</td>
                <td>{e.fair_odds}</td>
                <td>{e.market_odds ?? "—"}</td>
                <td className={
                  e.edge_pct == null ? "text-muted-foreground/60" :
                  e.edge_pct >= 3 ? "text-emerald-300 font-semibold" :
                  e.edge_pct >= 0 ? "text-foreground" : "text-rose-300"
                }>
                  {e.edge_pct == null ? "—" : `${e.edge_pct >= 0 ? "+" : ""}${e.edge_pct.toFixed(2)}%`}
                </td>
                <td>{e.push_probability ? `${(e.push_probability * 100).toFixed(1)}%` : "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}


// ── Performance card ───────────────────────────────────────────────────

function PerformanceCard() {
  const { user, token } = useAuth();
  const [data, setData] = useState(null);
  const [range, setRange] = useState(0);     // 0 = lifetime
  const [error, setError] = useState(null);

  useEffect(() => {
    if (!user) return;
    let cancel = false;
    (async () => {
      try {
        const res = await axios.get(
          `${API}/asian-handicap/performance?range_days=${range}`,
          { headers: { Authorization: `Bearer ${token}` } },
        );
        if (!cancel) setData(res.data);
      } catch (e) {
        if (!cancel) setError(e?.response?.data?.detail || e.message);
      }
    })();
    return () => { cancel = true; };
  }, [user, token, range]);

  if (!user) {
    return (
      <section className="bg-card/50 border border-border rounded-2xl p-6" data-testid="ah-perf-signed-out">
        <h2 className="text-lg font-semibold mb-1">Performance tracking</h2>
        <p className="text-sm text-muted-foreground">Sign in to record AH value bets and track lifetime ROI.</p>
      </section>
    );
  }

  return (
    <section className="bg-card/50 border border-border rounded-2xl p-6">
      <div className="flex flex-wrap items-baseline justify-between mb-4 gap-3">
        <h2 className="text-lg font-semibold">Performance tracking</h2>
        <div className="flex gap-2 text-xs">
          {[
            { k: 0, label: "Lifetime" },
            { k: 7, label: "7d" },
            { k: 30, label: "30d" },
            { k: 90, label: "90d" },
          ].map((opt) => (
            <button key={opt.k} onClick={() => setRange(opt.k)}
                    data-testid={`ah-range-${opt.k}`}
                    className={`px-3 py-1 rounded border ${range === opt.k
                      ? "bg-foreground text-background border-foreground" : "bg-card/40 text-muted-foreground border-border hover:border-foreground/40"}`}>
              {opt.label}
            </button>
          ))}
        </div>
      </div>

      {error && <div className="text-rose-300 text-sm">{error}</div>}
      {!data ? (
        <div className="text-sm text-muted-foreground/60" data-testid="ah-perf-loading">Loading…</div>
      ) : data.summary.total_settled_bets === 0 ? (
        <div className="rounded-lg border border-dashed border-border p-4 text-sm text-muted-foreground"
             data-testid="ah-perf-empty">
          No settled AH bets yet for this range.  Record value bets from the
          analyse panel and settle them to start tracking your edge.
        </div>
      ) : (
        <>
          <SummaryGrid s={data.summary} />
          <RollupSection title="By league" rows={data.by_league} keyName="league" />
          <RollupSection title="By risk tier" rows={data.by_tier} keyName="tier" />
        </>
      )}
    </section>
  );
}


function SummaryGrid({ s }) {
  const cards = [
    { label: "Total bets", value: s.total_settled_bets, testId: "ah-sum-bets" },
    { label: "Hit rate", value: `${s.hit_rate_pct.toFixed(1)}%`, testId: "ah-sum-hit" },
    { label: "ROI", value: `${s.roi_pct >= 0 ? "+" : ""}${s.roi_pct.toFixed(2)}%`,
      testId: "ah-sum-roi", tone: s.roi_pct >= 0 ? "text-emerald-300" : "text-rose-300" },
    { label: "P&L", value: `${s.gross_pnl >= 0 ? "+" : ""}${s.gross_pnl.toFixed(2)}`,
      testId: "ah-sum-pnl", tone: s.gross_pnl >= 0 ? "text-emerald-300" : "text-rose-300" },
    { label: "Avg CLV", value: s.avg_clv_pct == null ? "—" : `${s.avg_clv_pct >= 0 ? "+" : ""}${s.avg_clv_pct.toFixed(2)}%`,
      testId: "ah-sum-clv" },
  ];
  return (
    <div className="grid grid-cols-2 sm:grid-cols-5 gap-3 mb-6">
      {cards.map((c) => (
        <div key={c.label} className="rounded-xl bg-card/40 border border-border p-3" data-testid={c.testId}>
          <div className="text-xs uppercase tracking-wide text-muted-foreground">{c.label}</div>
          <div className={`text-xl font-semibold mt-1 ${c.tone || ""}`}>{c.value}</div>
        </div>
      ))}
    </div>
  );
}


function RollupSection({ title, rows, keyName }) {
  const items = Object.entries(rows || {});
  if (!items.length) return null;
  return (
    <div className="mt-4">
      <div className="text-xs uppercase tracking-wide font-semibold text-muted-foreground mb-2">{title}</div>
      <div className="rounded-xl border border-border overflow-hidden">
        <table className="w-full text-sm">
          <thead>
            <tr className="bg-card/50 text-left text-xs text-muted-foreground">
              <th className="px-3 py-2">{keyName === "league" ? "League" : "Tier"}</th>
              <th className="px-3 py-2">Bets</th>
              <th className="px-3 py-2">Hit rate</th>
              <th className="px-3 py-2">ROI</th>
              <th className="px-3 py-2">P&amp;L</th>
            </tr>
          </thead>
          <tbody>
            {items.sort((a, b) => b[1].bets - a[1].bets).map(([name, row]) => (
              <tr key={name} className="border-t border-border" data-testid={`ah-${keyName}-row-${name}`}>
                <td className="px-3 py-2 font-medium">{name}</td>
                <td className="px-3 py-2">{row.bets}</td>
                <td className="px-3 py-2">{row.hit_rate_pct.toFixed(1)}%</td>
                <td className={`px-3 py-2 ${row.roi_pct >= 0 ? "text-emerald-300" : "text-rose-300"}`}>
                  {row.roi_pct >= 0 ? "+" : ""}{row.roi_pct.toFixed(2)}%
                </td>
                <td className={`px-3 py-2 ${row.pnl >= 0 ? "text-emerald-300" : "text-rose-300"}`}>
                  {row.pnl >= 0 ? "+" : ""}{row.pnl.toFixed(2)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}


// ── Calibration card ───────────────────────────────────────────────────

function CalibrationCard() {
  const { user, token } = useAuth();
  const [bins, setBins] = useState(null);

  useEffect(() => {
    if (!user) return;
    let cancel = false;
    (async () => {
      try {
        const res = await axios.get(`${API}/asian-handicap/calibration`,
          { headers: { Authorization: `Bearer ${token}` } });
        if (!cancel) setBins(res.data.bins || {});
      } catch (_e) { /* swallow */ }
    })();
    return () => { cancel = true; };
  }, [user, token]);

  if (!user) return null;
  if (!bins || !Object.keys(bins).length) {
    return (
      <section className="bg-card/50 border border-border rounded-2xl p-6" data-testid="ah-calib-empty">
        <h2 className="text-lg font-semibold mb-1">Confidence calibration</h2>
        <p className="text-sm text-muted-foreground">
          Once you have ≥10 settled bets we&apos;ll plot cover-probability
          buckets vs actual hit rate so you can see whether the engine&apos;s
          confidence is well calibrated.
        </p>
      </section>
    );
  }

  return (
    <section className="bg-card/50 border border-border rounded-2xl p-6">
      <h2 className="text-lg font-semibold mb-1">Confidence calibration</h2>
      <p className="text-sm text-muted-foreground mb-4">
        Each row groups bets by predicted cover probability (10-pct
        buckets) and compares to realised hit rate.  Calibration error
        should hover near 0% — sustained positive means under-confidence,
        sustained negative means over-confidence.
      </p>
      <div className="rounded-xl border overflow-hidden">
        <table className="w-full text-sm">
          <thead>
            <tr className="bg-card/50 text-left text-xs text-muted-foreground">
              <th className="px-3 py-2">Bucket</th>
              <th className="px-3 py-2">Bets</th>
              <th className="px-3 py-2">Expected</th>
              <th className="px-3 py-2">Realised</th>
              <th className="px-3 py-2">Δ</th>
            </tr>
          </thead>
          <tbody>
            {Object.entries(bins).map(([label, b]) => (
              <tr key={label} className="border-t border-border" data-testid={`ah-calib-bin-${label}`}>
                <td className="px-3 py-2 font-mono">{label}</td>
                <td className="px-3 py-2">{b.bets}</td>
                <td className="px-3 py-2">{b.expected_pct.toFixed(1)}%</td>
                <td className="px-3 py-2">{b.hit_rate_pct.toFixed(1)}%</td>
                <td className={`px-3 py-2 ${Math.abs(b.calibration_error_pct) <= 5
                                ? "text-emerald-300" : "text-rose-300"}`}>
                  {b.calibration_error_pct >= 0 ? "+" : ""}{b.calibration_error_pct.toFixed(1)}%
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}


// ── Small bits ─────────────────────────────────────────────────────────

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


function MarginBar({ label, pct }) {
  return (
    <div className="flex items-center gap-2 text-xs">
      <div className="w-16 text-right text-muted-foreground">{label}</div>
      <div className="flex-1 h-3 bg-card/40 rounded overflow-hidden">
        <div className="h-full bg-emerald-500" style={{ width: `${Math.min(100, pct)}%` }} />
      </div>
      <div className="w-12 text-right font-mono">{pct.toFixed(1)}%</div>
    </div>
  );
}
