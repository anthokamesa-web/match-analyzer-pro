import { useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { useEffect, useRef, useState } from "react";
import {
  ArrowRight,
  CheckCircle2,
  Star,
  MoreVertical,
} from "lucide-react";
import { useTheme } from "../context/ThemeContext";
import DesignModeToggle from "../components/terminal/DesignModeToggle";
import { LanguageSwitcher } from "../components/LanguageSwitcher";
import ShockGamesCarousel from "../components/ShockGamesCarousel";

/**
 * Anonymous landing / marketing page (Iter 83 hard-wall).
 *
 * Renders for any visitor without a JWT.  No predictions are
 * disclosed — only marketing copy + signup CTAs.  Authenticated
 * users get the real homepage instead via the App.js gate.
 */
const LandingPage = () => {
  const navigate = useNavigate();
  const { theme, toggleTheme } = useTheme();
  const { t } = useTranslation();
  // 2026-12-16 — Compact mobile header: language / theme / design-mode
  // live inside a kebab menu so Log in + Get started always fit at 390px.
  const [menuOpen, setMenuOpen] = useState(false);
  const menuRef = useRef(null);
  useEffect(() => {
    if (!menuOpen) return;
    const onDocClick = (e) => {
      if (menuRef.current && !menuRef.current.contains(e.target)) {
        setMenuOpen(false);
      }
    };
    document.addEventListener("mousedown", onDocClick);
    document.addEventListener("touchstart", onDocClick);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      document.removeEventListener("touchstart", onDocClick);
    };
  }, [menuOpen]);

  return (
    <div className="min-h-screen bg-background text-foreground">
      {/* Top nav — compact at 390px: logo + Log in + Get started + kebab.
          Language, theme and design-mode toggles live inside the kebab
          popover so the bar never wraps or clips any control. */}
      <header className="border-b border-border sticky top-0 z-40 bg-background/85 backdrop-blur-xl pt-safe">
        <div className="max-w-7xl mx-auto px-3 sm:px-6 lg:px-8 h-14 sm:h-16 flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <img
              src="/ndakubet-logo.jpg"
              alt="NDAKUBET"
              className="h-9 w-9 sm:h-10 sm:w-10 rounded-xl object-cover shrink-0"
              data-testid="landing-logo"
            />
            <div className="min-w-0">
              <div className="font-display font-bold tracking-tight truncate text-sm sm:text-base">NDAKUBET</div>
              <div className="hidden sm:block text-xs text-muted-foreground">
                AI football intel
              </div>
            </div>
          </div>
          <div className="flex items-center gap-1 sm:gap-2 shrink-0">
            {/* Desktop controls — hidden on mobile to free the bar. */}
            <div className="hidden sm:flex items-center gap-2">
              <LanguageSwitcher compact />
              <button
                onClick={toggleTheme}
                className="text-xs font-semibold text-muted-foreground hover:text-foreground transition-colors px-3 py-1.5"
                data-testid="landing-theme-toggle"
                aria-label="Toggle theme"
              >
                {theme === "dark" ? "☀" : "☾"}
              </button>
              <DesignModeToggle />
            </div>
            <button
              onClick={() => navigate("/auth")}
              className="text-xs sm:text-sm font-semibold px-3 sm:px-4 py-2 rounded-full hover:bg-muted transition-colors"
              data-testid="landing-login-btn"
            >
              {t("common.login")}
            </button>
            <button
              onClick={() => navigate("/auth?mode=register")}
              className="text-xs sm:text-sm font-bold px-3 sm:px-4 py-2 rounded-full bg-foreground text-background hover:opacity-90 transition-opacity whitespace-nowrap"
              data-testid="landing-signup-btn"
            >
              {t("common.getStarted")}
            </button>
            {/* Mobile kebab — hosts language / theme / design-mode. */}
            <div className="relative sm:hidden" ref={menuRef}>
              <button
                onClick={() => setMenuOpen((v) => !v)}
                className="min-touch flex items-center justify-center rounded-full hover:bg-muted transition-colors"
                data-testid="landing-mobile-menu-btn"
                aria-label="More options"
                aria-expanded={menuOpen}
              >
                <MoreVertical size={18} className="text-muted-foreground" />
              </button>
              {menuOpen && (
                <div
                  className="absolute right-0 top-full mt-2 min-w-[180px] rounded-xl border border-border bg-card shadow-2xl p-2 z-50 flex flex-col gap-1"
                  data-testid="landing-mobile-menu"
                >
                  <div className="flex items-center justify-between px-2 py-1.5">
                    <span className="text-xs text-muted-foreground">Language</span>
                    <LanguageSwitcher compact />
                  </div>
                  <button
                    onClick={() => { toggleTheme(); setMenuOpen(false); }}
                    className="flex items-center justify-between px-2 py-2 rounded-lg hover:bg-muted transition-colors text-sm"
                    data-testid="landing-mobile-theme-toggle"
                  >
                    <span>Theme</span>
                    <span className="text-muted-foreground">{theme === "dark" ? "Dark" : "Light"}</span>
                  </button>
                  <div className="flex items-center justify-between px-2 py-1.5">
                    <span className="text-xs text-muted-foreground">Design</span>
                    <DesignModeToggle />
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      </header>

      <ShockGamesCarousel />

      {/* Hero */}
      <section className="relative overflow-hidden border-b border-border">
        <div className="relative max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-16 sm:py-24 lg:py-28">
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-10 items-center">
            {/* Copy */}
            <div className="lg:col-span-7">
              <div className="text-sm font-medium text-muted-foreground mb-5">
                {t("landing.eyebrow")}
              </div>
              <h1 className="font-display text-4xl sm:text-5xl lg:text-6xl font-bold tracking-tight leading-[1.05]">
                {t("landing.headlinePart1")}
                <br />
                <span className="text-primary">{t("landing.headlineHighlight")}</span>
              </h1>
              <p className="mt-6 text-base sm:text-lg text-muted-foreground max-w-xl leading-relaxed">
                {t("landing.subhead")}
              </p>

              <div className="mt-8 flex flex-wrap items-center gap-3">
                <button
                  onClick={() => navigate("/auth?mode=register")}
                  className="group inline-flex items-center gap-2 px-6 py-3 rounded-full bg-foreground text-background font-bold text-sm hover:opacity-90 transition-opacity shadow-lg"
                  data-testid="landing-hero-signup"
                >
                  {t("common.createAccount")}
                  <ArrowRight size={16} className="group-hover:translate-x-0.5 transition-transform" />
                </button>
                <button
                  onClick={() => navigate("/auth")}
                  className="text-sm font-semibold px-5 py-3 rounded-full border border-border hover:bg-muted transition-colors"
                  data-testid="landing-hero-login"
                >
                  {t("common.iHaveAccount")}
                </button>
              </div>

              <div className="mt-6 flex flex-wrap items-center gap-4 text-xs text-muted-foreground">
                <span className="inline-flex items-center gap-1">
                  <CheckCircle2 size={13} className="text-emerald-500" />
                  {t("common.free")}
                </span>
                <span className="inline-flex items-center gap-1">
                  <CheckCircle2 size={13} className="text-emerald-500" />
                  {t("common.cancelAnytime")}
                </span>
                <span className="inline-flex items-center gap-1">
                  <CheckCircle2 size={13} className="text-emerald-500" />
                  {t("common.responsibleGambling")}
                </span>
              </div>
            </div>

            {/* Sample card mockup */}
            <div className="lg:col-span-5">
              <div className="relative rounded-3xl border border-border bg-card/95 backdrop-blur-sm p-6 shadow-2xl">
                <div className="absolute -top-3 -right-3 inline-flex items-center gap-1 px-3 py-1 rounded-full bg-success text-success-foreground text-xs font-semibold shadow-md">
                  {t("landing.samplePick")}
                </div>
                <div className="flex items-center justify-between text-xs text-muted-foreground mb-3">
                  <span>🇬🇧 Premier League</span>
                  <span className="font-tabular">Sat 16:30</span>
                </div>
                <div className="font-display text-lg sm:text-xl font-bold leading-snug mb-3">
                  Manchester City <span className="text-muted-foreground font-normal">vs</span> Brentford
                </div>
                <div className="rounded-2xl bg-muted/40 border border-border p-4">
                  <div className="flex items-center justify-between text-xs text-muted-foreground mb-2">
                    <span>Half-time, both teams to score</span>
                    <span className="inline-flex items-center gap-0.5">
                      {[1, 2, 3, 4, 5].map((n) => (
                        <Star
                          key={n}
                          size={11}
                          className={
                            n <= 4
                              ? "fill-primary text-primary"
                              : "fill-transparent text-primary/30"
                          }
                        />
                      ))}
                    </span>
                  </div>
                  <div className="flex items-baseline justify-between">
                    <span className="font-display font-bold text-2xl">No</span>
                    <span className="font-tabular font-bold text-2xl text-primary">
                      85%
                    </span>
                  </div>
                  <div className="mt-2 h-1.5 w-full bg-background rounded-full overflow-hidden">
                    <div className="h-full bg-primary" style={{ width: "85%" }} />
                  </div>
                </div>
                <p className="mt-4 text-xs text-muted-foreground">
                  Trust 4★, league hit-rate 70% over the last 180 matches.
                </p>
              </div>
            </div>
          </div>
        </div>
      </section>

      {/* Three real examples, not six icon cards.  Each section
          shows a trimmed version of a feature the app actually
          renders inside the member area. */}
      <section className="border-b border-border">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-16 sm:py-20">
          <div className="text-center max-w-2xl mx-auto mb-12">
            <h2 className="font-display text-3xl sm:text-4xl font-bold tracking-tight">
              {t("landing.membersAreaTitle")}
            </h2>
            <p className="mt-3 text-muted-foreground">
              {t("landing.membersAreaSubtitle")}
            </p>
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
            {/* 1 — Trust Score pick card (mirrors members-area pick row) */}
            <ExampleBlock
              title="Every pick has a Trust Score"
              copy="Star rating earned from the pick's own last 30 days of results, so you can tell a 5★ lock from a 2★ guess at a glance."
            >
              <div className="rounded-xl border border-border bg-card p-4">
                <div className="flex items-center justify-between text-xs text-muted-foreground mb-2">
                  <span>Serie A, Sat 20:45</span>
                  <span className="font-tabular">1.72</span>
                </div>
                <div className="font-display font-bold text-base mb-1">
                  Inter <span className="text-muted-foreground font-normal">vs</span> Lazio
                </div>
                <div className="text-sm text-foreground/90 mb-3">
                  Over 2.5 goals
                </div>
                <div className="flex items-center justify-between">
                  <span className="inline-flex items-center gap-0.5">
                    {[1, 2, 3, 4, 5].map((n) => (
                      <Star
                        key={n}
                        size={14}
                        className={
                          n <= 5
                            ? "fill-primary text-primary"
                            : "fill-transparent text-primary/30"
                        }
                      />
                    ))}
                  </span>
                  <span className="text-xs text-muted-foreground font-tabular">
                    Hit-rate 74%, 96 matches
                  </span>
                </div>
              </div>
            </ExampleBlock>

            {/* 2 — Live in-play signal */}
            <ExampleBlock
              title="Live signals every 30 seconds"
              copy="Watch momentum shift in real time. Next-goal probability, pressure and dangerous attacks refresh while the ball is in play."
            >
              <div className="rounded-xl border border-border bg-card p-4">
                <div className="flex items-center justify-between text-xs mb-2">
                  <span className="inline-flex items-center gap-1.5 text-rose-400">
                    <span className="inline-block h-2 w-2 rounded-full bg-rose-400 animate-pulse" />
                    LIVE, 62'
                  </span>
                  <span className="font-tabular text-muted-foreground">La Liga</span>
                </div>
                <div className="flex items-baseline justify-between mb-3">
                  <span className="font-display font-bold text-base">Villarreal <span className="text-muted-foreground font-normal">vs</span> Betis</span>
                  <span className="font-tabular font-bold text-lg">1&nbsp;·&nbsp;0</span>
                </div>
                <div className="rounded-lg bg-muted/40 border border-border p-3 space-y-2">
                  <div className="flex items-center justify-between text-xs">
                    <span className="text-muted-foreground">Home pressure</span>
                    <span className="font-tabular font-semibold text-emerald-400">Rising</span>
                  </div>
                  <div className="flex items-center justify-between text-xs">
                    <span className="text-muted-foreground">Next goal, home</span>
                    <span className="font-tabular font-semibold text-primary">58%</span>
                  </div>
                  <div className="h-1.5 w-full bg-background rounded-full overflow-hidden">
                    <div className="h-full bg-primary" style={{ width: "58%" }} />
                  </div>
                </div>
              </div>
            </ExampleBlock>

            {/* 3 — Daily curated betslip */}
            <ExampleBlock
              title="Daily curated betslips"
              copy="Morning and evening accumulators built from the day's highest-trust legs. One tap routes the slip to Betway."
            >
              <div className="rounded-xl border border-border bg-card p-4">
                <div className="flex items-center justify-between text-xs text-muted-foreground mb-3">
                  <span>Today's daily double</span>
                  <span className="font-tabular">2 legs</span>
                </div>
                <ul className="space-y-2 mb-3">
                  <li className="flex items-center justify-between text-sm">
                    <div>
                      <div className="font-medium">Arsenal vs Fulham</div>
                      <div className="text-xs text-muted-foreground">Home win</div>
                    </div>
                    <span className="font-tabular text-sm">1.45</span>
                  </li>
                  <li className="flex items-center justify-between text-sm">
                    <div>
                      <div className="font-medium">Napoli vs Roma</div>
                      <div className="text-xs text-muted-foreground">Both teams to score, Yes</div>
                    </div>
                    <span className="font-tabular text-sm">1.68</span>
                  </li>
                </ul>
                <div className="flex items-center justify-between pt-3 border-t border-border">
                  <span className="text-xs text-muted-foreground">Combined odds</span>
                  <span className="font-tabular font-bold text-primary text-base">2.44</span>
                </div>
              </div>
            </ExampleBlock>
          </div>
        </div>
      </section>

      {/* Final CTA */}
      <section>
        <div className="max-w-3xl mx-auto px-4 sm:px-6 lg:px-8 py-16 sm:py-20 text-center">
          <h2 className="font-display text-3xl sm:text-4xl font-bold tracking-tight">
            {t("landing.ctaTitle")}
          </h2>
          <p className="mt-3 text-muted-foreground">
            {t("landing.ctaSubtitle")}
          </p>
          <button
            onClick={() => navigate("/auth?mode=register")}
            className="mt-7 group inline-flex items-center gap-2 px-7 py-3.5 rounded-full bg-foreground text-background font-bold text-sm hover:opacity-90 transition-opacity shadow-lg"
            data-testid="landing-final-signup"
          >
            {t("common.createAccount")}
            <ArrowRight size={16} className="group-hover:translate-x-0.5 transition-transform" />
          </button>
          <p className="mt-4 text-xs text-muted-foreground">
            <button
              onClick={() => navigate("/auth")}
              className="underline hover:text-foreground transition-colors"
              data-testid="landing-final-login"
            >
              {t("common.iHaveAccount")}
            </button>
          </p>
        </div>
      </section>
    </div>
  );
};

/** Replaces the generic icon-card: a plain two-line description + a
 *  trimmed-down version of what the feature actually renders inside
 *  the member area. */
const ExampleBlock = ({ title, copy, children }) => (
  <div className="rounded-2xl border border-border bg-card/40 p-6">
    <h3 className="font-display font-bold text-lg tracking-tight mb-2">{title}</h3>
    <p className="text-sm text-muted-foreground leading-relaxed mb-5">{copy}</p>
    {children}
  </div>
);

export default LandingPage;
