import React, { useState } from "react";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription, DialogFooter } from "../ui/dialog";
import { Checkbox } from "../ui/checkbox";
import { fmtDate, money } from "../../lib/billing";

// Shown before Stripe: trial end date, the charge after it and how to cancel.
export const CheckoutTermsDialog = ({ plan, trial, trialDays, open, onOpenChange, onConfirm, busy }) => {
  const [agreed, setAgreed] = useState(false);
  if (!plan) return null;
  const trialEnd = new Date(Date.now() + trialDays * 86400000).toISOString();
  return (
    <Dialog open={open} onOpenChange={(o) => { setAgreed(false); onOpenChange(o); }}>
      <DialogContent data-testid="trial-terms-dialog" className="bg-[#111113] border-[#1f1f23] text-zinc-200">
        <DialogHeader>
          <DialogTitle className="text-white">
            {trial ? `Start your ${trialDays}-day ${plan.name} trial` : `Subscribe to ${plan.name}`}
          </DialogTitle>
          <DialogDescription className="text-zinc-400">Please read before you continue to secure checkout.</DialogDescription>
        </DialogHeader>
        <dl className="space-y-3 text-sm">
          {trial && (
            <div className="flex justify-between gap-4">
              <dt className="text-zinc-400">Free until</dt>
              <dd data-testid="trial-end-date-text" className="font-mono tabular-nums text-white">{fmtDate(trialEnd)}</dd>
            </div>
          )}
          <div className="flex justify-between gap-4">
            <dt className="text-zinc-400">{trial ? "Then you pay" : "You pay today"}</dt>
            <dd data-testid="trial-charge-amount-text" className="font-mono tabular-nums text-white">
              {money(plan.amount)} every 30 days
            </dd>
          </div>
        </dl>
        <p className="text-sm text-zinc-400" data-testid="trial-cancel-instructions">
          {trial
            ? `A card is needed to start. You won’t be charged if you cancel before ${fmtDate(trialEnd)}. `
            : "Your plan renews automatically every 30 days. "}
          Cancel any time from <span className="text-white">Account → Membership → Cancel</span>; you keep access until the
          end of the period you paid for. One free trial per account.
        </p>
        <label className="flex items-start gap-3 text-sm text-zinc-300">
          <Checkbox data-testid="trial-terms-checkbox" checked={agreed} onCheckedChange={(v) => setAgreed(!!v)} className="mt-0.5" />
          I understand{trial ? " the trial ends on that date and" : ""} I’ll be billed {money(plan.amount)} every 30 days until I cancel.
        </label>
        <DialogFooter className="gap-2">
          <button data-testid="trial-cancel-button" type="button" onClick={() => onOpenChange(false)}
                  className="rounded-md border border-zinc-700 px-4 py-2 text-sm hover:bg-white/5">Not now</button>
          <button data-testid="trial-confirm-stripe-button" type="button" disabled={!agreed || busy} onClick={onConfirm}
                  className="rounded-md bg-[#dc2626] px-4 py-2 text-sm font-semibold text-white hover:bg-[#b91c1c] disabled:opacity-50">
            {busy ? "Opening checkout…" : "Continue to checkout"}
          </button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};
