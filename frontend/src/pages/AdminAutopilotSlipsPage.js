// 2026-12-II — Admin-only Autopilot slip explorer.
//
// Cross-user, read-only view of /api/admin/autopilot/slips.  Mirrors
// AdminUsersPage styling so admins move between admin tools without
// re-learning the chrome.  Non-admins are bounced to "/" via the
// `is_admin` guard so this page never renders for regular users.
//
// Read-only: the page NEVER places, reruns or mutates a slip.

import { useEffect, useState, useCallback, useMemo, Fragment } from "react";
import { useNavigate } from "react-router-dom";
import axios from "axios";
import { API } from "../App";
import { useAuth } from "../context/AuthContext";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Bot, Search, RefreshCcw, ChevronDown, ChevronRight, Clock,
  CheckCircle2, XCircle, AlertTriangle, Calendar, ListChecks, Users,
} from "lucide-react";
import TopNav from "../components/TopNav";
import { toast } from "sonner";

const fmtIsoDate = (d) => {
  // yyyy-mm-dd in UTC.
  if (!d) return "";
  const dt = typeof d === "string" ? new Date(d) : d;
  const y = dt.getUTCFullYear();
  const m = String(dt.getUTCMonth() + 1).padStart(2, "0");
  const dd = String(dt.getUTCDate()).padStart(2, "0");
  return `${y}-${m}-${dd}`;
};

const fmtTime = (iso) => {
  if (!iso) return "—";
  try {
    return new Date(iso).toLocaleTimeString(undefined, {
      hour: "2-digit", minute: "2-digit",
    });
  } catch { return "—"; }
};

const fmtOdds = (o) => {
  if (o == null) return "—";
  const n = Number(o);
  if (!Number.isFinite(n)) return "—";
  return n.toFixed(2);
};

const STATE_TONE = {
  placed:       "bg-emerald-500/20 text-emerald-200 border-emerald-500/40",
  settled:      "bg-emerald-500/20 text-emerald-200 border-emerald-500/40",
  failed:       "bg-rose-500/20 text-rose-200 border-rose-500/40",
  rejected:     "bg-rose-500/20 text-rose-200 border-rose-500/40",
  error:        "bg-rose-500/20 text-rose-200 border-rose-500/40",
  needs_review: "bg-amber-500/20 text-amber-200 border-amber-500/40",
  name_review:  "bg-amber-500/20 text-amber-200 border-amber-500/40",
};

const StatTile = ({ label, value, Icon, tone, testid }) => (
  <div className="nd-card p-4" data-testid={testid}>
    <div className="flex items-start justify-between gap-3">
      <div className="min-w-0">
        <p className="eyebrow">{label}</p>
        <p className={`mt-2 font-display font-bold text-2xl font-tabular ${tone || "text-foreground"}`}>
          {value}
        </p>
      </div>
      <div className="h-9 w-9 rounded-xl bg-muted flex items-center justify-center shrink-0">
        <Icon className="w-4 h-4 text-foreground" />
      </div>
    </div>
  </div>
);

