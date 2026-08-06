import { useEffect, useState } from "react";
import axios from "axios";
import { useNavigate } from "react-router-dom";
import { API } from "../App";
import { useAuth } from "../context/AuthContext";
import TopNav from "../components/TopNav";
import FollowTeamButton from "../components/FollowTeamButton";
import { Star, Calendar, Activity, Trophy } from "lucide-react";

/**
 * Iter 102 — "My Teams" page.
 *
 * Lists all teams the user has starred + their next 7 days of fixtures
 * (live, upcoming, recent settled). One-stop calendar view.
 */
const formatKickoff = (iso) => {
  if (!iso) return "TBD";
  try {
    const d = new Date(iso);
    return d.toLocaleString("en-GB", {
      weekday: "short", day: "2-digit", month: "short",
      hour: "2-digit", minute: "2-digit",
    });
  } catch {
    return iso?.slice(0, 16) || "TBD";
  }
};

const FixtureRow = ({ f, onClick, kind }) => {
  const isSettled = kind === "settled";
  const isLive = kind === "live";
  return (
    <li
      onClick={() => f?.fixture_id && onClick(f.fixture_id)}
      className={`px-3 py-2 rounded-lg border cursor-pointer transition-colors ${
        isLive
          ? "border-rose-500/40 bg-rose-500/5 hover:bg-rose-500/10"
          : "border-border/30 bg-background/40 hover:border-amber-500/40"
      }`}
      data-testid={`my-teams-fixture-${f.fixture_id}`}
    >
      <div className="flex items-center justify-between gap-3">
        <div className="text-sm font-bold leading-tight truncate">
          {f.home_team?.name} <span className="text-muted-foreground">vs</span> {f.away_team?.name}
        </div>
        {isSettled ? (
          <div className="text-sm font-display font-bold tabular-nums shrink-0">
            {f.goals_home}–{f.goals_away}
          </div>
        ) : isLive ? (
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[10px] font-bold uppercase tracking-wider bg-rose-500/20 text-rose-600 border border-rose-500/40 shrink-0">
            <span className="w-1.5 h-1.5 rounded-full bg-rose-500 animate-pulse" /> {f.status}
          </span>
        ) : (
          <span className="text-[10px] font-bold tracking-wider text-muted-foreground uppercase shrink-0">
            {formatKickoff(f.date)}
          </span>
        )}
      </div>
      <div className="text-[11px] text-muted-foreground mt-0.5">
        {f.league?.name} · {f.league?.country}
      </div>
    </li>
  );
};

const MyTeamsPage = () => {
  const navigate = useNavigate();
  const { token } = useAuth();
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    if (!token) {
      setLoading(false);
      return;
    }
    setLoading(true);
    axios
      .get(`${API}/me/teams-fixtures?days=7`, {
        headers: { Authorization: `Bearer ${token}` },
        timeout: 30000,
      })
      .then((r) => setData(r.data))
      .catch(() => setData(null))
      .finally(() => setLoading(false));
  }, [token]);

  return (
    <>
      <TopNav />
      <div className="container mx-auto max-w-6xl px-4 sm:px-6 lg:px-8 py-8">
        <div className="mb-8">
          <span className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[10px] font-bold tracking-[0.12em] uppercase bg-amber-500/15 text-amber-600 border border-amber-500/30 mb-3">
            <Star className="w-3 h-3" /> Iter 102 · My Teams
          </span>
          <h1 className="font-display text-4xl sm:text-5xl lg:text-6xl font-semibold tracking-tight leading-[1.05] mb-3">
            My <span className="text-amber-500">Teams</span>
          </h1>
          <p className="text-sm text-muted-foreground max-w-xl">
            Every team you've starred, plus their next 7 days of fixtures.
            Tap any fixture to dive into the model's pre-match breakdown.
          </p>
        </div>

        {loading ? (
          <div className="space-y-4">
            {[1, 2, 3].map((i) => (
              <div key={i} className="h-40 rounded-xl bg-muted/40 animate-pulse" />
            ))}
          </div>
        ) : !data || !data.teams?.length ? (
          <div className="rounded-2xl border border-border/40 bg-card p-8 text-center" data-testid="my-teams-empty">
            <Star className="w-10 h-10 text-muted-foreground mx-auto mb-3" />
            <h3 className="font-display text-xl font-semibold mb-2">No teams starred yet</h3>
            <p className="text-sm text-muted-foreground max-w-md mx-auto mb-4">
              Tap the ⭐ next to any team name on the homepage, Now Playing
              cards, or match details page. They'll show up here with their
              fixture calendar and live alerts.
            </p>
            <button
              onClick={() => navigate("/")}
              className="inline-flex items-center gap-2 px-4 py-2 rounded-full bg-foreground text-background text-sm font-bold tracking-[0.04em] uppercase"
            >
              Go to homepage
            </button>
          </div>
        ) : (
          <div className="grid lg:grid-cols-2 gap-6" data-testid="my-teams-grid">
            {data.teams.map((t) => (
              <div
                key={t.team_id}
                className="rounded-2xl border border-border/40 bg-card p-5"
                data-testid={`my-teams-team-${t.team_id}`}
              >
                <div className="flex items-center justify-between gap-3 mb-4">
                  <h3 className="font-display text-xl font-semibold tracking-tight inline-flex items-center gap-2">
                    {t.team_name}
                    <FollowTeamButton teamId={t.team_id} teamName={t.team_name} size="md" />
                  </h3>
                  <span className="text-[10px] font-bold tracking-[0.12em] uppercase text-muted-foreground">
                    {t.fixtures_total} fixture{t.fixtures_total === 1 ? "" : "s"}
                  </span>
                </div>

                {t.live.length > 0 && (
                  <div className="mb-4">
                    <h4 className="text-[11px] font-bold tracking-[0.1em] uppercase text-rose-500 mb-2 inline-flex items-center gap-1.5">
                      <Activity className="w-3 h-3" /> Live now
                    </h4>
                    <ul className="space-y-2">
                      {t.live.map((f) => (
                        <FixtureRow key={f.fixture_id} f={f} kind="live" onClick={(id) => navigate(`/match/${id}`)} />
                      ))}
                    </ul>
                  </div>
                )}

                {t.upcoming.length > 0 && (
                  <div className="mb-4">
                    <h4 className="text-[11px] font-bold tracking-[0.1em] uppercase text-amber-600 mb-2 inline-flex items-center gap-1.5">
                      <Calendar className="w-3 h-3" /> Next 7 days
                    </h4>
                    <ul className="space-y-2">
                      {t.upcoming.slice(0, 5).map((f) => (
                        <FixtureRow key={f.fixture_id} f={f} kind="upcoming" onClick={(id) => navigate(`/match/${id}`)} />
                      ))}
                    </ul>
                  </div>
                )}

                {t.recent_settled.length > 0 && (
                  <div>
                    <h4 className="text-[11px] font-bold tracking-[0.1em] uppercase text-muted-foreground mb-2 inline-flex items-center gap-1.5">
                      <Trophy className="w-3 h-3" /> Last results
                    </h4>
                    <ul className="space-y-2">
                      {t.recent_settled.slice(0, 3).map((f) => (
                        <FixtureRow key={f.fixture_id} f={f} kind="settled" onClick={(id) => navigate(`/match/${id}`)} />
                      ))}
                    </ul>
                  </div>
                )}

                {t.fixtures_total === 0 && (
                  <p className="text-sm text-muted-foreground italic">
                    No fixtures in the next 7 days.
                  </p>
                )}
              </div>
            ))}
          </div>
        )}
      </div>
    </>
  );
};

export default MyTeamsPage;
