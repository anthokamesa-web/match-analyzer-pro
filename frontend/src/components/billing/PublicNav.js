import React from "react";
import { Link } from "react-router-dom";
import { useAuth } from "../../context/AuthContext";

export const Logo = () => (
  <Link to="/" data-testid="brand-logo" className="flex flex-col leading-none">
    <span className="text-xl font-extrabold tracking-tight text-white">
      NDAKU<span className="text-[#dc2626]">BET</span>
    </span>
    <span className="mt-1 text-[10px] font-semibold uppercase tracking-[0.25em] text-zinc-500">Predict · Analyze · Win</span>
  </Link>
);

const LINKS = [
  ["Predictions", "/#how", "nav-link-predictions"],
  ["Pricing", "/pricing", "nav-link-pricing"],
  ["Track Record", "/#record", "nav-link-track-record"],
  ["Help", "/#faq", "nav-link-help"],
];

export const PublicNav = ({ active }) => {
  const { token } = useAuth();
  return (
    <header className="sticky top-0 z-50 border-b border-[#1f1f23] bg-[#09090b]/95 backdrop-blur-xl">
      <div className="mx-auto flex max-w-7xl items-center justify-between gap-6 px-5 py-4 lg:px-8">
        <Logo />
        <nav className="hidden items-center gap-7 text-sm md:flex">
          {LINKS.map(([label, to, id]) => (
            <a key={id} href={to} data-testid={id}
               className={`border-b-2 pb-1 transition-colors duration-150 ${
                 active === label ? "border-[#dc2626] text-white" : "border-transparent text-zinc-400 hover:text-white"
               }`}>{label}</a>
          ))}
        </nav>
        <div className="flex items-center gap-2">
          {token ? (
            <Link to="/" data-testid="nav-btn-dashboard"
                  className="rounded-md bg-[#dc2626] px-4 py-2 text-sm font-semibold text-white hover:bg-[#b91c1c]">Open app</Link>
          ) : (
            <>
              <Link to="/auth" data-testid="nav-btn-login"
                    className="rounded-md border border-zinc-600 px-4 py-2 text-sm text-white hover:border-white">Log in</Link>
              <Link to="/auth?next=/pricing" data-testid="nav-btn-get-started"
                    className="rounded-md bg-[#dc2626] px-4 py-2 text-sm font-semibold text-white hover:bg-[#b91c1c]">Get started</Link>
            </>
          )}
        </div>
      </div>
    </header>
  );
};
