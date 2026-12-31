import axios from "axios";

export const API = `${process.env.REACT_APP_BACKEND_URL}/api`;
export const TIERS = ["basic", "plus", "pro", "gold", "elite"];
export const TIER_NAMES = { basic: "Basic", plus: "Plus", pro: "Pro", gold: "Gold", elite: "Élite" };

export const tierRank = (t) => TIERS.indexOf(t) + 1;
export const hasTier = (current, needed) => tierRank(current) >= tierRank(needed);
// Gold access: admin, legacy Gold members or a paid Gold / Élite plan.
export const hasGold = (user) =>
  !!(user && (user.is_admin || user.is_gold || hasTier(user.member_tier, "gold")));

export const money = (cents) => `$${(cents / 100).toFixed(cents % 100 ? 2 : 0)}`;

export const fmtDate = (iso) =>
  iso ? new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" }) : "—";

export const errorText = (e, fallback = "Something went wrong") => {
  const d = e?.response?.data?.detail;
  return typeof d === "string" ? d : d?.code ? `This needs the ${TIER_NAMES[d.required_tier]} plan` : fallback;
};

export const getPlans = () => axios.get(`${API}/billing/plans`).then((r) => r.data);
export const getMe = () => axios.get(`${API}/billing/me`).then((r) => r.data);
export const getInvoices = () => axios.get(`${API}/billing/invoices`).then((r) => r.data.invoices);

export async function startCheckout(tier, acceptTerms = false) {
  const { data } = await axios.post(`${API}/billing/checkout`, {
    tier, origin_url: window.location.origin, accept_terms: acceptTerms,
  });
  window.location.href = data.checkout_url;
}

export const changePlan = (tier) => axios.post(`${API}/billing/change-plan`, { tier }).then((r) => r.data);
export const cancelPlan = () => axios.post(`${API}/billing/cancel`).then((r) => r.data);
export const resumePlan = () => axios.post(`${API}/billing/resume`).then((r) => r.data);
export const applyElite = (message) => axios.post(`${API}/billing/elite/apply`, { message }).then((r) => r.data);

export async function openPortal() {
  const { data } = await axios.post(`${API}/billing/portal`, { origin_url: window.location.origin });
  window.location.href = data.url;
}
