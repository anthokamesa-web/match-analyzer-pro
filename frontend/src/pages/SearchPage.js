import { useEffect, useState } from "react";
import { useSearchParams, useNavigate } from "react-router-dom";
import axios from "axios";
import { API } from "../App";
import { Badge } from "@/components/ui/badge";
import { Clock, Radio, Calendar, Archive, AlertCircle } from "lucide-react";
import TopNav from "../components/TopNav";
import SearchBar from "../components/SearchBar";
import { AddToSlipButton } from "../components/BetSlipDrawer";
import { countryToFlag } from "../lib/countryFlag";
import LiveOverlay from "../components/LiveOverlay";
import TeamLink from "../components/TeamLink";
import { useLiveSnapshot } from "../context/LiveSnapshotContext";

const formatKickoff = (iso) => {
  if (!iso) return "—";
  try {
    return new Date(iso).toLocaleString(undefined, {
      weekday: "short",
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return iso;
  }
};

const riskTone = (risk) => {
  const r = (risk || "").toLowerCase();
  if (r === "low") return "border-emerald-500/40 text-emerald-500 bg-emerald-500/10";
  if (r === "medium") return "border-amber-500/40 text-amber-500 bg-amber-500/10";
  if (r === "high") return "border-rose-500/40 text-rose-500 bg-rose-500/10";
  if (r === "live") return "border-red-500/40 text-red-500 bg-red-500/10";
  return "border-border text-muted-foreground bg-muted";
};

const FixtureCard = ({ match, prediction, result, kind }) => {
  const navigate = useNavigate();
  const { isLive } = useLiveSnapshot();
  const home = match?.home_team?.name || "?";
  const away = match?.away_team?.name || "?";
  const league = match?.league?.name;
  const country = match?.league?.country;
  const flag = country ? countryToFlag(country) : "";
  const tps = prediction?.top_predictions || [];
  const fid = match?.fixture_id || match?.id;
  // Promote upcoming → live if the snapshot says so (match started since the
  // search results were fetched).  Recent stays recent.
  const liveNow = isLive(fid);
  const effectiveKind = kind === "upcoming" && liveNow ? "live" : kind;

  return (
    <article
      className="rounded-2xl border border-border bg-card p-5 transition-all hover:border-foreground/30"
      data-testid={`fixture-card-${fid}`}
    >
      <div className="flex items-center justify-between mb-3 flex-wrap gap-2">
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          {flag && <span aria-hidden>{flag}</span>}
          <span className="truncate max-w-[14rem]">{league || "—"}</span>
        </div>
        <div className="flex items-center gap-2">
          {effectiveKind === "live" && (
            <LiveOverlay fixtureId={fid} />
          )}
          {effectiveKind !== "live" && kind === "live" && (
            <Badge className="bg-red-500/15 text-red-500 border border-red-500/40 text-[10px] font-bold tracking-wider animate-pulse">
              ● LIVE · {match.status}
            </Badge>
          )}
          {kind === "recent" && result?.actual_score && (
            <Badge variant="outline" className="text-[10px] font-bold tracking-wider">
              FT {typeof result.actual_score === "string"
                ? result.actual_score
                : `${result.actual_score.home}-${result.actual_score.away}`}
            </Badge>
          )}
          <span className="text-xs text-muted-foreground font-tabular">
            <Clock className="w-3 h-3 inline mr-1" />
            {formatKickoff(match.date)}
          </span>
        </div>
      </div>

      <button
        type="button"
        onClick={() => fid && navigate(`/match/${fid}`)}
        className="w-full text-left grid grid-cols-[1fr_auto_1fr] items-center gap-3 mb-4 group"
        data-testid={`fixture-open-${fid}`}
      >
        <div className="flex items-center gap-2 min-w-0">
          {match.home_team?.logo && (
            <img src={match.home_team.logo} alt="" className="w-8 h-8 object-contain shrink-0" />
          )}
          <span className="font-display font-semibold text-base truncate group-hover:underline">
            <TeamLink name={home} onClick={(e) => e.stopPropagation()} />
          </span>
        </div>
        <span className="text-[10px] font-bold text-muted-foreground tracking-[0.16em]">VS</span>
        <div className="flex items-center gap-2 justify-end min-w-0">
          <span className="font-display font-semibold text-base truncate text-right group-hover:underline">
            <TeamLink name={away} onClick={(e) => e.stopPropagation()} />
          </span>
          {match.away_team?.logo && (
            <img src={match.away_team.logo} alt="" className="w-8 h-8 object-contain shrink-0" />
          )}
        </div>
      </button>

      {tps.length > 0 ? (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
          {tps.slice(0, 8).map((p, i) => (
            <div
              key={i}
              className="rounded-lg border border-border bg-subtle px-3 py-2"
              data-testid={`market-${fid}-${i}`}
            >
              <div className="flex items-center justify-between gap-2 mb-1">
                <span className="text-[10px] uppercase tracking-[0.08em] text-muted-foreground truncate">
                  {p.market_type}
                </span>
                <div className="flex items-center gap-1.5 shrink-0">
                  <span
                    className={`text-[9px] font-bold uppercase px-1.5 py-0.5 rounded border ${riskTone(p.risk_level)}`}
                  >
                    {p.risk_level}
                  </span>
                  {kind !== "recent" && (
                    <AddToSlipButton
                      pick={{
                        fixture_id: fid,
                        home_team: home,
                        away_team: away,
                        league,
                        country,
                        kickoff: match.date,
                        market_type: p.market_type,
                        prediction: p.prediction,
                        confidence: p.confidence,
                        risk_level: p.risk_level,
                        odds: p.odds,
                        is_live: kind === "live",
                      }}
                    />
                  )}
                </div>
              </div>
              <div className="flex items-end justify-between gap-2">
                <span className="font-display font-semibold text-sm truncate">{p.prediction}</span>
                <span className="font-tabular font-bold text-sm">{Math.round(p.confidence)}%</span>
              </div>
            </div>
          ))}
        </div>
      ) : (
        <div className="rounded-lg border border-dashed border-border bg-muted/30 px-3 py-4 text-center text-xs text-muted-foreground">
          No prediction compiled yet for this fixture.
          {fid && (
            <button
              onClick={() => navigate(`/match/${fid}`)}
              className="ml-1 text-foreground font-semibold underline-offset-4 hover:underline"
              data-testid={`open-match-${fid}`}
            >
              Open match
            </button>
          )}
        </div>
      )}
    </article>
  );
};

const Section = ({ title, icon: Icon, items, kind, emptyMsg }) => (
  <section data-testid={`section-${kind}`} className="space-y-3">
    <div className="flex items-center gap-2 text-sm font-semibold uppercase tracking-[0.1em] text-muted-foreground">
      <Icon className="w-4 h-4" />
      {title}
      <span className="font-tabular text-foreground/80">· {items.length}</span>
    </div>
    {items.length === 0 ? (
      <div className="rounded-xl border border-dashed border-border bg-muted/20 px-4 py-6 text-sm text-muted-foreground text-center">
        {emptyMsg}
      </div>
    ) : (
      <div className="grid gap-3">
        {items.map((m, i) => (
          <FixtureCard
            key={(m.fixture_id || m.id || i) + "-" + kind}
            match={m}
            prediction={m.prediction}
            result={m.result}
            kind={kind}
          />
        ))}
      </div>
    )}
  </section>
);

export default function SearchPage() {
  const [searchParams] = useSearchParams();
  const q = searchParams.get("q") || "";
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (!q.trim()) {
      setData(null);
      return;
    }
    setLoading(true);
    setError(null);
    const ctrl = new AbortController();
    axios
      .get(`${API}/search/predictions`, {
        params: { q, days_back: 7, days_ahead: 30, limit: 40 },
        signal: ctrl.signal,
      })
      .then((r) => setData(r.data))
      .catch((e) => {
        if (e.name !== "CanceledError") setError(e.message || "Search failed");
      })
      .finally(() => setLoading(false));
    return () => ctrl.abort();
  }, [q]);

  return (
    <div className="min-h-screen bg-background">
      <TopNav />

      <main className="max-w-6xl mx-auto px-4 sm:px-6 lg:px-8 py-8 space-y-8">
        <header className="space-y-4 nd-fade-up">
          <span className="eyebrow">Search</span>
          <h1 className="font-display text-4xl sm:text-5xl font-bold tracking-tight">
            Predict any team, on demand.
          </h1>
          <p className="text-base text-muted-foreground max-w-2xl">
            Find live, upcoming, and recent matches by team, league, or country — including
            fixtures that aren't on today's top 25.
          </p>
          <div className="pt-2 max-w-xl">
            <SearchBar initialQuery={q} autoFocus={!q} />
          </div>
        </header>

        {!q.trim() && (
          <div
            className="rounded-2xl border border-dashed border-border bg-muted/20 px-6 py-10 text-center"
            data-testid="search-empty-state"
          >
            <p className="text-sm text-muted-foreground">
              Try searching <span className="font-semibold text-foreground">Arsenal</span>,{" "}
              <span className="font-semibold text-foreground">Premier League</span>, or{" "}
              <span className="font-semibold text-foreground">Brazil</span>.
            </p>
          </div>
        )}

        {loading && (
          <div
            className="rounded-2xl border border-border bg-card px-6 py-10 text-center text-sm text-muted-foreground"
            data-testid="search-loading"
          >
            Searching fixtures…
          </div>
        )}

        {error && (
          <div
            className="rounded-2xl border border-rose-500/40 bg-rose-500/5 px-4 py-4 text-sm text-rose-500 flex items-center gap-2"
            data-testid="search-error"
          >
            <AlertCircle className="w-4 h-4" /> {error}
          </div>
        )}

        {data && !loading && (
          <>
            <div className="text-sm text-muted-foreground" data-testid="search-result-count">
              <span className="font-tabular text-foreground font-bold">
                {data.counts?.total ?? 0}
              </span>{" "}
              fixtures matched <span className="font-semibold text-foreground">"{q}"</span>{" "}
              (last 7 days + next 30 days).
            </div>

            <Section
              title="Live now"
              icon={Radio}
              items={data.live || []}
              kind="live"
              emptyMsg="No live matches for this query right now."
            />

            <Section
              title="Upcoming fixtures"
              icon={Calendar}
              items={data.upcoming || []}
              kind="upcoming"
              emptyMsg={
                "No upcoming fixtures in the next 30 days. Try a different team or league."
              }
            />

            <Section
              title="Recent results"
              icon={Archive}
              items={data.recent || []}
              kind="recent"
              emptyMsg="No matches finished in the last 7 days for this query."
            />
          </>
        )}
      </main>
    </div>
  );
}
