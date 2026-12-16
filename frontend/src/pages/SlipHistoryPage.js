// Slip History page — 2026-12-II (ticket #SLIP-HIST-1)
//
// Unified view of Betway slips (betway_bets) + Autopilot parlays
// (auto_parlay_slips) for the logged-in user. Filter chips for
// status + source, expandable rows that fetch the leg detail,
// "Load older" paging, and "Re-add to Bet Slip" that funnels legs
// into the existing BetSlipContext.bulkAddPicks pipeline exactly
// the way TargetPayoutPage does.
import { useEffect, useState, useCallback, useMemo } from "react";
import { useNavigate } from "react-router-dom";
import axios from "axios";
import { toast } from "sonner";
import {
  ArrowLeft, ChevronDown, ChevronUp, Loader2, PlusCircle,
  Receipt, Bot, Filter,
} from "lucide-react";
import { Button } from "../components/ui/button";
import { Badge } from "../components/ui/badge";
import { StatusBadge, mapStatusToVariant } from "../components/ui-kit/StatusBadge";
import { useAuth } from "../context/AuthContext";
import { useBetSlip } from "../context/BetSlipContext";

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;

const STATUS_CHIPS = [
  { value: "all", label: "All" },
  { value: "placed", label: "Placed" },
  { value: "failed", label: "Failed" },
];

const SOURCE_CHIPS = [
  { value: "all", label: "Both" },
  { value: "slip", label: "Bet Slip" },
  { value: "autopilot", label: "Autopilot" },
];

const STATUS_TONE = {
  placed: "bg-emerald-500/10 text-emerald-300 border-emerald-500/50",
  settled: "bg-emerald-500/10 text-emerald-300 border-emerald-500/50",
  failed: "bg-rose-500/10 text-rose-300 border-rose-500/50",
  error: "bg-rose-500/10 text-rose-300 border-rose-500/50",
  slip_verify_failed: "bg-rose-500/10 text-rose-300 border-rose-500/50",
  slip_build_failed: "bg-rose-500/10 text-rose-300 border-rose-500/50",
  needs_review: "bg-amber-500/10 text-amber-300 border-amber-500/50",
};

const PAGE_LIMIT = 25;


function useAuthHeaders() {
  const { token } = useAuth() || {};
  return useMemo(
    () => (token ? { Authorization: `Bearer ${token}` } : {}),
    [token]
  );
}


async function _loadBetwaySlips(headers, { status, before }) {
  const params = new URLSearchParams();
  params.set("limit", String(PAGE_LIMIT));
  if (status && status !== "all") params.set("status", status);
  if (before) params.set("before", before);
  try {
    const { data } = await axios.get(
      `${API}/betway/parlays?${params.toString()}`,
      { headers }
    );
    return (data.bets || []).map((b) => ({
      source: "slip",
      id: b.id,
      status: b.status,
      stage: b.stage,
      message: b.message,
      stake: b.stake,
      created_at: b.created_at,
      leg_count: (b.placed_selections || b.selections || []).length,
      combined_odds: (b.slip_odds || {}).combined_decimal || null,
    }));
  } catch (e) {
    console.warn("[slip-history] betway load failed", e);
    return [];
  }
}


async function _loadAutopilotSlips(headers, { status, before }) {
  const params = new URLSearchParams();
  params.set("limit", String(PAGE_LIMIT));
  if (before) params.set("before", before);
  try {
    const { data } = await axios.get(
      `${API}/autopilot/slips?${params.toString()}`,
      { headers }
    );
    const rows = (data.slips || data.items || []).map((s) => ({
      source: "autopilot",
      id: s.id,
      status: s.state || s.status,
      stage: s.stage,
      message: s.message,
      stake: s.stake,
      created_at: s.created_at,
      leg_count: (s.legs || []).length,
      combined_odds: s.combined_decimal || s.combined_odds || null,
    }));
    if (status === "placed") {
      return rows.filter((r) => ["placed", "settled"].includes(r.status));
    }
    if (status === "failed") {
      return rows.filter((r) =>
        ["failed", "error", "needs_review", "rejected"].includes(r.status)
      );
    }
    return rows;
  } catch (e) {
    console.warn("[slip-history] autopilot load failed", e);
    return [];
  }
}


