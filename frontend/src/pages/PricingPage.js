import React, { useCallback, useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { useAuth } from "../context/AuthContext";
import { PublicNav } from "../components/billing/PublicNav";
import { PlanCards, NoGuaranteeNote } from "../components/billing/PlanCards";
import { CheckoutTermsDialog } from "../components/billing/CheckoutTermsDialog";
import { EliteApplyDialog } from "../components/billing/EliteApplyDialog";
import { getPlans, getMe, startCheckout, changePlan, errorText, TIER_NAMES } from "../lib/billing";

export default function PricingPage() {
  const { token, user } = useAuth();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const [catalog, setCatalog] = useState(null);
  const [me, setMe] = useState(null);
  const [chosen, setChosen] = useState(null);
  const [eliteOpen, setEliteOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  const reload = useCallback(() => {
    getPlans().then(setCatalog).catch(() => toast.error("Couldn't load plans"));
    if (token) getMe().then(setMe).catch(() => {});
  }, [token]);
  useEffect(reload, [reload]);

  const canBuy = catalog?.billing_enabled || user?.is_admin;
  const active = me?.subscription && ["active", "trialing"].includes(me.subscription.status);

  const select = useCallback(async (plan) => {
    if (!token) return navigate(`/auth?next=${encodeURIComponent(`/pricing?plan=${plan.tier}`)}`);
    if (!canBuy) return toast("Memberships open soon — billing hasn't launched yet.");
    if (plan.quote) {
      if (me?.elite_application?.status === "approved")
        return setChosen({ ...plan, amount: me.elite_application.price_cents });
      return setEliteOpen(true);
    }
    if (active) {
      if (!window.confirm(`Switch to ${plan.name}? Any price difference is charged or credited now.`)) return;
      setBusy(true);
      try {
        const r = await changePlan(plan.tier);
        toast.success(r.pending_update ? "Waiting for the payment to confirm…" : `You're now on ${plan.name}`);
        reload();
      } catch (e) { toast.error(errorText(e)); } finally { setBusy(false); }
      return;
    }
    setChosen(plan);
  }, [token, canBuy, me, active, navigate, reload]);

  useEffect(() => {
    const want = params.get("plan");
    if (want && catalog && (!token || me)) {
      const p = catalog.plans.find((x) => x.tier === want);
      setParams({}, { replace: true });
      if (p) select(p);
    }
  }, [params, catalog, me, token, select, setParams]);

  const confirm = async () => {
    setBusy(true);
    try { await startCheckout(chosen.tier, true); }
    catch (e) { toast.error(errorText(e)); setBusy(false); }
  };

  const trial = chosen?.tier === "basic" && (me?.trial_available ?? true);
  return (
    <div className="min-h-screen bg-[#09090b] text-zinc-200" data-testid="pricing-page">
      <PublicNav active="Pricing" />
      <main className="mx-auto max-w-7xl px-5 py-14 lg:px-8">
        <h1 className="text-4xl font-bold tracking-tight text-white sm:text-5xl">Choose your membership</h1>
        <p className="mt-3 max-w-2xl text-base text-zinc-400">
          Every plan renews every 30 days and includes everything in the plans before it. Cancel any time.
        </p>
        {catalog && !catalog.billing_enabled && (
          <div data-testid="billing-not-launched-banner"
               className="mt-6 rounded-md border border-[#FACC15]/30 bg-[#FACC15]/5 px-4 py-3 text-sm text-[#FACC15]">
            Memberships open soon. {user?.is_admin ? "Admin preview: checkout runs in Stripe test mode." : "You can look around until then."}
          </div>
        )}
        {me?.tier && (
          <p className="mt-6 text-sm text-zinc-400" data-testid="pricing-current-tier">
            You have <span className="text-white">{TIER_NAMES[me.tier]}</span> access
            {me.source === "legacy_gold" ? " as an existing Gold member — no charge." : "."}
          </p>
        )}
        <div className="mt-10">
          {catalog && <PlanCards plans={catalog.plans} onSelect={select} busy={busy}
                                 current={active ? me.subscription.tier : null}
                                 trialAvailable={me ? me.trial_available : true} />}
        </div>
        <NoGuaranteeNote className="mt-10 max-w-3xl" />
      </main>
      <CheckoutTermsDialog plan={chosen} trial={trial} trialDays={catalog?.trial_days || 5} busy={busy}
                           open={!!chosen} onOpenChange={(o) => !o && setChosen(null)} onConfirm={confirm} />
      <EliteApplyDialog open={eliteOpen} onOpenChange={setEliteOpen} status={me?.elite_application?.status}
                        onDone={reload} />
    </div>
  );
}
