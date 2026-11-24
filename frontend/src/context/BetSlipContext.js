import { createContext, useContext, useState, useCallback, useMemo, useEffect, useRef } from "react";
import { useAuth } from "./AuthContext";

const BetSlipContext = createContext(null);

/**
 * BetSlipProvider — global state for the "Add to Slip" basket flow.
 *
 * A pick is identified by `${fixture_id}-${market_type}-${prediction}` so
 * the same match can have multiple picks (1X2 + BTTS + O/U for example).
 *
 * Iter 288 — persistence + recovery.
 *   • Picks are mirrored to localStorage per-user so a browser refresh
 *     restores the basket exactly as the user left it.
 *   • Pending submissions (bet_id + submission_id + groups) are also
 *     persisted so after refresh we resume POLLING existing jobs
 *     instead of re-submitting them.
 *
 * Stored pick shape:
 *   { id, fixture_id, home_team, away_team, league, kickoff,
 *     market_type, prediction, confidence, risk_level, odds?, is_live? }
 */
const PICKS_KEY = (uid) => `nd::betslip::picks::${uid || "anon"}`;
const PENDING_KEY = (uid) => `nd::betslip::pending::${uid || "anon"}`;
// Iter 290 — persistent mapping from a slip-group fingerprint (sorted
// pick ids) to the submission_id first assigned to it.  A retry of the
// SAME picks reuses the same submission_id so the server (which has a
// unique index on (user_id, submission_id)) dedupes to a single bet.
const SUB_IDS_KEY = (uid) => `nd::betslip::subids::${uid || "anon"}`;

const safeRead = (key, fallback) => {
  try {
    const raw = typeof window !== "undefined" ? window.localStorage.getItem(key) : null;
    if (!raw) return fallback;
    const parsed = JSON.parse(raw);
    return parsed ?? fallback;
  } catch {
    return fallback;
  }
};

const safeWrite = (key, value) => {
  try {
    if (typeof window !== "undefined") {
      window.localStorage.setItem(key, JSON.stringify(value));
    }
  } catch {
    /* quota exceeded — ignore */
  }
};

