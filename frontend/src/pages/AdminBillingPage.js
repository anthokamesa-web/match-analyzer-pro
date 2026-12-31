import React, { useCallback, useEffect, useState } from "react";
import axios from "axios";
import { toast } from "sonner";
import { useAuth } from "../context/AuthContext";
import TopNav from "../components/TopNav";
import { API, errorText, fmtDate, money, TIER_NAMES } from "../lib/billing";

export default function AdminBillingPage() {
  const { user } = useAuth();
  if (!user?.is_admin) return <p className="p-10 text-zinc-400" data-testid="admin-only">Admins only.</p>;
  return <><TopNav /><AdminBilling /></>;
}

function AdminBilling() {
  const [apps, setApps] = useState([]);
  const [members, setMembers] = useState(null);
  const [prices, setPrices] = useState({});
  const load = useCallback(() => {
    axios.get(`${API}/billing/admin/elite`).then((r) => setApps(r.data.applications)).catch((e) => toast.error(errorText(e)));
    axios.get(`${API}/billing/admin/members`).then((r) => setMembers(r.data)).catch(() => {});
  }, []);
  useEffect(load, [load]);
  const post = async (url, body, ok) => {
    try { await axios.post(`${API}${url}`, body); toast.success(ok); load(); } catch (e) { toast.error(errorText(e)); }
  };
  return (
    <div className="mx-auto max-w-5xl space-y-8 px-5 py-10 text-zinc-200" data-testid="admin-billing-page">
      <div>
        <h1 className="text-2xl font-bold text-white">Memberships</h1>
        <p className="mt-1 text-sm text-zinc-400" data-testid="admin-billing-status">
          Billing is {members?.billing_enabled ? "LIVE for customers" : "OFF — only admins can open test checkouts, nothing is gated"}.
        </p>
      </div>
      <section>
        <h2 className="text-lg font-semibold text-white">Élite requests</h2>
        <ul className="mt-3 divide-y divide-[#1f1f23] rounded-xl border border-[#1f1f23] bg-[#111113]">
          {apps.length === 0 && <li className="p-4 text-sm text-zinc-500">No requests yet.</li>}
          {apps.map((a) => (
            <li key={a.id} className="flex flex-wrap items-center gap-3 p-4 text-sm" data-testid={`elite-app-${a.id}`}>
              <span className="min-w-[180px] text-white">{a.email}</span>
              <span className="text-zinc-400">{fmtDate(a.created_at)}</span>
              <span className="flex-1 text-zinc-400">{a.message || "—"}</span>
              {a.status === "pending" ? (
                <>
                  <input data-testid={`elite-price-${a.id}`} type="number" min="149" step="1" placeholder="149"
                         value={prices[a.id] ?? ""} onChange={(e) => setPrices({ ...prices, [a.id]: e.target.value })}
                         className="w-24 rounded-md border border-[#27272a] bg-[#09090b] px-2 py-1 font-mono" />
                  <button data-testid={`elite-approve-${a.id}`} className="rounded-md bg-[#dc2626] px-3 py-1 font-semibold text-white"
                          onClick={() => post(`/billing/admin/elite/${a.id}/approve`,
                                              { price_cents: Math.round(Number(prices[a.id] || 149) * 100) }, "Approved")}>Approve</button>
                  <button data-testid={`elite-reject-${a.id}`} className="rounded-md border border-zinc-600 px-3 py-1"
                          onClick={() => post(`/billing/admin/elite/${a.id}/reject`, {}, "Rejected")}>Reject</button>
                </>
              ) : <span className="text-zinc-300">{a.status}{a.price_cents ? ` · ${money(a.price_cents)}` : ""}</span>}
            </li>
          ))}
        </ul>
      </section>
      <section>
        <h2 className="text-lg font-semibold text-white">Subscribers</h2>
        <ul className="mt-3 divide-y divide-[#1f1f23] rounded-xl border border-[#1f1f23] bg-[#111113] text-sm">
          {(members?.members || []).length === 0 && <li className="p-4 text-zinc-500">No subscribers yet.</li>}
          {(members?.members || []).map((m) => (
            <li key={m.user_id} className="flex flex-wrap items-center gap-3 p-4" data-testid={`member-row-${m.user_id}`}>
              <span className="min-w-[180px] text-white">{m.email}</span>
              <span>{TIER_NAMES[m.tier] || "—"} · {m.status}</span>
              <span className="text-zinc-400">{["active", "trialing"].includes(m.status) ? `until ${fmtDate(m.current_period_end)}` : `ended${m.refunded_at ? ` ${fmtDate(m.refunded_at)}` : ""}`}</span>
              {m.status !== "refunded" && (
                <button data-testid={`member-refund-${m.user_id}`} className="ml-auto rounded-md border border-zinc-600 px-3 py-1 hover:border-white"
                        onClick={() => window.confirm(`Refund ${m.email}'s last payment and end access now?`)
                          && post("/billing/admin/refund", { user_id: m.user_id }, "Refunded — access ended")}>Refund & end</button>
              )}
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
