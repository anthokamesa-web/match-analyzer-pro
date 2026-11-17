/**
 * BetwayPlacedHistory — Iter 296
 *
 * "Placed bet history" section rendered under Settings → Betway.
 * Pulls the unified, cursor-paginated feed from
 * ``GET /api/betway/history`` (Bet Slip + Autopilot + X5 + T20,
 * confirmed bets only — failed / rejected / booking-only / dry-run
 * jobs are excluded on the server).
 *
 * Features
 *   • Refresh button — always starts a fresh page (reset cursor).
 *   • Load older bets — appends the next cursor page.
 *   • Per-row header: source pill + date + stake + receipt +
 *     combined-odds + slip hit-tracker.
 *   • Each leg row renders team names, pick, odds, live score when
 *     the fixture is in play, and a per-leg HitTrackerBadge
 *     (hit / miss / void / live / pending / unknown).
 *
 * data-testid conventions
 *   betway-history-root, betway-history-refresh, betway-history-load-more,
 *   betway-history-empty, betway-history-error,
 *   betway-history-row-{index}, betway-history-row-source-{index},
 *   betway-history-row-stake-{index}, betway-history-row-receipt-{index}
 */
import { useCallback, useEffect, useState } from "react";
import axios from "axios";
import { API } from "../App";
import { Button } from "../components/ui/button";
import { Badge } from "../components/ui/badge";
import HitTrackerBadge from "../components/HitTrackerBadge";
import { History, RefreshCw, ChevronDown, Receipt } from "lucide-react";
import { toast } from "sonner";

const PAGE_SIZE = 10;

const SOURCE_PILL = {
  slip:      { label: "Bet Slip",  cls: "bg-cyan-500/10 text-cyan-400 border-cyan-500/30" },
  autopilot: { label: "Autopilot", cls: "bg-indigo-500/10 text-indigo-400 border-indigo-500/30" },
  x5:        { label: "X5",        cls: "bg-emerald-500/10 text-emerald-400 border-emerald-500/30" },
  t20:       { label: "T20",       cls: "bg-amber-500/10 text-amber-400 border-amber-500/30" },
};

const _fmtDate = (iso) => {
  if (!iso) return "—";
  try {
    const d = new Date(iso);
    return d.toLocaleString(undefined, {
      year: "numeric", month: "short", day: "2-digit",
      hour: "2-digit", minute: "2-digit",
    });
  } catch {
    return iso;
  }
};

const _odds = (v) => {
  if (v == null || isNaN(Number(v))) return "—";
  const n = Number(v);
  return n > 10 ? n.toFixed(2) : n.toFixed(3);
};

