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

import { useMemo, useState, useEffect } from "react";
import { Target, TrendingUp, Shield, Zap, Sparkles, DollarSign, ListTree, Info } from "lucide-react";
import { toast } from "sonner";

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

  const onGenerate = () => {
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
        TARGET_PAYOUT_CONFIG_KEY,
        JSON.stringify(prepared)
      );
    } catch {
      /* quota exceeded — the toast + state hand-off still works */
    }
    toast.success(
      `Config ready — required combined odds ${combinedOdds.toFixed(2)}`
    );
  };

  const selectedTargetType = TARGET_TYPES.find((t) => t.id === targetType);
  const selectedRisk = RISK_PROFILES.find((r) => r.id === riskProfile);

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
                Beta · Phase 2
              </Badge>
            </h1>
            <p className="text-slate-400 mt-2 max-w-2xl">
              Enter your stake and desired return. We'll calculate the exact
              combined odds you need, then — in the next phase — assemble a
              slip that hits it, matched to the risk profile you pick here.
            </p>
          </div>
        </div>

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
