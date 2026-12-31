import React, { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { toast } from "sonner";
import { getMe, getInvoices, cancelPlan, resumePlan, openPortal, startCheckout, errorText,
         fmtDate, money, TIER_NAMES } from "../../lib/billing";

const STATUS = { active: "Active", trialing: "Free trial", past_due: "Payment failed", canceled: "Ended",
                 refunded: "Refunded", incomplete: "Awaiting payment", unpaid: "Unpaid" };

function Invoices() {
  const [rows, setRows] = useState(null);
  useEffect(() => { getInvoices().then(setRows).catch(() => setRows([])); }, []);
  if (!rows) return null;
  return (
    <div className="mt-5" data-testid="account-invoices-list">
      <h3 className="text-sm font-semibold text-white">Invoices</h3>
      {rows.length === 0 ? <p className="mt-2 text-sm text-zinc-500">No invoices yet.</p> : (
        <ul className="mt-2 divide-y divide-[#1f1f23] text-sm">
          {rows.map((i) => (
            <li key={i.id} className="flex items-center justify-between py-2" data-testid={`invoice-row-${i.id}`}>
              <span className="font-mono tabular-nums text-zinc-300">{fmtDate(i.created)}</span>
              <span className="font-mono tabular-nums text-white">{money(i.amount_paid || i.amount_due)}</span>
              <span className="text-zinc-400">{i.status}</span>
              {i.hosted_invoice_url && <a href={i.hosted_invoice_url} target="_blank" rel="noreferrer"
                                          className="text-[#dc2626] hover:underline">View</a>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export const MembershipPanel = () => {
  const [me, setMe] = useState(null);
  const [busy, setBusy] = useState(false);
  const load = useCallback(() => getMe().then(setMe).catch(() => setMe(false)), []);
  useEffect(() => { load(); }, [load]);
  if (!me) return null;
  const sub = me.subscription;
  const live = sub && ["active", "trialing"].includes(sub.status);
  const act = async (fn, ok) => {
    if (fn === cancelPlan && !window.confirm(
      `Cancel your plan? You keep access until ${fmtDate(sub.trial_end && sub.status === "trialing" ? sub.trial_end : sub.current_period_end)} and won't be charged again.`)) return;
    setBusy(true);
    try { await fn(); toast.success(ok); load(); } catch (e) { toast.error(errorText(e)); } finally { setBusy(false); }
  };
  const app = me.elite_application;
  return (
    <section data-testid="account-membership-panel" className="rounded-xl border border-[#1f1f23] bg-[#111113] p-6 text-zinc-200">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-lg font-semibold text-white">Membership</h2>
        <span data-testid="account-plan-badge" className="rounded-sm border border-[#dc2626]/60 px-2 py-0.5 text-xs font-semibold uppercase tracking-wider">
          {me.tier ? TIER_NAMES[me.tier] : "No plan"}
        </span>
      </div>
      {me.source === "legacy_gold" && !live && (
        <p className="mt-3 text-sm text-zinc-400" data-testid="account-legacy-gold">You’re an existing Gold member — Gold stays free for you.</p>
      )}
      {me.source === "admin" && <p className="mt-3 text-sm text-zinc-400">Admin accounts have full access.</p>}
      {sub && !live && (
        <p className="mt-4 text-sm text-zinc-400" data-testid="account-plan-ended">
          {TIER_NAMES[sub.tier] || "Plan"} · {STATUS[sub.status] || sub.status}. You won’t be charged.{" "}
          <Link to="/pricing" data-testid="account-see-plans-link" className="text-[#dc2626] hover:underline">See plans</Link>
        </p>
      )}
      {live ? (
        <dl className="mt-4 grid gap-3 text-sm sm:grid-cols-3">
          <div><dt className="text-zinc-500">Plan</dt><dd className="text-white">{TIER_NAMES[sub.tier] || "—"} · {STATUS[sub.status] || sub.status}</dd></div>
          <div><dt className="text-zinc-500">{sub.status === "trialing" ? "Trial ends" : sub.cancel_at_period_end ? "Access until" : "Renews on"}</dt>
            <dd data-testid="account-renewal-date" className="font-mono tabular-nums text-white">
              {fmtDate(sub.status === "trialing" ? sub.trial_end : sub.current_period_end)}</dd></div>
          <div><dt className="text-zinc-500">Price</dt><dd className="font-mono tabular-nums text-white">
            {sub.amount_cents ? `${money(sub.amount_cents)} / 30 days` : "—"}</dd></div>
        </dl>
      ) : !sub && !me.tier && (
        <p className="mt-3 text-sm text-zinc-400">You don’t have a membership yet. <Link to="/pricing" className="text-[#dc2626] hover:underline">See plans</Link></p>
      )}
      {live && sub.cancel_at_period_end && (
        <p className="mt-3 text-sm text-[#FACC15]" data-testid="account-cancel-scheduled">Cancelled — you won’t be charged again.</p>
      )}
      <div className="mt-5 flex flex-wrap gap-2">
        {live && !sub.cancel_at_period_end && (
          <button data-testid="account-cancel-sub-button" disabled={busy} onClick={() => act(cancelPlan, "Your plan will end at the close of this period")}
                  className="rounded-md border border-zinc-600 px-4 py-2 text-sm hover:border-white">Cancel plan</button>)}
        {live && sub.cancel_at_period_end && (
          <button data-testid="account-resume-sub-button" disabled={busy} onClick={() => act(resumePlan, "Your plan will keep renewing")}
                  className="rounded-md bg-[#dc2626] px-4 py-2 text-sm font-semibold text-white">Keep my plan</button>)}
        {live && <Link to="/pricing" data-testid="account-change-plan-link" className="rounded-md border border-zinc-600 px-4 py-2 text-sm hover:border-white">Change plan</Link>}
        {live && <button data-testid="account-portal-button" disabled={busy} onClick={() => openPortal().catch((e) => toast.error(errorText(e)))}
                        className="rounded-md border border-zinc-600 px-4 py-2 text-sm hover:border-white">Update card</button>}
      </div>
      {app && (
        <p data-testid="account-elite-quote-status" className="mt-4 text-sm text-zinc-300">
          Élite request: <span className="text-white">{app.status}</span>
          {app.status === "approved" && app.price_cents && !live && (
            <button data-testid="account-elite-pay-button" className="ml-3 rounded-md bg-[#dc2626] px-3 py-1 text-xs font-semibold text-white"
                    onClick={() => window.confirm(`Start Élite at ${money(app.price_cents)} every 30 days? Cancel any time from this page.`)
                      && startCheckout("elite", true).catch((e) => toast.error(errorText(e)))}>
              Pay {money(app.price_cents)} / 30 days</button>)}
        </p>
      )}
      {sub && <Invoices />}
    </section>
  );
};
