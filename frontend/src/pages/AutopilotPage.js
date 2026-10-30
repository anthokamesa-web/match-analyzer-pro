// Daily Autopilot page — 2026-10 redesign (ticket #288530).
//
// Layout only.  No betting / slip / parlay / X5 Rollover logic was touched.
// Every data-testid, every handler, every API call and the 30-second
// background refresh (`load(true)`) stay exactly as they were — the settings
// draft is kept in the parent so switching tabs preserves unsaved edits.
import { useEffect, useState, useCallback, useRef } from "react";
import axios from "axios";
import { useSearchParams } from "react-router-dom";
import { API } from "../App";
import { useAuth } from "../context/AuthContext";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { Label } from "../components/ui/label";
import { Badge } from "../components/ui/badge";
import { Switch } from "../components/ui/switch";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "../components/ui/tabs";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "../components/ui/alert-dialog";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "../components/ui/dialog";
import { AlertTriangle, Target, Layers, Repeat, BarChart3, Gauge, History } from "lucide-react";
import { toast } from "sonner";
import TopNav from "../components/TopNav";
import X5RolloverPanel from "./X5RolloverPanel";
import T20RolloverPanel from "./T20RolloverPanel";
import HitTrackerBadge from "../components/HitTrackerBadge";

const STATE_BADGE = {
  queued: { label: "Queued", cls: "bg-indigo-500/20 text-indigo-300" },
  placing: { label: "Placing", cls: "bg-amber-500/20 text-amber-300" },
  placed: { label: "Placed", cls: "bg-emerald-500/20 text-emerald-300" },
  settled: { label: "Settled", cls: "bg-emerald-600/30 text-emerald-200" },
  rejected: { label: "Rejected", cls: "bg-rose-500/20 text-rose-300" },
  failed: { label: "Failed", cls: "bg-rose-600/30 text-rose-200" },
  needs_review: { label: "Needs review", cls: "bg-amber-600/30 text-amber-200" },
  name_review: { label: "Name review", cls: "bg-sky-500/25 text-sky-200" },
};

const VALID_TABS = ["overview", "daily", "x5", "t20", "history"];

// ─────────────────────────────────────────────────────────────
// Live score + hit-tracker helpers for parlay legs (display only)
// ─────────────────────────────────────────────────────────────
// Mirrors the server-side `prediction_outcomes._judge` + the Schedule
// page's inline live-score chip so each parlay leg on the History tab
// shows the same badge language (hit / miss / live / pending / void).
// Pure display — no betting / slip logic touched.
const LIVE_STATUSES = new Set(["1H", "2H", "HT", "ET", "LIVE", "P", "BT"]);
const FINISHED_STATUSES = new Set(["FT", "AET", "PEN", "FINISHED"]);

function judgeLegClient(status, hg, ag, marketLabel, pick) {
  const m = (marketLabel || "").toLowerCase();
  const p = (pick || "").toUpperCase().trim();
  if (hg == null || ag == null) return null;
  const total = hg + ag;
  const btts = hg > 0 && ag > 0;
  // 1X2 / Match Result
  if (m.includes("1x2") || m.includes("match result") || m.includes("winner")) {
    const winner = hg > ag ? "1" : (ag > hg ? "2" : "X");
    if (["1", "2", "X"].includes(p)) return p === winner;
    if (p === "HOME") return winner === "1";
    if (p === "AWAY") return winner === "2";
    if (p === "DRAW") return winner === "X";
  }
  // Draw No Bet
  if (m.includes("dnb") || m.includes("draw no bet")) {
    if (hg === ag) return null;
    if (p === "1" || p === "HOME") return hg > ag;
    if (p === "2" || p === "AWAY") return ag > hg;
  }
  // BTTS
  if (m.includes("btts") || m.includes("both teams")) {
    if (["YES", "Y"].includes(p)) return btts;
    if (["NO", "N"].includes(p)) return !btts;
  }
  // Over / Under
  if (m.includes("over") || m.includes("under") || m.includes("goals")) {
    const cleaned = p.replace(",", ".").replace("_", " ");
    const num = parseFloat((cleaned.match(/\d+(\.\d+)?/) || [])[0]);
    if (!isNaN(num)) {
      if (cleaned.includes("OVER")) return total > num;
      if (cleaned.includes("UNDER")) return total < num;
    }
  }
  return null;
}

function trackerForLeg(matchDoc, leg) {
  if (!matchDoc) return "pending";
  const status = String(matchDoc.status || "").toUpperCase();
  const hg = matchDoc.goals_home ?? matchDoc.score?.home ?? null;
  const ag = matchDoc.goals_away ?? matchDoc.score?.away ?? null;
  if (FINISHED_STATUSES.has(status)) {
    const judged = judgeLegClient(status, hg, ag, leg.market_label, leg.pick);
    if (judged === true) return "hit";
    if (judged === false) return "miss";
    return "void";
  }
  if (LIVE_STATUSES.has(status)) return "live";
  return "pending";
}

function slipVerdict(trackers) {
  if (!trackers.length) return "pending";
  if (trackers.some(t => t === "miss")) return "miss";
  if (trackers.every(t => t === "hit")) return "hit";
  if (trackers.some(t => t === "live")) return "live";
  return "pending";
}

// Fetch each unique leg match_id once; also pull the live snapshot once
// (keyed by fixture_id) so we can surface the running minute next to the
// score chip, exactly like the Schedule page's FixtureRow.
function useLegMatchData(bets, auth) {
  const [matchById, setMatchById] = useState({});
  const [liveSnap, setLiveSnap] = useState({});
  const fetchedRef = useRef(new Set());

  // Build a stable key of unique leg match_ids so this effect doesn't
  // re-fire on unrelated `bets` reference changes (every 30s poll
  // returns a fresh array even when data is identical).
  const legIdsKey = (bets || [])
    .flatMap(b => (b.legs || []).map(l => l.match_id))
    .filter(Boolean)
    .sort()
    .join(",");

  useEffect(() => {
    const ids = legIdsKey ? legIdsKey.split(",") : [];
    const toFetch = ids.filter(id => !fetchedRef.current.has(id));
    if (!toFetch.length) return;
    toFetch.forEach(id => fetchedRef.current.add(id));
    let cancelled = false;
    (async () => {
      const results = await Promise.allSettled(
        toFetch.map(id => axios.get(`${API}/matches/${id}`, { headers: auth }))
      );
      if (cancelled) return;
      const next = {};
      results.forEach((r, i) => {
        next[toFetch[i]] = r.status === "fulfilled" ? r.value.data : null;
      });
      setMatchById(prev => ({ ...prev, ...next }));
    })();
    return () => { cancelled = true; };
  }, [legIdsKey, auth]);

  // Live snapshot — refreshes with the parent's 30s poll via `bets`.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const { data } = await axios.get(`${API}/live/snapshot`, { headers: auth });
        if (!cancelled) setLiveSnap(data?.fixtures || {});
      } catch { /* best-effort */ }
    })();
    return () => { cancelled = true; };
  }, [bets, auth]);

  return { matchById, liveSnap };
}