export const BetSlipProvider = ({ children }) => {
  const { user } = useAuth() || {};
  const uid = user?.id || null;
  // Initialise synchronously from the correct user bucket so the
  // first render never shows an empty slip while picks exist on disk.
  const initialPicks = useMemo(() => safeRead(PICKS_KEY(uid), []), [uid]);
  const initialPending = useMemo(
    () => safeRead(PENDING_KEY(uid), []),
    [uid]
  );
  const [picks, setPicks] = useState(initialPicks);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [pendingSubmissions, setPendingSubmissions] = useState(initialPending);

  // When the signed-in user changes, swap the bucket so each
  // account keeps its own basket + pending submissions.
  const lastUid = useRef(uid);
  useEffect(() => {
    if (lastUid.current !== uid) {
      lastUid.current = uid;
      setPicks(safeRead(PICKS_KEY(uid), []));
      setPendingSubmissions(safeRead(PENDING_KEY(uid), []));
    }
  }, [uid]);

  // Persist picks on every change.
  useEffect(() => {
    safeWrite(PICKS_KEY(uid), picks);
  }, [picks, uid]);

  // Persist pending submissions on every change.
  useEffect(() => {
    safeWrite(PENDING_KEY(uid), pendingSubmissions);
  }, [pendingSubmissions, uid]);

  const pickId = (fid, market, prediction) =>
    `${fid}-${market}-${prediction}`;

  const isPicked = useCallback(
    (fid, market, prediction) =>
      picks.some((p) => p.id === pickId(fid, market, prediction)),
    [picks]
  );

  const addPick = useCallback((pick) => {
    setPicks((prev) => {
      const id = pickId(pick.fixture_id, pick.market_type, pick.prediction);
      if (prev.some((p) => p.id === id)) return prev;
      return [...prev, { ...pick, id }];
    });
    setDrawerOpen(true);
  }, []);

  // Phase 5 — bulk-add used by the Target Payout Builder to drop
  // every leg of a generated slip into the drawer in ONE state
  // write (so the drawer doesn't thrash while rendering 15 legs).
  // Returns a summary: {added, skipped_duplicates, mapped_picks}.
  // Picks keep their canonical ``fixture_id-market_type-prediction``
  // id so the same dedupe logic as single-pick addition applies —
  // a leg already in the slip is skipped, not duplicated.
  const bulkAddPicks = useCallback((incoming) => {
    const summary = { added: 0, skipped_duplicates: 0, mapped_picks: [] };
    if (!Array.isArray(incoming) || incoming.length === 0) return summary;
    setPicks((prev) => {
      const existing = new Set(prev.map((p) => p.id));
      const next = [...prev];
      for (const pick of incoming) {
        if (!pick || pick.fixture_id == null || !pick.market_type || !pick.prediction) {
          continue; // malformed — caller already validated, but be defensive
        }
        const id = pickId(pick.fixture_id, pick.market_type, pick.prediction);
        if (existing.has(id)) {
          summary.skipped_duplicates += 1;
          continue;
        }
        existing.add(id);
        const merged = { ...pick, id };
        next.push(merged);
        summary.mapped_picks.push(merged);
        summary.added += 1;
      }
      return next;
    });
    if (summary.added > 0) {
      setDrawerOpen(true);
    }
    return summary;
  }, []);

  const removePick = useCallback((id) => {
    setPicks((prev) => prev.filter((p) => p.id !== id));
  }, []);

  const removePickIds = useCallback((ids) => {
    const set = new Set(ids || []);
    if (set.size === 0) return;
    setPicks((prev) => prev.filter((p) => !set.has(p.id)));
  }, []);

  const togglePick = useCallback((pick) => {
    const id = pickId(pick.fixture_id, pick.market_type, pick.prediction);
    setPicks((prev) => {
      if (prev.some((p) => p.id === id)) {
        return prev.filter((p) => p.id !== id);
      }
      return [...prev, { ...pick, id }];
    });
  }, []);

  const clear = useCallback(() => setPicks([]), []);

  // Pending-submission helpers ------------------------------------
  const addPendingSubmission = useCallback((submission) => {
    setPendingSubmissions((prev) => {
      if (prev.some((s) => s.bet_id === submission.bet_id)) return prev;
      return [...prev, submission];
    });
  }, []);

  const updatePendingSubmission = useCallback((bet_id, patch) => {
    setPendingSubmissions((prev) =>
      prev.map((s) => (s.bet_id === bet_id ? { ...s, ...patch } : s))
    );
  }, []);

  const removePendingSubmission = useCallback((bet_id) => {
    setPendingSubmissions((prev) => prev.filter((s) => s.bet_id !== bet_id));
  }, []);

  // Iter 290 — stable, per-user mapping from `fingerprint` (a sorted
  // string key derived from pick ids) → submission_id.  The caller
  // generates the fingerprint; we generate the submission_id ONCE per
  // fingerprint and persist it so a retry of the same picks reuses it.
  const reserveSubmissionId = useCallback((fingerprint) => {
    if (!fingerprint) return null;
    let store = safeRead(SUB_IDS_KEY(uid), {});
    if (store && typeof store === "object" && store[fingerprint]) {
      return store[fingerprint];
    }
    const newId =
      (typeof window !== "undefined" && window.crypto?.randomUUID?.()) ||
      `sub-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
    store = { ...(store || {}), [fingerprint]: newId };
    safeWrite(SUB_IDS_KEY(uid), store);
    return newId;
  }, [uid]);

  // Forget the submission_id for a fingerprint — call AFTER the slip
  // reaches a terminal success / user-dismissed uncertain state, so
  // the user can start a fresh slip with the same picks later.
  const releaseSubmissionId = useCallback((fingerprint) => {
    if (!fingerprint) return;
    const store = safeRead(SUB_IDS_KEY(uid), {});
    if (store && typeof store === "object" && store[fingerprint] != null) {
      const { [fingerprint]: _drop, ...rest } = store;
      safeWrite(SUB_IDS_KEY(uid), rest);
    }
  }, [uid]);

  const value = useMemo(
    () => ({
      picks,
      count: picks.length,
      isPicked,
      addPick,
      bulkAddPicks,
      removePick,
      removePickIds,
      togglePick,
      clear,
      drawerOpen,
      setDrawerOpen,
      // Recovery ------------------------
      pendingSubmissions,
      addPendingSubmission,
      updatePendingSubmission,
      removePendingSubmission,
      reserveSubmissionId,
      releaseSubmissionId,
    }),
    [
      picks,
      isPicked,
      addPick,
      bulkAddPicks,
      removePick,
      removePickIds,
      togglePick,
      clear,
      drawerOpen,
      pendingSubmissions,
      addPendingSubmission,
      updatePendingSubmission,
      removePendingSubmission,
      reserveSubmissionId,
      releaseSubmissionId,
    ]
  );

  return <BetSlipContext.Provider value={value}>{children}</BetSlipContext.Provider>;
};

export const useBetSlip = () => {
  const ctx = useContext(BetSlipContext);
  if (!ctx) throw new Error("useBetSlip must be used inside <BetSlipProvider>");
  return ctx;
};
