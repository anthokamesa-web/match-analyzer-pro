import { useCallback, useEffect, useState } from "react";
import axios from "axios";
import { Card, CardContent } from "./ui/card";
import { Sparkles, Trophy, Layers, Calendar } from "lucide-react";

const API = process.env.REACT_APP_BACKEND_URL;

const RATE_COLOR = (r) =>
  r === null || r === undefined ? "text-neutral-400"
  : r >= 70 ? "text-emerald-300"
  : r >= 55 ? "text-amber-200"
  : r >= 45 ? "text-amber-400"
  : "text-red-300";

const StatBig = ({ label, value, hint, tone = "amber" }) => {
  const palette = {
    amber: "bg-amber-500/10 border-amber-500/30 text-amber-100",
    emerald: "bg-emerald-500/10 border-emerald-500/30 text-emerald-100",
    neutral: "bg-neutral-500/10 border-neutral-500/30 text-neutral-200",
  };
  return (
    <div className={`rounded-lg border px-4 py-3 ${palette[tone]}`}>
      <div className="text-[10px] uppercase tracking-widest opacity-70">{label}</div>
      <div className="text-2xl font-black tabular-nums leading-tight">
        {value === null || value === undefined ? "—" : value}
      </div>
      {hint && <div className="text-[10px] opacity-70 mt-1">{hint}</div>}
    </div>
  );
};

const Table = ({ rows, nameKey, extraCol, testId }) => {
  if (!rows || rows.length === 0) {
    return <div className="p-4 text-center text-[11px] text-amber-500/60 italic">No graded picks yet — check back after a settle pass.</div>;
  }
  return (
    <div className="overflow-x-auto max-h-96 overflow-y-auto rounded border border-amber-500/15">
      <table className="w-full text-[12px]" data-testid={testId}>
        <thead className="sticky top-0 bg-black/95 z-10">
          <tr className="text-amber-500/70 uppercase tracking-widest text-[10px]">
            <th className="text-left px-2 py-1.5">Name</th>
            {extraCol && <th className="text-left px-2 py-1.5">{extraCol.label}</th>}
            <th className="text-right px-2 py-1.5">Hits</th>
            <th className="text-right px-2 py-1.5">Miss</th>
            <th className="text-right px-2 py-1.5">Void</th>
            <th className="text-right px-2 py-1.5">Pend</th>
            <th className="text-right px-2 py-1.5">Graded</th>
            <th className="text-right px-2 py-1.5">Hit %</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i} className="border-t border-amber-500/10 odd:bg-black/40">
              <td className="px-2 py-1.5 text-amber-100 truncate max-w-[180px]">
                {r[nameKey] || "—"}
                {r.country && <span className="ml-1 text-[10px] text-amber-500/60">· {r.country}</span>}
              </td>
              {extraCol && (
                <td className="px-2 py-1.5 text-amber-500/80 text-[11px] uppercase tracking-widest">
                  {r[extraCol.key]}
                </td>
              )}
              <td className="px-2 py-1.5 text-right text-emerald-300 tabular-nums">{r.hits}</td>
              <td className="px-2 py-1.5 text-right text-red-300 tabular-nums">{r.misses}</td>
              <td className="px-2 py-1.5 text-right text-neutral-400 tabular-nums">{r.voids}</td>
              <td className="px-2 py-1.5 text-right text-amber-400 tabular-nums">{r.pending}</td>
              <td className="px-2 py-1.5 text-right text-amber-100 tabular-nums font-semibold">{r.graded}</td>
              <td className={`px-2 py-1.5 text-right tabular-nums font-bold ${RATE_COLOR(r.hit_rate_pct)}`}>
                {r.hit_rate_pct === null || r.hit_rate_pct === undefined ? "—" : `${r.hit_rate_pct}%`}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
};

