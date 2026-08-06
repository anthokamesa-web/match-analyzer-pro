// Iter 145 — Confidence Trend analytics page.
//
// Public (logged-in) page that surfaces hit-rate drift across the most
// active leagues over a configurable window.  Each league row shows
// its 30-day sparkline plus a "drift" badge highlighting last-7d
// performance vs the full-window baseline.  Lets the team spot
// regressions before they get reported by users.

import { useEffect, useState } from "react";
import axios from "axios";
import { toast } from "sonner";
import TopNav from "../components/TopNav";
import ConfidenceTrendSparkline from "../components/ConfidenceTrendSparkline";
import { API } from "../App";
import { Card, CardContent } from "../components/ui/card";
import { Button } from "../components/ui/button";
import { Loader2, TrendingDown, TrendingUp, Activity } from "lucide-react";
import { countryToFlag } from "../lib/countryFlag";

const WINDOWS = [14, 30, 60, 90];

const driftTone = (d) =>
  d >= 3
    ? "text-emerald-300 bg-emerald-500/10 border-emerald-500/30"
    : d <= -3
    ? "text-rose-300 bg-rose-500/10 border-rose-500/30"
    : "text-muted-foreground bg-white/[0.04] border-white/10";

const AnalyticsConfidenceTrendPage = () => {
  const [days, setDays] = useState(30);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setData(null);
    axios
      .get(`${API}/analytics/confidence-trend?days=${days}&limit=20`)
      .then((r) => { if (!cancelled) setData(r.data); })
      .catch(() => { if (!cancelled) toast.error("Couldn't load analytics"); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [days]);

  const leagues = data?.leagues || [];

  // Pre-sort: largest drift magnitude first so regressions float up.
  const sorted = [...leagues].sort(
    (a, b) => Math.abs(b.drift_pp) - Math.abs(a.drift_pp)
  );

  return (
    <div className="min-h-screen bg-background text-foreground">
      <TopNav />
      <div className="max-w-6xl mx-auto px-4 py-6">
        <header className="mb-6">
          <h1
            className="text-3xl font-black tracking-tight flex items-center gap-2"
            data-testid="analytics-trend-title"
          >
            <Activity className="w-6 h-6 text-emerald-400" />
            Confidence Trend
          </h1>
          <p className="text-sm text-muted-foreground mt-1 max-w-2xl">
            Per-league hit-rate over time vs the model's average
            confidence.  Leagues whose last-7-day hit-rate has drifted
            away from the window baseline are surfaced first so we can
            spot regressions early.
          </p>
        </header>

        {/* Window selector */}
        <div className="flex items-center gap-2 mb-6 flex-wrap">
          <span className="text-xs uppercase tracking-[0.14em] text-muted-foreground font-bold mr-1">
            Window
          </span>
          {WINDOWS.map((w) => (
            <Button
              key={w}
              variant={w === days ? "default" : "outline"}
              size="sm"
              onClick={() => setDays(w)}
              data-testid={`analytics-trend-window-${w}`}
              className="rounded-full"
            >
              {w}d
            </Button>
          ))}
        </div>

        {loading && (
          <div
            className="flex items-center gap-2 text-muted-foreground py-8"
            data-testid="analytics-trend-loading"
          >
            <Loader2 className="w-4 h-4 animate-spin" />
            Loading trend analytics…
          </div>
        )}

        {!loading && !sorted.length && (
          <Card className="border-white/10" data-testid="analytics-trend-empty">
            <CardContent className="p-8 text-center">
              <p className="text-base font-semibold mb-1">No settled samples in this window</p>
              <p className="text-sm text-muted-foreground">
                Try a longer window or wait for the next settlement run.
              </p>
            </CardContent>
          </Card>
        )}

        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          {sorted.map((lg) => {
            const flag = countryToFlag(lg.country) || "🌍";
            const Icon = lg.drift_pp > 0 ? TrendingUp : TrendingDown;
            return (
              <Card
                key={lg.league_id}
                className="border-white/10"
                data-testid={`analytics-trend-league-${lg.league_id}`}
              >
                <CardContent className="p-4">
                  <div className="flex items-start justify-between gap-2 mb-2">
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <span className="text-lg leading-none">{flag}</span>
                        <span className="font-bold truncate">{lg.league_name}</span>
                      </div>
                      <div className="text-[11px] text-muted-foreground mt-0.5">
                        {lg.country || "—"} · {lg.total_settled} settled · avg conf {lg.avg_confidence}%
                      </div>
                    </div>
                    <span
                      className={[
                        "inline-flex items-center gap-1 px-2 py-1 rounded-full border text-[11px] font-bold",
                        driftTone(lg.drift_pp),
                      ].join(" ")}
                      data-testid={`analytics-trend-drift-${lg.league_id}`}
                      title="Last 7 days vs full window"
                    >
                      <Icon className="w-3 h-3" />
                      {lg.drift_pp > 0 ? "+" : ""}{lg.drift_pp}pp
                    </span>
                  </div>
                  <ConfidenceTrendSparkline leagueId={lg.league_id} days={days} />
                  <div className="flex items-center gap-3 mt-2 text-[11px] text-muted-foreground">
                    <span>
                      Overall <strong className="text-emerald-300 font-tabular">{lg.overall_hit_rate}%</strong>
                    </span>
                    <span className="opacity-60">·</span>
                    <span>
                      Recent 7d <strong className="font-tabular">{lg.recent_hit_rate}%</strong>
                    </span>
                  </div>
                </CardContent>
              </Card>
            );
          })}
        </div>
      </div>
    </div>
  );
};

export default AnalyticsConfidenceTrendPage;
