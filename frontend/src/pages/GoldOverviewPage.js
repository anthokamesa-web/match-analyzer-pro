import { Link } from "react-router-dom";
import GoldSectionLayout from "../components/GoldSectionLayout";
import {
  Target, CalendarClock, FileSearch, Activity, ClipboardList,
  FlaskConical, ChevronRight,
} from "lucide-react";

const CARDS = [
  {
    to: "/gold/daily-picks",
    title: "Daily Picks",
    desc: "30 Picks of the Day + Halftime + Double Chance + BTTS + HT BTTS slates, auto-graded overnight.",
    icon: Target,
    testid: "gold-hub-daily-picks",
  },
  {
    to: "/gold/schedule",
    title: "7-Day Schedule",
    desc: "Every upcoming fixture with the ensemble's top-3 market picks and confidence tiers.",
    icon: CalendarClock,
    testid: "gold-hub-schedule",
  },
  {
    to: "/gold/dossier",
    title: "Match Dossier",
    desc: "Pick a fixture — every one of the 20 institutional layers auto-populates for full context.",
    icon: FileSearch,
    testid: "gold-hub-dossier",
  },
  {
    to: "/gold/accuracy",
    title: "Accuracy Tracker",
    desc: "Rolling hit-rate by league with an expandable per-market breakdown, category tabs, and daily trend.",
    icon: Activity,
    testid: "gold-hub-accuracy",
  },
  {
    to: "/gold/miss-analyzer",
    title: "Miss Analyzer",
    desc: "Self-learning post-mortems: every miss dissected and fed back into the predictor weights.",
    icon: ClipboardList,
    testid: "gold-hub-miss",
  },
  {
    to: "/gold/expert",
    title: "Expert Mode",
    desc: "Manual layer inspection — run each of the 20 layers by hand on any team, league or fixture.",
    icon: FlaskConical,
    testid: "gold-hub-expert",
  },
];

export default function GoldOverviewPage() {
  return (
    <GoldSectionLayout
      title="Intelligence Portal"
      subtitle="20-layer prediction engine · self-learning · every layer wired to real match data. Pick a section below to dive in."
      testid="gold-overview-page"
    >
      <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4">
        {CARDS.map(({ to, title, desc, icon: Icon, testid }) => (
          <Link
            key={to}
            to={to}
            data-testid={testid}
            className="group rounded-xl border border-amber-500/25 bg-gradient-to-br from-amber-950/25 via-black to-black p-5 hover:border-amber-400/70 hover:shadow-lg hover:shadow-amber-500/10 transition-all"
          >
            <div className="flex items-start justify-between mb-3">
              <div className="p-2 rounded-lg bg-amber-500/15 border border-amber-500/25">
                <Icon className="w-5 h-5 text-amber-300" />
              </div>
              <ChevronRight className="w-4 h-4 text-amber-500/40 group-hover:text-amber-300 group-hover:translate-x-0.5 transition-all" />
            </div>
            <h3 className="text-base font-bold tracking-widest uppercase text-amber-100 mb-1.5">
              {title}
            </h3>
            <p className="text-xs text-amber-100/60 leading-relaxed">{desc}</p>
          </Link>
        ))}
      </div>
    </GoldSectionLayout>
  );
}
