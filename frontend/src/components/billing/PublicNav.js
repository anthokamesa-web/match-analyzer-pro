import React from "react";
import { Link } from "react-router-dom";
import { useAuth } from "../../context/AuthContext";
import { NoGuaranteeNote } from "./PlanCards";

export const Logo = () => (
  <Link to="/" data-testid="brand-logo" className="flex shrink-0 items-center">
    <img src="/ndakubet-logo.png" alt="NDAKUBET" className="h-7 w-auto shrink-0 select-none sm:h-8" draggable={false} />
  </Link>
);

export const PublicFooter = () => (
  <footer className="border-t border-[#1f1f23]" data-testid="public-footer">
    <div className="mx-auto flex max-w-7xl flex-col gap-6 px-5 py-10 lg:flex-row lg:items-start lg:justify-between lg:px-8">
      <Link to="/" data-testid="public-footer-logo" className="shrink-0">
        <img src="/ndakubet-logo.png" alt="NDAKUBET" className="h-9 w-auto select-none" draggable={false} />
      </Link>
      <NoGuaranteeNote className="max-w-xl" />
      <Link to="/privacy" data-testid="public-footer-privacy" className="text-xs text-zinc-500 hover:text-white">Privacy</Link>
    </div>
  </footer>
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
                    className="whitespace-nowrap rounded-md border border-zinc-600 px-3 py-2 text-sm text-white hover:border-white sm:px-4">Log in</Link>
              <Link to="/auth?next=/pricing" data-testid="nav-btn-get-started"
                    className="whitespace-nowrap rounded-md bg-[#dc2626] px-3 py-2 text-sm font-semibold text-white hover:bg-[#b91c1c] sm:px-4">Get started</Link>
            </>
          )}
        </div>
      </div>
      <nav className="flex gap-5 overflow-x-auto border-t border-[#1f1f23] px-5 py-2 text-sm md:hidden" data-testid="mobile-public-nav">
        {LINKS.map(([label, to, id]) => (
          <a key={id} href={to} data-testid={`${id}-mobile`}
             className={active === label ? "whitespace-nowrap text-white" : "whitespace-nowrap text-zinc-400"}>{label}</a>
        ))}
      </nav>
    </header>
  );
};
