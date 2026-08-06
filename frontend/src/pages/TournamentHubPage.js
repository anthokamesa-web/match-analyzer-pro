import { useEffect, useState } from "react";
import axios from "axios";
import { useNavigate } from "react-router-dom";
import { API } from "../App";
import TopNav from "../components/TopNav";
import { Trophy, Calendar, Users, ChevronRight, Globe } from "lucide-react";

/**
 * Iter 98 — Tournament Hub page (/tournaments)
 *
 * Auto-detects which of the 9 tracked international/UEFA tournaments
 * have ≥1 fixture in the next 14 days and renders a mini hub for each:
 *   - Upcoming + live fixtures (clickable → match details)
 *   - Standings (matches/wins/draws/losses across the last 90d in this competition)
 *   - Model-implied tournament-winner odds (top 12 teams, fair decimal odds)
 *
 * When NO tracked tournament is active, shows a graceful "no tournaments
 * are running right now — check back during World Cup / AFCON / Euro /
 * Nations League windows" empty state.
 */
const TournamentHubPage = () => {
  const navigate = useNavigate();
  const [active, setActive] = useState([]);
  const [loadingActive, setLoadingActive] = useState(true);
  const [selected, setSelected] = useState(null);
  const [detail, setDetail] = useState(null);
  const [loadingDetail, setLoadingDetail] = useState(false);

  useEffect(() => {
    setLoadingActive(true);
    axios
      .get(`${API}/tournaments/active`, { timeout: 30000 })
      .then((r) => {
        const list = r.data?.active || [];
        setActive(list);
        if (list.length > 0) setSelected(list[0].slug);
      })
      .catch(() => setActive([]))
      .finally(() => setLoadingActive(false));
  }, []);

  useEffect(() => {
    if (!selected) return;
    setLoadingDetail(true);
    axios
      .get(`${API}/tournaments/${selected}`, { timeout: 30000 })
      .then((r) => setDetail(r.data))
      .catch(() => setDetail(null))
      .finally(() => setLoadingDetail(false));
  }, [selected]);

  return (
    <>
      <TopNav />
      <div className="container mx-auto max-w-7xl px-4 sm:px-6 lg:px-8 py-8">
      <div className="mb-8">
        <span className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[10px] font-bold tracking-[0.12em] uppercase bg-amber-500/15 text-amber-600 border border-amber-500/30 mb-3">
          <Trophy className="w-3 h-3" /> Iter 98 · Tournament Hub
        </span>
        <h1 className="font-display text-4xl sm:text-5xl lg:text-6xl font-semibold tracking-tight leading-[1.05] mb-3">
          Tournament <span className="text-amber-500">Hub</span>
        </h1>
        <p className="text-sm text-muted-foreground max-w-xl">
          Auto-active during World Cup, AFCON, Euro, Nations League, and the
          UEFA club competitions. Live standings, model winner odds, and
          all upcoming fixtures in one place.
        </p>
      </div>

      {loadingActive ? (
        <div className="space-y-3">
          {[1, 2, 3].map((i) => (
            <div key={i} className="h-20 rounded-xl bg-muted/40 animate-pulse" />
          ))}
        </div>
      ) : active.length === 0 ? (
        <div className="rounded-2xl border border-border/40 bg-card p-8 text-center" data-testid="tournament-empty">
          <Globe className="w-10 h-10 text-muted-foreground mx-auto mb-3" />
          <h3 className="font-display text-xl font-semibold mb-2">No tournaments running right now</h3>
          <p className="text-sm text-muted-foreground max-w-md mx-auto">
            We track 9 international + UEFA tournaments. When any of them have
            fixtures in the next 14 days, this hub will auto-activate with
            standings, brackets, and winner odds.
          </p>
        </div>
      ) : (
        <>
          {/* Tournament tabs */}
          <div className="flex flex-wrap gap-2 mb-6" data-testid="tournament-tabs">
            {active.map((t) => (
              <button
                key={t.slug}
                onClick={() => setSelected(t.slug)}
                data-testid={`tournament-tab-${t.slug}`}
                className={`inline-flex items-center gap-2 px-4 py-2 rounded-full text-sm font-bold tracking-[0.04em] transition-colors ${
                  selected === t.slug
                    ? "bg-foreground text-background"
                    : "border border-border bg-background/40 hover:border-foreground/40"
                }`}
              >
                <span className="text-lg">{t.flag}</span>
                {t.name}
                <span className="text-[10px] font-bold opacity-70">{t.fixtures_in_window}</span>
              </button>
            ))}
          </div>

          {loadingDetail ? (
            <div className="grid lg:grid-cols-3 gap-4">
              {[1, 2, 3].map((i) => (
                <div key={i} className="h-96 rounded-xl bg-muted/40 animate-pulse" />
              ))}
            </div>
          ) : !detail ? (
            <p className="text-muted-foreground">Couldn't load tournament data.</p>
          ) : (
            <>
            <div className="grid lg:grid-cols-3 gap-4">
              {/* Fixtures */}
              <div className="rounded-2xl border border-border/40 bg-card p-5" data-testid="tournament-fixtures">
                <h3 className="font-display text-lg font-semibold mb-3 inline-flex items-center gap-2">
                  <Calendar className="w-4 h-4 text-amber-500" /> Upcoming + live
                </h3>
                {(detail.live?.length || 0) + (detail.upcoming?.length || 0) === 0 ? (
                  <p className="text-sm text-muted-foreground italic">No fixtures in window.</p>
                ) : (
                  <ul className="space-y-2 max-h-[380px] overflow-auto">
                    {detail.live?.map((f) => (
                      <li
                        key={f.fixture_id}
                        onClick={() => navigate(`/match/${f.fixture_id}`)}
                        className="px-3 py-2 rounded-lg border border-rose-500/40 bg-rose-500/5 hover:bg-rose-500/10 cursor-pointer transition-colors"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <div className="text-sm font-bold leading-tight truncate">
                            {f.home_team?.name} <span className="text-muted-foreground">vs</span> {f.away_team?.name}
                          </div>
                          <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-bold uppercase bg-rose-500/20 text-rose-600 shrink-0">
                            <span className="w-1.5 h-1.5 rounded-full bg-rose-500 animate-pulse" /> {f.status}
                          </span>
                        </div>
                        <div className="text-[11px] text-muted-foreground">
                          {f.goals_home != null ? `${f.goals_home}–${f.goals_away}` : f.date?.slice(0, 16).replace("T", " · ")}
                        </div>
                      </li>
                    ))}
                    {detail.upcoming?.slice(0, 25).map((f) => (
                      <li
                        key={f.fixture_id}
                        onClick={() => navigate(`/match/${f.fixture_id}`)}
                        className="px-3 py-2 rounded-lg border border-border/30 bg-background/40 hover:border-amber-500/40 cursor-pointer transition-colors"
                      >
                        <div className="text-sm font-bold leading-tight truncate">
                          {f.home_team?.name} <span className="text-muted-foreground">vs</span> {f.away_team?.name}
                        </div>
                        <div className="text-[11px] text-muted-foreground">
                          {f.date?.slice(0, 16).replace("T", " · ")} · {f.status}
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
                {detail.settled?.length > 0 && (
                  <>
                    <h4 className="text-[10px] font-bold tracking-[0.12em] uppercase text-muted-foreground mt-4 mb-2">
                      Last 30 days · settled
                    </h4>
                    <ul className="space-y-2 max-h-[200px] overflow-auto" data-testid="tournament-settled">
                      {detail.settled.slice(0, 15).map((f) => (
                        <li
                          key={f.fixture_id}
                          onClick={() => navigate(`/match/${f.fixture_id}`)}
                          className="px-3 py-2 rounded-lg border border-border/20 bg-muted/30 hover:bg-muted/50 cursor-pointer transition-colors"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <div className="text-sm leading-tight truncate text-muted-foreground">
                              {f.home_team?.name} <span>vs</span> {f.away_team?.name}
                            </div>
                            <span className="font-display font-bold tabular-nums text-sm shrink-0">
                              {f.goals_home}–{f.goals_away}
                            </span>
                          </div>
                          <div className="text-[10px] text-muted-foreground">
                            {f.date?.slice(0, 10)} · {f.status}
                          </div>
                        </li>
                      ))}
                    </ul>
                  </>
                )}
              </div>

              {/* Standings */}
              <div className="rounded-2xl border border-border/40 bg-card p-5" data-testid="tournament-standings">
                <h3 className="font-display text-lg font-semibold mb-3 inline-flex items-center gap-2">
                  <Users className="w-4 h-4 text-amber-500" /> Standings
                  {detail.eliminated_count > 0 && (
                    <span className="text-[10px] font-bold uppercase tracking-wider px-1.5 py-0.5 rounded bg-rose-500/15 text-rose-600">
                      {detail.eliminated_count} out
                    </span>
                  )}
                </h3>
                {detail.standings.length === 0 ? (
                  <p className="text-sm text-muted-foreground italic">Not enough settled matches yet.</p>
                ) : (
                  <ul className="space-y-1 max-h-[480px] overflow-auto">
                    {detail.standings.slice(0, 16).map((s, idx) => (
                      <li
                        key={s.team_id}
                        className={`flex items-center gap-2 px-2 py-1.5 rounded text-sm ${
                          s.eliminated ? "bg-rose-500/5 line-through opacity-60" : "bg-background/40"
                        }`}
                      >
                        <span className="font-display font-bold text-amber-500 w-5 tabular-nums text-xs">
                          {idx + 1}
                        </span>
                        {s.logo && <img src={s.logo} alt="" className="w-4 h-4" />}
                        <span className="flex-1 truncate">{s.team_name}</span>
                        {s.eliminated && (
                          <span className="text-[9px] font-bold uppercase tracking-wider px-1 py-0 rounded bg-rose-500/15 text-rose-600">
                            OUT
                          </span>
                        )}
                        <span className="text-xs text-muted-foreground tabular-nums">
                          {s.wins}-{s.draws}-{s.losses}
                        </span>
                        <span className="font-display font-bold tabular-nums w-7 text-right">
                          {s.score.toFixed(0)}
                        </span>
                      </li>
                    ))}
                  </ul>
                )}
              </div>

              {/* Winner odds */}
              <div className="rounded-2xl border border-amber-500/30 bg-amber-500/5 p-5" data-testid="tournament-winner-odds">
                <h3 className="font-display text-lg font-semibold mb-3 inline-flex items-center gap-2">
                  <Trophy className="w-4 h-4 text-amber-500" /> Winner odds
                </h3>
                <p className="text-xs text-muted-foreground mb-3">
                  Model-implied · eliminated teams excluded
                </p>
                {detail.winner_odds.length === 0 ? (
                  <p className="text-sm text-muted-foreground italic">Not enough data yet.</p>
                ) : (
                  <ul className="space-y-1 max-h-[420px] overflow-auto">
                    {detail.winner_odds.map((w, idx) => (
                      <li
                        key={w.team_id}
                        className="flex items-center gap-2 px-2 py-1.5 rounded text-sm bg-background/40"
                      >
                        <span className="font-display font-bold text-amber-500 w-5 tabular-nums text-xs">
                          {idx + 1}
                        </span>
                        {w.logo && <img src={w.logo} alt="" className="w-4 h-4" />}
                        <span className="flex-1 truncate">{w.team_name}</span>
                        <span className="text-xs text-muted-foreground tabular-nums">
                          {w.implied_probability_pct}%
                        </span>
                        <span className="font-display font-bold text-amber-500 tabular-nums w-12 text-right">
                          {w.fair_decimal_odds}×
                        </span>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>

            {/* Bracket visualizer */}
            {detail.bracket?.length > 0 && (
              <div className="mt-8 rounded-2xl border border-border/40 bg-card p-5 overflow-x-auto" data-testid="tournament-bracket">
                <h3 className="font-display text-lg font-semibold mb-4 inline-flex items-center gap-2">
                  <Trophy className="w-4 h-4 text-amber-500" /> Bracket
                </h3>
                <div className="flex gap-6 min-w-fit">
                  {detail.bracket.map((round, ri) => (
                    <div key={ri} className="flex flex-col gap-3 min-w-[220px]" data-testid={`bracket-round-${ri}`}>
                      <div className="text-[10px] font-bold tracking-[0.12em] uppercase text-amber-600 mb-1">
                        {round.stage}
                      </div>
                      {round.fixtures.map((f) => (
                        <div
                          key={f.fixture_id}
                          onClick={() => f.fixture_id && navigate(`/match/${f.fixture_id}`)}
                          className={`rounded-lg border px-3 py-2 cursor-pointer transition-colors ${
                            f.is_settled
                              ? "border-border/40 bg-muted/30"
                              : "border-amber-500/30 bg-amber-500/5 hover:bg-amber-500/10"
                          }`}
                        >
                          <div className="flex items-center justify-between gap-2 text-sm">
                            <span className="truncate font-bold">{f.home_team?.name}</span>
                            <span className="font-display font-bold tabular-nums text-xs shrink-0">
                              {f.is_settled ? f.goals_home : "–"}
                            </span>
                          </div>
                          <div className="flex items-center justify-between gap-2 text-sm">
                            <span className="truncate text-muted-foreground">{f.away_team?.name}</span>
                            <span className="font-display font-bold tabular-nums text-xs text-muted-foreground shrink-0">
                              {f.is_settled ? f.goals_away : "–"}
                            </span>
                          </div>
                          <div className="text-[10px] text-muted-foreground mt-1">
                            {f.date?.slice(0, 10)} · {f.status}
                          </div>
                        </div>
                      ))}
                    </div>
                  ))}
                </div>
              </div>
            )}
            </>
          )}
        </>
      )}
      </div>
    </>
  );
};

export default TournamentHubPage;
