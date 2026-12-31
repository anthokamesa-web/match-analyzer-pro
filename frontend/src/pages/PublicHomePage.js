import React, { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ArrowRight, CalendarDays, Clock, ShieldCheck, BarChart3, Layers, PlayCircle } from "lucide-react";
import axios from "axios";
import { PublicNav, PublicFooter } from "../components/billing/PublicNav";
import { PlanCards } from "../components/billing/PlanCards";
import { API, getPlans } from "../lib/billing";

const HERO_IMG = "https://images.pexels.com/photos/28827841/pexels-photo-28827841.jpeg?auto=compress&cs=tinysrgb&dpr=2&h=900&w=1600";
const BALL_IMG = "https://images.pexels.com/photos/16826134/pexels-photo-16826134.jpeg?auto=compress&cs=tinysrgb&dpr=2&h=650&w=940";

function TeamLogo({ src, name, testId }) {
  const [failed, setFailed] = useState(false);
  const base = "h-10 w-10 shrink-0 rounded-full border border-[#1f1f23] sm:h-12 sm:w-12";
  if (!src || failed) {
    return (
      <div data-testid={testId} className={`${base} flex items-center justify-center bg-[#18181b] text-xs font-bold text-zinc-300`}>
        {(name || "").slice(0, 2).toUpperCase()}
      </div>
    );
  }
  return <img data-testid={testId} src={src} alt="" onError={() => setFailed(true)}
              className={`${base} bg-white/5 object-contain p-1`} />;
}

