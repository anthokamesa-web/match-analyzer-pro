// Target Payout Builder — Phase 2 configuration interface.
//
// Collects: stake, financial target, target type (Total Payout /
// Net Profit), maximum legs, risk profile.  Computes the required
// combined odds live.  "Generate My Bet" validates everything and
// hands the prepared configuration off to the next phase (Phase 3
// will consume this; for now the config is stashed on the module
// state + sessionStorage and a success toast fires).
//
// NO prediction lookup, NO Betway placement, NO new backend calls.
// Pure configuration UI reusing shadcn primitives + the existing
// NDAKUBET slate-950 design system.

import { useMemo, useState, useEffect, useCallback } from "react";
import axios from "axios";
import {
  Target, TrendingUp, Shield, Zap, Sparkles, DollarSign, ListTree, Info,
  ChevronDown, ChevronRight, CheckSquare, Square, MinusSquare, Lock,
  Save, RotateCcw, Layers, PlusCircle, AlertTriangle, Loader2,
  ClipboardCopy, ExternalLink, CheckCircle2, Hand, Rocket,
  Search, ListChecks, Filter, BarChart3, Percent, GitBranch, Trophy,
  CalendarDays,
} from "lucide-react";
import { toast } from "sonner";

import { API } from "../App";
import { useAuth } from "../context/AuthContext";
import { useBetSlip } from "../context/BetSlipContext";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { Label } from "../components/ui/label";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Badge } from "../components/ui/badge";
import TopNav from "../components/TopNav";

// Stake guardrails — match the backend contract (BetwayParlayIn:
// stake >0, <=10000) so the preview never diverges from what the
// placement route will accept in Phase 4.
export const STAKE_MIN = 0.1;
export const STAKE_MAX = 10000;

// Legs — Betway's observed hard cap sits at 20; keep the slider
// below so a built slip is placeable without hitting the ceiling.
export const LEGS_MIN = 2;
export const LEGS_MAX = 20;
export const LEGS_DEFAULT = 8;

// sessionStorage key — Phase 3 picks this up to seed the search.
export const TARGET_PAYOUT_CONFIG_KEY = "nd::target-payout::config";

// Phase 3 — in-page cache key for the catalogue (static per deploy).
const MARKET_CATALOG_CACHE_KEY = "nd::target-payout::market-catalog";

const TARGET_TYPES = [
  {
    id: "total_payout",
    label: "Total Payout",
    icon: Target,
    hint: "Stake comes back on top of winnings",
  },
  {
    id: "net_profit",
    label: "Net Profit",
    icon: TrendingUp,
    hint: "Your profit after the stake is returned",
  },
];

const RISK_PROFILES = [
  {
    id: "conservative",
    label: "Conservative",
    icon: Shield,
    accent: "emerald",
    description: "Highest confidence picks only, more legs to reach target",
  },
  {
    id: "balanced",
    label: "Balanced",
    icon: Sparkles,
    accent: "indigo",
    description: "Mix of safety and value — the recommended default",
  },
  {
    id: "aggressive",
    label: "Aggressive",
    icon: Zap,
    accent: "amber",
    description: "Fewer legs, higher odds per leg, bigger swing",
  },
];

// ─── Pure helpers (also used by the Phase 2 tests) ───────────────

/** Compute required combined decimal odds given the target type. */
export function requiredCombinedOdds({ stake, target, targetType }) {
  const s = Number(stake);
  const t = Number(target);
  if (!Number.isFinite(s) || s <= 0) return null;
  if (!Number.isFinite(t) || t <= 0) return null;
  if (targetType === "total_payout") {
    if (t < s) return null;             // target must cover the stake
    return t / s;
  }
  if (targetType === "net_profit") {
    return (t + s) / s;
  }
  return null;
}

/** Validate a draft configuration.  Returns ``{ ok, errors }``
 * where ``errors`` is a dict keyed on field name so the UI can
 * light up the offending input. */
export function validateConfig(cfg) {
  const errors = {};
  const stake = Number(cfg.stake);
  const target = Number(cfg.target);
  const maxLegs = Number(cfg.maxLegs);

  if (!Number.isFinite(stake) || stake <= 0) {
    errors.stake = "Enter a positive stake";
  } else if (stake < STAKE_MIN) {
    errors.stake = `Minimum stake is $${STAKE_MIN}`;
  } else if (stake > STAKE_MAX) {
    errors.stake = `Maximum stake is $${STAKE_MAX.toLocaleString()}`;
  }

  if (!Number.isFinite(target) || target <= 0) {
    errors.target = "Enter a positive target";
  } else if (cfg.targetType === "total_payout" && Number.isFinite(stake) && target < stake) {
    errors.target = "Total Payout target must be at least the stake";
  } else if (cfg.targetType === "total_payout" && Number.isFinite(stake) && target <= stake) {
    errors.target = "Total Payout must beat your stake";
  }

  if (!["total_payout", "net_profit"].includes(cfg.targetType)) {
    errors.targetType = "Choose a target type";
  }

  if (!Number.isFinite(maxLegs) || !Number.isInteger(Number(cfg.maxLegs))) {
    errors.maxLegs = "Legs must be a whole number";
  } else if (maxLegs < LEGS_MIN) {
    errors.maxLegs = `At least ${LEGS_MIN} legs`;
  } else if (maxLegs > LEGS_MAX) {
    errors.maxLegs = `No more than ${LEGS_MAX} legs`;
  }

  if (!["conservative", "balanced", "aggressive"].includes(cfg.riskProfile)) {
    errors.riskProfile = "Choose a risk profile";
  }

  const odds = requiredCombinedOdds({
    stake: cfg.stake,
    target: cfg.target,
    targetType: cfg.targetType,
  });
  if (odds !== null && odds < 1.01) {
    errors.target = errors.target ||
      "Target is too close to stake — required odds below 1.01";
  }

  return { ok: Object.keys(errors).length === 0, errors };
}

// ─── Page ──────────────────────────────────────────────────────────