export default function GoldAccuracyOverview({ token }) {
  const [data, setData] = useState(null);
  const [days, setDays] = useState(30);
  const [loading, setLoading] = useState(false);
  const [subTab, setSubTab] = useState("league");

  const fetchData = useCallback(async () => {
    if (!token) return;
    setLoading(true);
    try {
      const res = await axios.get(`${API}/api/gold/accuracy/overview`, {
        params: { days },
        headers: { Authorization: `Bearer ${token}` },
      });
      setData(res.data);
    } catch {
      setData(null);
    } finally {
      setLoading(false);
    }
  }, [days, token]);

  useEffect(() => { fetchData(); }, [fetchData]);

  const g = data?.global || {};
  const cats = data?.by_category || {};

  return (
    <Card
      className="border-amber-500/30 bg-gradient-to-br from-amber-950/30 via-black to-black"
      data-testid="gold-accuracy-overview"
    >
      <CardContent className="p-4">
        <div className="flex flex-col md:flex-row md:items-center md:justify-between gap-3 mb-4">
          <div>
            <div className="flex items-center gap-2 text-amber-300">
              <Sparkles className="w-5 h-5" />
              <h2 className="text-lg font-bold tracking-widest uppercase">
                GOLD Intelligence · Accuracy Tracker
              </h2>
            </div>
            <div className="text-[11px] text-amber-500/60 mt-1">
              Rolling {days}-day hit-rate of every GOLD daily pick — by league, market and category.
            </div>
          </div>
          <div className="flex gap-1">
            {[7, 14, 30, 60, 90].map((d) => (
              <button
                key={d}
                onClick={() => setDays(d)}
                className={`px-2 py-1 text-[11px] rounded uppercase tracking-widest font-semibold border transition-colors ${
                  d === days
                    ? "bg-amber-500/30 text-amber-100 border-amber-400"
                    : "bg-black/60 text-amber-500/70 border-amber-500/25 hover:bg-amber-500/10"
                }`}
                data-testid={`gold-accuracy-days-${d}`}
              >
                {d}d
              </button>
            ))}
          </div>
        </div>

        {loading && !data && (
          <div className="p-6 text-center text-amber-400 animate-pulse">Loading accuracy…</div>
        )}

        {data && (
          <>
            {/* Global stats */}
            <div className="grid grid-cols-2 md:grid-cols-6 gap-2 mb-4">
              <StatBig
                label="Overall Hit Rate"
                value={g.hit_rate_pct !== null ? `${g.hit_rate_pct}%` : "—"}
                hint={`${g.hits ?? 0}h / ${g.graded ?? 0} graded`}
                tone={(g.hit_rate_pct ?? 0) >= 70 ? "emerald" : "amber"}
              />
              <StatBig
                label="Picks of the Day"
                value={cats.main?.hit_rate_pct !== null ? `${cats.main?.hit_rate_pct}%` : "—"}
                hint={`${cats.main?.hits ?? 0}/${cats.main?.graded ?? 0} · ${cats.main?.total ?? 0} total`}
                tone={(cats.main?.hit_rate_pct ?? 0) >= 70 ? "emerald" : "amber"}
              />
              <StatBig
                label="Halftime"
                value={cats.halftime?.hit_rate_pct !== null ? `${cats.halftime?.hit_rate_pct}%` : "—"}
                hint={`${cats.halftime?.hits ?? 0}/${cats.halftime?.graded ?? 0} · ${cats.halftime?.total ?? 0} total`}
                tone={(cats.halftime?.hit_rate_pct ?? 0) >= 70 ? "emerald" : "amber"}
              />
              <StatBig
                label="Double Chance"
                value={cats.double_chance?.hit_rate_pct !== null ? `${cats.double_chance?.hit_rate_pct}%` : "—"}
                hint={`${cats.double_chance?.hits ?? 0}/${cats.double_chance?.graded ?? 0} · ${cats.double_chance?.total ?? 0} total`}
                tone={(cats.double_chance?.hit_rate_pct ?? 0) >= 70 ? "emerald" : "amber"}
              />
              <StatBig
                label="BTTS"
                value={cats.btts?.hit_rate_pct !== null ? `${cats.btts?.hit_rate_pct}%` : "—"}
                hint={`${cats.btts?.hits ?? 0}/${cats.btts?.graded ?? 0} · ${cats.btts?.total ?? 0} total`}
                tone={(cats.btts?.hit_rate_pct ?? 0) >= 70 ? "emerald" : "amber"}
              />
              <StatBig
                label="HT BTTS"
                value={cats.halftime_btts?.hit_rate_pct !== null ? `${cats.halftime_btts?.hit_rate_pct}%` : "—"}
                hint={`${cats.halftime_btts?.hits ?? 0}/${cats.halftime_btts?.graded ?? 0} · ${cats.halftime_btts?.total ?? 0} total`}
                tone={(cats.halftime_btts?.hit_rate_pct ?? 0) >= 70 ? "emerald" : "amber"}
              />
            </div>

            {/* Sub-tabs */}
            <div className="flex gap-1 mb-3 flex-wrap">
              {[
                { id: "league", label: "By League", icon: Trophy },
                { id: "market", label: "By Market", icon: Layers },
                { id: "day", label: "Daily Trend", icon: Calendar },
              ].map((t) => {
                const Icon = t.icon;
                const active = t.id === subTab;
                return (
                  <button
                    key={t.id}
                    onClick={() => setSubTab(t.id)}
                    data-testid={`gold-accuracy-tab-${t.id}`}
                    className={`flex items-center gap-2 px-3 py-1.5 rounded border transition-colors ${
                      active
                        ? "bg-amber-500/25 text-amber-100 border-amber-400"
                        : "bg-black/60 text-amber-500/70 border-amber-500/25 hover:bg-amber-500/10"
                    }`}
                  >
                    <Icon className="w-3.5 h-3.5" />
                    <span className="text-[11px] font-bold uppercase tracking-widest">{t.label}</span>
                  </button>
                );
              })}
            </div>

            {subTab === "league" && (
              <Table
                rows={data.by_league || []}
                nameKey="league_name"
                testId="gold-accuracy-league-table"
              />
            )}
            {subTab === "market" && (
              <Table
                rows={data.by_market || []}
                nameKey="market_type"
                extraCol={{ label: "Cat", key: "category" }}
                testId="gold-accuracy-market-table"
              />
            )}
            {subTab === "day" && (
              <Table
                rows={data.by_day || []}
                nameKey="date"
                testId="gold-accuracy-day-table"
              />
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}