function FeaturedMatch() {
  const [m, setM] = useState(undefined);
  useEffect(() => {
    axios.get(`${API}/public/featured-match`).then((r) => setM(r.data.match)).catch(() => setM(null));
  }, []);
  if (m === null) return null;
  const k = m?.kickoff ? new Date(m.kickoff) : null;
  return (
    <div data-testid="hero-featured-match-card"
         className="relative w-full max-w-md rounded-xl border-2 border-[#dc2626] bg-[#09090b]/90 p-6 backdrop-blur-md">
      <span className="absolute -top-3 left-1/2 -translate-x-1/2 rounded-full bg-[#FACC15] px-3 py-0.5 text-xs font-bold text-black">
        Next big kickoff
      </span>
      {m === undefined ? (
        <div className="h-28 animate-pulse rounded bg-white/5" />
      ) : (
        <>
          <p className="text-center text-xs uppercase tracking-[0.2em] text-zinc-500" data-testid="featured-match-league">
            {[m.country, m.league].filter(Boolean).join(" · ")}
          </p>
          <div className="mt-4 grid grid-cols-[1fr_auto_1fr] items-center gap-3 text-center">
            <div className="flex min-w-0 flex-col items-center gap-2">
              <TeamLogo src={m.home_logo} name={m.home} testId="featured-match-home-logo" />
              <span className="max-w-full truncate text-lg font-bold text-white sm:text-xl" title={m.home}
                    data-testid="featured-match-home">{m.home}</span>
            </div>
            <span className="text-sm text-[#dc2626]">VS</span>
            <div className="flex min-w-0 flex-col items-center gap-2">
              <TeamLogo src={m.away_logo} name={m.away} testId="featured-match-away-logo" />
              <span className="max-w-full truncate text-lg font-bold text-white sm:text-xl" title={m.away}
                    data-testid="featured-match-away">{m.away}</span>
            </div>
          </div>
          {k && (
            <div className="mt-5 flex items-center justify-center gap-4 border-t border-[#1f1f23] pt-4 text-sm text-zinc-300">
              <span className="flex items-center gap-1.5"><CalendarDays className="h-4 w-4" />
                {k.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" })}</span>
              <span className="flex items-center gap-1.5"><Clock className="h-4 w-4" />
                {k.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}</span>
            </div>
          )}
        </>
      )}
    </div>
  );
}

const Facts = () => (
  <div className="mt-10 grid max-w-xl grid-cols-3 gap-6 text-sm" data-testid="hero-facts">
    {[["5 days", "Free Basic trial"], ["30 days", "Plans renew, cancel any time"], ["Live", "In-play match insights"]].map(([a, b]) => (
      <div key={a} className="border-l-2 border-[#dc2626] pl-3">
        <div className="text-lg font-semibold text-white">{a}</div>
        <div className="text-zinc-400">{b}</div>
      </div>
    ))}
  </div>
);

const FAQ = [
  ["How does the free trial work?", "Basic comes with 5 free days. A card is needed to start, and you won’t be charged if you cancel before the trial ends. One trial per account."],
  ["How do I cancel?", "Account → Membership → Cancel. You keep access until the end of the period you paid for."],
  ["Can I change plan?", "Yes, any time from the pricing page. Upgrades are charged pro rata straight away."],
  ["What is Élite?", "Our professional tier, from $149 per 30 days by private quote. An admin approves each request."],
];

export default function PublicHomePage() {
  const navigate = useNavigate();
  const [catalog, setCatalog] = useState(null);
  useEffect(() => { getPlans().then(setCatalog).catch(() => {}); }, []);
  const pick = (p) => navigate(`/pricing?plan=${p.tier}`);
  return (
    <div className="min-h-screen bg-[#09090b] text-zinc-200" data-testid="public-home-page">
      <PublicNav />
      <section className="relative overflow-hidden border-b border-[#1f1f23]">
        <img src={HERO_IMG} alt="" className="absolute inset-0 h-full w-full object-cover opacity-40" />
        <div className="absolute inset-0 bg-[#09090b]/60" />
        <div className="absolute -right-24 top-0 h-full w-40 rotate-12 bg-[#dc2626]/80 hidden lg:block" />
        <div className="relative mx-auto grid max-w-7xl gap-12 px-5 py-20 lg:grid-cols-[1.2fr_1fr] lg:items-center lg:px-8 lg:py-28">
          <div>
            <span className="inline-block rounded-sm bg-[#dc2626] px-3 py-1 text-xs font-bold uppercase tracking-wider text-white">
              The football intelligence platform
            </span>
            <h1 className="mt-6 text-4xl font-extrabold leading-[1.05] tracking-tight text-white sm:text-5xl lg:text-6xl">
              Smarter football<br /><span className="text-[#FACC15]">predictions</span>
            </h1>
            <p className="mt-4 text-lg font-semibold text-white md:text-xl">Predict · Analyze · Win</p>
            <p className="mt-4 max-w-lg text-base text-zinc-300">
              Model-driven picks, match analysis and live in-play reads across the leagues you follow — with every
              result graded in the open.
            </p>
            <div className="mt-8 flex flex-wrap gap-3">
              <Link to="/pricing?plan=basic" data-testid="hero-trial-cta-button"
                    className="inline-flex items-center gap-2 rounded-md bg-[#dc2626] px-6 py-3 font-semibold text-white transition-colors hover:bg-[#b91c1c]">
                Start 5-day free trial <ArrowRight className="h-4 w-4" />
              </Link>
              <a href="#how" data-testid="hero-how-it-works-button"
                 className="inline-flex items-center gap-2 rounded-md border border-zinc-500 px-6 py-3 text-white transition-colors hover:border-white">
                <PlayCircle className="h-4 w-4" /> How it works
              </a>
            </div>
            <Facts />
          </div>
          <div className="flex justify-center lg:justify-end"><FeaturedMatch /></div>
        </div>
      </section>

      <section id="how" className="mx-auto max-w-7xl px-5 py-20 lg:px-8">
        <div className="flex items-center gap-4">
          <span className="h-px w-16 bg-[#dc2626]" />
          <h2 className="text-2xl font-bold text-white sm:text-3xl">Choose your membership</h2>
        </div>
        <p className="mt-3 max-w-2xl text-zinc-400">Each plan includes everything in the ones before it. Upgrade or cancel any time.</p>
        <div className="mt-10">{catalog && <PlanCards plans={catalog.plans} onSelect={pick} />}</div>
      </section>

      <section id="record" className="border-y border-[#1f1f23] bg-[#0d0d0f]">
        <div className="mx-auto grid max-w-7xl gap-6 px-5 py-8 text-sm text-zinc-300 sm:grid-cols-3 lg:px-8">
          {[[ShieldCheck, "Card details stay with Stripe — we never see or store them"],
            [BarChart3, "Transparent track record: wins and losses, every settled pick"],
            [Layers, "Data-driven analysis from fixtures, form, odds and in-play stats"]].map(([I, t]) => (
            <div key={t} className="flex items-center gap-3"><I className="h-5 w-5 shrink-0 text-zinc-400" />{t}</div>
          ))}
        </div>
      </section>

      <section className="mx-auto max-w-7xl px-5 py-20 lg:px-8">
        <div className="relative overflow-hidden rounded-xl border border-[#1f1f23]">
          <img src={BALL_IMG} alt="" className="absolute inset-0 h-full w-full object-cover object-right opacity-50" />
          <div className="absolute inset-0 bg-[#09090b]/55" />
          <div className="absolute left-0 top-0 h-full w-2 bg-[#dc2626]" />
          <div className="relative px-8 py-12 sm:px-12">
            <h2 className="text-3xl font-extrabold italic text-white sm:text-4xl">
              Start your <span className="text-[#FACC15]">5-day</span> free trial
            </h2>
            <p className="mt-3 max-w-md text-zinc-300">Try Basic free for 5 days. Cancel before it ends and you pay nothing.</p>
            <Link to="/pricing?plan=basic" data-testid="banner-trial-cta-button"
                  className="mt-6 inline-flex items-center gap-2 rounded-md bg-[#dc2626] px-6 py-3 font-semibold text-white hover:bg-[#b91c1c]">
              Get started free <ArrowRight className="h-4 w-4" />
            </Link>
          </div>
        </div>
      </section>

      <section id="faq" className="mx-auto max-w-4xl px-5 pb-16 lg:px-8">
        <h2 className="text-2xl font-bold text-white">Help</h2>
        <dl className="mt-6 divide-y divide-[#1f1f23] border-y border-[#1f1f23]">
          {FAQ.map(([q, a]) => (
            <div key={q} className="py-4">
              <dt className="font-semibold text-white">{q}</dt>
              <dd className="mt-1 text-sm text-zinc-400">{a}</dd>
            </div>
          ))}
        </dl>
      </section>

      <PublicFooter />
    </div>
  );
}