export default function TargetPayoutPage() {
  const [stake, setStake] = useState("20");
  const [target, setTarget] = useState("500");
  const [targetType, setTargetType] = useState("total_payout");
  const [maxLegs, setMaxLegs] = useState(String(LEGS_DEFAULT));
  const [riskProfile, setRiskProfile] = useState("balanced");
  const [errors, setErrors] = useState({});

  // Correction (2026-02): prediction-date selector.  Default
  // selection follows the user's brief: today's date; if today
  // has no compiled predictions the loader below falls back to
  // the newest available date (surfaced with an explicit banner
  // so the user always sees why it changed).
  const [predictionDate, setPredictionDate] = useState("");
  const [availableDates, setAvailableDates] = useState([]);
  const [datesLoading, setDatesLoading] = useState(true);
  const [datesError, setDatesError] = useState(null);

  const config = useMemo(() => ({
    stake, target, targetType, maxLegs: Number(maxLegs), riskProfile,
  }), [stake, target, targetType, maxLegs, riskProfile]);

  const combinedOdds = useMemo(
    () => requiredCombinedOdds({ stake, target, targetType }),
    [stake, target, targetType]
  );

  // Live validation — clear per-field error the moment it passes.
  useEffect(() => {
    if (Object.keys(errors).length === 0) return;
    const { errors: next } = validateConfig(config);
    setErrors(next);
  }, [stake, target, targetType, maxLegs, riskProfile, errors, config]);

  const [buildState, setBuildState] = useState({ loading: false, result: null, error: null });
  const { token } = useAuth() || {};

  // Correction (2026-02): load available prediction dates from
  // the shared Schedule source.  Runs once per session; the user
  // can refresh by changing dates in the picker.
  useEffect(() => {
    if (!token) return;
    let cancelled = false;
    (async () => {
      setDatesLoading(true);
      setDatesError(null);
      try {
        const { data } = await axios.get(
          `${API}/target-payout/available-dates`,
          { headers: { Authorization: `Bearer ${token}` } },
        );
        if (cancelled) return;
        const list = Array.isArray(data?.dates) ? data.dates : [];
        setAvailableDates(list);
        // Default: today's UTC date if present, else newest.
        const today = data?.today_utc;
        const def = (today && list.some((d) => d.date === today))
          ? today
          : (data?.default_date || (list[0]?.date) || "");
        setPredictionDate(def);
      } catch (e) {
        if (!cancelled) {
          setDatesError(
            e?.response?.data?.detail || e?.message ||
            "Failed to load available dates",
          );
        }
      } finally {
        if (!cancelled) setDatesLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [token]);

  const selectedDateInfo = useMemo(
    () => availableDates.find((d) => d.date === predictionDate) || null,
    [availableDates, predictionDate],
  );

  const selectedTargetType = TARGET_TYPES.find((t) => t.id === targetType);
  const selectedRisk = RISK_PROFILES.find((r) => r.id === riskProfile);

  const onGenerate = async () => {
    const { ok, errors: errs } = validateConfig(config);
    setErrors(errs);
    if (!ok) {
      toast.error("Please fix the highlighted fields before generating.");
      return;
    }
    const prepared = {
      stake: Number(stake),
      target: Number(target),
      target_type: targetType,
      max_legs: Number(maxLegs),
      risk_profile: riskProfile,
      required_combined_odds: Number(combinedOdds.toFixed(4)),
      prepared_at: new Date().toISOString(),
    };
    try {
      window.sessionStorage.setItem(
        TARGET_PAYOUT_CONFIG_KEY, JSON.stringify(prepared),
      );
    } catch { /* quota — ok */ }

    // Phase 4 — call the optimizer and render three strategies.
    setBuildState({ loading: true, result: null, error: null });
    try {
      const { data } = await axios.post(
        `${API}/target-payout/build`,
        {
          stake: Number(stake),
          target: Number(target),
          target_type: targetType,
          max_legs: Number(maxLegs),
          risk_profile: riskProfile,
          // Correction (2026-02): send explicit prediction date.
          ...(predictionDate ? { prediction_date: predictionDate } : {}),
        },
        {
          headers: token ? { Authorization: `Bearer ${token}` } : {},
        }
      );
      setBuildState({ loading: false, result: data, error: null });
      const builtCount = (data.alternatives || []).length;
      if (builtCount === 0) {
        toast.message(
          "No slip hit your target — scroll down for why.",
          { description: "The engine will not force picks to hit a target." }
        );
      } else {
        toast.success(
          `Built ${builtCount} strateg${builtCount === 1 ? "y" : "ies"} — scroll for details.`
        );
      }
    } catch (e) {
      const detail = e?.response?.data?.detail;
      const msg = (detail && typeof detail === "object" && detail.message)
        || (typeof detail === "string" ? detail : null)
        || e?.message
        || "Failed to build slip";
      // Phase 7 — surface stages the backend already completed
      // before the failure point (the 422 "all markets disabled"
      // response carries its own stages array).
      const errorStages = (detail && typeof detail === "object" && detail.stages) || null;
      setBuildState({ loading: false, result: null, error: String(msg), errorStages });
      toast.error(String(msg));
    }
  };

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100" data-testid="target-payout-page">
      <TopNav />
      <div className="max-w-5xl mx-auto p-4 md:p-8 space-y-6">
        {/* Header ----------------------------------------------- */}
        <div className="flex items-start justify-between flex-wrap gap-4">
          <div>
            <h1 className="text-3xl md:text-4xl font-bold tracking-tight flex items-center gap-3">
              <Target className="h-8 w-8 text-emerald-400" />
              Target Payout Builder
              <Badge className="bg-indigo-500/20 text-indigo-300 border-0 text-xs">
                Beta · Phase 4
              </Badge>
            </h1>
            <p className="text-slate-400 mt-2 max-w-2xl">
              Enter your stake and desired return. We'll calculate the exact
              combined odds you need, then — in the next phase — assemble a
              slip that hits it, matched to the risk profile you pick here.
            </p>
          </div>
        </div>

        {/* Prediction date selector (Correction 2026-02) ---------- */}
        <PredictionDateSelector
          value={predictionDate}
          onChange={(nextDate) => {
            setPredictionDate(nextDate);
            // Clear prior result so the user can't accidentally
            // Add-to-BetSlip legs from a different date.
            setBuildState({ loading: false, result: null, error: null });
          }}
          dates={availableDates}
          selectedDateInfo={selectedDateInfo}
          loading={datesLoading}
          error={datesError}
          todayUtc={availableDates.length ? undefined : undefined}
        />

        {/* Configuration grid ----------------------------------- */}
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
          {/* Left column: numeric inputs ------------------------ */}
          <Card className="bg-slate-900/70 border-slate-800 lg:col-span-2">
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-slate-200">
                <DollarSign className="h-5 w-5 text-emerald-400" />
                Money & Legs
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-6">
              {/* Stake --------------------------------------- */}
              <div className="space-y-2">
                <Label htmlFor="stake-input" className="text-slate-300">
                  Stake Amount (USD)
                </Label>
                <div className="relative">
                  <span className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-500 pointer-events-none">
                    $
                  </span>
                  <Input
                    id="stake-input"
                    data-testid="stake-input"
                    type="number"
                    inputMode="decimal"
                    step="0.01"
                    min={STAKE_MIN}
                    max={STAKE_MAX}
                    value={stake}
                    onChange={(e) => setStake(e.target.value)}
                    className={`pl-7 bg-slate-950 border-slate-700 text-slate-100 ${
                      errors.stake ? "border-rose-500" : ""
                    }`}
                    placeholder="20.00"
                  />
                </div>
                <p className="text-xs text-slate-500">
                  Decimal values allowed · min ${STAKE_MIN} · max ${STAKE_MAX.toLocaleString()}
                </p>
                {errors.stake && (
                  <p data-testid="stake-error" className="text-xs text-rose-400">
                    {errors.stake}
                  </p>
                )}
              </div>

              {/* Target amount ------------------------------- */}
              <div className="space-y-2">
                <Label htmlFor="target-input" className="text-slate-300">
                  Financial Target (USD)
                </Label>
                <div className="relative">
                  <span className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-500 pointer-events-none">
                    $
                  </span>
                  <Input
                    id="target-input"
                    data-testid="target-input"
                    type="number"
                    inputMode="decimal"
                    step="0.01"
                    min={0.01}
                    value={target}
                    onChange={(e) => setTarget(e.target.value)}
                    className={`pl-7 bg-slate-950 border-slate-700 text-slate-100 ${
                      errors.target ? "border-rose-500" : ""
                    }`}
                    placeholder="500.00"
                  />
                </div>
                {errors.target && (
                  <p data-testid="target-error" className="text-xs text-rose-400">
                    {errors.target}
                  </p>
                )}
              </div>

              {/* Target type --------------------------------- */}
              <div className="space-y-2">
                <Label className="text-slate-300">Target Type</Label>
                <div
                  data-testid="target-type-group"
                  className="grid grid-cols-1 sm:grid-cols-2 gap-3"
                >
                  {TARGET_TYPES.map((t) => {
                    const active = targetType === t.id;
                    const Icon = t.icon;
                    return (
                      <button
                        key={t.id}
                        type="button"
                        data-testid={`target-type-${t.id}`}
                        onClick={() => setTargetType(t.id)}
                        className={`text-left p-3 rounded-lg border transition ${
                          active
                            ? "bg-emerald-500/10 border-emerald-500/60"
                            : "bg-slate-950/60 border-slate-700 hover:border-slate-600"
                        }`}
                      >
                        <div className="flex items-center gap-2">
                          <Icon className={`h-4 w-4 ${active ? "text-emerald-400" : "text-slate-400"}`} />
                          <div className={`font-semibold ${active ? "text-emerald-300" : "text-slate-200"}`}>
                            {t.label}
                          </div>
                        </div>
                        <div className="text-xs text-slate-400 mt-1">{t.hint}</div>
                      </button>
                    );
                  })}
                </div>
                {errors.targetType && (
                  <p className="text-xs text-rose-400">{errors.targetType}</p>
                )}
              </div>

              {/* Max legs ------------------------------------ */}
              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <Label htmlFor="legs-input" className="text-slate-300 flex items-center gap-2">
                    <ListTree className="h-4 w-4 text-slate-500" />
                    Maximum Number of Legs
                  </Label>
                  <span className="text-slate-400 text-sm font-mono" data-testid="legs-display">
                    {maxLegs}
                  </span>
                </div>
                <Input
                  id="legs-input"
                  data-testid="legs-input"
                  type="number"
                  inputMode="numeric"
                  step="1"
                  min={LEGS_MIN}
                  max={LEGS_MAX}
                  value={maxLegs}
                  onChange={(e) => setMaxLegs(e.target.value)}
                  className={`bg-slate-950 border-slate-700 text-slate-100 ${
                    errors.maxLegs ? "border-rose-500" : ""
                  }`}
                />
                <p className="text-xs text-slate-500">
                  Between {LEGS_MIN} and {LEGS_MAX} legs
                </p>
                {errors.maxLegs && (
                  <p data-testid="legs-error" className="text-xs text-rose-400">
                    {errors.maxLegs}
                  </p>
                )}
              </div>

              {/* Risk profile -------------------------------- */}
              <div className="space-y-2">
                <Label className="text-slate-300">Risk Profile</Label>
                <div
                  data-testid="risk-profile-group"
                  className="grid grid-cols-1 sm:grid-cols-3 gap-3"
                >
                  {RISK_PROFILES.map((r) => {
                    const active = riskProfile === r.id;
                    const Icon = r.icon;
                    const activeCls =
                      r.accent === "emerald"
                        ? "bg-emerald-500/10 border-emerald-500/60"
                        : r.accent === "amber"
                        ? "bg-amber-500/10 border-amber-500/60"
                        : "bg-indigo-500/10 border-indigo-500/60";
                    const iconCls =
                      r.accent === "emerald"
                        ? "text-emerald-400"
                        : r.accent === "amber"
                        ? "text-amber-400"
                        : "text-indigo-400";
                    return (
                      <button
                        key={r.id}
                        type="button"
                        data-testid={`risk-profile-${r.id}`}
                        onClick={() => setRiskProfile(r.id)}
                        className={`text-left p-3 rounded-lg border transition ${
                          active
                            ? activeCls
                            : "bg-slate-950/60 border-slate-700 hover:border-slate-600"
                        }`}
                      >
                        <div className="flex items-center gap-2">
                          <Icon className={`h-4 w-4 ${active ? iconCls : "text-slate-400"}`} />
                          <div className={`font-semibold text-sm ${active ? "text-slate-100" : "text-slate-200"}`}>
                            {r.label}
                          </div>
                        </div>
                        <div className="text-xs text-slate-400 mt-1">{r.description}</div>
                      </button>
                    );
                  })}
                </div>
                {errors.riskProfile && (
                  <p className="text-xs text-rose-400">{errors.riskProfile}</p>
                )}
              </div>
            </CardContent>
          </Card>

          {/* Right column: live summary + CTA ------------------- */}
          <Card className="bg-slate-900/70 border-slate-800 lg:col-span-1 h-fit sticky top-20">
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-slate-200">
                <Sparkles className="h-5 w-5 text-indigo-400" />
                Your Target
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-4">
              <SummaryRow label="Stake" value={fmtMoney(stake)} testid="summary-stake" />
              <SummaryRow label="Desired target" value={fmtMoney(target)} testid="summary-target" />
              <SummaryRow
                label="Target type"
                value={selectedTargetType?.label || "—"}
                testid="summary-target-type"
              />
              <SummaryRow
                label="Maximum legs"
                value={Number.isFinite(Number(maxLegs)) ? maxLegs : "—"}
                testid="summary-max-legs"
              />
              <SummaryRow
                label="Risk profile"
                value={selectedRisk?.label || "—"}
                testid="summary-risk"
              />

              <div className="border-t border-slate-800 pt-4">
                <div className="text-xs uppercase tracking-wider text-slate-500 mb-1">
                  Required Combined Odds
                </div>
                <div
                  data-testid="required-odds"
                  className="text-4xl font-bold font-mono text-emerald-300"
                >
                  {combinedOdds !== null ? combinedOdds.toFixed(2) : "—"}
                </div>
                <p className="text-xs text-slate-500 mt-2 flex items-start gap-1">
                  <Info className="h-3.5 w-3.5 mt-0.5 shrink-0 text-slate-600" />
                  {targetType === "total_payout"
                    ? "Target ÷ Stake"
                    : "(Target + Stake) ÷ Stake"}
                </p>
              </div>

              <Button
                data-testid="generate-bet-button"
                onClick={onGenerate}
                className="w-full bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold"
                size="lg"
              >
                <Sparkles className="h-4 w-4 mr-2" />
                Generate My Bet
              </Button>
              <p className="text-xs text-slate-500 text-center">
                Validates the configuration and prepares it for the next phase.
                No bets placed yet.
              </p>
            </CardContent>
          </Card>
        </div>

        {/* Market Preferences (Phase 3) ------------------------- */}
        <MarketPreferences />

        {/* Build results (Phase 4) ------------------------------ */}
        <BuildResults state={buildState} />
      </div>
    </div>
  );
}

function SummaryRow({ label, value, testid }) {
  return (
    <div className="flex items-center justify-between text-sm">
      <span className="text-slate-400">{label}</span>
      <span data-testid={testid} className="text-slate-100 font-medium">
        {value}
      </span>
    </div>
  );
}

function fmtMoney(v) {
  const n = Number(v);
  if (!Number.isFinite(n) || n <= 0) return "—";
  return `$${n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

// ─── Market Preferences (Phase 3) ────────────────────────────────

/** Fetch the market catalogue once and cache it in sessionStorage.
 *  The catalogue is static per deploy so a stale cache is safe
 *  across a session. */
function useMarketCatalog(authHeaders) {
  const [catalog, setCatalog] = useState(() => {
    try {
      const cached = window.sessionStorage.getItem(MARKET_CATALOG_CACHE_KEY);
      return cached ? JSON.parse(cached) : null;
    } catch {
      return null;
    }
  });
  const [loading, setLoading] = useState(!catalog);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (catalog) return;
    let cancelled = false;
    (async () => {
      try {
        setLoading(true);
        const { data } = await axios.get(
          `${API}/target-payout/market-catalog`,
          { headers: authHeaders }
        );
        if (cancelled) return;
        setCatalog(data);
        try {
          window.sessionStorage.setItem(
            MARKET_CATALOG_CACHE_KEY,
            JSON.stringify(data)
          );
        } catch { /* quota — fine */ }
      } catch (e) {
        if (!cancelled) setError(e?.message || "Failed to load catalog");
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line
  }, []);

  return { catalog, loading, error };
}

export function MarketPreferences() {
  const { token } = useAuth() || {};
  const authHeaders = useMemo(
    () => (token ? { Authorization: `Bearer ${token}` } : {}),
    [token]
  );
  const { catalog, loading: catalogLoading, error: catalogError } =
    useMarketCatalog(authHeaders);

  const [enabled, setEnabled] = useState(() => new Set());
  const [expanded, setExpanded] = useState(() => new Set());
  const [prefsLoaded, setPrefsLoaded] = useState(false);
  const [saving, setSaving] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [lastSavedAt, setLastSavedAt] = useState(null);

  // Load saved preferences once we have a token.
  useEffect(() => {
    if (!token) return;
    let cancelled = false;
    (async () => {
      try {
        const { data } = await axios.get(
          `${API}/target-payout/preferences`,
          { headers: authHeaders }
        );
        if (cancelled) return;
        setEnabled(new Set(data.enabled_market_ids || []));
        setLastSavedAt(data.updated_at || null);
        setPrefsLoaded(true);
      } catch (e) {
        if (!cancelled) {
          toast.error("Couldn't load your market preferences — using defaults.");
          setPrefsLoaded(true);
        }
      }
    })();
    return () => { cancelled = true; };
  }, [token, authHeaders]);

  // Expand every category by default so users SEE the markets they
  // can toggle on first load.
  useEffect(() => {
    if (!catalog) return;
    setExpanded(new Set(catalog.categories.map((c) => c.id)));
  }, [catalog]);

  const supportedIds = useMemo(() => {
    if (!catalog) return new Set();
    const s = new Set();
    for (const c of catalog.categories) {
      for (const m of c.markets) {
        if (m.supported) s.add(m.id);
      }
    }
    return s;
  }, [catalog]);

  const toggleMarket = useCallback((mid) => {
    if (!supportedIds.has(mid)) return;  // hard-locked unsupported
    setEnabled((prev) => {
      const next = new Set(prev);
      if (next.has(mid)) next.delete(mid); else next.add(mid);
      return next;
    });
    setDirty(true);
  }, [supportedIds]);

  const toggleCategory = useCallback((cat) => {
    const catSupported = cat.markets.filter((m) => m.supported);
    if (catSupported.length === 0) return;
    const allOn = catSupported.every((m) => enabled.has(m.id));
    setEnabled((prev) => {
      const next = new Set(prev);
      for (const m of catSupported) {
        if (allOn) next.delete(m.id); else next.add(m.id);
      }
      return next;
    });
    setDirty(true);
  }, [enabled]);

  const toggleExpanded = useCallback((catId) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(catId)) next.delete(catId); else next.add(catId);
      return next;
    });
  }, []);

  const enableAll = useCallback(() => {
    if (!catalog) return;
    setEnabled(new Set(Array.from(supportedIds)));
    setDirty(true);
  }, [catalog, supportedIds]);

  const disableAll = useCallback(() => {
    setEnabled(new Set());
    setDirty(true);
  }, []);

  const save = useCallback(async () => {
    if (saving) return;
    setSaving(true);
    try {
      const { data } = await axios.put(
        `${API}/target-payout/preferences`,
        { enabled_market_ids: Array.from(enabled) },
        { headers: authHeaders }
      );
      setEnabled(new Set(data.enabled_market_ids || []));
      setLastSavedAt(data.updated_at || null);
      setDirty(false);
      toast.success(
        `Saved — ${data.enabled_market_ids.length} markets enabled.`
      );
    } catch (e) {
      toast.error("Failed to save preferences.");
    } finally {
      setSaving(false);
    }
  }, [saving, enabled, authHeaders]);

  const resetDefaults = useCallback(async () => {
    setSaving(true);
    try {
      const { data } = await axios.delete(
        `${API}/target-payout/preferences`,
        { headers: authHeaders }
      );
      setEnabled(new Set(data.enabled_market_ids || []));
      setLastSavedAt(data.updated_at || null);
      setDirty(false);
      toast.success("Preferences reset to default.");
    } catch (e) {
      toast.error("Failed to reset preferences.");
    } finally {
      setSaving(false);
    }
  }, [authHeaders]);

  const categoryState = useCallback(
    (cat) => {
      const supported = cat.markets.filter((m) => m.supported);
      if (supported.length === 0) return "none";
      const on = supported.filter((m) => enabled.has(m.id)).length;
      if (on === 0) return "none";
      if (on === supported.length) return "all";
      return "some";
    },
    [enabled]
  );

  if (catalogError) {
    return (
      <Card className="bg-slate-900/70 border-rose-800" data-testid="market-prefs-error">
        <CardContent className="p-6 text-rose-300 text-sm">
          Failed to load the market catalog: {catalogError}
        </CardContent>
      </Card>
    );
  }

  if (catalogLoading || !catalog || !prefsLoaded) {
    return (
      <Card className="bg-slate-900/70 border-slate-800" data-testid="market-prefs-loading">
        <CardContent className="p-6 text-slate-400 text-sm">
          Loading market preferences…
        </CardContent>
      </Card>
    );
  }

  const enabledCount = Array.from(enabled).filter((id) => supportedIds.has(id)).length;
  const totalSupported = supportedIds.size;

  return (
    <Card className="bg-slate-900/70 border-slate-800" data-testid="market-preferences">
      <CardHeader>
        <div className="flex items-start justify-between gap-4 flex-wrap">
          <div>
            <CardTitle className="flex items-center gap-2 text-slate-200">
              <Layers className="h-5 w-5 text-indigo-400" />
              Market Preferences
            </CardTitle>
            <p className="text-sm text-slate-400 mt-1">
              Choose which Betway markets the builder can pick from.
              Disabled markets will never appear in a generated slip.
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Badge
              data-testid="market-prefs-counter"
              className="bg-slate-800 text-slate-300 border-slate-700 font-mono"
            >
              {enabledCount}/{totalSupported} enabled
            </Badge>
            {lastSavedAt && !dirty && (
              <Badge className="bg-emerald-500/15 text-emerald-300 border-0 text-xs">
                Saved
              </Badge>
            )}
            {dirty && (
              <Badge className="bg-amber-500/15 text-amber-300 border-0 text-xs"
                     data-testid="market-prefs-dirty-badge">
                Unsaved
              </Badge>
            )}
          </div>
        </div>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="flex flex-wrap items-center gap-2">
          <Button
            data-testid="enable-all-markets"
            variant="outline"
            size="sm"
            onClick={enableAll}
            className="border-slate-700 bg-slate-950 hover:bg-slate-800 text-slate-100"
          >
            <CheckSquare className="h-4 w-4 mr-1" /> Enable All
          </Button>
          <Button
            data-testid="disable-all-markets"
            variant="outline"
            size="sm"
            onClick={disableAll}
            className="border-slate-700 bg-slate-950 hover:bg-slate-800 text-slate-100"
          >
            <Square className="h-4 w-4 mr-1" /> Disable All
          </Button>
          <div className="flex-1" />
          <Button
            data-testid="reset-market-prefs"
            variant="outline"
            size="sm"
            onClick={resetDefaults}
            disabled={saving}
            className="border-slate-700 bg-slate-950 hover:bg-slate-800 text-slate-100"
          >
            <RotateCcw className="h-4 w-4 mr-1" /> Reset to Default
          </Button>
          <Button
            data-testid="save-market-prefs"
            onClick={save}
            disabled={saving || !dirty}
            className="bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold"
            size="sm"
          >
            <Save className="h-4 w-4 mr-1" />
            {saving ? "Saving…" : "Save Preferences"}
          </Button>
        </div>

        <div className="space-y-2" data-testid="market-category-list">
          {catalog.categories.map((cat) => {
            const state = categoryState(cat);
            const isExpanded = expanded.has(cat.id);
            const supportedInCat = cat.markets.filter((m) => m.supported).length;
            const CategoryCheckIcon =
              state === "all" ? CheckSquare
                : state === "some" ? MinusSquare
                : Square;
            const ChevIcon = isExpanded ? ChevronDown : ChevronRight;
            return (
              <div
                key={cat.id}
                data-testid={`market-category-${cat.id}`}
                className="rounded-lg border border-slate-800 bg-slate-950/40 overflow-hidden"
              >
                <div className="flex items-stretch">
                  <button
                    type="button"
                    data-testid={`category-expand-${cat.id}`}
                    onClick={() => toggleExpanded(cat.id)}
                    className="flex-1 px-4 py-3 flex items-center gap-3 text-left hover:bg-slate-900 transition"
                  >
                    <ChevIcon className="h-4 w-4 text-slate-500 shrink-0" />
                    <div className="flex-1 min-w-0">
                      <div className="font-semibold text-slate-100 text-sm">
                        {cat.label}
                      </div>
                      <div className="text-xs text-slate-500 truncate">
                        {cat.description}
                      </div>
                    </div>
                    {supportedInCat === 0 && (
                      <Badge className="bg-slate-800 text-slate-500 border-0 text-[10px]">
                        <Lock className="h-3 w-3 mr-1" /> Not supported
                      </Badge>
                    )}
                  </button>
                  <button
                    type="button"
                    data-testid={`category-toggle-${cat.id}`}
                    disabled={supportedInCat === 0}
                    onClick={() => toggleCategory(cat)}
                    className="px-4 flex items-center border-l border-slate-800 hover:bg-slate-900 disabled:opacity-40 disabled:cursor-not-allowed transition"
                  >
                    <CategoryCheckIcon
                      className={`h-5 w-5 ${
                        state === "all"
                          ? "text-emerald-400"
                          : state === "some"
                          ? "text-amber-400"
                          : "text-slate-600"
                      }`}
                    />
                  </button>
                </div>
                {isExpanded && (
                  <div className="border-t border-slate-800 bg-slate-950/60 divide-y divide-slate-900">
                    {cat.markets.map((mk) => (
                      <MarketRow
                        key={mk.id}
                        market={mk}
                        checked={enabled.has(mk.id)}
                        onToggle={() => toggleMarket(mk.id)}
                      />
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </CardContent>
    </Card>
  );
}

function MarketRow({ market, checked, onToggle }) {
  const supported = !!market.supported;
  const Icon = checked ? CheckSquare : Square;
  return (
    <button
      type="button"
      data-testid={`market-row-${market.id}`}
      disabled={!supported}
      onClick={onToggle}
      className={`w-full px-4 py-2.5 flex items-center gap-3 text-left transition ${
        supported
          ? "hover:bg-slate-900 cursor-pointer"
          : "cursor-not-allowed opacity-60"
      }`}
    >
      {supported ? (
        <Icon
          data-testid={`market-check-${market.id}`}
          className={`h-4 w-4 shrink-0 ${checked ? "text-emerald-400" : "text-slate-600"}`}
        />
      ) : (
        <Lock className="h-4 w-4 shrink-0 text-slate-600" />
      )}
      <div className="flex-1 min-w-0">
        <div className="text-sm text-slate-200 flex items-center gap-2">
          {market.label}
          {!supported && (
            <Badge className="bg-slate-800 text-slate-500 border-0 text-[10px]">
              Not on Betway
            </Badge>
          )}
          {supported && market.note && (
            <Badge className="bg-slate-800/60 text-slate-400 border-0 text-[10px]">
              Note
            </Badge>
          )}
        </div>
        {!supported && market.unsupported_reason && (
          <div className="text-xs text-slate-500 mt-0.5">
            {market.unsupported_reason}
          </div>
        )}
        {supported && market.note && (
          <div className="text-xs text-slate-500 mt-0.5">{market.note}</div>
        )}
      </div>
    </button>
  );
}

// ─── Build Results (Phase 4 + Phase 7 progress) ──────────────────

const STRATEGY_META = {
  conservative: { label: "Conservative", accent: "emerald", icon: Shield },
  balanced:     { label: "Balanced",     accent: "indigo",  icon: Sparkles },
  aggressive:   { label: "Aggressive",   accent: "amber",   icon: Zap },
};

// Phase 7 — canonical analysis stage order.  Mirror of
// ``STAGE_IDS`` in ``routes/target_payout_routes.py``; UI never
// invents stages the backend didn't report.
export const ANALYSIS_STAGES = [
  { id: "discover_fixtures",        label: "Discovering fixtures",         icon: Search },
  { id: "retrieve_markets",         label: "Retrieving available markets", icon: ListChecks },
  { id: "apply_market_preferences", label: "Applying market preferences",  icon: Filter },
  { id: "analyze_statistics",       label: "Analyzing match statistics",   icon: BarChart3 },
  { id: "evaluate_probabilities",   label: "Evaluating probabilities",     icon: Percent },
  { id: "optimize_combinations",    label: "Optimizing combinations",      icon: GitBranch },
  { id: "validate_target_payout",   label: "Validating the target payout", icon: Trophy },
];

/** Pure merger: combine the canonical stage definitions with any
 *  stage records the backend returned.  While the request is in
 *  flight the UI calls this with an empty ``backendStages`` array;
 *  no stage is ever marked ``completed`` without a backend record.
 *
 *  Returns a list of ``{id, label, icon, status, elapsed_ms, note}``
 *  — exactly ``ANALYSIS_STAGES.length`` entries, in canonical order.
 */
export function mergeAnalysisStages(backendStages, {
  loading = false,
  activeIndex = 0,
  errored = false,
} = {}) {
  const byId = {};
  (backendStages || []).forEach((s) => {
    if (s && s.id) byId[s.id] = s;
  });
  return ANALYSIS_STAGES.map((def, i) => {
    const b = byId[def.id];
    if (b) {
      return {
        ...def,
        status: b.status || "completed",
        elapsed_ms: Number(b.elapsed_ms) || 0,
        note: b.note || null,
      };
    }
    // No backend record yet.  Decide status from the UI state:
    if (errored) {
      return { ...def, status: "skipped", elapsed_ms: 0, note: null };
    }
    if (loading) {
      // The "active" stage shows as running; everything after it as
      // pending.  We NEVER mark earlier stages as "completed" from
      // the UI alone — that would fabricate progress.
      if (i < activeIndex) return { ...def, status: "running", elapsed_ms: 0, note: null };
      if (i === activeIndex) return { ...def, status: "running", elapsed_ms: 0, note: null };
      return { ...def, status: "pending", elapsed_ms: 0, note: null };
    }
    return { ...def, status: "pending", elapsed_ms: 0, note: null };
  });
}

// ─── Prediction Date Selector (Correction 2026-02) ──────────────

/** Pure helper: formats a YYYY-MM-DD string as a short, readable
 *  label like "Wed · Jul 1, 2026" — used by the picker buttons.
 *  Returns the input unchanged if parsing fails (defensive). */
export function formatPredictionDateLabel(dateStr) {
  if (!dateStr || typeof dateStr !== "string") return dateStr || "";
  const parts = dateStr.slice(0, 10).split("-");
  if (parts.length !== 3) return dateStr;
  const [y, m, d] = parts.map((p) => parseInt(p, 10));
  if (!y || !m || !d) return dateStr;
  // Parse at UTC midnight to match the backend's day boundary.
  const dt = new Date(Date.UTC(y, m - 1, d));
  if (Number.isNaN(dt.getTime())) return dateStr;
  return dt.toLocaleDateString(undefined, {
    weekday: "short", month: "short", day: "numeric", year: "numeric",
    timeZone: "UTC",
  });
}

function PredictionDateSelector({
  value, onChange, dates, selectedDateInfo, loading, error,
}) {
  const hasDates = Array.isArray(dates) && dates.length > 0;
  const selectedCount = selectedDateInfo?.total_predictions ?? 0;
  const availableSet = useMemo(
    () => new Set((dates || []).map((d) => d.date)),
    [dates],
  );
  const selectedAvailable = hasDates && availableSet.has(value);

  return (
    <Card
      data-testid="prediction-date-card"
      className="bg-slate-900/70 border-slate-800"
    >
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 text-slate-200">
          <CalendarDays className="h-5 w-5 text-indigo-400" />
          Prediction Date
          {loading && (
            <Loader2 className="h-3.5 w-3.5 animate-spin text-indigo-400 ml-1" />
          )}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <p className="text-xs text-slate-400">
          Choose which day's Schedule predictions feed this build.
          Only dates with existing Quantum Engine predictions are
          offered — new predictions are never generated here.
        </p>
        <div className="flex flex-wrap items-center gap-3">
          <div className="flex items-center gap-2">
            <Label htmlFor="prediction-date-input" className="text-slate-300 text-sm">
              Date
            </Label>
            <Input
              id="prediction-date-input"
              data-testid="prediction-date-input"
              type="date"
              value={value || ""}
              onChange={(e) => onChange(e.target.value)}
              className="bg-slate-950/60 border-slate-700 text-slate-100 w-[11.5rem]"
            />
          </div>
          {hasDates && (
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-[11px] uppercase tracking-wider text-slate-500">
                Available
              </span>
              {dates.slice(0, 7).map((d) => {
                const active = d.date === value;
                return (
                  <button
                    key={d.date}
                    type="button"
                    data-testid={`prediction-date-chip-${d.date}`}
                    onClick={() => onChange(d.date)}
                    className={`px-2.5 py-1 rounded-md text-xs border transition-colors ${
                      active
                        ? "bg-indigo-500/20 border-indigo-500/60 text-indigo-100"
                        : "bg-slate-950/40 border-slate-700 text-slate-300 hover:border-slate-500"
                    }`}
                  >
                    {formatPredictionDateLabel(d.date)}
                    <span className={`ml-1.5 font-mono text-[10px] ${
                      active ? "text-indigo-300" : "text-slate-500"
                    }`}>
                      ({d.total_predictions})
                    </span>
                  </button>
                );
              })}
            </div>
          )}
        </div>

        {/* Status row — must be honest about availability + count */}
        {error ? (
          <div
            data-testid="prediction-date-error"
            className="text-xs text-rose-300 flex items-center gap-1.5"
          >
            <AlertTriangle className="h-3.5 w-3.5" />
            {String(error)}
          </div>
        ) : loading ? (
          <div className="text-xs text-slate-500">Loading available dates…</div>
        ) : !hasDates ? (
          <div
            data-testid="prediction-date-empty"
            className="text-xs text-amber-300 flex items-center gap-1.5"
          >
            <AlertTriangle className="h-3.5 w-3.5" />
            No compiled predictions are available yet. Ask the
            Quantum Engine to run a compile from the Schedule.
          </div>
        ) : !value ? (
          <div className="text-xs text-slate-500">Pick a date to continue.</div>
        ) : !selectedAvailable ? (
          <div
            data-testid="prediction-date-none"
            className="text-xs text-amber-300 flex items-center gap-1.5"
          >
            <AlertTriangle className="h-3.5 w-3.5" />
            No predictions exist for {formatPredictionDateLabel(value)} —
            the builder will return an empty pool. Pick one of the
            available dates above.
          </div>
        ) : (
          <div
            data-testid="prediction-date-summary"
            className="text-xs text-emerald-300 flex items-center gap-1.5"
          >
            <CheckCircle2 className="h-3.5 w-3.5" />
            {selectedCount} prediction{selectedCount === 1 ? "" : "s"} available
            for {formatPredictionDateLabel(value)}.
          </div>
        )}
      </CardContent>
    </Card>
  );
}


function AnalysisProgress({ loading, stages, error }) {
  // While the request is in flight the UI cycles a visual "focus"
  // through the stages so the user sees motion.  No stage is ever
  // claimed complete without a backend record — the focus is just
  // the icon that spins; every stage still reads "Running…".
  const [tick, setTick] = useState(0);
  useEffect(() => {
    if (!loading) return undefined;
    const t = window.setInterval(
      () => setTick((v) => (v + 1) % ANALYSIS_STAGES.length), 650,
    );
    return () => window.clearInterval(t);
  }, [loading]);

  const merged = useMemo(
    () => mergeAnalysisStages(stages, {
      loading, activeIndex: tick, errored: !!error && !stages,
    }),
    [stages, loading, tick, error]
  );
  const anyBackend = Array.isArray(stages) && stages.length > 0;
  const totalMs = anyBackend
    ? merged.reduce((s, x) => s + (Number(x.elapsed_ms) || 0), 0)
    : null;

  const panelClass = error && !anyBackend
    ? "bg-rose-500/5 border-rose-500/40"
    : anyBackend
      ? "bg-slate-900/70 border-slate-800"
      : "bg-slate-900/70 border-indigo-500/40";

  return (
    <Card
      data-testid="analysis-progress"
      className={`${panelClass}`}
    >
      <CardHeader className="pb-3">
        <CardTitle className="text-slate-200 flex items-center gap-2 text-base">
          {loading ? (
            <Loader2 className="h-4 w-4 animate-spin text-indigo-400" />
          ) : error && !anyBackend ? (
            <AlertTriangle className="h-4 w-4 text-rose-400" />
          ) : (
            <CheckCircle2 className="h-4 w-4 text-emerald-400" />
          )}
          <span>Analysis pipeline</span>
          {!loading && anyBackend && totalMs != null && (
            <Badge
              data-testid="analysis-progress-total"
              className="ml-2 bg-slate-800 border-0 text-slate-300 text-[10px] font-mono"
            >
              {totalMs < 1000
                ? `${totalMs.toFixed(0)} ms`
                : `${(totalMs / 1000).toFixed(2)} s`}
            </Badge>
          )}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        {merged.map((st, i) => (
          <StageRow key={st.id} stage={st} index={i} loading={loading} activeIndex={tick} />
        ))}
        {loading && (
          <p className="text-[11px] text-slate-500 pt-2 border-t border-slate-800">
            Stages mark as <span className="text-emerald-300">Completed</span> only
            after the backend reports real timings — no fabricated progress.
          </p>
        )}
      </CardContent>
    </Card>
  );
}

function StageRow({ stage, index, loading, activeIndex }) {
  const Icon = stage.icon;
  const running = stage.status === "running";
  const completed = stage.status === "completed";
  const skipped = stage.status === "skipped";
  const failed = stage.status === "failed";
  const pending = stage.status === "pending";
  const isActive = loading && index === activeIndex;

  const dotCls = failed ? "text-rose-400"
    : completed ? "text-emerald-400"
    : skipped ? "text-slate-500"
    : (running || isActive) ? "text-indigo-400"
    : "text-slate-600";

  return (
    <div
      data-testid={`stage-${stage.id}`}
      data-stage-status={stage.status}
      className={`flex items-center gap-3 rounded-md px-2 py-1.5 border ${
        failed
          ? "bg-rose-500/5 border-rose-500/30"
          : completed
          ? "bg-emerald-500/5 border-emerald-500/20"
          : (isActive && loading)
          ? "bg-indigo-500/5 border-indigo-500/30"
          : "bg-slate-950/40 border-slate-800"
      }`}
    >
      <div className="w-4 shrink-0 flex items-center justify-center">
        {isActive && loading ? (
          <Loader2 className="h-3.5 w-3.5 animate-spin text-indigo-400" />
        ) : completed ? (
          <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />
        ) : failed ? (
          <AlertTriangle className="h-3.5 w-3.5 text-rose-400" />
        ) : (
          <Icon className={`h-3.5 w-3.5 ${dotCls}`} />
        )}
      </div>
      <div className="flex-1 min-w-0">
        <div className="flex items-center justify-between gap-2">
          <span className={`text-xs ${
            completed ? "text-slate-200"
            : failed ? "text-rose-200"
            : skipped ? "text-slate-500"
            : "text-slate-300"
          }`}>
            {stage.label}
          </span>
          <span
            data-testid={`stage-status-${stage.id}`}
            className={`text-[10px] font-mono ${
              completed ? "text-emerald-300"
              : failed ? "text-rose-300"
              : skipped ? "text-slate-500"
              : (running || (isActive && loading)) ? "text-indigo-300"
              : "text-slate-500"
            }`}
          >
            {completed
              ? `${stage.elapsed_ms < 1 ? "<1" : stage.elapsed_ms.toFixed(0)} ms`
              : failed
              ? "Failed"
              : skipped
              ? "Skipped"
              : (running || (isActive && loading))
              ? "Running…"
              : "Pending"}
          </span>
        </div>
        {stage.note && !pending && (
          <div className="text-[10px] text-slate-500 truncate" title={stage.note}>
            {stage.note}
          </div>
        )}
      </div>
    </div>
  );
}

// Phase 5 — maximum tolerated 1X2 odds drift before we force the
// user to review before dropping into the BetSlip.  5% matches the
// Betway slip's own "odds changed" nudge.
const ODDS_DRIFT_THRESHOLD = 0.05;

/** Phase 5 — pure helper: compute recalculated combined odds for
 *  a slip whose per-leg odds have been refreshed from the Betway
 *  availability endpoint.  Returns ``{combined, drift_legs}`` where
 *  ``drift_legs`` is a list of `{index, stored, current, delta_pct}`
 *  for every leg whose odds moved beyond the threshold. */
export function recalcSlip(legs, refreshedByKey) {
  let combined = 1;
  const drift_legs = [];
  const refreshed_legs = legs.map((leg, i) => {
    const key = `${leg.home_team}||${leg.away_team}||${leg.league}||${leg.country}`;
    const r = refreshedByKey && refreshedByKey[key];
    const stored = Number(leg.odds) || null;
    let current = stored;
    // Only 1X2 markets have a cheap refresh path — leave everything
    // else at the stored odds (iter-315 pre-flight re-checks at place).
    const mt = String(leg.market_type || "").toLowerCase();
    if (r && (mt.includes("match result") || mt.includes("1x2"))) {
      const pick = String(leg.prediction || "").toLowerCase();
      let got = null;
      if (pick.includes("home")) got = r.home;
      else if (pick.includes("draw")) got = r.draw;
      else if (pick.includes("away")) got = r.away;
      if (got != null && Number.isFinite(Number(got))) {
        current = Number(got);
      }
    }
    if (current != null) combined *= current;
    if (stored != null && current != null && stored !== current) {
      const delta_pct = (current - stored) / stored;
      if (Math.abs(delta_pct) >= ODDS_DRIFT_THRESHOLD) {
        drift_legs.push({ index: i, stored, current, delta_pct });
      }
    }
    return { ...leg, odds: current };
  });
  return {
    combined_odds: combined,
    refreshed_legs,
    drift_legs,
  };
}

export function BuildResults({ state }) {
  if (state.loading) {
    return (
      <AnalysisProgress
        loading
        stages={null}
        error={null}
      />
    );
  }
  if (state.error) {
    return (
      <div className="space-y-4" data-testid="build-error-wrap">
        <AnalysisProgress
          loading={false}
          stages={state.errorStages || null}
          error={state.error}
        />
        <Card className="bg-slate-900/70 border-rose-800" data-testid="build-error">
          <CardContent className="p-6 text-rose-300 text-sm">
            {state.error}
          </CardContent>
        </Card>
      </div>
    );
  }
  if (!state.result) return null;

  const result = state.result;
  const alts = result.alternatives || [];
  const skipped = result.skipped_strategies || [];
  const pool = result.candidate_pool_size || 0;

  return (
    <div className="space-y-6" data-testid="build-results">
      {/* Phase 7 — analysis progress (real timings) ---------- */}
      <AnalysisProgress
        loading={false}
        stages={result.stages || null}
        error={null}
      />

      {/* Summary strip */}
      <Card className="bg-slate-900/70 border-slate-800">
        <CardContent className="p-4 flex flex-wrap items-center gap-4 text-sm">
          <Badge className="bg-indigo-500/20 text-indigo-300 border-0">
            Build id: <span className="font-mono ml-1">{result.build_id || "—"}</span>
          </Badge>
          {result.prediction_date && (
            <Badge
              data-testid="build-prediction-date-badge"
              className="bg-slate-800 text-slate-200 border-0"
            >
              Date:{" "}
              <span className="font-mono ml-1">
                {formatPredictionDateLabel(result.prediction_date)}
              </span>
            </Badge>
          )}
          <span className="text-slate-400">
            Candidate pool: <span className="text-slate-100 font-medium">{pool}</span>
          </span>
          {Array.isArray(result.market_whitelist_applied) && (
            <span className="text-slate-400">
              Markets applied:{" "}
              <span className="text-slate-100 font-medium">
                {result.market_whitelist_applied.length}
              </span>
            </span>
          )}
          <span className="text-slate-400">
            Required odds:{" "}
            <span className="text-emerald-300 font-mono">
              {Number(result.requested?.required_combined_odds || 0).toFixed(2)}
            </span>
          </span>
        </CardContent>
      </Card>

      {/* Source-of-truth transparency (Correction 2026-02) --- */}
      {result.predictions_source && (
        <Card
          data-testid="predictions-source-card"
          className="bg-emerald-500/5 border-emerald-500/30"
        >
          <CardContent className="p-3 flex items-start gap-3 text-xs text-emerald-200">
            <CheckCircle2 className="h-4 w-4 mt-0.5 shrink-0 text-emerald-400" />
            <div className="space-y-0.5">
              <div className="font-medium">
                Picks pulled directly from the Schedule's Quantum Engine
              </div>
              <div className="text-emerald-300/80">
                Source:{" "}
                <span className="font-mono">
                  {result.predictions_source.endpoint || "/api/predictions/tiered"}
                </span>{" "}
                · Mode:{" "}
                <span className="font-mono">
                  {result.predictions_source.mode || "read-only"}
                </span>
              </div>
              <div className="text-slate-400">
                {result.predictions_source.note ||
                  "Target Payout Builder is a pure consumer of existing predictions — it never regenerates them."}
              </div>
            </div>
          </CardContent>
        </Card>
      )}

      {/* Alternatives */}
      {alts.length === 0 && (
        <Card className="bg-slate-900/70 border-amber-800" data-testid="no-alternatives">
          <CardContent className="p-6 space-y-3">
            <div className="text-amber-300 font-semibold flex items-center gap-2">
              <Info className="h-5 w-5" /> No qualifying slip hit your target
            </div>
            <p className="text-sm text-slate-400">
              The engine will not force picks to reach a target when the
              numbers don't support it. Try raising Max Legs, lowering the
              Financial Target, or widening enabled markets.
            </p>
          </CardContent>
        </Card>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4" data-testid="strategy-grid">
        {alts.map((a) => (
          <StrategyCard
            key={a.strategy}
            alt={a}
            candidatePool={result.candidate_pool || []}
            targetPayout={Number(result.requested?.target || 0)}
            targetType={result.requested?.target_type || "payout"}
          />
        ))}
      </div>

      {/* Skipped strategies — explain why */}
      {skipped.length > 0 && (
        <Card className="bg-slate-900/70 border-slate-800" data-testid="skipped-strategies">
          <CardHeader>
            <CardTitle className="text-sm text-slate-300 flex items-center gap-2">
              <Info className="h-4 w-4 text-slate-500" /> Strategies with no qualifying slip
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-2 text-sm">
            {skipped.map((s) => (
              <div key={s.strategy} className="flex gap-3">
                <span className="text-slate-400 w-28 shrink-0 capitalize">{s.strategy}</span>
                <span className="text-slate-500">{s.reason}</span>
              </div>
            ))}
          </CardContent>
        </Card>
      )}
    </div>
  );
}

// 2026-11-III — stable identity for a leg across removal / replacement.
// Falls back through fixture_id / market_type / prediction so a candidate
// row (which lacks match_id) still produces a deterministic key.
function legKey(leg) {
  if (!leg) return "";
  const fid = leg.fixture_id ?? leg.match_id ?? "";
  const m = leg.market_type || leg.market_label || leg.market || "";
  const p = leg.prediction || leg.pick || "";
  return `${fid}||${m}||${p}`;
}

function StrategyCard({ alt, candidatePool = [], targetPayout = 0, targetType = "payout" }) {
  const meta = STRATEGY_META[alt.strategy] || STRATEGY_META.balanced;
  const Icon = meta.icon;
  const accentRing =
    meta.accent === "emerald" ? "border-emerald-500/60"
    : meta.accent === "amber" ? "border-amber-500/60"
    : "border-indigo-500/60";
  const accentIcon =
    meta.accent === "emerald" ? "text-emerald-400"
    : meta.accent === "amber" ? "text-amber-400"
    : "text-indigo-400";

  // Phase 5 — Add to BetSlip flow: validate availability + odds via
  // the existing /betway/availability/odds endpoint before bulk-
  // adding the legs into the existing BetSlipContext.
  const { token } = useAuth() || {};
  const { bulkAddPicks, setDrawerOpen } = useBetSlip();
  const [validation, setValidation] = useState(null);
  const [checking, setChecking] = useState(false);

  // 2026-11-III — per-card mutation state.
  //   removedKeys     : stable legKeys the user (or bulk-remove)
  //                     has struck from this slip.
  //   replacementsByOriginalKey : stable legKey of the DROPPED leg
  //                     → candidate row that replaced it.
  const [removedKeys, setRemovedKeys] = useState(() => new Set());
  const [replacementsByOriginalKey, setReplacementsByOriginalKey] = useState(
    () => new Map()
  );

  // 2026-11-III — derived active legs.  Original legs with
  //   * replacements swapped in at the same position
  //   * removed legs filtered out entirely
  // Everything downstream (validation, picks, fingerprint, odds)
  // runs off this list.
  const activeLegs = useMemo(() => {
    return (alt.legs || [])
      .map((leg) => {
        const k = legKey(leg);
        if (removedKeys.has(k)) return null;
        const repl = replacementsByOriginalKey.get(k);
        return repl ? { ...leg, ...repl } : leg;
      })
      .filter(Boolean);
  }, [alt.legs, removedKeys, replacementsByOriginalKey]);

  const activeCombinedOdds = useMemo(() => {
    if (activeLegs.length === 0) return 0;
    return activeLegs.reduce(
      (acc, l) => acc * Number(l.odds || 1), 1
    );
  }, [activeLegs]);
  const activePayout = activeCombinedOdds * Number(alt.stake || 0);
  const activeNetProfit = activePayout - Number(alt.stake || 0);
  const isMutated =
    removedKeys.size > 0 || replacementsByOriginalKey.size > 0;
  // Resolve the user's dollar target so we can warn when the new
  // payout drops below it.  ``target_type`` can be "payout" or
  // "net_profit" (the backend already echoes both in requested).
  const effectiveTarget =
    targetType === "net_profit"
      ? Number(targetPayout || 0) + Number(alt.stake || 0)
      : Number(targetPayout || 0);
  const belowTarget =
    isMutated && effectiveTarget > 0 && activePayout < effectiveTarget;

  const authHeaders = useMemo(
    () => (token ? { Authorization: `Bearer ${token}` } : {}),
    [token]
  );

  // Candidate-pool bookkeeping — which prediction_keys are already
  // on the slip (so "replace" doesn't offer a fixture we already have).
  const activeFixtureIds = useMemo(
    () => new Set(activeLegs.map((l) => String(l.fixture_id || ""))),
    [activeLegs]
  );
  const activeLegKeys = useMemo(
    () => new Set(activeLegs.map((l) => legKey(l))),
    [activeLegs]
  );

  // Return the highest-confidence candidate not already on the slip,
  // not on a fixture we already have, and (optionally) matching a
  // preferred market.  Candidate pool is pre-filtered by the backend
  // to only Betway-live leagues.
  const pickReplacement = useCallback(
    (droppedLeg) => {
      const preferMarket = (droppedLeg?.market_type || "").toLowerCase();
      // Sort by confidence desc so the "next best" is deterministic.
      const sorted = [...(candidatePool || [])].sort(
        (a, b) => Number(b.confidence || 0) - Number(a.confidence || 0),
      );
      const pickFrom = (filter) =>
        sorted.find(
          (c) =>
            filter(c) &&
            !activeFixtureIds.has(String(c.fixture_id || "")) &&
            !activeLegKeys.has(legKey(c))
        );
      // Prefer same market first (keeps the slip's risk profile).
      return (
        pickFrom((c) => (c.market_type || "").toLowerCase() === preferMarket) ||
        pickFrom(() => true) ||
        null
      );
    },
    [candidatePool, activeFixtureIds, activeLegKeys]
  );

  const removeLeg = useCallback((leg) => {
    const k = legKey(leg);
    setRemovedKeys((prev) => {
      const next = new Set(prev);
      next.add(k);
      return next;
    });
    setReplacementsByOriginalKey((prev) => {
      if (!prev.has(k)) return prev;
      const next = new Map(prev);
      next.delete(k);
      return next;
    });
    setValidation(null);   // force a re-check with the new leg set
  }, []);

  const replaceLeg = useCallback(
    (droppedLeg) => {
      const picked = pickReplacement(droppedLeg);
      if (!picked) {
        toast.error(
          "No spare candidate available — try removing this leg or rebuilding."
        );
        return;
      }
      const originalKey = legKey(droppedLeg);
      setReplacementsByOriginalKey((prev) => {
        const next = new Map(prev);
        next.set(originalKey, picked);
        return next;
      });
      setRemovedKeys((prev) => {
        if (!prev.has(originalKey)) return prev;
        const next = new Set(prev);
        next.delete(originalKey);
        return next;
      });
      setValidation(null);   // new leg → re-check
      toast.success(
        `Swapped in ${picked.home_team} vs ${picked.away_team} (${picked.market_type} · ${picked.prediction}).`,
      );
    },
    [pickReplacement]
  );

  const continueWithMapped = useCallback(() => {
    if (!validation) return;
    const unmappedKeys = new Set(
      validation.unmatched_legs
        .filter((u) => u.reason !== "odds_unavailable")
        .map((u) => legKey(activeLegs[u.index]))
        .filter(Boolean)
    );
    if (unmappedKeys.size === 0) return;
    setRemovedKeys((prev) => {
      const next = new Set(prev);
      unmappedKeys.forEach((k) => next.add(k));
      return next;
    });
    setValidation(null);
    toast.message(
      `Dropped ${unmappedKeys.size} unmapped leg${unmappedKeys.size === 1 ? "" : "s"} — re-checking the rest.`
    );
  }, [validation, activeLegs]);

  const runValidation = useCallback(async () => {
    if (activeLegs.length === 0) return;
    setChecking(true);
    setValidation(null);
    try {
      const matches = activeLegs.map((l) => ({
        home_team: l.home_team,
        away_team: l.away_team,
        league: l.league,
        country: l.country,
      }));
      let refreshedByKey = {};
      let unmatched_legs = [];
      try {
        const { data } = await axios.post(
          `${API}/betway/availability/odds`,
          { matches },
          { headers: authHeaders }
        );
        const rows = data?.results || data?.odds || [];
        rows.forEach((r, i) => {
          const leg = activeLegs[i];
          if (!leg) return;
          const key = `${leg.home_team}||${leg.away_team}||${leg.league}||${leg.country}`;
          // 2026-11-II — ``matched`` is now the authoritative flag:
          // the backend sets ``matched: true`` whenever the fixture
          // itself resolved in the Betway cache, even when the
          // 1X2 strip is still being parsed.  Treat ``matched`` OR
          // the presence of ANY odds/href as "on calendar" so a
          // calendar_v2 shell doesn't look like a hard miss.
          const anyOdds =
            r && (r.home != null || r.draw != null || r.away != null);
          const matched =
            !!r && (r.matched === true || anyOdds || !!r.href);
          if (matched) {
            if (anyOdds) {
              refreshedByKey[key] = r;
            } else {
              // On the Betway calendar but odds not yet parsed —
              // distinct bucket so the UI can say "we'll use the
              // stored odds and Betway re-validates at placement".
              unmatched_legs.push({
                index: i,
                home_team: leg.home_team,
                away_team: leg.away_team,
                league: leg.league,
                kickoff: r.kickoff || null,
                reason: "odds_unavailable",
              });
            }
          } else {
            unmatched_legs.push({
              index: i,
              home_team: leg.home_team,
              away_team: leg.away_team,
              league: leg.league,
              reason: r?.reason || "fixture_not_on_betway_calendar",
            });
          }
        });
      } catch (e) {
        // Endpoint unreachable — surface the issue but still allow
        // the user to proceed with STORED odds (Betway's own slip
        // validator is the last line of defence).
        toast.message(
          "Couldn't refresh odds — using the odds from the build.",
          { description: "Betway will re-validate at placement." }
        );
      }
      const recalc = recalcSlip(activeLegs, refreshedByKey);
      setValidation({
        unmatched_legs,
        drift_legs: recalc.drift_legs,
        refreshed_legs: recalc.refreshed_legs,
        recalculated_combined_odds: recalc.combined_odds,
      });
    } finally {
      setChecking(false);
    }
  }, [activeLegs, authHeaders]);

  const sendToBetSlip = useCallback(
    (opts = {}) => {
      const { force = false } = opts;
      const v = validation;
      if (!v) return;
      // 2026-11-III — must have at least 2 active legs to form a
      // parlay.  Below that → Rebuild is the honest path.
      if (activeLegs.length < 2) {
        toast.error(
          "You need at least 2 legs to form a parlay. Rebuild to pick fresh picks."
        );
        return;
      }
      // 2026-11-II — ``odds_unavailable`` legs are on the Betway
      // calendar; only ``fixture_not_on_betway_calendar`` is a
      // hard block.  Betway re-validates at placement time anyway.
      const hardMisses = v.unmatched_legs.filter(
        (u) => u.reason !== "odds_unavailable"
      );
      if (hardMisses.length > 0) {
        toast.error(
          "Some legs couldn't be mapped onto Betway's calendar — remove or rebuild before adding."
        );
        return;
      }
      if (v.drift_legs.length > 0 && !force) {
        toast.error(
          "Odds have changed since the build — review the diff before adding."
        );
        return;
      }
      // Convert each leg into the existing BetSlipContext pick shape.
      const picks = v.refreshed_legs.map((leg) => ({
        fixture_id: leg.fixture_id,
        match_id: leg.match_id,
        home_team: leg.home_team,
        away_team: leg.away_team,
        league: leg.league,
        country: leg.country,
        kickoff: leg.kickoff_at,
        market_type: leg.market_type,
        prediction: leg.prediction,
        odds: leg.odds,
        confidence: leg.confidence,
        risk_level: leg.risk_level,
        is_live: false,
        source: "target_payout_builder",
        build_strategy: alt.strategy,
      }));
      const summary = bulkAddPicks(picks);
      if (summary.added === 0) {
        toast.message(
          "Every leg was already on your slip.",
          { description: `${summary.skipped_duplicates} duplicate(s) skipped.` }
        );
      } else {
        const skip = summary.skipped_duplicates
          ? ` · ${summary.skipped_duplicates} duplicate(s) skipped`
          : "";
        toast.success(
          `Added ${summary.added} leg(s) to BetSlip${skip}.`
        );
        setDrawerOpen(true);
      }
    },
    [validation, bulkAddPicks, setDrawerOpen, alt.strategy, activeLegs.length]
  );

  const canAdd =
    validation &&
    activeLegs.length >= 2 &&
    validation.unmatched_legs.filter(
      (u) => u.reason !== "odds_unavailable"
    ).length === 0 &&
    validation.drift_legs.length === 0;
  const hasDrift = validation && validation.drift_legs.length > 0;
  const hasUnmatched =
    validation &&
    validation.unmatched_legs.filter(
      (u) => u.reason !== "odds_unavailable"
    ).length > 0;
  const tooFewLegs = activeLegs.length < 2;

  // ── Phase 6 — placement flow state ────────────────────────────
  // placementStage: idle → added → review → placing → placed | failed
  const [placementStage, setPlacementStage] = useState("idle");
  const [placementResult, setPlacementResult] = useState(null);
  const [manualOpen, setManualOpen] = useState(false);
  const [addedPicks, setAddedPicks] = useState([]);
  const { reserveSubmissionId, addPendingSubmission } = useBetSlip();

  // Wrap the Phase 5 sendToBetSlip so a success moves us into the
  // "added" stage (which enables Phase 6's REVIEW & PLACE BET).
  const sendAndRevealPhase6 = useCallback(
    (opts = {}) => {
      const v = validation;
      if (!v) return;
      if (activeLegs.length < 2) {
        sendToBetSlip(opts);   // delegates to the ≥2 legs toast.
        return;
      }
      if (
        v.unmatched_legs.filter((u) => u.reason !== "odds_unavailable").length > 0 ||
        (v.drift_legs.length > 0 && !opts.force)
      ) {
        sendToBetSlip(opts);
        return;
      }
      const picks = v.refreshed_legs.map((leg) => ({
        fixture_id: leg.fixture_id,
        match_id: leg.match_id,
        home_team: leg.home_team,
        away_team: leg.away_team,
        league: leg.league,
        country: leg.country,
        kickoff: leg.kickoff_at,
        market_type: leg.market_type,
        prediction: leg.prediction,
        odds: leg.odds,
        confidence: leg.confidence,
        risk_level: leg.risk_level,
        is_live: false,
        source: "target_payout_builder",
        build_strategy: alt.strategy,
      }));
      const summary = bulkAddPicks(picks);
      if (summary.added > 0) {
        toast.success(`Added ${summary.added} leg(s) to BetSlip.`);
      } else if (summary.skipped_duplicates > 0) {
        toast.message("Every leg was already on your slip — proceeding to review.");
      }
      setDrawerOpen(true);
      setAddedPicks(picks);
      setPlacementStage("added");
    },
    [validation, sendToBetSlip, bulkAddPicks, setDrawerOpen, alt.strategy, activeLegs.length]
  );

  return (
    <Card
      data-testid={`strategy-${alt.strategy}`}
      className={`bg-slate-900/70 border ${accentRing}`}
    >
      <CardHeader className="pb-3">
        <div className="flex items-center justify-between">
          <CardTitle className="text-slate-100 flex items-center gap-2 text-base">
            <Icon className={`h-4 w-4 ${accentIcon}`} /> {meta.label}
          </CardTitle>
          <Badge
            data-testid={`leg-count-${alt.strategy}`}
            className={`border-0 text-[10px] font-mono ${isMutated ? "bg-amber-500/20 text-amber-200" : "bg-slate-800 text-slate-300"}`}
          >
            {isMutated && (
              <span className="line-through text-slate-500 mr-1">
                {alt.leg_count}
              </span>
            )}
            {activeLegs.length}&nbsp;legs
          </Badge>
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="grid grid-cols-2 gap-x-3 gap-y-1 text-xs">
          <ResultRow
            label="Combined odds"
            value={
              isMutated ? (
                <>
                  <span className="text-slate-500 line-through mr-1">
                    {Number(alt.combined_odds).toFixed(2)}
                  </span>
                  <span className="text-slate-100">
                    {Number(activeCombinedOdds).toFixed(2)}
                  </span>
                </>
              ) : (
                Number(alt.combined_odds).toFixed(2)
              )
            }
            mono
            testid={`combined-odds-${alt.strategy}`}
          />
          <ResultRow label="Stake" value={`$${alt.stake.toFixed(2)}`} mono />
          <ResultRow
            label="Total payout"
            value={
              isMutated ? (
                <>
                  <span className="text-slate-500 line-through mr-1">
                    ${Number(alt.potential_total_payout).toFixed(2)}
                  </span>
                  <span className={belowTarget ? "text-rose-300" : "text-emerald-300"}>
                    ${activePayout.toFixed(2)}
                  </span>
                </>
              ) : (
                `$${Number(alt.potential_total_payout).toFixed(2)}`
              )
            }
            mono
            emerald={!isMutated}
            testid={`payout-${alt.strategy}`}
          />
          <ResultRow
            label="Net profit"
            value={
              isMutated ? (
                <>
                  <span className="text-slate-500 line-through mr-1">
                    ${Number(alt.potential_net_profit).toFixed(2)}
                  </span>
                  <span className={belowTarget ? "text-rose-300" : "text-emerald-300"}>
                    ${activeNetProfit.toFixed(2)}
                  </span>
                </>
              ) : (
                `$${Number(alt.potential_net_profit).toFixed(2)}`
              )
            }
            mono
            emerald={!isMutated}
          />
          <ResultRow
            label="Joint probability"
            value={`${(alt.approx_joint_probability * 100).toFixed(2)}%`}
            mono
            testid={`joint-prob-${alt.strategy}`}
          />
          <ResultRow label="Risk" value={alt.risk_classification} mono />
        </div>
        {belowTarget && (
          <div
            data-testid={`below-target-warning-${alt.strategy}`}
            className="text-xs text-amber-200 bg-amber-500/10 border border-amber-500/40 rounded-md p-2"
          >
            New payout of <span className="font-mono">${activePayout.toFixed(2)}</span>{" "}
            falls below your target of{" "}
            <span className="font-mono">${effectiveTarget.toFixed(2)}</span> —
            stake is unchanged.  Remove a weaker leg or rebuild for a fresh slip.
          </div>
        )}
        <div className="border-t border-slate-800 pt-3 space-y-2">
          {activeLegs.map((leg, idx) => (
            <LegRow
              key={legKey(leg) || idx}
              leg={leg}
              onRemove={activeLegs.length > 1 ? () => removeLeg(leg) : null}
              testidPrefix={`leg-${alt.strategy}-${idx}`}
            />
          ))}
          {activeLegs.length === 0 && (
            <div
              data-testid={`all-legs-removed-${alt.strategy}`}
              className="text-xs text-slate-500"
            >
              All legs removed — rebuild to pick fresh picks.
            </div>
          )}
        </div>

        {/* Phase 5 — Validation state (surfaced INSIDE the card) -- */}
        {validation && placementStage === "idle" && (
          <ValidationPanel
            validation={validation}
            originalCombined={alt.combined_odds}
            stake={alt.stake}
            strategy={alt.strategy}
            activeLegs={activeLegs}
            onRemoveLeg={(idx) => removeLeg(activeLegs[idx])}
            onReplaceLeg={(idx) => replaceLeg(activeLegs[idx])}
            onContinueWithMapped={continueWithMapped}
            hasSpareCandidates={(candidatePool || []).length > 0}
          />
        )}

        {/* Action row (Phase 5 → 6) --------------------------- */}
        {placementStage === "idle" && (
          <div className="pt-3 border-t border-slate-800 space-y-2">
            {tooFewLegs && (
              <div className="flex gap-2">
                <Button
                  data-testid={`too-few-legs-rebuild-${alt.strategy}`}
                  size="sm"
                  variant="outline"
                  onClick={() => window.scrollTo({ top: 0, behavior: "smooth" })}
                  className="flex-1 border-rose-500/60 bg-rose-500/10 hover:bg-rose-500/20 text-rose-100"
                >
                  Rebuild — need at least 2 legs
                </Button>
              </div>
            )}
            {!tooFewLegs && !validation && (
              <Button
                data-testid={`validate-${alt.strategy}`}
                onClick={runValidation}
                disabled={checking}
                className="w-full bg-slate-800 hover:bg-slate-700 text-slate-100"
                size="sm"
              >
                {checking ? (
                  <><Loader2 className="h-4 w-4 mr-1 animate-spin" />
                    Checking availability…</>
                ) : (
                  <><PlusCircle className="h-4 w-4 mr-1" />
                    Add to BetSlip</>
                )}
              </Button>
            )}
            {!tooFewLegs && validation && !canAdd && (
              <div className="flex gap-2">
                <Button
                  data-testid={`recheck-${alt.strategy}`}
                  variant="outline"
                  size="sm"
                  onClick={runValidation}
                  disabled={checking}
                  className="flex-1 border-slate-700 bg-slate-950 hover:bg-slate-800 text-slate-100"
                >
                  {checking ? (
                    <><Loader2 className="h-4 w-4 mr-1 animate-spin" />Re-checking…</>
                  ) : (<>Re-check availability</>)}
                </Button>
                {hasDrift && !hasUnmatched && (
                  <Button
                    data-testid={`add-after-review-${alt.strategy}`}
                    size="sm"
                    onClick={() => sendAndRevealPhase6({ force: true })}
                    className="flex-1 bg-amber-500 hover:bg-amber-400 text-slate-950 font-semibold"
                  >
                    Add anyway at new odds
                  </Button>
                )}
              </div>
            )}
            {canAdd && (
              <Button
                data-testid={`confirm-add-${alt.strategy}`}
                onClick={() => sendAndRevealPhase6()}
                className="w-full bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold"
                size="sm"
              >
                <PlusCircle className="h-4 w-4 mr-1" />
                Confirm &amp; add {activeLegs.length} legs to BetSlip
              </Button>
            )}
          </div>
        )}

        {/* Phase 6 — Placement options ------------------------- */}
        {placementStage === "added" && (
          <div className="pt-3 border-t border-slate-800 space-y-2"
               data-testid={`placement-options-${alt.strategy}`}>
            <div className="text-xs text-emerald-300 flex items-center gap-1.5">
              <CheckCircle2 className="h-3.5 w-3.5" /> Legs added to BetSlip
            </div>
            <div className="grid grid-cols-1 gap-2">
              <Button
                data-testid={`review-place-${alt.strategy}`}
                onClick={() => setPlacementStage("review")}
                className="w-full bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold"
                size="sm"
              >
                <Rocket className="h-4 w-4 mr-1" /> Review &amp; Place Bet
              </Button>
              <Button
                data-testid={`place-manually-${alt.strategy}`}
                onClick={() => setManualOpen(true)}
                variant="outline"
                className="w-full border-slate-700 bg-slate-950 hover:bg-slate-800 text-slate-100"
                size="sm"
              >
                <Hand className="h-4 w-4 mr-1" /> Place Bet Manually
              </Button>
            </div>
          </div>
        )}

        {placementStage === "review" && (
          <ReviewPanel
            alt={alt}
            picks={addedPicks.length ? addedPicks : activeLegs}
            onCancel={() => setPlacementStage("added")}
            onConfirmed={(result) => {
              setPlacementResult(result);
              setPlacementStage(result.ok ? "placed" : "failed");
            }}
            reserveSubmissionId={reserveSubmissionId}
            addPendingSubmission={addPendingSubmission}
            authHeaders={authHeaders}
          />
        )}

        {placementStage === "placing" && (
          <div
            data-testid={`placement-placing-${alt.strategy}`}
            className="bg-slate-800/40 border border-slate-700 rounded-md p-3 text-xs text-slate-300 flex items-center gap-2"
          >
            <Loader2 className="h-4 w-4 animate-spin" />
            Submitting your slip to Betway…
          </div>
        )}

        {(placementStage === "placed" || placementStage === "failed")
          && placementResult && (
            <PlacementResult
              result={placementResult}
              strategy={alt.strategy}
              onDismiss={() => {
                setPlacementStage("added");
                setPlacementResult(null);
              }}
            />
          )}

        {manualOpen && (
          <ManualPanel
            alt={alt}
            picks={addedPicks.length ? addedPicks : activeLegs}
            onClose={() => setManualOpen(false)}
            authHeaders={authHeaders}
          />
        )}

        <p className="text-[10px] text-slate-500 leading-snug">
          Joint probability is an approximation —{" "}
          {alt.joint_probability_method}
        </p>
      </CardContent>
    </Card>
  );
}

function ValidationPanel({
  validation, originalCombined, stake, strategy,
  activeLegs = [], onRemoveLeg, onReplaceLeg,
  onContinueWithMapped, hasSpareCandidates = false,
}) {
  const { unmatched_legs, drift_legs, recalculated_combined_odds } = validation;
  const recalcPayout = recalculated_combined_odds * stake;
  // 2026-11-II — split calendar misses (block) from odds-only
  // misses (warning).
  const unmatched_hard = unmatched_legs.filter(
    (u) => u.reason !== "odds_unavailable"
  );
  const unmatched_soft = unmatched_legs.filter(
    (u) => u.reason === "odds_unavailable"
  );
  if (unmatched_legs.length === 0 && drift_legs.length === 0) {
    return (
      <div
        data-testid={`validation-ok-${strategy}`}
        className="bg-emerald-500/10 border border-emerald-500/40 rounded-md p-3 text-xs text-emerald-300"
      >
        All legs matched on Betway — odds unchanged.  Combined odds
        stay at <span className="font-mono">{originalCombined.toFixed(2)}</span>.
      </div>
    );
  }
  return (
    <div
      data-testid={`validation-issues-${strategy}`}
      className="bg-amber-500/5 border border-amber-500/40 rounded-md p-3 space-y-2 text-xs"
    >
      <div className="flex items-center gap-2 text-amber-300 font-semibold">
        <AlertTriangle className="h-4 w-4" />
        {unmatched_hard.length > 0
          ? "Some selections couldn't be mapped onto Betway"
          : unmatched_soft.length > 0 && drift_legs.length === 0
          ? "Odds pending on some legs — Betway will revalidate"
          : "Odds have changed since the build"}
      </div>
      {unmatched_hard.length > 0 && (
        <>
          <ul
            data-testid={`validation-hard-misses-${strategy}`}
            className="space-y-1.5 text-slate-300"
          >
            {unmatched_hard.map((u) => (
              <li
                key={`h-${u.index}`}
                data-testid={`validation-hard-row-${strategy}-${u.index}`}
                className="flex items-start justify-between gap-2 bg-slate-950/50 border border-slate-800 rounded-md p-2"
              >
                <div className="min-w-0">
                  <div className="text-slate-100 truncate">
                    {u.home_team} vs {u.away_team}
                  </div>
                  <div className="text-slate-500 truncate">
                    {u.league} ·{" "}
                    <span className="font-mono">{u.reason}</span>
                  </div>
                </div>
                <div className="flex gap-1 shrink-0">
                  {onReplaceLeg && hasSpareCandidates && (
                    <button
                      type="button"
                      data-testid={`replace-leg-${strategy}-${u.index}`}
                      onClick={() => onReplaceLeg(u.index)}
                      className="px-2 py-1 text-[10px] rounded border border-indigo-500/50 bg-indigo-500/10 hover:bg-indigo-500/20 text-indigo-200"
                      title="Swap in the next best unused candidate"
                    >
                      Replace
                    </button>
                  )}
                  {onRemoveLeg && activeLegs.length > 1 && (
                    <button
                      type="button"
                      data-testid={`remove-leg-${strategy}-${u.index}`}
                      onClick={() => onRemoveLeg(u.index)}
                      className="px-2 py-1 text-[10px] rounded border border-rose-500/50 bg-rose-500/10 hover:bg-rose-500/20 text-rose-200"
                    >
                      Remove
                    </button>
                  )}
                </div>
              </li>
            ))}
          </ul>
          {onContinueWithMapped &&
            activeLegs.length - unmatched_hard.length >= 2 && (
              <button
                type="button"
                data-testid={`continue-with-mapped-${strategy}`}
                onClick={onContinueWithMapped}
                className="w-full px-3 py-2 text-[11px] rounded border border-emerald-500/50 bg-emerald-500/10 hover:bg-emerald-500/20 text-emerald-200 font-semibold"
              >
                Continue with {activeLegs.length - unmatched_hard.length} mapped leg
                {activeLegs.length - unmatched_hard.length === 1 ? "" : "s"}
              </button>
          )}
        </>
      )}
      {unmatched_soft.length > 0 && (
        <ul
          data-testid={`validation-soft-misses-${strategy}`}
          className="space-y-1 text-slate-400 list-disc pl-5"
        >
          {unmatched_soft.map((u) => (
            <li key={`s-${u.index}`}>
              <span className="text-slate-200">{u.home_team} vs {u.away_team}</span>{" "}
              <span className="text-slate-500">({u.league})</span>{" "}
              — <span className="text-amber-300/80">odds pending; Betway will revalidate at placement</span>
            </li>
          ))}
        </ul>
      )}
      {unmatched_soft.length > 0 && (
        <ul
          data-testid={`validation-soft-misses-${strategy}`}
          className="space-y-1 text-slate-400 list-disc pl-5"
        >
          {unmatched_soft.map((u) => (
            <li key={`s-${u.index}`}>
              <span className="text-slate-200">{u.home_team} vs {u.away_team}</span>{" "}
              <span className="text-slate-500">({u.league})</span>{" "}
              — <span className="text-amber-300/80">odds pending; Betway will revalidate at placement</span>
            </li>
          ))}
        </ul>
      )}
      {drift_legs.length > 0 && (
        <div className="space-y-1">
          <div className="text-slate-400">
            Review odds changes before adding:
          </div>
          {drift_legs.map((d) => (
            <div key={d.index} className="flex items-center justify-between text-slate-300">
              <span>Leg {d.index + 1}</span>
              <span className="font-mono">
                <span className="text-slate-500 line-through mr-1">
                  {d.stored.toFixed(2)}
                </span>
                <span className={d.delta_pct >= 0 ? "text-emerald-300" : "text-rose-300"}>
                  {d.current.toFixed(2)}
                </span>
                <span className="text-slate-500 ml-1">
                  ({d.delta_pct >= 0 ? "+" : ""}
                  {(d.delta_pct * 100).toFixed(1)}%)
                </span>
              </span>
            </div>
          ))}
          <div className="flex items-center justify-between pt-1 border-t border-slate-800 text-slate-400">
            <span>Recalculated combined</span>
            <span className="font-mono text-slate-100">
              {recalculated_combined_odds.toFixed(2)}
            </span>
          </div>
          <div className="flex items-center justify-between text-slate-400">
            <span>Recalculated payout</span>
            <span className="font-mono text-emerald-300">
              ${recalcPayout.toFixed(2)}
            </span>
          </div>
        </div>
      )}
    </div>
  );
}

function LegRow({ leg, onRemove, testidPrefix }) {
  const kickoff = leg.kickoff_at
    ? new Date(leg.kickoff_at).toLocaleString(undefined, {
        month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
      })
    : "—";
  return (
    <div
      data-testid={testidPrefix || undefined}
      className="text-xs bg-slate-950/60 border border-slate-800 rounded-md p-2 space-y-1"
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="font-semibold text-slate-200 truncate">
            {leg.home_team} vs {leg.away_team}
          </div>
          <div className="text-slate-500 truncate">
            {leg.league} · {leg.country} · {kickoff}
          </div>
        </div>
        <div className="flex items-center gap-1 shrink-0">
          <Badge className="bg-slate-800 border-0 text-slate-300 text-[10px] font-mono">
            {Number(leg.odds || 0).toFixed(2)}
          </Badge>
          {onRemove && (
            <button
              type="button"
              data-testid={testidPrefix ? `${testidPrefix}-remove` : undefined}
              onClick={onRemove}
              className="text-slate-500 hover:text-rose-300 transition-colors text-[10px] px-1"
              title="Remove this leg"
            >
              ✕
            </button>
          )}
        </div>
      </div>
      <div className="flex items-center justify-between text-slate-300">
        <span className="truncate">
          <span className="text-slate-500">{leg.market_type} ·</span>{" "}
          {leg.prediction}
        </span>
        <span className="text-slate-400 font-mono shrink-0">
          {Number(leg.confidence || 0).toFixed(1)}%
        </span>
      </div>
    </div>
  );
}

function ResultRow({ label, value, mono, emerald, testid }) {
  return (
    <div className="flex items-center justify-between">
      <span className="text-slate-500">{label}</span>
      <span
        data-testid={testid}
        className={`${mono ? "font-mono" : ""} ${emerald ? "text-emerald-300" : "text-slate-100"}`}
      >
        {value}
      </span>
    </div>
  );
}

// ─── Phase 6 — placement UI ──────────────────────────────────────

function ReviewPanel({ alt, picks, onCancel, onConfirmed,
                       reserveSubmissionId, addPendingSubmission,
                       authHeaders }) {
  const [submitting, setSubmitting] = useState(false);
  const [checked, setChecked] = useState(false);

  // Fingerprint identical to the one BetSlipDrawer would compute —
  // reserveSubmissionId is idempotent per (uid, fingerprint) so a
  // retry of the exact same slip reuses the same submission_id and
  // hits the server-side payload_hash dedupe at /betway/parlay.
  const fingerprint = useMemo(() => {
    const ids = picks
      .map((p) => `${p.fixture_id}-${p.market_type}-${p.prediction}`)
      .sort();
    return ids.join("|") + `|stake=${alt.stake}`;
  }, [picks, alt.stake]);

  const place = useCallback(async () => {
    if (submitting || !checked) return;
    setSubmitting(true);
    try {
      const submission_id = reserveSubmissionId
        ? reserveSubmissionId(fingerprint)
        : null;
      const selections = picks.map((p) => ({
        match_id: String(p.match_id || ""),
        home_team: p.home_team,
        away_team: p.away_team,
        market_label: p.market_type,
        pick: p.prediction,
        odds: Number(p.odds),
        confidence: Number(p.confidence || 0),
        league: p.league,
        country: p.country,
        is_live: false,
      }));
      const body = {
        stake: Number(alt.stake),
        bet_type: "accumulator",
        action: "place",
        is_live: false,
        require_all_legs: true,
        submission_id,
        accepted_disclaimer: true,
        selections,
      };
      const { data } = await axios.post(
        `${API}/betway/parlay`, body, { headers: authHeaders },
      );
      // Register with BetSlipContext so BetSlipDrawer's poll loop
      // picks the submission up and surfaces status in the drawer.
      if (data?.bet_id && addPendingSubmission) {
        addPendingSubmission({
          bet_id: data.bet_id,
          submission_id,
          groups: [{
            key: `tpb-${alt.strategy}`,
            bet_id: data.bet_id,
            status: data.status || "pending",
            label: `Target Payout · ${alt.strategy}`,
          }],
          created_at: new Date().toISOString(),
          source: "target_payout_builder",
        });
      }
      toast.success(
        data.status === "placed"
          ? "Bet placed successfully."
          : "Submission accepted — track status in the BetSlip."
      );
      onConfirmed({ ok: true, ...data });
    } catch (e) {
      const detail = e?.response?.data?.detail;
      const msg =
        (detail && typeof detail === "object" && detail.message)
          ? detail.message
          : (typeof detail === "string" ? detail : e?.message)
            || "Placement failed";
      toast.error(String(msg));
      onConfirmed({
        ok: false,
        error: String(msg),
        skipped_legs: detail?.skipped_legs || detail?.failed_legs || [],
      });
    } finally {
      setSubmitting(false);
    }
  }, [submitting, checked, picks, alt, fingerprint,
      reserveSubmissionId, addPendingSubmission, authHeaders, onConfirmed]);

  return (
    <div
      data-testid={`review-panel-${alt.strategy}`}
      className="bg-emerald-500/5 border border-emerald-500/40 rounded-md p-3 space-y-3 text-xs"
    >
      <div className="font-semibold text-emerald-300 flex items-center gap-2">
        <Rocket className="h-4 w-4" /> Final review before placement
      </div>
      <ul className="space-y-1 text-slate-300 max-h-48 overflow-y-auto pr-1">
        {picks.map((p, i) => (
          <li key={i} className="flex items-center justify-between gap-2">
            <span className="truncate">
              <span className="text-slate-500">{i + 1}.</span>{" "}
              {p.home_team} vs {p.away_team}{" "}
              <span className="text-slate-500">· {p.market_type} · {p.prediction}</span>
            </span>
            <span className="font-mono text-slate-200 shrink-0">
              {Number(p.odds || 0).toFixed(2)}
            </span>
          </li>
        ))}
      </ul>
      <div className="grid grid-cols-2 gap-x-3 gap-y-1 border-t border-emerald-500/30 pt-2">
        <ResultRow label="Stake" value={`$${alt.stake.toFixed(2)}`} mono />
        <ResultRow label="Combined odds" value={alt.combined_odds.toFixed(2)} mono />
        <ResultRow label="Total payout" value={`$${alt.potential_total_payout.toFixed(2)}`} mono emerald />
        <ResultRow label="Net profit" value={`$${alt.potential_net_profit.toFixed(2)}`} mono emerald />
      </div>
      <label className="flex items-start gap-2 text-slate-300 cursor-pointer"
             data-testid={`review-confirm-checkbox-${alt.strategy}`}>
        <input
          type="checkbox"
          checked={checked}
          onChange={(e) => setChecked(e.target.checked)}
          className="mt-0.5 accent-emerald-500"
        />
        <span className="leading-snug">
          I have reviewed every selection, the current odds and the stake
          of <span className="font-mono text-slate-100">${alt.stake.toFixed(2)}</span>,
          and authorize NDAKUBET to place this bet on my Betway account.
        </span>
      </label>
      <div className="flex items-center gap-2">
        <Button
          data-testid={`review-cancel-${alt.strategy}`}
          variant="outline"
          size="sm"
          onClick={onCancel}
          disabled={submitting}
          className="flex-1 border-slate-700 bg-slate-950 hover:bg-slate-800 text-slate-100"
        >
          Cancel
        </Button>
        <Button
          data-testid={`place-bet-confirm-${alt.strategy}`}
          size="sm"
          onClick={place}
          disabled={!checked || submitting}
          className="flex-1 bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold"
        >
          {submitting ? (
            <><Loader2 className="h-4 w-4 mr-1 animate-spin" />Placing…</>
          ) : (
            <><Rocket className="h-4 w-4 mr-1" />Confirm &amp; place bet</>
          )}
        </Button>
      </div>
    </div>
  );
}

function PlacementResult({ result, strategy, onDismiss }) {
  const status = result?.status || (result.ok ? "pending" : "failed");
  const uncertain = status === "uncertain";
  const placed = status === "placed";
  return (
    <div
      data-testid={`placement-result-${strategy}`}
      className={`rounded-md p-3 text-xs space-y-2 border ${
        placed
          ? "bg-emerald-500/10 border-emerald-500/40"
          : uncertain
          ? "bg-amber-500/10 border-amber-500/40"
          : status === "pending"
          ? "bg-indigo-500/10 border-indigo-500/40"
          : "bg-rose-500/10 border-rose-500/40"
      }`}
    >
      <div className="font-semibold flex items-center gap-2
          ${placed ? 'text-emerald-300' : uncertain ? 'text-amber-300' : 'text-rose-300'}"
      >
        {placed && <CheckCircle2 className="h-4 w-4 text-emerald-300" />}
        {uncertain && <AlertTriangle className="h-4 w-4 text-amber-300" />}
        {status === "pending" && <Loader2 className="h-4 w-4 animate-spin text-indigo-300" />}
        {status === "failed" && <AlertTriangle className="h-4 w-4 text-rose-300" />}
        <span className="capitalize">{status}</span>
      </div>
      {result?.bet_id && (
        <div className="text-slate-400">
          Bet id:{" "}
          <span className="font-mono text-slate-100 break-all">{result.bet_id}</span>
        </div>
      )}
      {result?.bet_id_betway && (
        <div className="text-slate-400">
          Betway reference:{" "}
          <span className="font-mono text-emerald-300 break-all">
            {result.bet_id_betway}
          </span>
        </div>
      )}
      {uncertain && (
        <p className="text-amber-200 leading-snug">
          Placement status is uncertain.  Check your Betway account before
          resubmitting — NDAKUBET will NOT auto-retry.
        </p>
      )}
      {!result.ok && result.error && (
        <p className="text-rose-200 leading-snug">{result.error}</p>
      )}
      {(result?.skipped_legs || []).length > 0 && (
        <ul className="list-disc pl-5 text-slate-300 space-y-0.5">
          {result.skipped_legs.map((s, i) => (
            <li key={i}>
              <span className="text-slate-500">{s.fixture_label || s.home_team}:</span>{" "}
              <span className="text-slate-400 font-mono">{s.reason}</span>
            </li>
          ))}
        </ul>
      )}
      <div className="flex items-center gap-2 pt-1">
        <Button
          size="sm"
          variant="outline"
          onClick={onDismiss}
          data-testid={`placement-dismiss-${strategy}`}
          className="border-slate-700 bg-slate-950 hover:bg-slate-800 text-slate-100"
        >
          Dismiss
        </Button>
        {result?.bet_id && (
          <Button
            size="sm"
            variant="outline"
            onClick={() => {
              try {
                window.sessionStorage.setItem(
                  "nd::betslip::last_bet_id",
                  result.bet_id,
                );
              } catch { /* noop */ }
              toast.message(
                "Opening BetSlip — status updates there.",
              );
            }}
            data-testid={`placement-view-slip-${strategy}`}
            className="border-slate-700 bg-slate-950 hover:bg-slate-800 text-slate-100"
          >
            View in BetSlip
          </Button>
        )}
      </div>
    </div>
  );
}

function ManualPanel({ alt, picks, onClose, authHeaders }) {
  const [betwayUrl, setBetwayUrl] = useState(null);
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const { data } = await axios.get(
          `${API}/betway/account`, { headers: authHeaders },
        );
        if (!cancelled) setBetwayUrl(data?.betway_url || null);
      } catch { /* no account linked — fallback below */ }
    })();
    return () => { cancelled = true; };
  }, [authHeaders]);

  const clipboardText = useMemo(() => {
    const lines = [
      `NDAKUBET — Target Payout Builder slip (${alt.strategy})`,
      `Stake: $${alt.stake.toFixed(2)} · Combined odds: ${alt.combined_odds.toFixed(2)}`,
      `Potential payout: $${alt.potential_total_payout.toFixed(2)} (net $${alt.potential_net_profit.toFixed(2)})`,
      "",
      "Legs:",
      ...picks.map((p, i) => {
        const kickoff = p.kickoff || p.kickoff_at || "";
        return `  ${i + 1}. ${p.home_team} vs ${p.away_team} — ${p.league || ""} (${p.country || ""})`
          + `\n     ${p.market_type} · ${p.prediction} · odds ${Number(p.odds || 0).toFixed(2)}`
          + (kickoff ? `\n     Kickoff: ${kickoff}` : "");
      }),
    ];
    return lines.join("\n");
  }, [alt, picks]);

  const copy = useCallback(async () => {
    try {
      await navigator.clipboard.writeText(clipboardText);
      toast.success("BetSlip copied to clipboard.");
    } catch {
      toast.error("Copy failed — long-press the text block to select.");
    }
  }, [clipboardText]);

  const openBetway = useCallback(() => {
    const url =
      betwayUrl ||
      "https://betway.co.za/soccer/";
    window.open(url, "_blank", "noopener,noreferrer");
  }, [betwayUrl]);

  return (
    <div
      data-testid={`manual-panel-${alt.strategy}`}
      className="bg-slate-800/40 border border-slate-700 rounded-md p-3 space-y-3 text-xs"
    >
      <div className="font-semibold text-slate-100 flex items-center gap-2">
        <Hand className="h-4 w-4" /> Place manually
      </div>
      <pre
        data-testid={`manual-text-${alt.strategy}`}
        className="bg-slate-950 border border-slate-800 rounded p-2 text-slate-300 whitespace-pre-wrap text-[11px] max-h-60 overflow-y-auto"
      >
        {clipboardText}
      </pre>
      <div className="flex flex-wrap items-center gap-2">
        <Button
          data-testid={`copy-betslip-${alt.strategy}`}
          size="sm"
          onClick={copy}
          variant="outline"
          className="border-slate-700 bg-slate-950 hover:bg-slate-800 text-slate-100"
        >
          <ClipboardCopy className="h-4 w-4 mr-1" /> Copy BetSlip
        </Button>
        <Button
          data-testid={`open-betway-${alt.strategy}`}
          size="sm"
          onClick={openBetway}
          variant="outline"
          className="border-slate-700 bg-slate-950 hover:bg-slate-800 text-slate-100"
        >
          <ExternalLink className="h-4 w-4 mr-1" /> Open Betway
        </Button>
        <div className="flex-1" />
        <Button
          size="sm"
          onClick={onClose}
          variant="ghost"
          className="text-slate-400"
        >
          Close
        </Button>
      </div>
      <p className="text-[10px] text-slate-500">
        Manual placement never triggers automated submission.
      </p>
    </div>
  );
}