export default function SlipHistoryPage() {
  const navigate = useNavigate();
  const headers = useAuthHeaders();
  const { bulkAddPicks, setDrawerOpen } = useBetSlip();

  const [statusFilter, setStatusFilter] = useState("all");
  const [sourceFilter, setSourceFilter] = useState("all");
  const [rows, setRows] = useState([]);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [hasMore, setHasMore] = useState(true);
  const [expanded, setExpanded] = useState({});   // {rowKey: legs | 'loading' | 'error'}
  const [reAdding, setReAdding] = useState(null); // rowKey being added

  const fetchPage = useCallback(
    async (before = null, replace = false) => {
      if (replace) setLoading(true);
      else setLoadingMore(true);
      try {
        const [slips, auto] = await Promise.all([
          sourceFilter === "autopilot"
            ? Promise.resolve([])
            : _loadBetwaySlips(headers, { status: statusFilter, before }),
          sourceFilter === "slip"
            ? Promise.resolve([])
            : _loadAutopilotSlips(headers, { status: statusFilter, before }),
        ]);
        const merged = [...slips, ...auto].sort(
          (a, b) => String(b.created_at || "").localeCompare(String(a.created_at || ""))
        );
        setHasMore(merged.length >= PAGE_LIMIT);
        setRows((prev) => (replace ? merged : [...prev, ...merged]));
      } finally {
        if (replace) setLoading(false);
        else setLoadingMore(false);
      }
    },
    [headers, statusFilter, sourceFilter]
  );

  useEffect(() => {
    setRows([]);
    setExpanded({});
    fetchPage(null, true);
    // deps intentionally omit fetchPage — resets the list each time
    // the user flips a filter chip.
  }, [statusFilter, sourceFilter]);

  const toggleRow = useCallback(
    async (row) => {
      const key = `${row.source}:${row.id}`;
      setExpanded((prev) => {
        if (prev[key] && prev[key] !== "loading" && prev[key] !== "error") {
          const copy = { ...prev };
          delete copy[key];
          return copy;
        }
        return { ...prev, [key]: "loading" };
      });
      try {
        const url =
          row.source === "slip"
            ? `${API}/betway/parlays/${row.id}/legs`
            : `${API}/autopilot/parlay/${row.id}/legs`;
        const { data } = await axios.get(url, { headers });
        setExpanded((prev) => ({ ...prev, [key]: data }));
      } catch (e) {
        setExpanded((prev) => ({ ...prev, [key]: "error" }));
      }
    },
    [headers]
  );

  const reAddToBetSlip = useCallback(
    async (row) => {
      const key = `${row.source}:${row.id}`;
      setReAdding(key);
      try {
        let detail = expanded[key];
        if (!detail || detail === "loading" || detail === "error") {
          const url =
            row.source === "slip"
              ? `${API}/betway/parlays/${row.id}/legs`
              : `${API}/autopilot/parlay/${row.id}/legs`;
          const { data } = await axios.get(url, { headers });
          detail = data;
          setExpanded((prev) => ({ ...prev, [key]: data }));
        }
        const legs = detail.legs || [];
        const [kept, skipped] = legs.reduce(
          (acc, lg) => {
            (lg.started ? acc[1] : acc[0]).push(lg);
            return acc;
          },
          [[], []]
        );
        if (kept.length === 0) {
          toast.error(
            `Nothing to add — all ${legs.length} leg(s) have already kicked off.`
          );
          return;
        }
        const picks = kept.map((lg) => ({
          // Map to the BetSlipContext pick shape — same mapping
          // TargetPayoutPage uses so dedupe + lint rules behave.
          fixture_id: lg.fixture_id || lg.match_id,
          match_id: lg.match_id,
          home_team: lg.home_team,
          away_team: lg.away_team,
          league: lg.league,
          country: lg.country,
          kickoff: lg.kickoff_utc,
          market_type: lg.market_label,
          prediction: lg.pick,
          line: lg.line,
          odds: lg.odds,
          confidence: lg.confidence,
          is_live: false,
          source: row.source === "slip" ? "slip_history_rebet" : "autopilot_history_rebet",
          source_id: row.id,
        }));
        const summary = bulkAddPicks(picks);
        setDrawerOpen(true);
        const skippedTotal = skipped.length + (summary.skipped_duplicates || 0);
        if (summary.added === 0) {
          toast.message(
            "Every pick was already on your BetSlip — nothing to add.",
            { description: `${skippedTotal} leg(s) skipped total.` }
          );
        } else {
          const parts = [`Added ${summary.added} leg(s) to BetSlip`];
          if (skipped.length)
            parts.push(`${skipped.length} already kicked off`);
          if (summary.skipped_duplicates)
            parts.push(`${summary.skipped_duplicates} duplicate(s) skipped`);
          toast.success(parts.join(" · "));
        }
      } catch (e) {
        toast.error(
          "Re-add failed: " + (e?.response?.data?.detail || e.message)
        );
      } finally {
        setReAdding(null);
      }
    },
    [bulkAddPicks, setDrawerOpen, expanded, headers]
  );

  const loadOlder = useCallback(() => {
    const last = rows[rows.length - 1];
    if (!last) return;
    fetchPage(last.created_at, false);
  }, [rows, fetchPage]);

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <div className="max-w-5xl mx-auto px-4 py-6 space-y-5">
        <header className="flex items-center gap-3 flex-wrap">
          <Button
            data-testid="slip-history-back"
            variant="ghost" size="sm"
            onClick={() => navigate(-1)}
            className="text-slate-400 hover:text-slate-100"
          >
            <ArrowLeft className="w-4 h-4 mr-1" />
            Back
          </Button>
          <h1 className="text-2xl font-semibold">Slip History</h1>
        </header>

        <div
          className="flex flex-wrap gap-3 items-center p-3 rounded-md border border-slate-800 bg-slate-900/60"
          data-testid="slip-history-filters"
        >
          <span className="text-xs text-slate-500 inline-flex items-center gap-1">
            <Filter className="w-3.5 h-3.5" /> status
          </span>
          {STATUS_CHIPS.map((c) => (
            <button
              key={c.value}
              type="button"
              data-testid={`status-chip-${c.value}`}
              onClick={() => setStatusFilter(c.value)}
              className={`px-3 py-1 rounded-full text-xs border transition-colors ${
                statusFilter === c.value
                  ? "bg-indigo-500/20 border-indigo-500/60 text-indigo-100"
                  : "bg-slate-950 border-slate-700 text-slate-300 hover:bg-slate-800"
              }`}
            >
              {c.label}
            </button>
          ))}
          <span className="mx-2 text-slate-700">·</span>
          <span className="text-xs text-slate-500">source</span>
          {SOURCE_CHIPS.map((c) => (
            <button
              key={c.value}
              type="button"
              data-testid={`source-chip-${c.value}`}
              onClick={() => setSourceFilter(c.value)}
              className={`px-3 py-1 rounded-full text-xs border transition-colors ${
                sourceFilter === c.value
                  ? "bg-indigo-500/20 border-indigo-500/60 text-indigo-100"
                  : "bg-slate-950 border-slate-700 text-slate-300 hover:bg-slate-800"
              }`}
            >
              {c.label}
            </button>
          ))}
        </div>

        {loading ? (
          <div className="text-slate-400 text-sm" data-testid="slip-history-loading">
            Loading your slips…
          </div>
        ) : rows.length === 0 ? (
          <div
            data-testid="slip-history-empty"
            className="text-slate-500 text-sm bg-slate-900/40 rounded-md border border-slate-800 p-6 text-center"
          >
            No slips match this filter.
          </div>
        ) : (
          <ul className="space-y-2" data-testid="slip-history-rows">
            {rows.map((row) => {
              const key = `${row.source}:${row.id}`;
              const open = expanded[key] && expanded[key] !== "loading"
                && expanded[key] !== "error";
              const detail = open ? expanded[key] : null;
              const Icon = row.source === "slip" ? Receipt : Bot;
              return (
                <li
                  key={key}
                  data-testid={`slip-row-${row.source}-${row.id}`}
                  className="app-card rounded-xl border border-border bg-card"
                >
                  <div className="p-3 flex items-start justify-between gap-3 flex-wrap">
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2 mb-1 flex-wrap">
                        <Icon className="w-4 h-4 text-muted-foreground shrink-0" />
                        <StatusBadge
                          status={mapStatusToVariant(row.status)}
                          label={row.status || "unknown"}
                          size="sm"
                        />
                        {row.stage && (
                          <span className="text-[10px] text-muted-foreground font-mono">
                            {row.stage}
                          </span>
                        )}
                        <span className="text-[10px] text-muted-foreground">
                          · {row.leg_count} leg{row.leg_count === 1 ? "" : "s"}
                        </span>
                        {row.combined_odds && (
                          <span className="text-[10px] text-success font-mono">
                            · @{Number(row.combined_odds).toFixed(2)}
                          </span>
                        )}
                        <span className="text-[10px] text-slate-500 ml-auto">
                          {new Date(row.created_at).toLocaleString()}
                        </span>
                      </div>
                      {row.message && (
                        <div className="text-xs text-slate-400 truncate">
                          {row.message}
                        </div>
                      )}
                    </div>
                    <div className="flex gap-2 shrink-0">
                      <Button
                        data-testid={`slip-row-readd-${row.source}-${row.id}`}
                        size="sm"
                        variant="outline"
                        disabled={reAdding === key}
                        onClick={() => reAddToBetSlip(row)}
                        className="h-8 border-emerald-500/50 bg-emerald-500/10 hover:bg-emerald-500/20 text-emerald-200"
                      >
                        {reAdding === key ? (
                          <><Loader2 className="w-3.5 h-3.5 mr-1 animate-spin" />Adding…</>
                        ) : (
                          <><PlusCircle className="w-3.5 h-3.5 mr-1" />Re-add</>
                        )}
                      </Button>
                      <Button
                        data-testid={`slip-row-expand-${row.source}-${row.id}`}
                        size="sm"
                        variant="outline"
                        onClick={() => toggleRow(row)}
                        className="h-8 border-slate-700 bg-slate-950 hover:bg-slate-800 text-slate-100"
                      >
                        {open ? (
                          <><ChevronUp className="w-3.5 h-3.5 mr-1" />Hide</>
                        ) : (
                          <><ChevronDown className="w-3.5 h-3.5 mr-1" />Legs</>
                        )}
                      </Button>
                    </div>
                  </div>
                  {expanded[key] === "loading" && (
                    <div className="px-3 pb-3 text-xs text-slate-500">
                      Loading legs…
                    </div>
                  )}
                  {expanded[key] === "error" && (
                    <div className="px-3 pb-3 text-xs text-rose-300">
                      Couldn't load legs for this slip.
                    </div>
                  )}
                  {detail && (
                    <div
                      data-testid={`slip-row-legs-${row.source}-${row.id}`}
                      className="px-3 pb-3 space-y-1.5 border-t border-slate-800 pt-3"
                    >
                      {(detail.legs || []).map((lg, idx) => (
                        <div
                          key={idx}
                          className="text-xs bg-slate-950/60 border border-slate-800 rounded-md p-2 flex items-start justify-between gap-2 flex-wrap"
                        >
                          <div className="min-w-0 flex-1">
                            <div className="text-slate-200">
                              {lg.home_team} vs {lg.away_team}{" "}
                              {lg.started && (
                                <span
                                  data-testid={`leg-started-${idx}`}
                                  className="text-[10px] text-amber-300 ml-1"
                                >
                                  (already kicked off)
                                </span>
                              )}
                            </div>
                            <div className="text-slate-500 truncate">
                              {lg.league} · {lg.country} ·{" "}
                              {lg.market_label} = {lg.pick}
                            </div>
                            {lg.failure_reason && (
                              <div className="text-[11px] text-amber-300 font-mono">
                                failure: {lg.failure_reason}
                              </div>
                            )}
                            {lg.miss_reason && (
                              <div className="text-[11px] text-slate-400">
                                miss: {lg.miss_reason}
                              </div>
                            )}
                          </div>
                          <div className="text-slate-400 font-mono shrink-0">
                            {lg.odds ? `@${Number(lg.odds).toFixed(2)}` : "—"}
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        )}

        {rows.length > 0 && hasMore && (
          <div className="flex justify-center">
            <Button
              data-testid="slip-history-load-older"
              variant="outline"
              size="sm"
              disabled={loadingMore}
              onClick={loadOlder}
              className="border-slate-700 bg-slate-950 hover:bg-slate-800 text-slate-100"
            >
              {loadingMore ? (
                <><Loader2 className="w-3.5 h-3.5 mr-1 animate-spin" />Loading…</>
              ) : (
                "Load older"
              )}
            </Button>
          </div>
        )}
      </div>
    </div>
  );
}
