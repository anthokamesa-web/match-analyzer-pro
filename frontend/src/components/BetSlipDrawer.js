import { useState, useEffect, useMemo, useRef } from "react";
import axios from "axios";
import { Plus, X, Trash2, ShoppingBasket, Loader2, ChevronDown, ChevronUp, AlertTriangle, Download } from "lucide-react";
import { toast } from "sonner";
import { useNavigate } from "react-router-dom";
import { useBetSlip } from "../context/BetSlipContext";
import { useAuth } from "../context/AuthContext";
import { API } from "../App";
import { Button } from "./ui/button";
import { Input } from "./ui/input";
import { Badge } from "./ui/badge";
import { downloadNodeAsPng } from "../lib/slipToPng";

/**
 * Floating "Bet Slip" basket widget. Fixed to bottom-right of every page.
 *
 * Flow:
 *   1. User clicks "+" on any prediction card → pick lands here
 *   2. Widget shows count badge + stake input
 *   3. Checkout button: POST /api/betway/parlay then polls until terminal
 *   4. On placed: confirms + clears slip; on match_not_found / skipped:
 *      reports which legs were removed from the parlay
 */
export const BetSlipDrawer = () => {
  const {
    picks, removePick, removePickIds, clear, drawerOpen, setDrawerOpen,
    pendingSubmissions, addPendingSubmission, updatePendingSubmission,
    removePendingSubmission, reserveSubmissionId, releaseSubmissionId,
  } = useBetSlip();
  const { user } = useAuth() || {};
  const navigate = useNavigate();
  const [stake, setStake] = useState("1.00");
  const [placing, setPlacing] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const captureRef = useRef(null);
  const [accountLinked, setAccountLinked] = useState(null);
  const [betStatus, setBetStatus] = useState(null);
  // Per-group live progress map: { [groupKey]: {bet_id, stage, message, status, progress, failed_legs} }
  const [groupStatus, setGroupStatus] = useState({});
  // Iter 289 — 5-state Bet Slip eligibility (shared with autopilot's
  // supported-league verdict).  States per pick id:
  //   selection_verified | match_listed | league_supported | unavailable | unknown
  const [pickEligibility, setPickEligibility] = useState({});
  // Per-pick Betway availability (true / false / null) — kept for the
  // badge in the pick row, derived from eligibility above.
  const [pickAvailability, setPickAvailability] = useState({});
  // Per-pick 1X2 decimal odds map  ({pickId: {home, draw, away, href} | null})
  const [pickOdds, setPickOdds] = useState({});
  // Monotonic counter — bump to force an eligibility refetch.  We bump
  // it when the drawer opens AND right before checkout so a stale
  // green badge can never fool the user into submitting a leg Betway
  // has since dropped.
  const [refreshNonce, setRefreshNonce] = useState(0);

  // Iter 289 — whenever picks change OR the drawer opens OR a
  // refresh is forced, ask the server for a 5-state eligibility
  // verdict per pick.  This reuses autopilot's supported-league rule
  // exactly, so a selection that passes here will pass autopilot.
  useEffect(() => {
    if (picks.length === 0) {
      setPickEligibility({});
      setPickAvailability({});
      setPickOdds({});
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        const selections = picks.map((p) => ({
          match_id: String(p.fixture_id),
          home_team: p.home_team,
          away_team: p.away_team,
          market_label: p.market_type,
          pick: p.prediction,
          odds: p.odds ?? null,
          league: p.league,
          country: p.country,
          is_live: !!p.is_live,
          // Iter 304b — identity fields.  The server planner uses
          // these to build a strict ``(match_id, market_label,
          // period, line, outcome_tag)`` identity tuple; omitting
          // them forces legacy inference from pick text which has
          // already caused "Over 2.5" + line=None vs line=2.5
          // mismatches between the planner and the slip reader.
          market_period: p.market_period ?? null,
          line: p.line ?? null,
          outcome_tag: p.outcome_tag ?? null,
        }));
        // Eligibility is the source of truth; we also fetch odds in
        // parallel so the per-group payout row keeps rendering.
        const matches = picks.map((p) => ({
          home_team: p.home_team, away_team: p.away_team,
          league: p.league, country: p.country,
        }));
        const [{ data: elig }, { data: odds }] = await Promise.all([
          axios.post(`${API}/betway/eligibility`, { selections }),
          axios.post(`${API}/betway/availability/odds`, { matches }),
        ]);
        if (cancelled) return;
        const eligMap = {};
        const availMap = {};
        const oddsMap = {};
        (elig?.results || []).forEach((v, i) => {
          const id = picks[i]?.id;
          if (!id) return;
          eligMap[id] = v;
          // Derived boolean for the badge in the pick row: only green
          // when verified or at least listed; everything else leaves
          // the badge off (unknown/league_supported) or shows red
          // (unavailable).
          if (v.state === "selection_verified" || v.state === "match_listed") {
            availMap[id] = true;
          } else if (v.state === "unavailable") {
            availMap[id] = false;
          } else {
            availMap[id] = null;
          }
        });
        (odds?.results || []).forEach((val, i) => {
          const id = picks[i]?.id;
          if (id) oddsMap[id] = val;
        });
        setPickEligibility(eligMap);
        setPickAvailability(availMap);
        setPickOdds(oddsMap);
      } catch (_) {
        // On error we CLEAR optimistic green badges so a stale ok
        // never survives a failure.  Keep whatever odds we had.
        if (!cancelled) setPickAvailability({});
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line
  }, [picks, refreshNonce]);

  // Refresh eligibility when the drawer opens.
  useEffect(() => {
    if (drawerOpen) setRefreshNonce((n) => n + 1);
  }, [drawerOpen]);

  // List of pick ids that Betway explicitly does NOT have right now
  const unavailableIds = useMemo(
    () => picks.filter((p) => pickAvailability[p.id] === false).map((p) => p.id),
    [picks, pickAvailability]
  );

  // Decide which 1X2 side a pick refers to so we can pull the right
  // decimal odd from the cache.  Returns null for non-1X2 markets
  // (BTTS / Over-Under / Correct Score / etc.) — those legs show "—"
  // in the UI and are excluded from the parlay payout multiplication.
  const pickToSide = (p) => {
    const mt = (p.market_type || "").toLowerCase();
    const pr = (p.prediction || "").toLowerCase().trim();
    const home = (p.home_team || "").toLowerCase();
    const away = (p.away_team || "").toLowerCase();
    // Only the match-result family carries usable 1X2 odds.
    if (
      !mt.includes("match result") &&
      !mt.includes("1x2") &&
      !mt.includes("full time result") &&
      mt !== "result"
    ) {
      return null;
    }
    if (pr === "draw" || pr === "x") return "draw";
    if (pr === "home" || pr === "1") return "home";
    if (pr === "away" || pr === "2") return "away";
    if (home && (pr === home || pr.includes(home))) return "home";
    if (away && (pr === away || pr.includes(away))) return "away";
    return null;
  };

  // Decimal odds for each pick (or null when no 1X2 odds available)
  const pickDecimalOdds = useMemo(() => {
    const out = {};
    for (const p of picks) {
      const cached = pickOdds[p.id];
      const side = pickToSide(p);
      if (cached && side && cached[side] != null) {
        out[p.id] = cached[side];
      } else {
        out[p.id] = null;
      }
    }
    return out;
  }, [picks, pickOdds]);

  // Parlay decimal odds = ∏ of leg odds.  Legs without odds are
  // multiplied as 1.0 so they don't zero out the payout — but the UI
  // shows a "missing odds" warning so the user understands.
  const combinedDecimal = useMemo(() => {
    let prod = 1;
    let knownLegs = 0;
    for (const p of picks) {
      const o = pickDecimalOdds[p.id];
      if (o && o > 1) {
        prod *= o;
        knownLegs += 1;
      }
    }
    return { decimal: prod, knownLegs };
  }, [picks, pickDecimalOdds]);

  const stakeNum = parseFloat(stake) || 0;
  const potentialPayout = stakeNum * combinedDecimal.decimal;
  const potentialProfit = potentialPayout - stakeNum;
  const allLegsHaveOdds =
    picks.length > 0 && combinedDecimal.knownLegs === picks.length;

  // Iter 304 — client-side mirror of the server's SlipPlan.
  // Groups picks by canonical fixture_id into components; 2+ picks
  // on the same fixture become one "Same Game Parlay" component,
  // a single pick becomes an ordinary component.  Order preserved.
  // ``component_count`` is the number of outer-accumulator rows;
  // ``selection_count`` is the total number of underlying legs.
  // The server builds its own plan from the submitted selections
  // and may reject with an UnsupportedCombinationError — the UI
  // surfaces those precise reasons in the failure banner below.
  const slipPlan = useMemo(() => {
    const order = [];
    const byFx = new Map();
    for (const p of picks) {
      const fid = String(p.fixture_id || "");
      if (!fid) continue;
      if (!byFx.has(fid)) {
        byFx.set(fid, []);
        order.push(fid);
      }
      byFx.get(fid).push(p);
    }
    const components = order.map((fid) => {
      const ps = byFx.get(fid);
      return {
        match_id: fid,
        kind: ps.length >= 2 ? "same_game" : "single",
        home_team: ps[0].home_team,
        away_team: ps[0].away_team,
        league: ps[0].league,
        picks: ps,
      };
    });
    return {
      components,
      component_count: components.length,
      selection_count: picks.length,
      has_same_game: components.some((c) => c.kind === "same_game"),
    };
  }, [picks]);

  // Iter 304 — precise failure reasons from the last submission's
  // server plan report (``slip_match_report`` + ``slip_quote_report``
  // + ``slip_plan_error``).  Keyed by submission bet_id so a
  // subsequent clean submission clears old banners.
  const [planFailure, setPlanFailure] = useState(null);

  const removeUnavailable = () => {
    if (unavailableIds.length === 0) return;
    unavailableIds.forEach((id) => removePick(id));
    toast.success(
      `Removed ${unavailableIds.length} pick${unavailableIds.length === 1 ? "" : "s"} not on Betway`,
      { duration: 2500 }
    );
  };

  // Picks whose kickoff is more than 18 hours away — Betway CA
  // typically only publishes lines ~18-24h before kickoff, so these
  // legs will silently get skipped at placement time.  We show a
  // warning + a one-click "Drop them" button.
  const earlyPicks = useMemo(() => {
    const now = Date.now();
    const HOURS_18 = 18 * 60 * 60 * 1000;
    return picks.filter((p) => {
      if (!p.kickoff) return false;
      const ko = new Date(p.kickoff).getTime();
      if (isNaN(ko)) return false;
      return ko - now > HOURS_18;
    });
  }, [picks]);

  const dropEarlyPicks = () => {
    earlyPicks.forEach((p) => removePick(p.id));
    toast.success(`Removed ${earlyPicks.length} pick${earlyPicks.length === 1 ? "" : "s"} that kick off in >18 h`);
  };

  useEffect(() => {
    if (!user) {
      setAccountLinked(null);
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        const r = await axios.get(`${API}/betway/account`);
        if (!cancelled) setAccountLinked(!!r.data.linked);
      } catch {
        if (!cancelled) setAccountLinked(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [user]);

  // Iter 290 — Hydrate groupStatus from persisted pendingSubmissions
  // on mount so failed groups that were kept across a refresh show
  // up in the status panel immediately.
  const hydrationDoneRef = useRef(false);
  useEffect(() => {
    if (hydrationDoneRef.current) return;
    if (!pendingSubmissions || pendingSubmissions.length === 0) return;
    hydrationDoneRef.current = true;
    setGroupStatus((prev) => {
      const next = { ...prev };
      pendingSubmissions.forEach((sub) => {
        (sub.groups || []).forEach((g) => {
          if (next[g.key]) return; // already have fresh live status
          // Iter 291 — hydrate TERMINAL states (placed/failed/
          // uncertain) from pendingSubmissions so the UI immediately
          // reflects the stored verdict + per-leg reasons after a
          // reload, without waiting for another POLL.  Non-terminal
          // groups that already have a bet_id are left alone — the
          // resume effect's pollSubmission will fill them.
          if (["placed", "failed", "uncertain"].includes(g.status)) {
            next[g.key] = {
              bet_id: g.bet_id || null,
              stage: g.stage || g.status,
              status: g.status,
              message: g.message || g.lastError || "",
              skipped_selections: g.skipped_selections || [],
              placed_selections: g.placed_selections || [],
            };
            return;
          }
          if (g.bet_id) return; // let the resume poll fill it
          // No bet_id and not a known terminal state — surface the
          // original POST failure (if any) so the user sees it.
          next[g.key] = {
            bet_id: null,
            stage: g.status === "rejected" ? "pre_placement_blocked" : "submission_failed",
            status: "failed",
            message: g.lastError || "Previous submission did not complete",
            skipped_selections: [],
          };
        });
      });
      return next;
    });
    // eslint-disable-next-line
  }, [pendingSubmissions.length]);

  // Iter 315 — mount-time hygiene sweep.  Any persisted submission
  // whose groups are ALL already in a terminal state (placed /
  // failed / uncertain) is stale localStorage leftover from the
  // pre-iter-315 "keep uncertain pending" behaviour.  Drop it so
  // the "Resuming previous submission…" spinner never resurrects
  // after a reload.
  const hygieneDoneRef = useRef(false);
  useEffect(() => {
    if (hygieneDoneRef.current) return;
    if (!pendingSubmissions || pendingSubmissions.length === 0) return;
    hygieneDoneRef.current = true;
    const TERMINAL = new Set(["placed", "failed", "uncertain"]);
    pendingSubmissions.forEach((sub) => {
      const groups = sub.groups || [];
      if (groups.length === 0) return;
      const allTerminal = groups.every((g) => TERMINAL.has(g.status));
      if (allTerminal) {
        removePendingSubmission(sub.bet_id || sub.submission_id);
      }
    });
    // eslint-disable-next-line
  }, [pendingSubmissions.length]);

  // Iter 288 — Resume polling any pending submission after refresh.
  // We NEVER re-POST on mount; we only resume the GET loop for jobs
  // the user previously submitted.  When all groups in a submission
  // are terminal we remove it from the pending list and (on placed)
  // drop the corresponding picks from the slip.
  //
  // Depends on `pendingSubmissions.length` too because the context
  // may hydrate it from localStorage a tick AFTER `user` becomes
  // available.
  const resumedKeysRef = useRef(new Set());
  useEffect(() => {
    if (!user) return;
    if (!pendingSubmissions || pendingSubmissions.length === 0) return;
    pendingSubmissions.forEach((sub) => {
      const key = sub.bet_id || (sub.groups && sub.groups[0] && sub.groups[0].bet_id);
      if (!key || resumedKeysRef.current.has(key)) return;
      // Iter 291 — only resume polling if there is at least one group
      // with a real bet_id to poll.  Submissions that never got a
      // bet_id (POST failed before a server row existed) must NOT
      // produce GET /parlay/undefined calls.
      const pollable = (sub.groups || []).filter((g) => !!g.bet_id);
      if (pollable.length === 0) return;
      resumedKeysRef.current.add(key);
      void pollSubmission({ ...sub, groups: pollable });
    });
    // eslint-disable-next-line
  }, [user, pendingSubmissions.length]);

  // True iff ANY pendingSubmission has at least one non-terminal
  // group.  Used to keep the checkout button disabled so the user
  // can't accidentally submit the same picks twice.
  const hasActivePending = pendingSubmissions.length > 0 && (
    pendingSubmissions.some((sub) => (sub.groups || []).some((g) => {
      const s = groupStatus[g.key];
      return !s || !["placed", "failed", "uncertain"].includes(s.status);
    }))
  );
  // Iter 291 — ``hasUncertain`` checks BOTH the live groupStatus
  // (filled by in-session polls) AND the persisted pending-submission
  // entries (surviving across refresh), so checkout stays blocked the
  // moment the user reloads with an unresolved uncertain outcome.
  const hasUncertain = (
    Object.values(groupStatus).some((s) => s.status === "uncertain")
    || pendingSubmissions.some((sub) =>
      (sub.groups || []).some((g) => g.status === "uncertain")
    )
  );

  // Poll one submission (one or more parallel groups) until all are
  // terminal, applying partial-failure rules per group.
  const pollSubmission = async (submission) => {
    const { groups } = submission;
    const deadline = Date.now() + 15 * 60 * 1000; // Iter 292 — 15 min covers 10 min server budget + 5 min grace
    // Iter 291 — skip groups without a bet_id up front; they are
    // "retry me" entries, not actual Betway bets.
    const pollableGroups = groups.filter((g) => !!g.bet_id);
    const stillOpen = new Set(pollableGroups.map((g) => g.key));
    const terminalDocs = {};
    while (stillOpen.size > 0 && Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 2000));
      await Promise.all(
        [...stillOpen].map(async (key) => {
          const g = pollableGroups.find((gg) => gg.key === key);
          if (!g || !g.bet_id) {
            stillOpen.delete(key);
            return;
          }
          try {
            const { data: doc } = await axios.get(`${API}/betway/parlay/${g.bet_id}`);
            setGroupStatus((prev) => ({
              ...prev,
              [key]: {
                bet_id: g.bet_id,
                stage: doc.stage,
                status: doc.status,
                progress: doc.progress,
                message: doc.message,
                skipped_selections: doc.skipped_selections || [],
                placed_selections: doc.placed_selections || [],
              },
            }));
            if (["placed", "failed", "uncertain"].includes(doc.status)) {
              stillOpen.delete(key);
              terminalDocs[key] = doc;
              // Iter 291 — persist per-leg rejection reasons AND the
              // terminal status into the pending-submission entry so
              // they survive a page reload (not just this session's
              // groupStatus state).
              if (submission.bet_id) {
                updatePendingSubmission(submission.bet_id, {
                  groups: (pendingSubmissions.find(
                    (s) => s.bet_id === submission.bet_id
                  )?.groups || []).map((gg) =>
                    gg.key === key
                      ? {
                          ...gg,
                          status: doc.status,
                          stage: doc.stage,
                          message: doc.message,
                          skipped_selections: doc.skipped_selections || [],
                          placed_selections: doc.placed_selections || [],
                        }
                      : gg
                  ),
                });
              }
            }
          } catch (err) {
            // Iter 315 — a 404 (bet document gone — pod lost the
            // row, admin wiped it, or the stuck-bets janitor is
            // about to flip it) must not keep the spinner alive
            // forever.  Mark the group as uncertain so the UI
            // unblocks and the user is told to check Betway.
            // Other HTTP errors (5xx, network) stay transient
            // and the loop keeps retrying.
            const status = err && err.response && err.response.status;
            if (status === 404) {
              const lostMsg =
                "Previous submission is no longer tracked on the server — check Betway before resubmitting.";
              stillOpen.delete(key);
              terminalDocs[key] = {
                status: "uncertain",
                stage: "server_lost_record",
                message: lostMsg,
                skipped_selections: [],
                placed_selections: [],
              };
              setGroupStatus((prev) => ({
                ...prev,
                [key]: {
                  bet_id: g.bet_id,
                  stage: "server_lost_record",
                  status: "uncertain",
                  message: lostMsg,
                  skipped_selections: [],
                  placed_selections: [],
                },
              }));
              if (submission.bet_id) {
                updatePendingSubmission(submission.bet_id, {
                  groups: (pendingSubmissions.find(
                    (s) => s.bet_id === submission.bet_id
                  )?.groups || []).map((gg) =>
                    gg.key === key
                      ? {
                          ...gg,
                          status: "uncertain",
                          stage: "server_lost_record",
                          message: lostMsg,
                        }
                      : gg
                  ),
                });
              }
            }
            // else: transient GET error — keep polling.
          }
        })
      );
    }

    // Partial-failure handling: only remove picks of groups that
    // Betway confirmed placed.  Failed groups keep their picks so
    // the user can fix them.  Uncertain groups keep their picks AND
    // we leave the submission on the pending list so the user can
    // check Betway manually; we do NOT auto-retry.
    let anyPlaced = false;
    let anyFailed = false;
    let anyUncertain = false;
    const explain = [];
    const terminalFingerprints = [];
    groups.forEach((g) => {
      const doc = terminalDocs[g.key];
      if (doc && doc.status === "placed") {
        anyPlaced = true;
        removePickIds(g.pick_ids);
        const skipN = (doc.skipped_selections || []).length;
        explain.push(`${g.pick_ids.length - skipN}/${g.pick_ids.length} ${g.label} placed`);
        // Iter 290 — successfully placed → release the fingerprint
        // so a future slip with the same picks gets a fresh id.
        if (g.fingerprint) terminalFingerprints.push(g.fingerprint);
      } else if (doc && doc.status === "failed") {
        anyFailed = true;
        const failedLegs = (doc.skipped_selections || [])
          .map((s) => `${s?.home_team || "?"} vs ${s?.away_team || "?"}`)
          .join(", ");
        explain.push(
          `${g.label}: ${doc.message || "failed"}${
            failedLegs ? ` · rejected legs: ${failedLegs}` : ""
          }`
        );
      } else if (doc && doc.status === "uncertain") {
        anyUncertain = true;
        explain.push(`${g.label}: ${doc.message || "uncertain — do not resubmit, check Betway"}`);
      }
    });
    // Release fingerprints of successfully placed groups (iter 290).
    terminalFingerprints.forEach((fp) => releaseSubmissionId(fp));

    // Remove from pending list ONLY when all groups are terminal AND
    // none are uncertain.  Uncertain submissions stay pending so the
    // Iter 315 — any terminal state (placed / failed / uncertain)
    // clears the pending submission from localStorage so the
    // "Resuming previous submission…" spinner goes away.  The
    // uncertain banner is still rendered via ``groupStatus`` for
    // the remainder of the session; the user explicitly asked to
    // stop tracking uncertain runs across reloads (iter 315).
    if (stillOpen.size === 0) {
      removePendingSubmission(submission.bet_id || submission.submission_id);
    }

    if (anyPlaced && !anyFailed && !anyUncertain) {
      toast.success(`Bet placed on Betway · ${explain.join(" + ")}`, { duration: 6500 });
    } else if (anyUncertain) {
      toast.warning(
        `Uncertain submission — ${explain.join(" · ")}. We will NOT resubmit.`,
        { duration: 9000 }
      );
    } else if (anyFailed) {
      toast.error(`Partial failure: ${explain.join(" · ")}`, { duration: 9000 });
    }
  };

  const placeBet = async () => {
    if (picks.length === 0) {
      toast.error("Slip is empty — tap + on any pick to add it.");
      return;
    }
    if (!user) {
      toast.error("Please sign in first.");
      navigate("/auth");
      return;
    }
    if (accountLinked === false) {
      toast.error("Link your Betway account first (/account).");
      navigate("/account");
      return;
    }
    const amount = parseFloat(stake);
    if (!amount || amount < 0.5) {
      toast.error("Enter a valid stake (min $0.50).");
      return;
    }

    setPlacing(true);
    setBetStatus({ stage: "queued", message: "Submitting parlay…" });
    // Iter 289 — refresh eligibility right before submitting so a
    // stale green badge can't lead to a surprise 422 or an
    // automatically-rejected leg.
    setRefreshNonce((n) => n + 1);
    // Give the fetch a tick to land; the server will also re-run
    // eligibility, so even if the UI hasn't repainted the submission
    // is still safe.
    await new Promise((r) => setTimeout(r, 150));
    try {
      // Betway regulates in-play and pre-match into SEPARATE parlays in
      // most regions — split the slip so each half gets placed cleanly.
      const livePicks = picks.filter((p) => p.is_live);
      const preMatchPicks = picks.filter((p) => !p.is_live);
      const groupsRaw = [];
      if (preMatchPicks.length > 0) {
        groupsRaw.push({ key: "pre", label: "pre-match", picks: preMatchPicks, live: false });
      }
      if (livePicks.length > 0) {
        groupsRaw.push({ key: "live", label: "live", picks: livePicks, live: true });
      }
      if (groupsRaw.length > 1) {
        toast.info(
          `Auto-splitting into ${groupsRaw.length} parlays (live + pre-match can't combine). ` +
          `Stake applies per bet — total $${(amount * groupsRaw.length).toFixed(2)}.`,
          { duration: 5500 }
        );
      }

      // Iter 290 — pre-generate (or reuse) one submission_id per
      // group and PERSIST the whole submission skeleton to
      // ``pendingSubmissions`` BEFORE sending a byte over the wire.
      // Crash / lost response / reload now all recover cleanly:
      //   * the server dedupes on submission_id (iter 288 index),
      //   * the client stores the id keyed by sorted pick_ids so a
      //     retry of the same picks reuses the SAME id → one bet.
      const groupsPrepared = groupsRaw.map((group) => {
        const pickIds = [...group.picks.map((p) => p.id)].sort();
        const fingerprint = `${group.live ? "live" : "pre"}::${pickIds.join("|")}::${amount}`;
        const submission_id = reserveSubmissionId(fingerprint);
        return {
          key: group.key,
          label: group.label,
          live: group.live,
          picks: group.picks,
          pick_ids: pickIds,
          fingerprint,
          submission_id,
          bet_id: null,
          status: "submitting",
          lastError: null,
        };
      });

      // Iter 290 fix — reuse an existing pending-submission entry for
      // the SAME set of fingerprints so a retry doesn't double-push.
      const fingerprintKey = groupsPrepared.map((g) => g.fingerprint).sort().join("|");
      const existingPending = pendingSubmissions.find(
        (s) => (s.groups || []).map((g) => g.fingerprint).sort().join("|") === fingerprintKey
      );
      const submissionLocalId = existingPending?.bet_id || `local-${Date.now()}`;

      const submission = {
        bet_id: submissionLocalId,
        created_at: existingPending?.created_at || new Date().toISOString(),
        groups: groupsPrepared.map(({ picks: _p, ...rest }) => rest),
      };
      // Mark so the resume effect doesn't double-poll this one.
      resumedKeysRef.current.add(submissionLocalId);
      if (existingPending) {
        updatePendingSubmission(submissionLocalId, submission);
      } else {
        addPendingSubmission(submission);
      }

      const placeOne = async (prepared) => {
        const payload = {
          stake: amount,
          action: "place",
          accepted_disclaimer: true,
          is_live: prepared.live,
          submission_id: prepared.submission_id,
          require_all_legs: true, // Iter 288 — all-or-nothing for Bet Slip
          selections: prepared.picks.map((p) => ({
            match_id: String(p.fixture_id),
            home_team: p.home_team,
            away_team: p.away_team,
            market_label: p.market_type,
            pick: p.prediction,
            odds: p.odds ?? null,
            confidence: p.confidence ?? null,
            league: p.league ?? null,
            country: p.country ?? null,
            is_live: !!p.is_live,
            // Iter 304b — identity fields on the placement payload.
            market_period: p.market_period ?? null,
            line: p.line ?? null,
            outcome_tag: p.outcome_tag ?? null,
          })),
        };
        // Lightweight retry on network error — the server dedupes by
        // submission_id so a replay never creates a second bet.
        let data;
        for (let attempt = 0; attempt < 3; attempt += 1) {
          try {
            const r = await axios.post(`${API}/betway/parlay`, payload);
            data = r.data;
            break;
          } catch (e) {
            if (attempt === 2) throw e;
            const status = e?.response?.status;
            if (status && status >= 400 && status < 500) throw e;
            await new Promise((r) => setTimeout(r, 1200));
          }
        }
        return data;
      };

      // Iter 290 — Promise.allSettled so one group's failure does NOT
      // abort the other group's submission.  Each group's result is
      // written back independently to its slot inside
      // ``pendingSubmissions``.
      const settled = await Promise.allSettled(groupsPrepared.map(placeOne));
      const liveGroups = groupsPrepared.map((prepared, i) => {
        const r = settled[i];
        if (r.status === "fulfilled") {
          const data = r.value;
          return {
            key: prepared.key,
            label: prepared.label,
            submission_id: data.submission_id || prepared.submission_id,
            bet_id: data.bet_id,
            pick_ids: prepared.pick_ids,
            fingerprint: prepared.fingerprint,
            status: "submitted",
            lastError: null,
          };
        }
        // Failure: keep the submission_id so a retry reuses it and
        // the server deduplicates.  bet_id stays null; the UI will
        // surface the failure and let the user retry.
        const err = r.reason;
        const detail = err?.response?.data?.detail;
        let errMsg = detail ?? err?.message ?? "network_error";
        let skipped = [];
        // Iter 291 — pre-placement 422 carries per-leg reasons.
        // Persist them in the group so a refresh still shows WHY
        // each leg was rejected.
        if (errMsg && typeof errMsg === "object" && Array.isArray(errMsg.failed_legs)) {
          skipped = errMsg.failed_legs.map((fl) => {
            const [hh, aa] = String(fl.fixture_label || " vs ").split(" vs ");
            return {
              home_team: hh || "?",
              away_team: aa || "?",
              reason: fl.reason || fl.state || "unavailable",
              market_label: fl.market_label || null,
              pick: fl.pick || null,
            };
          });
          errMsg = errMsg.message || "eligibility_failed";
        } else if (typeof errMsg !== "string") {
          errMsg = JSON.stringify(errMsg).slice(0, 200);
        }
        return {
          key: prepared.key,
          label: prepared.label,
          submission_id: prepared.submission_id,
          bet_id: null,
          pick_ids: prepared.pick_ids,
          fingerprint: prepared.fingerprint,
          status: err?.response?.status === 422 ? "rejected" : "failed",
          http_status: err?.response?.status || null,
          lastError: errMsg,
          message: errMsg,
          stage: err?.response?.status === 422 ? "pre_placement_blocked" : "submission_failed",
          skipped_selections: skipped,
        };
      });
      updatePendingSubmission(submissionLocalId, { groups: liveGroups });

      // Iter 304 — collect precise plan-related failure reasons
      // from each failed group's error payload (unsupported-
      // combination, slip-match drift, quote-verification failure)
      // and pin them on ``planFailure`` so the banner above the
      // picks list shows them.  Successful submissions clear it.
      const planReasons = [];
      settled.forEach((r, i) => {
        if (r.status !== "rejected") return;
        const prepared = groupsPrepared[i];
        const detail = r.reason?.response?.data?.detail;
        const payload = typeof detail === "object" ? detail : {};
        const label = prepared?.label || "slip";
        if (payload.skip_reason === "unsupported_combination" && payload.message) {
          planReasons.push(`[${label}] ${payload.message}`);
        }
        const missing = payload.slip_match_report?.missing || [];
        const extra = payload.slip_match_report?.extra || [];
        const drift = payload.slip_match_report?.mismatched_components || [];
        missing.forEach((m) =>
          planReasons.push(
            `[${label}] missing on slip — ${(m.identity?.market_label) || "?"} / ${(m.identity?.outcome_tag) || "?"} on match ${(m.identity?.match_id) || "?"}`
          )
        );
        extra.forEach((e) =>
          planReasons.push(
            `[${label}] extra on slip — ${(e.identity?.market_label) || "?"} / ${(e.identity?.outcome_tag) || "?"} on match ${(e.identity?.match_id) || "?"}`
          )
        );
        drift.forEach((d) =>
          planReasons.push(
            `[${label}] component drift on match ${d.match_id} — planned ${d.expected_kind}, got ${d.actual_kind}`
          )
        );
        (payload.slip_quote_report?.reasons || []).forEach((reason) =>
          planReasons.push(`[${label}] ${reason}`)
        );
      });
      if (planReasons.length > 0) {
        setPlanFailure({ title: "Submission rejected", reasons: planReasons });
      } else if (liveGroups.every((g) => g.bet_id)) {
        setPlanFailure(null);
      }

      const successfulGroups = liveGroups.filter((g) => g.bet_id);
      const failedGroups = liveGroups.filter((g) => !g.bet_id);

      if (failedGroups.length > 0) {
        const lines = failedGroups.map(
          (g) => `[${g.label}] ${g.lastError || "submission failed"}`
        );
        toast.error(
          `${failedGroups.length}/${liveGroups.length} submission${failedGroups.length === 1 ? "" : "s"} failed. ` +
          `Picks retained; tap retry to reuse the same submission ID.\n${lines.join("\n")}`,
          { duration: 9000 }
        );
        // Mark the failed groups' eligibility reasons on the status
        // panel so the user sees the per-group explanation.
        setGroupStatus((prev) => {
          const next = { ...prev };
          failedGroups.forEach((g) => {
            next[g.key] = {
              bet_id: null,
              stage: g.http_status === 422 ? "pre_placement_blocked" : "submission_failed",
              status: g.http_status === 422 ? "failed" : "failed",
              message: g.lastError,
              skipped_selections: [],
              placed_selections: [],
            };
          });
          return next;
        });
      }

      if (successfulGroups.length > 0) {
        // Poll only the successful groups — the failed ones are
        // retained for user-initiated retry.
        await pollSubmission({
          ...submission,
          bet_id: submissionLocalId,
          groups: successfulGroups,
        });
      } else {
        // Nothing to poll; leave pending submission on the list so
        // the user can retry via the status panel.
      }
    } catch (e) {
      let msg = e?.response?.data?.detail ?? e?.message ?? "Placement error";
      // Iter 289 — structured 422 payload from the server's
      // pre-placement eligibility gate.  Shape:
      // {message, failed_legs: [{index, state, reason, fixture_label, ...}]}
      if (msg && typeof msg === "object" && Array.isArray(msg.failed_legs)) {
        const lines = msg.failed_legs.map(
          (fl) =>
            `${fl.fixture_label || `leg ${fl.index + 1}`}: ${fl.reason || fl.state}`
        );
        toast.error(`${msg.message}\n${lines.join("\n")}`, { duration: 9000 });
        setBetStatus({
          stage: "pre_placement_blocked",
          status: "failed",
          message: msg.message,
          skipped_selections: msg.failed_legs.map((fl) => ({
            home_team: fl.fixture_label?.split(" vs ")[0],
            away_team: fl.fixture_label?.split(" vs ")[1],
            reason: fl.reason,
          })),
        });
        return;
      }
      if (Array.isArray(msg)) {
        // FastAPI 422 validation errors → list of {loc, msg, type} objects
        msg = msg.map((d) => d?.msg || JSON.stringify(d)).join(" · ");
      } else if (typeof msg !== "string") {
        msg = JSON.stringify(msg);
      }
      toast.error(msg);
    } finally {
      setPlacing(false);
    }
  };

  if (picks.length === 0 && !drawerOpen && (!pendingSubmissions || pendingSubmissions.length === 0)) return null;

  // Iter 288 — totals and splits for the footer.
  const livePicks = picks.filter((p) => p.is_live);
  const preMatchPicks = picks.filter((p) => !p.is_live);
  const groupsForUi = [];
  if (preMatchPicks.length) groupsForUi.push({ key: "pre", label: "pre-match", picks: preMatchPicks });
  if (livePicks.length) groupsForUi.push({ key: "live", label: "live", picks: livePicks });
  const splitCount = groupsForUi.length || 1;
  const totalStake = stakeNum * splitCount;

  // Per-group odds + return (only when EVERY leg in that group has
  // a decimal odd; otherwise we hide the number — iter 288 rule
  // "hide incomplete payout estimates").
  //
  // Iter 294 — same-game parlays: when 2+ legs in a group share the
  // same ``fixture_id`` Betway publishes its own SGP combined quote
  // that is NOT the product of per-leg prices.  We therefore HIDE
  // both the combined odds AND the potential return for that group
  // and surface a one-line note instead ("Final odds set by Betway").
  const perGroup = groupsForUi.map((g) => {
    const seenFids = new Set();
    let sameGame = false;
    g.picks.forEach((p) => {
      const fid = String(p.fixture_id || "").trim();
      if (!fid) return;
      if (seenFids.has(fid)) sameGame = true;
      seenFids.add(fid);
    });
    let prod = 1;
    let known = 0;
    g.picks.forEach((p) => {
      const o = pickDecimalOdds[p.id];
      if (o && o > 1) {
        prod *= o;
        known += 1;
      }
    });
    const complete = known === g.picks.length && g.picks.length > 0;
    return {
      ...g,
      sameGame,
      decimal: sameGame ? null : (complete ? prod : null),
      payout: sameGame ? null : (complete ? stakeNum * prod : null),
      profit: sameGame ? null : (complete ? stakeNum * prod - stakeNum : null),
    };
  });

  return (
    <div
      className="fixed bottom-20 sm:bottom-4 right-4 z-50 max-w-[92vw] sm:max-w-sm"
      data-testid="betslip-drawer"
    >
      {!drawerOpen ? (
        <button
          onClick={() => setDrawerOpen(true)}
          className="group relative flex items-center gap-2 px-4 py-3 rounded-full bg-foreground text-background shadow-2xl hover:scale-105 transition-transform"
          data-testid="betslip-open-btn"
        >
          <ShoppingBasket className="w-4 h-4" />
          <span className="font-display font-semibold text-sm">Bet Slip</span>
          <Badge
            variant="secondary"
            className="ml-1 bg-background text-foreground border-background font-bold"
            data-testid="betslip-count"
          >
            {picks.length}
          </Badge>
        </button>
      ) : (
        <div
          className="nd-card shadow-2xl border-2 border-foreground/20 w-[360px] sm:w-[400px] max-h-[80vh] flex flex-col"
          ref={captureRef}
        >
          {/* Header */}
          <div className="flex items-center justify-between px-4 py-3 border-b border-border">
            <div className="flex items-center gap-2">
              <ShoppingBasket className="w-4 h-4" />
              <span className="font-display font-bold text-sm">Bet Slip</span>
              <Badge variant="outline" className="ml-1 text-[11px]">
                {picks.length} {picks.length === 1 ? "pick" : "picks"}
              </Badge>
            </div>
            <div className="flex items-center gap-1" data-png-skip="1">
              {picks.length > 0 && (
                <button
                  onClick={async () => {
                    if (downloading) return;
                    setDownloading(true);
                    const ok = await downloadNodeAsPng(captureRef.current, "ndakubet-betslip");
                    setDownloading(false);
                    if (ok) toast.success("Saved as PNG");
                    else toast.error("Couldn't render PNG. Try again.");
                  }}
                  className="p-1.5 rounded-md hover:bg-muted text-muted-foreground disabled:opacity-50"
                  title="Download as PNG"
                  disabled={downloading}
                  data-testid="betslip-download-png"
                >
                  {downloading ? (
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  ) : (
                    <Download className="w-3.5 h-3.5" />
                  )}
                </button>
              )}
              {picks.length > 0 && (
                <button
                  onClick={clear}
                  className="p-1.5 rounded-md hover:bg-muted text-muted-foreground"
                  title="Clear all"
                  data-testid="betslip-clear"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              )}
              <button
                onClick={() => setDrawerOpen(false)}
                className="p-1.5 rounded-md hover:bg-muted text-muted-foreground"
                data-testid="betslip-close"
              >
                <ChevronDown className="w-4 h-4" />
              </button>
            </div>
          </div>

          {/* Picks list */}
          <div className="flex-1 overflow-y-auto px-3 py-3 space-y-2">
            {/* Auto-remove unavailable banner */}
            {unavailableIds.length > 0 && (
              <div
                className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 flex items-start gap-2"
                data-testid="betslip-unavailable-banner"
              >
                <AlertTriangle className="w-4 h-4 text-amber-500 shrink-0 mt-0.5" />
                <div className="flex-1 min-w-0">
                  <div className="text-xs font-semibold text-foreground">
                    {unavailableIds.length} pick{unavailableIds.length === 1 ? "" : "s"} not on Betway right now
                  </div>
                  <button
                    onClick={removeUnavailable}
                    className="mt-1.5 inline-flex items-center gap-1 text-[11px] font-bold tracking-[0.04em] uppercase rounded-full px-2.5 py-1 bg-foreground text-background hover:bg-foreground/90"
                    data-testid="betslip-remove-unavailable"
                  >
                    <X className="w-3 h-3" /> Remove unavailable
                  </button>
                </div>
              </div>
            )}

            {picks.length === 0 ? (
              <div className="text-center text-sm text-muted-foreground py-10">
                Tap <span className="font-bold text-foreground">+</span> on any pick above to add it.
              </div>
            ) : (
              <>
                {/* Iter 304 — plan summary.  Shows the outer-
                    accumulator row count vs the underlying selection
                    total.  Mirrors the server-side SlipPlan so the
                    user can see exactly what Betway will receive.  */}
                <div
                  className="mb-2 flex items-center justify-between text-[10px] font-semibold uppercase tracking-[0.06em] text-muted-foreground"
                  data-testid="betslip-plan-summary"
                >
                  <span>
                    {slipPlan.component_count} component
                    {slipPlan.component_count === 1 ? "" : "s"} ·{" "}
                    {slipPlan.selection_count} selection
                    {slipPlan.selection_count === 1 ? "" : "s"}
                  </span>
                  {slipPlan.has_same_game && (
                    <span
                      className="px-1.5 py-0.5 rounded-sm bg-primary/10 text-primary border border-primary/40"
                      data-testid="betslip-sgp-indicator"
                    >
                      Same-game parlay
                    </span>
                  )}
                </div>

                {/* Iter 304 — precise server failure reasons from the
                    last submission.  Only renders when a plan error,
                    slip-match drift or quote-verification failure is
                    pinned on the state.  Contains structured per-
                    fixture detail so the user can see exactly which
                    leg is missing / extra / unpriced.  */}
                {planFailure && (
                  <div
                    className="mb-3 rounded-lg border border-destructive/60 bg-destructive/5 p-3 text-[11px]"
                    data-testid="betslip-plan-failure"
                  >
                    <div className="flex items-center gap-1.5 font-bold text-destructive mb-1.5">
                      <AlertTriangle className="w-3.5 h-3.5" />
                      {planFailure.title || "Submission rejected"}
                    </div>
                    <ul className="space-y-0.5 text-muted-foreground list-disc list-inside">
                      {(planFailure.reasons || []).map((r, i) => (
                        <li key={i} data-testid={`betslip-plan-failure-reason-${i}`}>
                          {r}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                {slipPlan.components.map((comp) => (
                  <div
                    key={comp.match_id}
                    className={`mb-2 rounded-lg border ${
                      comp.kind === "same_game"
                        ? "border-primary/40 bg-primary/5"
                        : "border-transparent"
                    }`}
                    data-testid={`betslip-component-${comp.match_id}`}
                  >
                    {comp.kind === "same_game" && (
                      <div
                        className="flex items-center justify-between px-2.5 py-1.5 border-b border-primary/20 text-[10px] font-bold uppercase tracking-[0.06em]"
                        data-testid={`betslip-sgp-header-${comp.match_id}`}
                      >
                        <span className="text-primary">
                          SGP · {comp.home_team} vs {comp.away_team}
                        </span>
                        <span className="text-muted-foreground tabular-nums">
                          {comp.picks.length} legs
                        </span>
                      </div>
                    )}
                    <div className="p-1.5 space-y-1.5">
                      {comp.picks.map((p) => {
                        const avail = pickAvailability[p.id];
                        const offBetway = avail === false;
                        return (
                <div
                  key={p.id}
                  className={`rounded-lg border px-3 py-2.5 text-xs ${
                    offBetway
                      ? "border-amber-500/40 bg-amber-500/5"
                      : "border-border bg-subtle"
                  }`}
                  data-testid={`betslip-pick-${p.id}`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="font-semibold text-foreground truncate flex items-center gap-1.5">
                        {p.is_live && (
                          <span
                            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-sm text-[9px] font-bold uppercase tracking-[0.06em] bg-destructive/15 text-destructive border border-destructive/40"
                            data-testid={`betslip-live-badge-${p.id}`}
                          >
                            <span className="w-1 h-1 rounded-full bg-destructive animate-pulse" />
                            LIVE
                          </span>
                        )}
                        <span className="truncate">{p.home_team} vs {p.away_team}</span>
                      </div>
                      <div className="text-muted-foreground text-[11px] mt-0.5 truncate">
                        {p.market_type} · <span className="text-foreground">{p.prediction}</span>
                      </div>
                      <div className="flex items-center gap-2 mt-1 flex-wrap">
                        <span className="text-[10px] font-bold text-foreground tabular-nums">
                          {p.confidence}%
                        </span>
                        {p.risk_level && (
                          <span className="text-[10px] text-muted-foreground">
                            · {p.risk_level} risk
                          </span>
                        )}
                        {pickDecimalOdds[p.id] != null && (
                          <span
                            className="text-[10px] font-bold tabular-nums text-emerald-700 dark:text-emerald-400"
                            data-testid={`betslip-odds-${p.id}`}
                            title="Decimal odds from Betway CA"
                          >
                            @ {pickDecimalOdds[p.id].toFixed(2)}
                          </span>
                        )}
                        {pickToSide(p) != null && pickDecimalOdds[p.id] == null && (
                          <span className="text-[10px] text-muted-foreground">
                            @ —
                          </span>
                        )}
                        {(() => {
                          // Iter 289 — 5-state badges.
                          const elig = pickEligibility[p.id];
                          const state = elig?.state || "unknown";
                          const reason = elig?.reason || "";
                          const common = "text-[9px] font-bold tracking-[0.04em] uppercase";
                          if (state === "selection_verified") {
                            return (
                              <span
                                className={`${common} text-emerald-600 dark:text-emerald-400`}
                                data-testid={`betslip-elig-${p.id}`}
                                title={reason}
                              >
                                ✓ Selection verified
                              </span>
                            );
                          }
                          if (state === "match_listed") {
                            return (
                              <span
                                className={`${common} text-emerald-700 dark:text-emerald-300`}
                                data-testid={`betslip-elig-${p.id}`}
                                title={reason}
                              >
                                ✓ Match listed
                              </span>
                            );
                          }
                          if (state === "league_supported") {
                            return (
                              <span
                                className={`${common} text-sky-600 dark:text-sky-400`}
                                data-testid={`betslip-elig-${p.id}`}
                                title={reason}
                              >
                                ~ League supported
                              </span>
                            );
                          }
                          if (state === "unavailable") {
                            return (
                              <span
                                className={`${common} text-amber-600 dark:text-amber-400`}
                                data-testid={`betslip-elig-${p.id}`}
                                title={reason}
                              >
                                — Unavailable ({reason || "n/a"})
                              </span>
                            );
                          }
                          return (
                            <span
                              className={`${common} text-muted-foreground`}
                              data-testid={`betslip-elig-${p.id}`}
                              title={reason || "No data"}
                            >
                              ? Unknown
                            </span>
                          );
                        })()}
                      </div>
                    </div>
                    <button
                      onClick={() => removePick(p.id)}
                      className="shrink-0 p-1 rounded hover:bg-muted text-muted-foreground hover:text-red-500"
                      data-testid={`betslip-remove-${p.id}`}
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  </div>
                </div>
                );
                      })}
                    </div>
                  </div>
                ))}
              </>
            )}
          </div>

          {/* Status bubble — per group so partial failures are visible */}
          {(Object.keys(groupStatus).length > 0 || pendingSubmissions.length > 0 || betStatus) && (
            <div className="px-4 py-2 border-t border-border bg-subtle text-[11px] text-muted-foreground space-y-1.5" data-testid="betslip-group-status">
              {/* Pre-placement eligibility block (iter 289) — appears
                  when the server returned 422 with failed_legs (either
                  via the main betStatus or any per-group status set by
                  the mixed-slip partial-failure path). */}
                  {(() => {
                    const blockedGroupKey = Object.entries(groupStatus).find(
                      ([, s]) => s && s.stage === "pre_placement_blocked"
                    )?.[0];
                    const blocked =
                      (betStatus && betStatus.stage === "pre_placement_blocked")
                        ? betStatus
                        : (blockedGroupKey ? groupStatus[blockedGroupKey] : null);
                    if (!blocked) return null;
                    return (
                      <div className="leading-snug" data-testid="betslip-pre-placement-blocked">
                        <span className="font-semibold text-amber-600 dark:text-amber-400 capitalize">
                          [pre-placement] blocked
                        </span>
                        {blocked.message && (
                          <span> · {String(blocked.message).slice(0, 200)}</span>
                        )}
                        {Array.isArray(blocked.skipped_selections) && blocked.skipped_selections.length > 0 && (
                          <div className="mt-0.5 text-[10px]">
                            Rejected leg{blocked.skipped_selections.length === 1 ? "" : "s"}:{" "}
                            {blocked.skipped_selections
                              .map((x) => `${x?.home_team || "?"} vs ${x?.away_team || "?"}${x?.reason ? ` (${x.reason})` : ""}`)
                              .join(", ")}
                          </div>
                        )}
                      </div>
                    );
                  })()}
              {Object.entries(groupStatus).map(([key, s]) => (
                <div key={key} className="leading-snug" data-testid={`betslip-group-status-${key}`}>
                  <span className="font-semibold text-foreground capitalize">
                    [{key}] {typeof s.stage === "string" ? s.stage : "status"}
                  </span>
                  {s.message && (
                    <span>
                      {" · "}
                      {String(
                        typeof s.message === "string"
                          ? s.message
                          : Array.isArray(s.message)
                          ? s.message.map((d) => d?.msg || JSON.stringify(d)).join(", ")
                          : JSON.stringify(s.message)
                      ).slice(0, 180)}
                    </span>
                  )}
                  {s.status === "uncertain" && (
                    <div className="mt-0.5 text-amber-600 dark:text-amber-400 text-[10px] font-semibold">
                      Uncertain — do not resubmit. Check your Betway account for the slip.
                    </div>
                  )}
                  {Array.isArray(s.skipped_selections) && s.skipped_selections.length > 0 && (
                    <div className="mt-0.5 text-[10px]">
                      Rejected leg{s.skipped_selections.length === 1 ? "" : "s"}:{" "}
                      {s.skipped_selections
                        .map((x) => `${x?.home_team || "?"} vs ${x?.away_team || "?"}`)
                        .join(", ")}
                    </div>
                  )}
                </div>
              ))}
              {pendingSubmissions.length > 0 && Object.keys(groupStatus).length === 0 && (
                <div className="text-[10px] italic" data-testid="betslip-pending-note">
                  Resuming {pendingSubmissions.length} pending submission{pendingSubmissions.length === 1 ? "" : "s"}…
                </div>
              )}
            </div>
          )}

          {/* Footer — stake + place */}
          <div className="px-4 py-3 border-t border-border space-y-2">
            {earlyPicks.length > 0 && (
              <div
                className="rounded-lg bg-amber-500/10 border border-amber-500/30 px-3 py-2 text-[11px] flex items-start gap-2"
                data-testid="betslip-early-warning"
              >
                <AlertTriangle className="w-4 h-4 text-amber-600 dark:text-amber-400 shrink-0 mt-0.5" />
                <div className="flex-1 leading-snug">
                  <span className="font-semibold text-amber-700 dark:text-amber-300">
                    {earlyPicks.length} of {picks.length} pick{earlyPicks.length === 1 ? "" : "s"} kick off in 18+ hours
                  </span>
                  <p className="text-muted-foreground mt-0.5">
                    Betway CA typically publishes lines ~18&ndash;24h before kickoff.
                    These legs will likely be <strong>skipped</strong> at placement time.
                  </p>
                  <button
                    type="button"
                    onClick={dropEarlyPicks}
                    className="mt-1.5 text-amber-700 dark:text-amber-300 underline hover:no-underline font-semibold"
                    data-testid="betslip-drop-early-btn"
                  >
                    Drop them ({earlyPicks.length})
                  </button>
                </div>
              </div>
            )}
            {picks.length > 0 && (
              <div
                className="rounded-lg bg-emerald-500/10 border border-emerald-500/30 px-3 py-2 text-[11px] space-y-1.5"
                data-testid="betslip-payout-summary"
              >
                {perGroup.map((g) => (
                  <div key={g.key} className="space-y-0.5" data-testid={`betslip-group-${g.key}`}>
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-muted-foreground capitalize">
                        {g.label} · {g.picks.length} leg{g.picks.length === 1 ? "" : "s"} · stake
                      </span>
                      <span className="font-bold tabular-nums text-foreground">
                        ${stakeNum.toFixed(2)}
                      </span>
                    </div>
                    {!g.sameGame && (
                      <>
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-muted-foreground">Combined odds</span>
                          <span className="font-bold tabular-nums text-foreground">
                            {g.decimal != null ? g.decimal.toFixed(2) : "—"}
                          </span>
                        </div>
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-muted-foreground">Potential return</span>
                          <span
                            className="font-display font-bold text-sm tabular-nums text-emerald-600 dark:text-emerald-400"
                            data-testid={`betslip-group-payout-${g.key}`}
                          >
                            {g.payout != null ? `$${g.payout.toFixed(2)}` : "—"}
                          </span>
                        </div>
                        {g.payout != null && (
                          <div className="flex items-center justify-between gap-2 text-muted-foreground">
                            <span>Profit if it hits</span>
                            <span className="tabular-nums">${g.profit.toFixed(2)}</span>
                          </div>
                        )}
                      </>
                    )}
                    {g.sameGame && (
                      <div
                        className="text-[10px] text-amber-600 dark:text-amber-400 leading-snug"
                        data-testid={`betslip-group-same-game-note-${g.key}`}
                      >
                        Same-game parlay — final odds and return are set by
                        Betway's Same Game Parlay quote, not the product of
                        per-leg prices.
                      </div>
                    )}
                  </div>
                ))}
                {splitCount > 1 && (
                  <div className="pt-1 mt-1 border-t border-emerald-500/30 flex items-center justify-between gap-2" data-testid="betslip-total-stake-row">
                    <span className="font-semibold text-foreground">Total stake ({splitCount} bets)</span>
                    <span className="font-display font-bold tabular-nums text-foreground">
                      ${totalStake.toFixed(2)}
                    </span>
                  </div>
                )}
                {perGroup.some((g) => !g.sameGame && g.decimal == null) && (
                  <div className="text-[10px] text-amber-600 dark:text-amber-400 leading-snug" data-testid="betslip-incomplete-odds-note">
                    Some legs don't have 1X2 odds cached — their payout is hidden
                    until Betway publishes odds.  Final payout follows Betway's combined odds.
                  </div>
                )}
              </div>
            )}
            <div className="flex items-center gap-2">
              <span className="text-[11px] font-semibold text-muted-foreground">Stake ($)</span>
              <Input
                type="number"
                min="0.5"
                step="0.5"
                value={stake}
                onChange={(e) => setStake(e.target.value)}
                className="h-8 w-24 text-sm font-tabular"
                data-testid="betslip-stake"
                disabled={placing}
              />
            </div>
            <Button
              onClick={placeBet}
              disabled={placing || picks.length === 0 || hasActivePending || hasUncertain}
              className="w-full bg-foreground text-background hover:bg-foreground/90 font-display font-bold"
              data-testid="betslip-checkout"
            >
              {placing ? (
                <>
                  <Loader2 className="w-4 h-4 mr-2 animate-spin" />
                  Placing on Betway…
                </>
              ) : hasUncertain ? (
                "Uncertain submission — check Betway first"
              ) : hasActivePending ? (
                <>
                  <Loader2 className="w-4 h-4 mr-2 animate-spin" />
                  Resuming previous submission…
                </>
              ) : accountLinked === false ? (
                "Link Betway Account →"
              ) : splitCount > 1 ? (
                `Place ${splitCount} Parlays · $${totalStake.toFixed(2)} total`
              ) : (
                `Place Parlay · $${(parseFloat(stake) || 0).toFixed(2)}`
              )}
            </Button>
            {hasUncertain && (
              <button
                type="button"
                onClick={() => {
                  // User confirmed they checked Betway — clear the uncertain state.
                  pendingSubmissions.forEach((s) => {
                    removePendingSubmission(s.bet_id || s.submission_id);
                  });
                  setGroupStatus({});
                }}
                className="w-full mt-1.5 text-[11px] text-muted-foreground underline"
                data-testid="betslip-dismiss-uncertain"
              >
                Dismiss — I checked Betway, it's safe to submit again
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
};

/**
 * Compact "+"/"✓" toggle button to attach to each prediction pick card.
 */
export const AddToSlipButton = ({ pick, size = "sm" }) => {
  const { isPicked, togglePick } = useBetSlip();
  const picked = isPicked(pick.fixture_id, pick.market_type, pick.prediction);
  return (
    <button
      type="button"
      onClick={(e) => {
        e.stopPropagation();
        togglePick(pick);
        toast[picked ? "message" : "success"](
          picked ? "Removed from slip" : "Added to slip",
          { duration: 1500 }
        );
      }}
      className={`shrink-0 inline-flex items-center justify-center rounded-full border transition-colors
        ${picked
          ? "bg-foreground text-background border-foreground"
          : "bg-background text-foreground border-border hover:border-foreground"}
        ${size === "sm" ? "h-6 w-6" : "h-8 w-8"}`}
      data-testid={`add-to-slip-${pick.fixture_id}-${pick.market_type}-${pick.prediction}`.replace(/\s+/g, "-")}
      aria-label={picked ? "Remove from slip" : "Add to slip"}
      aria-pressed={picked}
    >
      {picked ? (
        <span className="text-xs font-bold">✓</span>
      ) : (
        <Plus className="w-3 h-3" />
      )}
    </button>
  );
};

export default BetSlipDrawer;