// Compact live-score + status chip reused from the Schedule page's
// FixtureRow styling. Shown inline next to each parlay leg.
const LegScoreChip = ({ match, liveFx }) => {
  if (!match) return null;
  const status = String(match.status || "").toUpperCase();
  const isLive = LIVE_STATUSES.has(status);
  const isFinished = FINISHED_STATUSES.has(status);
  const hg = match.goals_home ?? match.score?.home;
  const ag = match.goals_away ?? match.score?.away;
  const hasScore = hg != null && ag != null;
  const minute = liveFx?.minute;
  return (
    <span className="inline-flex items-center gap-1 ml-1 align-middle">
      {isLive && (
        <span
          className="inline-flex items-center gap-1 text-[9px] uppercase tracking-[0.14em] font-bold text-rose-200 bg-rose-500/20 border border-rose-500/40 rounded-full px-1.5 py-0.5"
          data-testid="leg-live-pill"
        >
          <span className="w-1 h-1 bg-rose-400 rounded-full animate-pulse" />
          LIVE
          {status === "HT" ? " · HT" : (minute != null ? ` · ${minute}'` : "")}
        </span>
      )}
      {hasScore && (
        <span
          className="font-bold font-tabular tabular-nums bg-white/5 border border-white/10 rounded px-1 py-0.5 text-[10px] text-slate-100"
          data-testid="leg-live-score"
        >
          {hg}-{ag}
        </span>
      )}
      {isFinished && !isLive && (
        <span className="text-[9px] uppercase tracking-[0.14em] text-slate-400 font-bold">
          {status === "FT" ? "FT" : status}
        </span>
      )}
    </span>
  );
};

