/**
 * Iter 145bt — Double Chance dedicated page.
 *
 * Mirrors the Halftime page structure with a tab toggle between the
 * Daily 25 slate and the Week's Best (Mon→Sun, 5/day) focus mode.
 * Double Chance is the platform's strongest market historically
 * (~70% hit-rate) so it merits its own first-class menu entry.
 */
import { useState } from "react";
import { ShieldCheck, CalendarRange, Layers } from "lucide-react";
import TopNav from "../components/TopNav";
import DoubleChanceBetslipPanel from "../components/DoubleChanceBetslipPanel";
import WeekBestPanel from "../components/WeekBestPanel";

export default function DoubleChancePage() {
  const [view, setView] = useState("daily");

  return (
    <div className="min-h-screen bg-background text-foreground" data-testid="double-chance-page">
      <TopNav />

      <header className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 pt-10 pb-6 nd-fade-up">
        <span className="eyebrow flex items-center gap-2">
          <ShieldCheck className="w-3.5 h-3.5" /> Highest-converting market
        </span>
        <h1 className="font-display text-4xl sm:text-5xl lg:text-6xl font-bold tracking-[-0.03em] mt-2 max-w-3xl">
          Double Chance.
        </h1>
        <p className="text-muted-foreground mt-3 max-w-2xl">
          1X / X2 / 12 — the safest way to bet a fancied side. The platform's
          most consistent market by hit-rate, refreshed daily with auto-graded
          outcomes.
        </p>
      </header>

      <main className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 pb-24">
        {/* View toggle: Daily slate vs Week's Best focus mode */}
        <div
          className="flex items-center gap-1 mb-6 border border-border rounded-full p-1 bg-card/50 w-fit"
          role="tablist"
          aria-label="Double Chance slate view"
          data-testid="double-chance-view-toggle"
        >
          <button
            type="button"
            role="tab"
            aria-selected={view === "daily"}
            onClick={() => setView("daily")}
            data-testid="double-chance-view-daily"
            className={`inline-flex items-center gap-1.5 px-4 py-2 rounded-full text-[11px] font-bold uppercase tracking-[0.14em] transition-colors ${
              view === "daily"
                ? "bg-foreground text-background"
                : "text-muted-foreground hover:text-foreground"
            }`}
          >
            <Layers className="w-3 h-3" />
            Daily 25
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={view === "week-best"}
            onClick={() => setView("week-best")}
            data-testid="double-chance-view-week-best"
            className={`inline-flex items-center gap-1.5 px-4 py-2 rounded-full text-[11px] font-bold uppercase tracking-[0.14em] transition-colors ${
              view === "week-best"
                ? "bg-foreground text-background"
                : "text-muted-foreground hover:text-foreground"
            }`}
          >
            <CalendarRange className="w-3 h-3" />
            Week's Best · Focus mode
          </button>
        </div>

        {view === "week-best" ? (
          <WeekBestPanel market="double-chance" />
        ) : (
          <DoubleChanceBetslipPanel />
        )}
      </main>
    </div>
  );
}