export default function AdminAutopilotSlipsPage() {
  const { user: currentUser } = useAuth();
  const navigate = useNavigate();

  const [date, setDate] = useState(() => fmtIsoDate(new Date()));
  const [userSearch, setUserSearch] = useState("");
  const [stateFilter, setStateFilter] = useState("all");
  const [stageFilter, setStageFilter] = useState("");
  const [minLegs, setMinLegs] = useState(0);
  const [limit] = useState(100);

  const [slips, setSlips] = useState([]);
  const [summary, setSummary] = useState(null);
  const [nextCursor, setNextCursor] = useState(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState(null);

  const [expanded, setExpanded] = useState({});   // slip_id → true
  const [detailCache, setDetailCache] = useState({});
  const [loadingDetail, setLoadingDetail] = useState({});

  // Bounce non-admins back to the home page.
  useEffect(() => {
    if (currentUser && !currentUser.is_admin) navigate("/", { replace: true });
  }, [currentUser, navigate]);

  const params = useMemo(() => {
    const p = { date, limit };
    if (userSearch.trim()) p.user = userSearch.trim();
    if (stateFilter && stateFilter !== "all") p.state = stateFilter;
    if (stageFilter.trim()) p.stage = stageFilter.trim();
    if (Number(minLegs) > 0) p.min_legs = Number(minLegs);
    return p;
  }, [date, userSearch, stateFilter, stageFilter, minLegs, limit]);

  const load = useCallback(async (append = false, cursor = null) => {
    setLoading(true);
    setErr(null);
    try {
      const r = await axios.get(`${API}/admin/autopilot/slips`, {
        params: cursor ? { ...params, cursor } : params,
      });
      setSlips((prev) => append ? [...prev, ...r.data.slips] : r.data.slips);
      setSummary(r.data.summary);
      setNextCursor(r.data.next_cursor || null);
      if (!append) setExpanded({});
    } catch (e) {
      const detail = e?.response?.data?.detail || e.message;
      if (e?.response?.status === 403) {
        setErr("You don't have admin access.");
        toast.error("Admin access required");
      } else {
        setErr(typeof detail === "string" ? detail : "Failed to load slips");
      }
    } finally {
      setLoading(false);
    }
  }, [params]);

  useEffect(() => { load(false); }, [load]);

  const toggleRow = async (slipId) => {
    const was = !!expanded[slipId];
    setExpanded((prev) => ({ ...prev, [slipId]: !was }));
    if (!was && !detailCache[slipId]) {
      setLoadingDetail((prev) => ({ ...prev, [slipId]: true }));
      try {
        const r = await axios.get(
          `${API}/admin/autopilot/slips/${slipId}`,
        );
        setDetailCache((prev) => ({ ...prev, [slipId]: r.data }));
      } catch (e) {
        toast.error(e?.response?.data?.detail || "Failed to load slip");
      } finally {
        setLoadingDetail((prev) => ({ ...prev, [slipId]: false }));
      }
    }
  };

  // ── Render ────────────────────────────────────────────────────────

  return (
    <div className="min-h-screen bg-background">
      <TopNav />
      <main className="container py-6 sm:py-8"
            data-testid="admin-autopilot-slips-page">
        <div className="flex items-center justify-between gap-3 flex-wrap mb-6">
          <div>
            <h1 className="text-2xl sm:text-3xl font-display font-bold flex items-center gap-2">
              <Bot className="w-6 h-6 text-cyan-300" />
              Autopilot Slip Explorer
            </h1>
            <p className="text-sm text-muted-foreground mt-1">
              Cross-user, read-only view of Autopilot parlays for a single UTC day.
            </p>
          </div>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => load(false)}
            disabled={loading}
            data-testid="admin-ap-slips-refresh"
          >
            <RefreshCcw className={`w-4 h-4 mr-1.5 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </Button>
        </div>

        {/* Summary tiles */}
        {summary && (
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-3 mb-6">
            <StatTile label="Total slips" value={summary.total}
                      Icon={ListChecks}
                      testid="admin-ap-slips-stat-total" />
            <StatTile label="Placed" value={summary.placed || 0}
                      Icon={CheckCircle2} tone="text-emerald-300"
                      testid="admin-ap-slips-stat-placed" />
            <StatTile label="Failed" value={summary.failed || 0}
                      Icon={XCircle}
                      tone={(summary.failed || 0) > 0 ? "text-rose-300" : "text-foreground"}
                      testid="admin-ap-slips-stat-failed" />
            <StatTile label="Needs review" value={summary.needs_review || 0}
                      Icon={AlertTriangle}
                      tone={(summary.needs_review || 0) > 0 ? "text-amber-300" : "text-foreground"}
                      testid="admin-ap-slips-stat-needs-review" />
          </div>
        )}

        {/* Filter bar */}
        <div className="nd-card p-3 mb-4 flex flex-wrap items-end gap-2">
          <div className="min-w-[160px]">
            <label className="eyebrow text-[10px] mb-1 block flex items-center gap-1">
              <Calendar className="w-3 h-3" /> Date (UTC)
            </label>
            <Input
              type="date"
              value={date}
              onChange={(e) => setDate(e.target.value)}
              className="h-9"
              data-testid="admin-ap-slips-date"
            />
          </div>
          <div className="flex-1 min-w-[200px]">
            <label className="eyebrow text-[10px] mb-1 block">User (email or id)</label>
            <div className="relative">
              <Search className="absolute left-2.5 top-2.5 w-4 h-4 text-muted-foreground" />
              <Input
                placeholder="alice@example.com"
                value={userSearch}
                onChange={(e) => setUserSearch(e.target.value)}
                className="pl-8 h-9"
                data-testid="admin-ap-slips-user"
              />
            </div>
          </div>
          <div className="min-w-[140px]">
            <label className="eyebrow text-[10px] mb-1 block">State</label>
            <select
              value={stateFilter}
              onChange={(e) => setStateFilter(e.target.value)}
              className="bg-muted text-sm rounded-md px-2 py-1.5 border border-white/10 h-9 w-full"
              data-testid="admin-ap-slips-state"
            >
              <option value="all">All states</option>
              <option value="placed">Placed</option>
              <option value="failed">Failed</option>
              <option value="needs_review">Needs review</option>
              <option value="draft">Draft</option>
              <option value="queued">Queued</option>
              <option value="placing">Placing</option>
              <option value="validated">Validated</option>
              <option value="rejected">Rejected</option>
            </select>
          </div>
          <div className="min-w-[160px]">
            <label className="eyebrow text-[10px] mb-1 block">Stage</label>
            <Input
              placeholder="any"
              value={stageFilter}
              onChange={(e) => setStageFilter(e.target.value)}
              className="h-9"
              data-testid="admin-ap-slips-stage"
            />
          </div>
          <div className="min-w-[100px]">
            <label className="eyebrow text-[10px] mb-1 block">Min legs</label>
            <Input
              type="number"
              min="0"
              value={minLegs}
              onChange={(e) => setMinLegs(e.target.value)}
              className="h-9"
              data-testid="admin-ap-slips-min-legs"
            />
          </div>
        </div>

        {/* Per-user mini-summary — surfaces "which admin's parlay failed" at a glance */}
        {summary?.by_user?.length > 1 && (
          <div className="nd-card p-3 mb-4" data-testid="admin-ap-slips-by-user">
            <div className="flex items-center gap-2 mb-2">
              <Users className="w-4 h-4 text-muted-foreground" />
              <span className="text-xs font-semibold tracking-wide uppercase text-muted-foreground">
                By user ({summary.by_user.length})
              </span>
            </div>
            <div className="flex flex-wrap gap-2">
              {summary.by_user.map((u) => (
                <button
                  key={u.user_id || u.email}
                  type="button"
                  onClick={() => setUserSearch(u.email || u.user_id || "")}
                  className="text-xs px-2 py-1 rounded-md bg-muted/50 hover:bg-muted border border-white/5 font-mono flex items-center gap-2"
                  data-testid={`admin-ap-slips-by-user-${u.user_id}`}
                >
                  <span className="font-semibold">{u.email || u.user_id}</span>
                  <span className="text-muted-foreground">
                    {u.total} total
                  </span>
                  {u.placed > 0 && <span className="text-emerald-300">· {u.placed} placed</span>}
                  {u.failed > 0 && <span className="text-rose-300">· {u.failed} failed</span>}
                  {u.needs_review > 0 && <span className="text-amber-300">· {u.needs_review} review</span>}
                </button>
              ))}
            </div>
          </div>
        )}

        {/* Error */}
        {err && (
          <div className="nd-card p-3 mb-3 border-rose-500/40 bg-rose-500/[0.04] text-sm text-rose-200"
               data-testid="admin-ap-slips-error">
            {err}
          </div>
        )}

        {/* Slip table — card list for mobile-friendliness */}
        <div className="space-y-2" data-testid="admin-ap-slips-list">
          {slips.map((s) => {
            const isOpen = !!expanded[s.id];
            const detail = detailCache[s.id];
            const legs = detail?.legs || [];
            const stateTone = STATE_TONE[s.state] || "bg-muted text-muted-foreground border-white/10";
            return (
              <Fragment key={s.id}>
                <div className="nd-card p-3"
                     data-testid={`admin-ap-slips-row-${s.id}`}>
                  <div className="flex items-start gap-3 flex-wrap">
                    <button
                      type="button"
                      onClick={() => toggleRow(s.id)}
                      className="shrink-0 h-8 w-8 rounded-md bg-muted hover:bg-muted/70 flex items-center justify-center"
                      data-testid={`admin-ap-slips-toggle-${s.id}`}
                    >
                      {isOpen ? <ChevronDown className="w-4 h-4" />
                               : <ChevronRight className="w-4 h-4" />}
                    </button>
                    <div className="flex-1 min-w-0">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="font-mono text-sm font-semibold truncate"
                              data-testid={`admin-ap-slips-row-${s.id}-email`}>
                          {s.user_email || s.user_id || "—"}
                        </span>
                        {s.user_is_admin && (
                          <Badge variant="outline" className="text-[9px] py-0 px-1.5 border-emerald-500/40 text-emerald-200">
                            ADMIN
                          </Badge>
                        )}
                        <Badge className={`text-[10px] py-0 px-1.5 border ${stateTone}`}>
                          {(s.state || "unknown").toUpperCase()}
                        </Badge>
                        {s.stage && (
                          <Badge variant="outline" className="text-[10px] py-0 px-1.5 border-white/15">
                            {s.stage}
                          </Badge>
                        )}
                      </div>
                      <div className="text-[11px] text-muted-foreground mt-1 flex flex-wrap items-center gap-x-3 gap-y-0.5">
                        <span className="flex items-center gap-1">
                          <Clock className="w-3 h-3" />
                          {fmtTime(s.created_at)}
                        </span>
                        <span>· {s.legs_count ?? 0} leg{s.legs_count === 1 ? "" : "s"}</span>
                        <span>· stake {Number(s.stake || 0).toFixed(2)}</span>
                        <span>· odds {fmtOdds(s.combined_odds)}</span>
                        {s.trigger && <span>· trigger {s.trigger}</span>}
                        {s.placed_bet_id && (
                          <span className="font-mono text-emerald-300/80">· bet {s.placed_bet_id}</span>
                        )}
                      </div>
                      {s.message && (
                        <div className="text-[11px] mt-1.5 text-muted-foreground italic truncate"
                             data-testid={`admin-ap-slips-row-${s.id}-msg`}
                             title={s.message}>
                          "{s.message}"
                        </div>
                      )}
                    </div>
                  </div>

                  {/* Expandable leg list */}
                  {isOpen && (
                    <div className="mt-3 border-t border-white/5 pt-3"
                         data-testid={`admin-ap-slips-legs-${s.id}`}>
                      {loadingDetail[s.id] && (
                        <div className="text-xs text-muted-foreground">Loading legs…</div>
                      )}
                      {!loadingDetail[s.id] && legs.length === 0 && (
                        <div className="text-xs text-muted-foreground italic">
                          No legs recorded on this slip.
                        </div>
                      )}
                      {legs.length > 0 && (
                        <div className="space-y-1.5">
                          {legs.map((lg, i) => (
                            <div key={`${s.id}-${i}`}
                                 className="flex items-start gap-2 text-xs font-mono flex-wrap"
                                 data-testid={`admin-ap-slips-leg-${s.id}-${i}`}>
                              <span className="w-6 shrink-0 text-muted-foreground">
                                {i + 1}.
                              </span>
                              <span className="flex-1 min-w-0 truncate">
                                {lg.home_team || "?"}
                                <span className="text-muted-foreground"> vs </span>
                                {lg.away_team || "?"}
                              </span>
                              <span className="text-cyan-200">
                                {lg.market_label || "—"}
                              </span>
                              <span className="text-foreground">
                                {lg.pick ?? "—"}
                                {lg.line != null && <span className="text-muted-foreground"> ({lg.line})</span>}
                              </span>
                              <span className="text-foreground font-semibold">
                                {fmtOdds(lg.odds)}
                              </span>
                              {lg.started && (
                                <Badge className="text-[9px] py-0 px-1 bg-amber-500/20 text-amber-200 border-amber-500/40">
                                  STARTED
                                </Badge>
                              )}
                              {lg.outcome && (
                                <Badge className={`text-[9px] py-0 px-1 ${
                                  lg.outcome === "hit"
                                    ? "bg-emerald-500/20 text-emerald-200 border-emerald-500/40"
                                    : lg.outcome === "miss"
                                    ? "bg-rose-500/20 text-rose-200 border-rose-500/40"
                                    : "bg-muted text-muted-foreground border-white/10"
                                }`}>
                                  {lg.outcome.toUpperCase()}
                                </Badge>
                              )}
                              {lg.failure_reason && (
                                <span className="text-rose-300 text-[10px] italic">
                                  · {lg.failure_reason}
                                </span>
                              )}
                              {lg.miss_reason && (
                                <span className="text-amber-300 text-[10px] italic">
                                  · miss: {lg.miss_reason}
                                </span>
                              )}
                            </div>
                          ))}
                        </div>
                      )}
                      {detail?.skipped_selections?.length > 0 && (
                        <div className="mt-3 text-[11px] text-muted-foreground">
                          <div className="font-semibold uppercase tracking-wide mb-1">
                            Skipped candidates ({detail.skipped_selections.length})
                          </div>
                          <div className="space-y-0.5 font-mono">
                            {detail.skipped_selections.slice(0, 20).map((sk, i) => (
                              <div key={i} className="truncate">
                                {sk.home_team || "?"} vs {sk.away_team || "?"}
                                <span className="text-rose-300">
                                  {" "}· {sk.reason || sk.failure_reason || "skipped"}
                                </span>
                              </div>
                            ))}
                          </div>
                        </div>
                      )}
                      {detail?.timeline?.length > 0 && (
                        <details className="mt-3">
                          <summary className="text-[11px] text-muted-foreground cursor-pointer select-none">
                            Timeline ({detail.timeline.length} events)
                          </summary>
                          <div className="mt-2 space-y-0.5 text-[10px] font-mono">
                            {detail.timeline.map((t, i) => (
                              <div key={i} className="flex items-start gap-2">
                                <span className="text-muted-foreground w-28 shrink-0">
                                  {fmtTime(t.at)}
                                </span>
                                <span className="text-cyan-200">{t.state || t.stage}</span>
                                <span className="text-muted-foreground truncate">
                                  {t.note || ""}
                                </span>
                              </div>
                            ))}
                          </div>
                        </details>
                      )}
                    </div>
                  )}
                </div>
              </Fragment>
            );
          })}

          {!loading && slips.length === 0 && (
            <div className="nd-card p-6 text-center text-sm text-muted-foreground"
                 data-testid="admin-ap-slips-empty">
              No Autopilot slips match these filters.
            </div>
          )}
        </div>

        {/* Load older */}
        {nextCursor && (
          <div className="flex justify-center mt-4">
            <Button
              variant="outline"
              size="sm"
              disabled={loading}
              onClick={() => load(true, nextCursor)}
              data-testid="admin-ap-slips-load-older"
            >
              Load older
            </Button>
          </div>
        )}
      </main>
    </div>
  );
}
