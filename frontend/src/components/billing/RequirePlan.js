import React, { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Lock } from "lucide-react";
import { useAuth } from "../../context/AuthContext";
import { getPlans, hasTier, TIER_NAMES } from "../../lib/billing";

let _plans;
const plansOnce = () => (_plans = _plans || getPlans().catch(() => ({ billing_enabled: false })));

// UI mirror of the server gate: only active once billing has launched.
export const RequirePlan = ({ tier, children }) => {
  const { user } = useAuth();
  const [enabled, setEnabled] = useState(null);
  useEffect(() => { plansOnce().then((p) => setEnabled(!!p.billing_enabled)); }, []);
  if (enabled === null) return null;
  if (!enabled || hasTier(user?.member_tier, tier)) return children;
  return (
    <div className="flex min-h-[60vh] items-center justify-center px-5">
      <div data-testid="upgrade-prompt-banner" className="max-w-md rounded-xl border border-[#1f1f23] bg-[#111113] p-8 text-center text-zinc-200">
        <Lock className="mx-auto h-8 w-8 text-[#dc2626]" />
        <h2 className="mt-4 text-lg font-semibold text-white">Part of {TIER_NAMES[tier]}</h2>
        <p className="mt-2 text-sm text-zinc-400">This feature is included from the {TIER_NAMES[tier]} plan.</p>
        <Link to={tier === "elite" ? "/pricing?plan=elite" : `/pricing?plan=${tier}`} data-testid="upgrade-prompt-button"
              className="mt-6 inline-block rounded-md bg-[#dc2626] px-5 py-2 text-sm font-semibold text-white hover:bg-[#b91c1c]">
          See plans</Link>
      </div>
    </div>
  );
};