export default function BetwayPlacedHistory() {
  const [items, setItems] = useState([]);
  const [cursor, setCursor] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [loadedOnce, setLoadedOnce] = useState(false);

  const _fetchPage = useCallback(async (opts = {}) => {
    const reset = !!opts.reset;
    setLoading(true);
    setError(null);
    try {
      const params = { limit: PAGE_SIZE };
      if (!reset && cursor) params.before = cursor;
      const { data } = await axios.get(`${API}/betway/history`, { params });
      const incoming = Array.isArray(data.items) ? data.items : [];
      setItems((prev) => (reset ? incoming : [...prev, ...incoming]));
      setCursor(data.next_before || null);
      setLoadedOnce(true);
    } catch (e) {
      const msg = e.response?.data?.detail || e.message || String(e);
      setError(String(msg));
      if (reset) toast.error("Couldn't load bet history");
    } finally {
      setLoading(false);
    }
  }, [cursor]);

  useEffect(() => {
    _fetchPage({ reset: true });
  }, []); // run once on mount

  const refresh = () => {
    setCursor(null);
    _fetchPage({ reset: true });
  };

  return (
    <div
      data-testid="betway-history-root"
      className="rounded-xl border border-border bg-card/40 p-4 md:p-6 space-y-4"
    >
      <div className="flex items-start justify-between gap-3">
        <div className="flex items-center gap-2">
          <History className="w-5 h-5 text-muted-foreground" />
          <div>
            <h2 className="font-display text-lg font-semibold">Placed bet history</h2>
            <div className="text-xs text-muted-foreground mt-0.5">
              Every confirmed Betway bet across Bet Slip, Autopilot, X5 and T20.
              Failed and booking-only slips are hidden.
            </div>
          </div>
        </div>
        <Button
          size="sm"
          variant="outline"
          onClick={refresh}
          disabled={loading}
          data-testid="betway-history-refresh"
          className="h-8 rounded-full px-3 text-xs"
        >
          <RefreshCw className={`w-3.5 h-3.5 mr-1 ${loading ? "animate-spin" : ""}`} />
          Refresh
        </Button>
      </div>

      {error && (
        <div
          data-testid="betway-history-error"
          className="text-xs text-rose-400 bg-rose-500/5 border border-rose-500/20 rounded-lg px-3 py-2"
        >
          {error}
        </div>
      )}

      {loadedOnce && items.length === 0 && !loading && (
        <div
          data-testid="betway-history-empty"
          className="text-xs text-muted-foreground bg-muted/40 border border-border rounded-lg px-3 py-6 text-center"
        >
          No placed bets yet — your Betway history will show up here.
        </div>
      )}

      <div className="space-y-3">
        {items.map((row, i) => {
          const pill = SOURCE_PILL[row.source] || SOURCE_PILL.slip;
          return (
            <div
              key={`${row.source}-${row.id}-${i}`}
              data-testid={`betway-history-row-${i}`}
              className="rounded-lg border border-border bg-background/40 p-3 space-y-2"
            >
              <div className="flex items-center justify-between gap-2 flex-wrap">
                <div className="flex items-center gap-2 flex-wrap">
                  <Badge
                    data-testid={`betway-history-row-source-${i}`}
                    className={`border text-[10px] ${pill.cls}`}
                    variant="outline"
                  >
                    {pill.label}
                  </Badge>
                  <span className="text-xs text-muted-foreground">
                    {_fmtDate(row.placed_at)}
                  </span>
                  <HitTrackerBadge tracker={row.slip_tracker || "pending"} />
                </div>
                <div className="flex items-center gap-3 text-xs">
                  <span className="text-muted-foreground">Stake</span>
                  <span
                    data-testid={`betway-history-row-stake-${i}`}
                    className="font-tabular font-semibold"
                  >
                    ${Number(row.stake || 0).toFixed(2)}
                  </span>
                  {row.combined_odds ? (
                    <>
                      <span className="text-muted-foreground">@</span>
                      <span className="font-tabular">{_odds(row.combined_odds)}</span>
                    </>
                  ) : null}
                </div>
              </div>

              {row.receipt && (
                <div className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
                  <Receipt className="w-3 h-3" />
                  <span>Receipt</span>
                  <span
                    data-testid={`betway-history-row-receipt-${i}`}
                    className="font-tabular text-foreground break-all"
                  >
                    {row.receipt}
                  </span>
                </div>
              )}

              <div className="space-y-1">
                {(row.legs || []).map((lg, j) => {
                  const score =
                    lg.score_home != null && lg.score_away != null
                      ? `${lg.score_home}–${lg.score_away}`
                      : null;
                  return (
                    <div
                      key={j}
                      data-testid={`betway-history-row-${i}-leg-${j}`}
                      className="flex items-center justify-between gap-2 rounded-md bg-muted/30 px-2 py-1.5 text-xs"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="truncate font-medium">
                          {lg.home_team || "—"} vs {lg.away_team || "—"}
                        </div>
                        <div className="truncate text-[10px] text-muted-foreground">
                          {lg.market_label || "Match Result"} · {lg.pick || "—"}
                          {lg.odds ? ` · ${_odds(lg.odds)}` : ""}
                        </div>
                      </div>
                      <div className="flex items-center gap-2 shrink-0">
                        {score ? (
                          <span
                            data-testid={`betway-history-row-${i}-leg-${j}-score`}
                            className="font-tabular text-[11px] text-foreground"
                          >
                            {score}
                          </span>
                        ) : null}
                        <HitTrackerBadge tracker={lg.tracker || "pending"} />
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          );
        })}
      </div>

      {cursor && (
        <div className="flex justify-center pt-1">
          <Button
            size="sm"
            variant="outline"
            onClick={() => _fetchPage({ reset: false })}
            disabled={loading}
            data-testid="betway-history-load-more"
            className="h-8 rounded-full px-4 text-xs"
          >
            <ChevronDown className="w-3.5 h-3.5 mr-1" />
            {loading ? "Loading…" : "Load older bets"}
          </Button>
        </div>
      )}
    </div>
  );
}
