import React from "react";
import { Check, Layers, BarChart3, Crown, Gem, Sparkles, ArrowRight } from "lucide-react";
import { money } from "../../lib/billing";

const ICONS = { basic: Layers, plus: BarChart3, pro: Crown, gold: Gem, elite: Sparkles };

const ctaLabel = (p, trialAvailable) =>
  p.quote ? "Apply for Élite" : p.tier === "basic" && trialAvailable ? "Start free trial" : `Get ${p.name}`;

function PlanCard({ plan, onSelect, current, trialAvailable, busy }) {
  const Icon = ICONS[plan.tier];
  const pro = plan.recommended;
  const isCurrent = current === plan.tier;
  return (
    <div
      data-testid={`plan-card-${plan.tier}`}
      className={`relative flex flex-col rounded-xl p-5 transition-colors duration-200 ${
        pro ? "bg-[#1a0d0e] border-2 border-[#dc2626]" : "bg-[#111113] border border-[#1f1f23] hover:border-[#3f3f46]"
      }`}
    >
      {pro && (
        <span className="absolute -top-3 left-5 rounded-sm bg-[#dc2626] px-2 py-0.5 text-[11px] font-bold uppercase tracking-wider text-white">
          Recommended
        </span>
      )}
      <div className="flex items-center gap-2 text-white">
        <Icon className={`h-5 w-5 ${pro ? "text-[#FACC15]" : "text-zinc-300"}`} />
        <h3 className="text-lg font-semibold">{plan.name}</h3>
      </div>
      <p className="mt-1 text-sm text-zinc-400 min-h-[40px]">{plan.tagline}</p>
      <div className="mt-4 flex items-baseline gap-1.5">
        {plan.quote && <span className="text-sm text-zinc-400">From</span>}
        <span className="font-mono text-3xl font-semibold tabular-nums text-white">{money(plan.amount)}</span>
        <span className="text-xs text-zinc-500">/ 30 days</span>
      </div>
      {plan.trial_days && trialAvailable && (
        <span className="mt-2 w-fit rounded-sm border border-[#FACC15]/40 px-2 py-0.5 text-xs text-[#FACC15]">
          {plan.trial_days}-day free trial
        </span>
      )}
      <ul className="mt-4 space-y-2 border-t border-[#1f1f23] pt-4 text-sm text-zinc-300 flex-1">
        {plan.features.map((f) => (
          <li key={f} className="flex gap-2"><Check className="mt-0.5 h-4 w-4 shrink-0 text-[#dc2626]" />{f}</li>
        ))}
      </ul>
      <button
        type="button"
        data-testid={`plan-cta-${plan.tier}`}
        disabled={busy || isCurrent}
        onClick={() => onSelect(plan)}
        className={`mt-5 inline-flex items-center justify-center gap-2 rounded-md px-4 py-2.5 text-sm font-semibold transition-colors duration-150 disabled:opacity-60 ${
          pro ? "bg-[#dc2626] text-white hover:bg-[#b91c1c]" : "border border-zinc-600 text-white hover:border-white hover:bg-white/5"
        }`}
      >
        {isCurrent ? "Your plan" : ctaLabel(plan, trialAvailable)}
        {pro && !isCurrent && <ArrowRight className="h-4 w-4" />}
      </button>
    </div>
  );
}

export const PlanCards = ({ plans, onSelect, current = null, trialAvailable = true, busy = false }) => (
  <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-5" data-testid="plan-cards">
    {plans.map((p) => (
      <PlanCard key={p.tier} plan={p} onSelect={onSelect} current={current}
                trialAvailable={trialAvailable} busy={busy} />
    ))}
  </div>
);

export const NoGuaranteeNote = ({ className = "" }) => (
  <p data-testid="no-guarantee-note" className={`text-xs leading-relaxed text-zinc-500 ${className}`}>
    Predictions are statistical estimates, not certainties. They do not guarantee profit, and past results
    don’t promise future ones. 18+ only. Only stake what you can afford to lose.
  </p>
);
