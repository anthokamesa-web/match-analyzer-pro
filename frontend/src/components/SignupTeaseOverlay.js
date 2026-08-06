import { useNavigate } from "react-router-dom";
import { Lock, Sparkles, Star } from "lucide-react";

/**
 * Lock overlay for tease-mode unauthenticated users.
 * Wraps content in a relative container, blurs it, and pops a
 * "Sign up to unlock" CTA on top.
 *
 * Props:
 *   children: the content to blur
 *   message?: override headline copy
 *   sub?: override subtext
 *   testId?: data-testid on the overlay
 *   compact?: smaller variant (no decorative wrapper)
 */
export const SignupTeaseOverlay = ({ children, message, sub, testId, compact = false }) => {
  const navigate = useNavigate();
  return (
    <div className="relative" data-testid={testId || "signup-tease"}>
      <div className="pointer-events-none select-none blur-md opacity-70">{children}</div>
      <div
        className={`absolute inset-0 flex items-center justify-center ${
          compact ? "" : "bg-gradient-to-b from-background/30 via-background/70 to-background"
        }`}
      >
        <div className="relative max-w-md w-full mx-4 rounded-3xl border border-amber-400/40 bg-card/95 backdrop-blur-md shadow-2xl px-6 py-7 text-center">
          <div className="absolute -top-3 left-1/2 -translate-x-1/2 inline-flex items-center gap-1 px-3 py-1 rounded-full bg-amber-400 text-amber-950 text-[10px] font-bold tracking-[0.16em] uppercase shadow-md">
            <Sparkles size={11} className="fill-amber-950" />
            Members only
          </div>
          <Lock className="mx-auto mb-3 text-amber-500" size={28} />
          <h3 className="font-display text-xl font-bold tracking-tight">
            {message || "Sign up to unlock the full slate."}
          </h3>
          <p className="mt-2 text-sm text-muted-foreground">
            {sub || "Free account · 1-5★ Trust Scores · Daily betslips · Live in-play signals."}
          </p>
          <div className="mt-5 flex items-center justify-center gap-2">
            <button
              type="button"
              onClick={() => navigate("/auth?mode=register")}
              className="inline-flex items-center justify-center gap-1.5 px-5 py-2.5 rounded-full bg-amber-500 hover:bg-amber-400 text-amber-950 font-bold text-sm transition-colors shadow-md"
              data-testid="tease-cta-signup"
            >
              <Star size={14} className="fill-amber-950" />
              Create free account
            </button>
            <button
              type="button"
              onClick={() => navigate("/auth")}
              className="inline-flex items-center justify-center px-4 py-2.5 rounded-full border border-border bg-card hover:bg-muted text-sm font-semibold transition-colors"
              data-testid="tease-cta-login"
            >
              Log in
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};

export default SignupTeaseOverlay;
