import React, { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import axios from "axios";
import { CheckCircle2, Loader2, XCircle } from "lucide-react";
import { API, TIER_NAMES } from "../lib/billing";

const Shell = ({ children, testId }) => (
  <div className="flex min-h-screen items-center justify-center bg-[#09090b] px-5 text-zinc-200">
    <div data-testid={testId} className="w-full max-w-md rounded-xl border border-[#1f1f23] bg-[#111113] p-8 text-center">{children}</div>
  </div>
);

export function PaymentSuccessPage() {
  const [params] = useSearchParams();
  const [state, setState] = useState("checking");
  const [tier, setTier] = useState(null);
  useEffect(() => {
    const id = params.get("session_id");
    let tries = 0, timer;
    const poll = async () => {
      try {
        const { data } = await axios.get(`${API}/billing/status/${id}`);
        setTier(data.tier);
        if (data.status === "completed") return setState("paid");
        if (["failed", "expired"].includes(data.payment_status)) return setState("failed");
      } catch { return setState("failed"); }
      if (++tries < 15) timer = setTimeout(poll, 2000); else setState("pending");
    };
    if (id) poll(); else setState("failed");
    return () => clearTimeout(timer);
  }, [params]);
  return (
    <Shell testId="payment-success-page">
      {state === "checking" && <><Loader2 className="mx-auto h-8 w-8 animate-spin text-zinc-400" />
        <p className="mt-4" data-testid="payment-status-checking">Confirming your payment with Stripe…</p></>}
      {state === "paid" && <><CheckCircle2 className="mx-auto h-10 w-10 text-[#22c55e]" />
        <h1 className="mt-4 text-xl font-semibold text-white" data-testid="payment-status-paid">
          Welcome to {TIER_NAMES[tier] || "your plan"}</h1>
        <p className="mt-2 text-sm text-zinc-400">Your membership is active. Manage it any time from your account.</p></>}
      {state === "pending" && <p data-testid="payment-status-pending">Still confirming — refresh this page in a minute.</p>}
      {state === "failed" && <><XCircle className="mx-auto h-10 w-10 text-[#f43f5e]" />
        <p className="mt-4" data-testid="payment-status-failed">We couldn’t confirm this payment. Nothing has been unlocked.</p></>}
      <Link to="/account" data-testid="payment-go-account" className="mt-6 inline-block rounded-md bg-[#dc2626] px-5 py-2 text-sm font-semibold text-white">Go to my account</Link>
    </Shell>
  );
}

export function PaymentCancelPage() {
  return (
    <Shell testId="payment-cancel-page">
      <h1 className="text-xl font-semibold text-white">Checkout cancelled</h1>
      <p className="mt-2 text-sm text-zinc-400">Nothing was charged.</p>
      <Link to="/pricing" data-testid="payment-back-pricing" className="mt-6 inline-block rounded-md border border-zinc-600 px-5 py-2 text-sm text-white">Back to pricing</Link>
    </Shell>
  );
}