export default function AutopilotPage() {
  const { token } = useAuth();
  const [params, setParams] = useSearchParams();
  const initialTab = VALID_TABS.includes(params.get("tab")) ? params.get("tab") : "overview";
  const [activeTab, setActiveTab] = useState(initialTab);

  const [config, setConfig] = useState(null);
  const [draft, setDraft] = useState(null);
  const [status, setStatus] = useState(null);
  const [candidates, setCandidates] = useState([]);
  const [candidatesEmptyReason, setCandidatesEmptyReason] = useState(null);
  const [bets, setBets] = useState([]);
  const [pnlBuckets, setPnlBuckets] = useState([]);
  const [balance, setBalance] = useState(null);
  const [x5Status, setX5Status] = useState(null); // for Overview mode cards + conflict banner
  const [refreshingBalance, setRefreshingBalance] = useState(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [ticking, setTicking] = useState(false);

  const auth = token ? { Authorization: `Bearer ${token}` } : {};

  // Live score + per-leg hit tracker data for the History tab. Pure
  // display — fetches match docs by match_id + a single /live/snapshot
  // to merge the running minute, same visual language as the Schedule
  // page's FixtureRow.
  const { matchById, liveSnap } = useLegMatchData(bets, auth);

  // Ticket #288530 - background=true is the 30s poll: keep the page on screen
  // (no "Loading autopilot..." swap), do not overwrite settings the user is
  // editing, and do not reset the selected tab.
  const load = useCallback(async (background = false) => {
    if (!background) setLoading(true);
    try {
      const [cfg, st, cands, bts, pnl, bal, x5] = await Promise.all([
        axios.get(`${API}/autopilot/config`, { headers: auth }),
        axios.get(`${API}/autopilot/status`, { headers: auth }),
        axios.get(`${API}/autopilot/candidates?limit=100`, { headers: auth }),
        axios.get(`${API}/autopilot/bets?limit=50`, { headers: auth }),
        axios.get(`${API}/autopilot/pnl-hourly`, { headers: auth }),
        axios.get(`${API}/autopilot/balance`, { headers: auth }).catch(() => ({ data: null })),
        axios.get(`${API}/x5-rollover/status`, { headers: auth }).catch(() => ({ data: null })),
      ]);
      setConfig(cfg.data);
      setDraft((d) => (background && d ? d : cfg.data));
      setStatus(st.data);
      setCandidates(cands.data.items || []);
      setCandidatesEmptyReason(cands.data.empty_reason || null);
      setBets(bts.data.items || []);
      setPnlBuckets(pnl.data.buckets || []);
      setBalance(bal.data);
      setX5Status(x5.data);
    } catch (e) {
      if (!background) toast.error("Failed to load autopilot: " + (e?.response?.data?.detail || e.message));
      else console.warn("[autopilot] background refresh failed:", e?.message);
    } finally {
      setLoading(false);
    }
  }, [token]);

  useEffect(() => { load(); const t = setInterval(() => load(true), 30000); return () => clearInterval(t); }, [load]);

  // Faster balance-only poll — surfaces header movement the instant a
  // bet settles without pulling the whole dashboard again.
  useEffect(() => {
    const t = setInterval(async () => {
      try {
        const { data } = await axios.get(`${API}/autopilot/balance`, { headers: auth });
        setBalance(data);
      } catch { /* best-effort */ }
    }, 15000);
    return () => clearInterval(t);
  }, [token]);

  // Tab <-> URL sync (preserves other query params).
  const changeTab = (next) => {
    setActiveTab(next);
    const nextParams = new URLSearchParams(params);
    nextParams.set("tab", next);
    setParams(nextParams, { replace: true });
  };

  const refreshBalance = async () => {
    setRefreshingBalance(true);
    try {
      const { data } = await axios.post(`${API}/autopilot/balance/refresh`, {}, { headers: auth });
      setBalance(data);
      if (data?.balance != null) {
        toast.success(`Balance: ${data.currency} ${data.balance.toFixed(2)}`);
      } else {
        toast.info(data?.message || "Balance refresh returned no value");
      }
    } catch (e) {
      toast.error("Balance refresh failed: " + (e?.response?.data?.detail || e.message));
    } finally {
      setRefreshingBalance(false);
    }
  };

  const toggleEnabled = async (checked) => {
    try {
      const { data } = await axios.post(`${API}/autopilot/config/enable`,
        { enabled: !!checked }, { headers: auth });
      setConfig(data); setDraft(data);
      toast.success(checked ? "Autopilot ARMED" : "Autopilot stopped");
      load();
    } catch (e) {
      toast.error("Toggle failed: " + (e?.response?.data?.detail || e.message));
    }
  };

  const saveConfig = async () => {
    if (!draft) return;
    setSaving(true);
    try {
      const { data } = await axios.post(`${API}/autopilot/config`, draft, { headers: auth });
      setConfig(data); setDraft(data);
      toast.success("Autopilot config saved");
      load();
    } catch (e) {
      toast.error("Save failed: " + (e?.response?.data?.detail || e.message));
    } finally { setSaving(false); }
  };

  const manualTick = async () => {
    setTicking(true);
    try {
      const { data } = await axios.post(`${API}/autopilot/tick`, {}, { headers: auth });
      if (data.placed_bet_id) {
        const c = data.candidate || {};
        toast.success(`Queued ${c.home_team} vs ${c.away_team} / ${c.market_type} ${c.pick_label}`);
      } else {
        toast.info("Tick skipped: " + (data.skip_reason || "no candidate"));
      }
      load();
    } catch (e) {
      toast.error("Tick failed: " + (e?.response?.data?.detail || e.message));
    } finally { setTicking(false); }
  };

  // ─── Needs-review resolver (ticket #288530 follow-up) ────────────
  // Two buttons on every needs_review row: "Bet was placed" /
  // "No bet was placed". Both pop a confirm reminding the user to
  // check Betway's My Bets first. "Not placed" marks the ticket
  // REJECTED (frees dedup + unblocks today's autopilot). "Placed"
  // marks it PLACED so the normal settler takes over.
  const [reviewTarget, setReviewTarget] = useState(null); // { bet, outcome }
  const [reviewSubmitting, setReviewSubmitting] = useState(false);

  // ─── Name-review resolver (ticket 288530-NR) ─────────────────────
  // Clicking a "Name review" row opens a dialog asking, per team,
  // whether our team name matches a Betway name from that page.
  // The user picks the matching Betway name from a dropdown of the
  // games the bot saw, or types the exact Betway name in a free
  // text box.  Confirmed pairs are stored in a shared
  // team_name_aliases collection, then the bet is retried once if
  // kickoff is still further out than the user's kickoff lead.
  const [nameReviewBet, setNameReviewBet] = useState(null);
  // Per-leg selections. For single-leg bets we still populate a 1-item array
  // using the top-level `request` + `candidate_games` so the UI code paths
  // merge. Each item: { home, away, homeMode, awayMode }.
  const [nameReviewLegSel, setNameReviewLegSel] = useState([]);
  const [nameReviewSubmitting, setNameReviewSubmitting] = useState(false);

  // Derive the list of review legs for a bet. Parlays expose
  // `name_review_legs[]` (each with home_team/away_team/market_label/pick/
  // candidate_games). Single-match bets expose a top-level `request` +
  // `candidate_games` — we wrap that into a 1-item array so one render path
  // handles both shapes.
  const getNameReviewLegs = (bet) => {
    if (!bet) return [];
    if (Array.isArray(bet.name_review_legs) && bet.name_review_legs.length) {
      return bet.name_review_legs;
    }
    const req = bet.request || {};
    return [{
      home_team: req.home_team,
      away_team: req.away_team,
      market_label: req.market_label,
      pick: req.pick,
      candidate_games: bet.candidate_games || [],
    }];
  };

  const openNameReview = (bet) => {
    setNameReviewBet(bet);
    const legs = getNameReviewLegs(bet);
    setNameReviewLegSel(legs.map(() => ({
      home: "", away: "", homeMode: "dropdown", awayMode: "dropdown",
    })));
  };

  const updateLegSel = (idx, patch) => {
    setNameReviewLegSel(prev => prev.map((s, i) => i === idx ? { ...s, ...patch } : s));
  };

  const confirmNameReview = async () => {
    if (!nameReviewBet) return;
    const legs = getNameReviewLegs(nameReviewBet);
    const aliases = [];
    legs.forEach((leg, i) => {
      const sel = nameReviewLegSel[i] || {};
      if (sel.home && sel.home !== leg.home_team) {
        aliases.push({ our_name: leg.home_team, betway_name: sel.home });
      }
      if (sel.away && sel.away !== leg.away_team) {
        aliases.push({ our_name: leg.away_team, betway_name: sel.away });
      }
    });
    if (!aliases.length) {
      const anyFilled = nameReviewLegSel.some(s => s.home || s.away);
      if (!anyFilled) {
        toast.error("Pick or type the Betway spelling for at least one team.");
        return;
      }
      // The user confirmed every name they filled already matches — just
      // retry without a new alias. Send a trivial pair so the backend
      // proceeds; it strips identical pairs itself.
      const firstLeg = legs[0] || {};
      aliases.push({ our_name: firstLeg.home_team || "x", betway_name: firstLeg.home_team || "x" });
    }
    setNameReviewSubmitting(true);
    try {
      const { data } = await axios.post(
        `${API}/autopilot/bets/${nameReviewBet.id}/resolve-name-review`,
        { aliases },
        { headers: auth },
      );
      if (data.retried) {
        toast.success(`Saved ${data.aliases_saved?.length || 0} alias(es) — retrying bet.`);
      } else {
        toast.info(data.message || "kicked off before review");
      }
      setNameReviewBet(null);
      load();
    } catch (e) {
      toast.error("Resolve failed: " + (e?.response?.data?.detail || e.message));
    } finally {
      setNameReviewSubmitting(false);
    }
  };

  const confirmReview = async () => {
    if (!reviewTarget) return;
    const { bet, outcome } = reviewTarget;
    setReviewSubmitting(true);
    try {
      await axios.post(
        `${API}/autopilot/bets/${bet.id}/resolve-review`,
        { outcome },
        { headers: auth },
      );
      toast.success(
        outcome === "placed"
          ? "Marked as placed — settlement will track it."
          : "Marked as not placed — autopilot can resume today."
      );
      setReviewTarget(null);
      load();
    } catch (e) {
      toast.error("Resolve failed: " + (e?.response?.data?.detail || e.message));
    } finally {
      setReviewSubmitting(false);
    }
  };

  if (loading) {
    return (
      <div className="min-h-screen bg-slate-950">
        <TopNav />
        <div className="p-10 text-slate-300">Loading autopilot…</div>
      </div>
    );
  }

  const s = status?.summary || {};
  const running = !!status?.running;
  const dailyOn = !!config?.enabled;
  const parlayOn = !!config?.parlay_mode_enabled;
  const x5Cfg = x5Status?.config || {};
  const x5Today = x5Status?.today || null;
  const x5On = !!x5Cfg.enabled;
  const bothOn = dailyOn && x5On;

  return (
    <div className="min-h-screen bg-background text-foreground">
      <TopNav />
      <div className="max-w-5xl mx-auto px-5 md:px-8 pt-10 md:pt-14 pb-24 space-y-10">
        {/* ── Page header — v3 Linear-clean, master switch to the right ── */}
        <div className="flex flex-col sm:flex-row sm:items-end sm:justify-between gap-4">
          <div>
            <div
              className="text-[11px] uppercase inline-flex items-center gap-2 mb-3"
              style={{
                color: "var(--v3-text-3)",
                letterSpacing: "0.14em",
                fontFamily: "var(--v3-font-mono)",
              }}
            >
              <span
                className="h-1 w-1 rounded-full"
                style={{ background: running ? "#22c55e" : "var(--v3-text-4)" }}
              />
              Autopilot · {status?.today}
            </div>
            <h1
              className="text-4xl md:text-5xl"
              data-testid="autopilot-title"
              style={{ fontWeight: 500, letterSpacing: "-0.045em", lineHeight: 1.05 }}
            >
              Daily Autopilot
            </h1>
            <p
              className="mt-4 max-w-xl text-[14px] leading-relaxed"
              style={{ color: "var(--v3-text-2)" }}
            >
              Scans today's schedule every {config?.scan_interval_minutes || 15}&nbsp;min, sizes each
              stake with Kelly, stops at ${config?.daily_loss_stop} daily loss.
            </p>
          </div>
          <div className="flex items-center gap-4">
            <span
              className="text-[11px] uppercase inline-flex items-center gap-1.5"
              style={{
                color: running ? "#22c55e" : "var(--v3-text-3)",
                letterSpacing: "0.12em",
                fontFamily: "var(--v3-font-mono)",
                fontWeight: 500,
              }}
            >
              <span
                className="h-1.5 w-1.5 rounded-full"
                style={{
                  background: running ? "#22c55e" : "var(--v3-text-4)",
                  boxShadow: running ? "0 0 6px #22c55e" : "none",
                }}
              />
              {running ? "Running" : "Stopped"}
            </span>
            <Switch
              checked={!!config?.enabled}
              onCheckedChange={toggleEnabled}
              data-testid="autopilot-master-switch"
            />
          </div>
        </div>

        {/* ── Tabs — v3 hairline-underline rail ── */}
        <Tabs value={activeTab} onValueChange={changeTab} className="w-full">
          <div className="-mx-4 px-4 overflow-x-auto scrollbar-hide">
            <TabsList
              className="h-auto w-full justify-start bg-transparent border-0 p-0 inline-flex gap-8 rounded-none"
              style={{ borderBottom: "1px solid var(--v3-line)" }}
              data-testid="autopilot-tabs"
            >
              <TabsTrigger
                value="overview"
                className="relative px-0 pb-3 pt-0 rounded-none bg-transparent data-[state=active]:bg-transparent data-[state=active]:shadow-none text-[13px] gap-1.5 text-[color:var(--v3-text-3)] data-[state=active]:text-[color:var(--v3-text)] after:absolute after:left-0 after:right-0 after:-bottom-px after:h-px after:bg-transparent data-[state=active]:after:bg-[color:var(--v3-text)]"
                data-testid="autopilot-tab-overview"
              >
                <Gauge className="h-[14px] w-[14px]" strokeWidth={1.75} /> Overview
              </TabsTrigger>
              <TabsTrigger
                value="daily"
                className="relative px-0 pb-3 pt-0 rounded-none bg-transparent data-[state=active]:bg-transparent data-[state=active]:shadow-none text-[13px] gap-1.5 text-[color:var(--v3-text-3)] data-[state=active]:text-[color:var(--v3-text)] after:absolute after:left-0 after:right-0 after:-bottom-px after:h-px after:bg-transparent data-[state=active]:after:bg-[color:var(--v3-text)]"
                data-testid="autopilot-tab-daily"
              >
                <Target className="h-[14px] w-[14px]" strokeWidth={1.75} /> Daily
              </TabsTrigger>
              <TabsTrigger
                value="x5"
                className="relative px-0 pb-3 pt-0 rounded-none bg-transparent data-[state=active]:bg-transparent data-[state=active]:shadow-none text-[13px] gap-1.5 text-[color:var(--v3-text-3)] data-[state=active]:text-[color:var(--v3-text)] after:absolute after:left-0 after:right-0 after:-bottom-px after:h-px after:bg-transparent data-[state=active]:after:bg-[color:var(--v3-text)]"
                data-testid="autopilot-tab-x5"
              >
                <Repeat className="h-[14px] w-[14px]" strokeWidth={1.75} /> X5
              </TabsTrigger>
              <TabsTrigger
                value="t20"
                className="relative px-0 pb-3 pt-0 rounded-none bg-transparent data-[state=active]:bg-transparent data-[state=active]:shadow-none text-[13px] gap-1.5 text-[color:var(--v3-text-3)] data-[state=active]:text-[color:var(--v3-text)] after:absolute after:left-0 after:right-0 after:-bottom-px after:h-px after:bg-transparent data-[state=active]:after:bg-[color:var(--v3-text)]"
                data-testid="autopilot-tab-t20"
              >
                <Repeat className="h-[14px] w-[14px]" strokeWidth={1.75} /> T20
              </TabsTrigger>
              <TabsTrigger
                value="history"
                className="relative px-0 pb-3 pt-0 rounded-none bg-transparent data-[state=active]:bg-transparent data-[state=active]:shadow-none text-[13px] gap-1.5 text-[color:var(--v3-text-3)] data-[state=active]:text-[color:var(--v3-text)] after:absolute after:left-0 after:right-0 after:-bottom-px after:h-px after:bg-transparent data-[state=active]:after:bg-[color:var(--v3-text)]"
                data-testid="autopilot-tab-history"
              >
                <History className="h-4 w-4" /> History
              </TabsTrigger>
            </TabsList>
          </div>

          {/* ─────────────────────── OVERVIEW ─────────────────────── */}
          <TabsContent value="overview" className="space-y-6 mt-4">
            {status?.stop_reason && !running ? (
              <Card className="bg-rose-950/30 border-rose-500/40">
                <CardContent className="py-3 px-4 text-rose-300 text-sm" data-testid="autopilot-stop-reason">
                  ⛔ Autopilot stopped: {status.stop_reason}
                </CardContent>
              </Card>
            ) : null}

            {bothOn ? (
              <Card className="bg-amber-950/30 border-amber-500/40" data-testid="autopilot-conflict-banner">
                <CardContent className="py-3 px-4 flex items-start gap-3">
                  <AlertTriangle className="h-5 w-5 text-amber-300 flex-shrink-0 mt-0.5" />
                  <div className="text-amber-200 text-sm">
                    <div className="font-semibold">Both Daily Autopilot and X5 Rollover are ON.</div>
                    <div className="text-amber-300/80 mt-0.5">
                      They share the Betway slip and can compete for the same stake. Keep one on at a time
                      unless you're intentionally running them in parallel.
                    </div>
                  </div>
                </CardContent>
              </Card>
            ) : null}

            {/* Betway balance (unchanged content, same testids) */}
            <Card className="bg-gradient-to-br from-emerald-950/50 to-slate-900 border-emerald-500/30" data-testid="betway-balance-widget">
              <CardContent className="p-5 flex items-center justify-between flex-wrap gap-3">
                <div>
                  <div className="text-emerald-300 text-xs uppercase tracking-wider font-semibold">Live Betway Balance</div>
                  <div className="flex items-baseline gap-2 mt-1">
                    <span className="text-white text-4xl font-bold tabular-nums" data-testid="betway-balance-value">
                      {balance?.balance != null ? `${balance.currency || "$"} ${Number(balance.balance).toFixed(2)}` : "— —"}
                    </span>
                    {balance?.updated_at ? (
                      <span className="text-slate-400 text-xs" data-testid="betway-balance-updated">
                        · {new Date(balance.updated_at).toLocaleTimeString()}
                      </span>
                    ) : null}
                  </div>
                  <div className="text-slate-400 text-xs mt-1">
                    {balance?.source === "auto_bet_placement"
                      ? "Captured right after your last auto-bet"
                      : balance?.source === "refresh"
                      ? "Live-scraped from Betway header"
                      : balance?.message || "Place a bet to seed, or refresh now"}
                  </div>
                </div>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={refreshBalance}
                  disabled={refreshingBalance}
                  data-testid="betway-balance-refresh-btn"
                >
                  {refreshingBalance ? "Reading…" : "Refresh"}
                </Button>
              </CardContent>
            </Card>

            {/* Summary tiles */}
            <div className="grid grid-cols-2 md:grid-cols-5 gap-4">
              <Card className="bg-slate-900 border-slate-800"><CardContent className="p-4">
                <div className="text-slate-400 text-xs">Queued today</div>
                <div className="text-white text-2xl font-bold" data-testid="autopilot-kpi-queued">{s.bets_queued || 0}</div>
              </CardContent></Card>
              <Card className="bg-slate-900 border-slate-800"><CardContent className="p-4">
                <div className="text-slate-400 text-xs">Placed</div>
                <div className="text-emerald-300 text-2xl font-bold" data-testid="autopilot-kpi-placed">{s.bets_placed || 0}</div>
              </CardContent></Card>
              <Card className="bg-slate-900 border-slate-800"><CardContent className="p-4">
                <div className="text-slate-400 text-xs">Realised P&amp;L</div>
                <div className={`text-2xl font-bold ${(s.realised_pnl || 0) >= 0 ? "text-emerald-300" : "text-rose-300"}`} data-testid="autopilot-kpi-pnl">
                  ${(s.realised_pnl || 0).toFixed(2)}
                </div>
              </CardContent></Card>
              <Card className="bg-slate-900 border-slate-800"><CardContent className="p-4">
                <div className="text-slate-400 text-xs">Daily loss (24h)</div>
                <div className="text-amber-300 text-2xl font-bold" data-testid="autopilot-kpi-loss">
                  ${(s.daily_realised_loss || 0).toFixed(2)}
                </div>
                <div className="text-slate-500 text-xs">of ${config?.daily_loss_stop} stop</div>
              </CardContent></Card>
              <Card className="bg-slate-900 border-slate-800"><CardContent className="p-4">
                <div className="text-slate-400 text-xs">Settled</div>
                <div className="text-white text-2xl font-bold" data-testid="autopilot-kpi-settled">
                  {(s.bets_settled_won || 0) + (s.bets_settled_lost || 0) + (s.bets_settled_void || 0)}
                </div>
                <div className="text-slate-500 text-xs">W {s.bets_settled_won || 0} · L {s.bets_settled_lost || 0}</div>
              </CardContent></Card>
            </div>

            {/* Mode status cards */}
            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
              <ModeStatusCard
                testid="mode-single"
                icon={<Target className="h-4 w-4" />}
                title="Single bets"
                on={dailyOn && !parlayOn}
                onLabel="On"
                offLabel={dailyOn ? "Off (parlay mode active)" : "Off"}
                detail={
                  dailyOn && !parlayOn
                    ? `${s.bets_placed || 0} placed · $${(s.realised_pnl || 0).toFixed(2)} today`
                    : "Flip the master switch and keep Parlay mode OFF to arm."
                }
              />
              <ModeStatusCard
                testid="mode-parlay"
                icon={<Layers className="h-4 w-4" />}
                title="Parlay mode"
                on={dailyOn && parlayOn}
                onLabel={`On · ${config?.parlay_legs ?? 3}-leg slips`}
                offLabel={parlayOn ? "Armed (master off)" : "Off"}
                detail={
                  parlayOn
                    ? `Stake $${Number(config?.parlay_stake ?? 0).toFixed(2)} / slip · one slip counts as one bet`
                    : "Off by default. 2–4 legs from different matches."
                }
              />
              <ModeStatusCard
                testid="mode-x5"
                icon={<Repeat className="h-4 w-4" />}
                title="X5 Rollover"
                on={x5On}
                onLabel={x5Today?.state ? `On · ${x5Today.state}` : "On"}
                offLabel="Off"
                detail={
                  x5Today
                    ? `${x5Today.date || ""} · stake $${Number(x5Today.stake ?? x5Cfg.current_stake ?? 0).toFixed(2)}`
                    : x5On
                      ? `Next stake $${Number(x5Cfg.current_stake ?? x5Cfg.starting_stake ?? 0).toFixed(2)}`
                      : "DC + HT 5-pick cascade. Independent of Parlay mode."
                }
              />
            </div>

            <PnlChart buckets={pnlBuckets} />
          </TabsContent>

          {/* ─────────────────────── DAILY AUTOPILOT ─────────────────────── */}
          <TabsContent value="daily" className="space-y-6 mt-4">
            <Card className="bg-slate-900 border-slate-800">
              <CardHeader className="flex-row items-center justify-between flex-wrap gap-3">
                <div>
                  <CardTitle className="text-white text-lg">Configuration</CardTitle>
                  <div className="text-xs text-slate-500 mt-1">
                    Scan interval, Kelly fraction, daily caps. Edits stay on screen while tabs switch — click Save to persist.
                  </div>
                </div>
                <div className="flex gap-2">
                  <Button variant="outline" size="sm" onClick={manualTick} disabled={ticking || !config?.enabled}
                    data-testid="autopilot-manual-tick">
                    {ticking ? "Ticking…" : "Run tick now"}
                  </Button>
                  <Button size="sm" onClick={saveConfig} disabled={saving} data-testid="autopilot-save-config">
                    {saving ? "Saving…" : "Save"}
                  </Button>
                </div>
              </CardHeader>
              <CardContent className="grid grid-cols-2 md:grid-cols-4 gap-4">
                <FormNum label="Min confidence (%)" value={draft?.min_confidence} onChange={v => setDraft({ ...draft, min_confidence: v })} testid="cfg-min-conf" />
                <FormNum label="Kelly fraction" value={draft?.kelly_fraction} step={0.05} onChange={v => setDraft({ ...draft, kelly_fraction: v })} testid="cfg-kelly" />
                <FormNum label="Bankroll ($)" value={draft?.bankroll} onChange={v => setDraft({ ...draft, bankroll: v })} testid="cfg-bankroll" />
                <FormNum label="Min stake ($)" value={draft?.min_stake} step={0.5} onChange={v => setDraft({ ...draft, min_stake: v })} testid="cfg-min-stake" />
                <FormNum label="Max stake ($)" value={draft?.max_stake} step={0.5} onChange={v => setDraft({ ...draft, max_stake: v })} testid="cfg-max-stake" />
                <FormNum label="Daily profit target ($)" value={draft?.daily_profit_target} onChange={v => setDraft({ ...draft, daily_profit_target: v })} testid="cfg-profit-target" />
                <FormNum label="Daily loss stop ($)" value={draft?.daily_loss_stop} onChange={v => setDraft({ ...draft, daily_loss_stop: v })} testid="cfg-loss-stop" />
                <FormNum label="Max bets / day" value={draft?.max_bets_per_day} step={1} onChange={v => setDraft({ ...draft, max_bets_per_day: v })} testid="cfg-max-bets" />
                <FormNum label="Scan interval (min)" value={draft?.scan_interval_minutes} step={1} onChange={v => setDraft({ ...draft, scan_interval_minutes: v })} testid="cfg-scan-min" />
                <div className="flex items-center gap-3 pt-6" data-testid="cfg-live-toggle">
                  <Switch
                    checked={!!draft?.include_live_fixtures}
                    onCheckedChange={v => setDraft({ ...draft, include_live_fixtures: !!v })}
                  />
                  <Label className="text-slate-300 text-sm cursor-pointer">
                    Scan live fixtures too <span className="text-slate-500">(in-play)</span>
                  </Label>
                </div>
              </CardContent>
            </Card>

            {/* Parlay mode — its own clearly separated section below Config */}
            <Card className="bg-slate-900 border-slate-800" data-testid="autopilot-parlay-card">
              <CardHeader className="flex-row items-center justify-between flex-wrap gap-3">
                <div>
                  <CardTitle className="text-white text-lg flex items-center gap-2">
                    <Layers className="h-4 w-4 text-indigo-300" /> Parlay mode
                  </CardTitle>
                  <div className="text-xs text-slate-500 mt-1 max-w-xl">
                    Off by default. When ON, each scan places one slip of 2–4 picks from different matches
                    instead of a single bet. One slip counts as one bet toward the daily cap. If any leg
                    can't be found on Betway the whole slip is skipped.
                  </div>
                </div>
                <div className="flex items-center gap-3" data-testid="cfg-parlay-toggle">
                  <Switch
                    checked={!!draft?.parlay_mode_enabled}
                    onCheckedChange={v => setDraft({ ...draft, parlay_mode_enabled: !!v })}
                  />
                  <Label className="text-slate-300 text-sm cursor-pointer">
                    {draft?.parlay_mode_enabled ? "ON" : "OFF"}
                  </Label>
                </div>
              </CardHeader>
              <CardContent className="grid grid-cols-2 md:grid-cols-4 gap-4">
                <FormNum
                  label="Legs per slip (2–4)"
                  value={draft?.parlay_legs}
                  step={1}
                  min={2}
                  max={4}
                  onChange={v => {
                    const n = Math.max(2, Math.min(4, Math.round(Number(v) || 3)));
                    setDraft({ ...draft, parlay_legs: n });
                  }}
                  testid="cfg-parlay-legs"
                  disabled={!draft?.parlay_mode_enabled}
                />
                <FormNum
                  label="Stake per slip ($)"
                  value={draft?.parlay_stake}
                  step={0.5}
                  onChange={v => setDraft({ ...draft, parlay_stake: v })}
                  testid="cfg-parlay-stake"
                  disabled={!draft?.parlay_mode_enabled}
                />
              </CardContent>
            </Card>

            {/* Candidates preview */}
            <Card className="bg-slate-900 border-slate-800">
              <CardHeader>
                <CardTitle className="text-white text-lg">
                  Next picks preview <span className="text-slate-400 text-sm">({candidates.length} shown, click "Save" after changing filters)</span>
                </CardTitle>
              </CardHeader>
              <CardContent className="p-0 overflow-x-auto">
                <table className="w-full text-sm">
                  <thead className="text-slate-400 text-left">
                    <tr className="border-b border-slate-800">
                      <th className="p-2">#</th><th>Match</th><th>League</th><th>Pick</th>
                      <th>Conf</th><th>Odds</th><th>Stake</th><th>Score</th><th>Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {candidates.map((c, i) => (
                      <tr key={c.dedup_key} className="border-b border-slate-800/50 hover:bg-slate-800/40">
                        <td className="p-2 text-slate-500">{i + 1}</td>
                        <td className="p-2 text-white">{c.home_team} <span className="text-slate-500">vs</span> {c.away_team}</td>
                        <td className="p-2 text-slate-400">{c.league}</td>
                        <td className="p-2 text-emerald-300">{c.market_type} / {c.pick_label}</td>
                        <td className="p-2 text-white">{c.confidence?.toFixed(1)}%</td>
                        <td className="p-2 text-slate-300">{c.estimated_odds?.toFixed(2)}</td>
                        <td className="p-2 text-amber-300">${c.stake?.toFixed(2)}</td>
                        <td className="p-2 text-slate-400">{c.score?.toFixed(1)}</td>
                        <td className="p-2">
                          {c.already_queued
                            ? <Badge className="bg-slate-700 text-slate-300">queued</Badge>
                            : <Badge className="bg-indigo-500/20 text-indigo-300">eligible</Badge>}
                        </td>
                      </tr>
                    ))}
                    {!candidates.length && (
                      <tr><td colSpan={9} className="p-6 text-center text-slate-500">
                        {candidatesEmptyReason
                          ? candidatesEmptyReason
                          : "No eligible candidates — lower min_confidence or widen allowed markets."}
                      </td></tr>
                    )}
                  </tbody>
                </table>
              </CardContent>
            </Card>
          </TabsContent>

          {/* ─────────────────────── X5 ROLLOVER ─────────────────────── */}
          <TabsContent value="x5" className="space-y-6 mt-4">
            <Card className="bg-slate-900 border-slate-800">
              <CardHeader className="flex-row items-center justify-between flex-wrap gap-3">
                <div>
                  <CardTitle className="text-white text-lg flex items-center gap-2">
                    <Repeat className="h-4 w-4 text-indigo-300" /> X5 Rollover
                  </CardTitle>
                  <div className="text-xs text-slate-500 mt-1 max-w-xl">
                    DC + HT 5-pick cascade on a fixed schedule. Independent of Daily Autopilot and Parlay mode.
                  </div>
                </div>
              </CardHeader>
              <CardContent className="pt-0">
                <X5RolloverPanel />
              </CardContent>
            </Card>
          </TabsContent>

          {/* ─────────────────────── T20 ROLLOVER ─────────────────────── */}
          <TabsContent value="t20" className="space-y-6 mt-4">
            <Card className="bg-slate-900 border-slate-800">
              <CardHeader className="flex-row items-center justify-between flex-wrap gap-3">
                <div>
                  <CardTitle className="text-white text-lg flex items-center gap-2">
                    <Repeat className="h-4 w-4 text-amber-300" /> Top 20 Elite Rollover
                  </CardTitle>
                  <div className="text-xs text-slate-500 mt-1 max-w-xl">
                    One parlay a day built from today's Top 20 Elite (New) list, then filtered through
                    Betway's supported-leagues verdict. Separate config, cycle, days and history from
                    X5 — turning this on does not affect X5 or Daily Autopilot.
                  </div>
                </div>
              </CardHeader>
              <CardContent className="pt-0">
                <T20RolloverPanel />
              </CardContent>
            </Card>
          </TabsContent>

          {/* ─────────────────────── HISTORY ─────────────────────── */}
          <TabsContent value="history" className="space-y-6 mt-4">
            <Card className="bg-slate-900 border-slate-800">
              <CardHeader>
                <CardTitle className="text-white text-lg">
                  Bets placed by autopilot today ({bets.length})
                </CardTitle>
              </CardHeader>
              <CardContent className="p-0 overflow-x-auto">
                <table className="w-full text-sm">
                  <thead className="text-slate-400 text-left">
                    <tr className="border-b border-slate-800">
                      <th className="p-2">State</th><th>Match</th><th>Pick</th>
                      <th>Stake</th><th>Odds</th><th>Message / stage</th><th>Created</th>
                      <th className="text-right pr-2">Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {bets.map(b => {
                      const req = b.request || {};
                      const sb = STATE_BADGE[b.state] || { label: b.state, cls: "bg-slate-700 text-slate-200" };
                      const isReview = b.state === "needs_review";
                      const isNameReview = b.state === "name_review";
                      // Parlay slips come in without a top-level `request`;
                      // their per-match detail lives on `legs[]`. Show one
                      // "Home vs Away · market / pick" line per leg so the
                      // row isn't blank.
                      const hasRequest = !!(req && (req.home_team || req.market_label));
                      const legs = Array.isArray(b.legs) ? b.legs : [];
                      const isParlay = !hasRequest && legs.length > 0;
                      // Per-leg trackers + overall slip verdict (display only).
                      const legTrackers = isParlay
                        ? legs.map(l => trackerForLeg(matchById[l.match_id], l))
                        : [];
                      const overallVerdict = isParlay ? slipVerdict(legTrackers) : null;
                      return (
                        <tr key={b.id} className="border-b border-slate-800/50 hover:bg-slate-800/40" data-testid={`autopilot-bet-row-${b.id}`}>
                          <td className="p-2 align-top"><Badge className={sb.cls}>{sb.label}</Badge></td>
                          <td className="p-2 text-white align-top">
                            {isParlay ? (
                              <div className="space-y-0.5" data-testid={`autopilot-bet-legs-${b.id}`}>
                                {legs.map((l, i) => {
                                  const match = matchById[l.match_id];
                                  const liveFx = match?.fixture_id ? liveSnap[String(match.fixture_id)] : null;
                                  return (
                                    <div key={i} className="text-xs leading-snug flex items-center flex-wrap gap-1">
                                      <span className="text-white">{l.home_team} vs {l.away_team}</span>
                                      <LegScoreChip match={match} liveFx={liveFx} />
                                      <span className="text-slate-500"> · </span>
                                      <span className="text-emerald-300">{l.market_label} / {l.pick}</span>
                                      <HitTrackerBadge tracker={legTrackers[i]} />
                                    </div>
                                  );
                                })}
                              </div>
                            ) : (
                              <>{req.home_team} vs {req.away_team}</>
                            )}
                          </td>
                          <td className="p-2 text-emerald-300 align-top">
                            {isParlay ? (
                              <div className="flex flex-col gap-1">
                                <span className="text-xs text-slate-400">
                                  {legs.length}-leg parlay
                                </span>
                                <HitTrackerBadge tracker={overallVerdict} />
                              </div>
                            ) : (
                              <>{req.market_label} / {req.pick}</>
                            )}
                          </td>
                          <td className="p-2 text-amber-300 align-top">${b.stake}</td>
                          <td className="p-2 text-slate-300 align-top">{isParlay ? (b.combined_odds ?? b.odds) : b.odds}</td>
                          <td className="p-2 text-slate-400 max-w-md truncate align-top">{b.message || b.stage || "—"}</td>
                          <td className="p-2 text-slate-500 align-top">{(b.created_at || "").slice(11, 19)} UTC</td>
                          <td className="p-2 text-right whitespace-nowrap align-top">
                            {isReview ? (
                              <div className="inline-flex gap-1.5">
                                <Button
                                  size="sm"
                                  className="h-7 px-2 text-xs bg-emerald-600 hover:bg-emerald-700 text-white"
                                  onClick={() => setReviewTarget({ bet: b, outcome: "placed" })}
                                  data-testid={`review-placed-btn-${b.id}`}
                                >
                                  Bet was placed
                                </Button>
                                <Button
                                  size="sm"
                                  variant="outline"
                                  className="h-7 px-2 text-xs border-rose-500/40 text-rose-300 hover:bg-rose-500/10"
                                  onClick={() => setReviewTarget({ bet: b, outcome: "not_placed" })}
                                  data-testid={`review-not-placed-btn-${b.id}`}
                                >
                                  No bet was placed
                                </Button>
                              </div>
                            ) : isNameReview ? (
                              <Button
                                size="sm"
                                className="h-7 px-2 text-xs bg-sky-600 hover:bg-sky-700 text-white"
                                onClick={() => openNameReview(b)}
                                data-testid={`name-review-btn-${b.id}`}
                              >
                                Review names
                              </Button>
                            ) : (
                              <span className="text-slate-700 text-xs">—</span>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                    {!bets.length && (
                      <tr><td colSpan={8} className="p-6 text-center text-slate-500">
                        No bets placed by autopilot yet today.
                      </td></tr>
                    )}
                  </tbody>
                </table>
              </CardContent>
            </Card>
          </TabsContent>
        </Tabs>
      </div>

      {/* Confirm dialog shared by both "Bet was placed" and "No bet was
          placed" actions on any Needs-review bet row. Reminds the user
          to check Betway's My Bets first — the whole point of the
          Needs-review state is Betway may have accepted the bet without
          confirming it to the autopilot. */}
      <AlertDialog
        open={!!reviewTarget}
        onOpenChange={(o) => { if (!o && !reviewSubmitting) setReviewTarget(null); }}
      >
        <AlertDialogContent
          className="bg-slate-900 border-slate-800 text-slate-100"
          data-testid="review-confirm-dialog"
        >
          <AlertDialogHeader>
            <AlertDialogTitle className="text-white">
              Check Betway My Bets first
            </AlertDialogTitle>
            <AlertDialogDescription className="text-slate-400 text-sm space-y-2">
              <div>
                Open <span className="text-amber-300 font-semibold">My Bets</span> on
                Betway and confirm whether this slip actually went through before
                clicking either option — getting it wrong here will either leave a
                real bet untracked or let autopilot place a second bet on top of it.
              </div>
              {reviewTarget && (
                <div className="pt-2 text-slate-300">
                  You are marking this bet as{" "}
                  <span className={
                    reviewTarget.outcome === "placed"
                      ? "text-emerald-300 font-semibold"
                      : "text-rose-300 font-semibold"
                  }>
                    {reviewTarget.outcome === "placed" ? "placed on Betway" : "NOT placed"}
                  </span>.
                  {reviewTarget.outcome === "not_placed" && (
                    <div className="text-slate-500 text-xs mt-1">
                      The match is freed for retry and Daily Autopilot, X5 Rollover
                      and Top-20 Rollover can carry on today.
                    </div>
                  )}
                  {reviewTarget.outcome === "placed" && (
                    <div className="text-slate-500 text-xs mt-1">
                      It will be tracked and settled like any other placed bet.
                    </div>
                  )}
                </div>
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel
              className="bg-slate-800 border-slate-700 text-slate-200 hover:bg-slate-700"
              data-testid="review-cancel-btn"
            >
              Cancel
            </AlertDialogCancel>
            <AlertDialogAction
              onClick={confirmReview}
              disabled={reviewSubmitting}
              className={
                reviewTarget?.outcome === "placed"
                  ? "bg-emerald-600 hover:bg-emerald-700 text-white"
                  : "bg-rose-600 hover:bg-rose-700 text-white"
              }
              data-testid="review-confirm-btn"
            >
              {reviewSubmitting
                ? "Working…"
                : reviewTarget?.outcome === "placed"
                  ? "Yes, it was placed"
                  : "Yes, it was NOT placed"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Name Review dialog — ticket 288530-NR.  Shown when the user
          clicks "Review names" on a NAME_REVIEW ticket.  Lists every
          game Betway rendered on the league page the bot searched and
          asks "Is <our name> the same as <Betway name>?" for each
          side.  The user may pick from the dropdown or type the
          exact Betway name in the free-text box. */}
      <Dialog open={!!nameReviewBet} onOpenChange={(o) => { if (!o && !nameReviewSubmitting) setNameReviewBet(null); }}>
        <DialogContent
          className="bg-slate-900 border-slate-800 text-slate-100 max-w-xl"
          data-testid="name-review-dialog"
        >
          <DialogHeader>
            <DialogTitle className="text-white">Confirm the Betway team names</DialogTitle>
            <DialogDescription className="text-slate-400 text-sm">
              Betway couldn't find one or more teams on the pages the bot
              searched. For each match below, pick the Betway-side spelling
              from the games Betway showed on that league page, or type it
              in. Confirmed pairs are saved so every future bet (and every
              account) picks them up.
            </DialogDescription>
          </DialogHeader>

          {nameReviewBet && (() => {
            const legs = getNameReviewLegs(nameReviewBet);
            const renderPicker = (sideLabel, ourName, candidates, value, setValue, mode, setMode, testPrefix) => (
              <div className="space-y-2 p-3 rounded-lg bg-slate-800/40 border border-slate-700">
                <div className="text-xs uppercase tracking-wider text-slate-400">{sideLabel}</div>
                <div className="text-sm text-slate-200">
                  Is{" "}
                  <span className="text-white font-semibold">{ourName}</span>{" "}
                  the same as…
                </div>
                <div className="flex items-center gap-2 text-xs">
                  <button
                    type="button"
                    className={`px-2 py-1 rounded ${mode === "dropdown" ? "bg-sky-600 text-white" : "bg-slate-700 text-slate-300"}`}
                    onClick={() => setMode("dropdown")}
                    data-testid={`${testPrefix}-mode-dropdown`}
                  >
                    Pick from page
                  </button>
                  <button
                    type="button"
                    className={`px-2 py-1 rounded ${mode === "typed" ? "bg-sky-600 text-white" : "bg-slate-700 text-slate-300"}`}
                    onClick={() => setMode("typed")}
                    data-testid={`${testPrefix}-mode-typed`}
                  >
                    Type Betway name
                  </button>
                </div>
                {mode === "dropdown" ? (
                  <select
                    value={value}
                    onChange={(e) => setValue(e.target.value)}
                    data-testid={`${testPrefix}-dropdown`}
                    className="w-full bg-slate-900 border border-slate-700 rounded px-2 py-2 text-sm text-slate-100"
                  >
                    <option value="">— pick a Betway name —</option>
                    {candidates.map(n => (<option key={n} value={n}>{n}</option>))}
                    {!candidates.length && (<option value="" disabled>No games were captured — switch to typed input.</option>)}
                  </select>
                ) : (
                  <Input
                    value={value}
                    onChange={(e) => setValue(e.target.value)}
                    placeholder="Exact Betway spelling"
                    data-testid={`${testPrefix}-typed`}
                    className="bg-slate-900 border-slate-700 text-slate-100 text-sm"
                  />
                )}
              </div>
            );
            return (
              <div className="space-y-4 py-2 max-h-[60vh] overflow-y-auto pr-1">
                {legs.map((leg, i) => {
                  const games = leg.candidate_games || [];
                  const candidates = Array.from(new Set(
                    games.flatMap(g => [g.home, g.away]).filter(Boolean)
                  )).sort();
                  const sel = nameReviewLegSel[i] || { home: "", away: "", homeMode: "dropdown", awayMode: "dropdown" };
                  return (
                    <div key={i} className="space-y-2" data-testid={`name-review-leg-${i}`}>
                      {legs.length > 1 && (
                        <div className="flex items-center justify-between text-xs text-slate-300">
                          <span className="font-semibold text-sky-300">
                            Leg {i + 1}: {leg.home_team} vs {leg.away_team}
                          </span>
                          {leg.market_label && (
                            <span className="text-emerald-300">
                              {leg.market_label}{leg.pick ? ` / ${leg.pick}` : ""}
                            </span>
                          )}
                        </div>
                      )}
                      {renderPicker(
                        "Home",
                        leg.home_team,
                        candidates,
                        sel.home,
                        (v) => updateLegSel(i, { home: v }),
                        sel.homeMode,
                        (m) => updateLegSel(i, { homeMode: m }),
                        `name-review-home-${i}`
                      )}
                      {renderPicker(
                        "Away",
                        leg.away_team,
                        candidates,
                        sel.away,
                        (v) => updateLegSel(i, { away: v }),
                        sel.awayMode,
                        (m) => updateLegSel(i, { awayMode: m }),
                        `name-review-away-${i}`
                      )}
                      {!!games.length && (
                        <div className="text-xs text-slate-500 pt-1">
                          Betway listed {games.length} game{games.length > 1 ? "s" : ""} on that page.
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            );
          })()}

          <DialogFooter>
            <Button
              variant="outline"
              className="bg-slate-800 border-slate-700 text-slate-200 hover:bg-slate-700"
              onClick={() => setNameReviewBet(null)}
              disabled={nameReviewSubmitting}
              data-testid="name-review-cancel-btn"
            >
              Cancel
            </Button>
            <Button
              className="bg-sky-600 hover:bg-sky-700 text-white"
              onClick={confirmNameReview}
              disabled={nameReviewSubmitting}
              data-testid="name-review-confirm-btn"
            >
              {nameReviewSubmitting ? "Saving…" : "Save & retry"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

// ──────────────────────────────────────────────────────────────
// Mode status card for the Overview tab
// ──────────────────────────────────────────────────────────────
const ModeStatusCard = ({ icon, title, on, onLabel, offLabel, detail, testid }) => (
  <Card
    className={`bg-slate-900 ${on ? "border-emerald-500/40" : "border-slate-800"}`}
    data-testid={testid}
  >
    <CardContent className="p-4">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2 text-slate-300 text-sm font-semibold">
          {icon} {title}
        </div>
        <Badge className={on ? "bg-emerald-500/20 text-emerald-300" : "bg-slate-700/60 text-slate-400"}>
          {on ? onLabel : offLabel}
        </Badge>
      </div>
      <div className="text-slate-400 text-xs mt-2">{detail}</div>
    </CardContent>
  </Card>
);

const FormNum = ({ label, value, onChange, step = 0.5, testid, min, max, disabled }) => (
  <div>
    <Label className="text-slate-400 text-xs mb-1 block">{label}</Label>
    <Input
      type="number"
      step={step}
      min={min}
      max={max}
      disabled={!!disabled}
      value={value ?? ""}
      onChange={e => onChange(parseFloat(e.target.value))}
      className="bg-slate-950 border-slate-700 text-white disabled:opacity-50"
      data-testid={testid}
    />
  </div>
);


// ──────────────────────────────────────────────────────────────
// PnlChart — SVG sparkline of cumulative P&L across 24 UTC hours
// plus a compact hourly breakdown table underneath.
// ──────────────────────────────────────────────────────────────
const PnlChart = ({ buckets }) => {
  if (!buckets || buckets.length === 0) return null;
  const W = 1000, H = 160, PAD = 24;
  const vals = buckets.map(b => b.cum_pnl || 0);
  const maxAbs = Math.max(1, ...vals.map(v => Math.abs(v)));
  const yFor = v => H - PAD - ((v + maxAbs) / (2 * maxAbs)) * (H - 2 * PAD);
  const xFor = i => PAD + (i / (buckets.length - 1)) * (W - 2 * PAD);
  const pts = buckets.map((b, i) => `${xFor(i).toFixed(1)},${yFor(b.cum_pnl || 0).toFixed(1)}`).join(" ");
  const zeroY = yFor(0);
  const finalPnl = vals[vals.length - 1] || 0;
  const totalPnl = buckets.reduce((a, b) => a + (b.pnl || 0), 0);
  const totalStaked = buckets.reduce((a, b) => a + (b.staked || 0), 0);
  return (
    <Card className="bg-slate-900 border-slate-800" data-testid="autopilot-pnl-chart">
      <CardHeader className="flex-row items-center justify-between flex-wrap gap-3">
        <CardTitle className="text-white text-lg flex items-center gap-2">
          <BarChart3 className="h-4 w-4 text-emerald-300" />
          Daily P&amp;L <span className="text-slate-400 text-sm font-normal">(cum. by UTC hour)</span>
        </CardTitle>
        <div className="flex items-center gap-5 text-sm">
          <div className="text-slate-400">Realised <span className={totalPnl >= 0 ? "text-emerald-300" : "text-rose-300"} data-testid="pnl-chart-total">${totalPnl.toFixed(2)}</span></div>
          <div className="text-slate-400">Staked <span className="text-amber-300">${totalStaked.toFixed(2)}</span></div>
          <div className="text-slate-400">Final cum. <span className={finalPnl >= 0 ? "text-emerald-300" : "text-rose-300"}>${finalPnl.toFixed(2)}</span></div>
        </div>
      </CardHeader>
      <CardContent>
        <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-40">
          <line x1={PAD} x2={W - PAD} y1={zeroY} y2={zeroY} stroke="#334155" strokeDasharray="4 4" />
          <polyline
            points={`${PAD},${zeroY} ${pts} ${(W - PAD)},${zeroY}`}
            fill={finalPnl >= 0 ? "rgba(16,185,129,0.18)" : "rgba(239,68,68,0.18)"}
            stroke="none"
          />
          <polyline points={pts} fill="none" stroke={finalPnl >= 0 ? "#10b981" : "#ef4444"} strokeWidth="2.5" />
          {buckets.map((b, i) => (i % 3 === 0 ? (
            <text key={i} x={xFor(i)} y={H - 4} fill="#64748b" fontSize="10" textAnchor="middle">
              {String(b.hour).padStart(2, "0")}h
            </text>
          ) : null))}
        </svg>
        <div className="overflow-x-auto">
          <table className="w-full text-xs mt-3">
            <thead className="text-slate-400">
              <tr className="border-b border-slate-800 text-left">
                <th className="p-1.5">Hr (UTC)</th>
                <th>Placed</th><th>W</th><th>L</th><th>Staked</th><th>Returned</th><th>P&amp;L</th><th>Cum.</th>
              </tr>
            </thead>
            <tbody>
              {buckets.filter(b => b.placed || b.settled_won || b.settled_lost || b.settled_void || b.staked).map(b => (
                <tr key={b.hour} className="border-b border-slate-800/40">
                  <td className="p-1.5 text-slate-400">{String(b.hour).padStart(2, "0")}:00</td>
                  <td className="text-slate-300">{b.placed}</td>
                  <td className="text-emerald-300">{b.settled_won}</td>
                  <td className="text-rose-300">{b.settled_lost}</td>
                  <td className="text-amber-300">${b.staked}</td>
                  <td className="text-slate-300">${b.returned}</td>
                  <td className={(b.pnl || 0) >= 0 ? "text-emerald-300" : "text-rose-300"}>${b.pnl}</td>
                  <td className={(b.cum_pnl || 0) >= 0 ? "text-emerald-300" : "text-rose-300"}>${b.cum_pnl}</td>
                </tr>
              ))}
              {!buckets.some(b => b.placed || b.staked) && (
                <tr><td colSpan={8} className="p-4 text-center text-slate-500">No activity yet today.</td></tr>
              )}
            </tbody>
          </table>
        </div>
      </CardContent>
    </Card>
  );
};
