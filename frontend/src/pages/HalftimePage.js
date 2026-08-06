import { useEffect, useState } from "react";
import axios from "axios";
import { API } from "../App";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Clock, TrendingUp, CalendarRange, Layers } from "lucide-react";
import { toast } from "sonner";
import { countryToFlag } from "../lib/countryFlag";
import TopNav from "../components/TopNav";
import TVBadge from "../components/TVBadge";
import HalftimeBetslipPanel from "../components/HalftimeBetslipPanel";
import DailyDoubleSlipPanel from "../components/DailyDoubleSlipPanel";
import WeekBestPanel from "../components/WeekBestPanel";

const getConfidenceColor = (c) =>
  c >= 75 ? "text-success" : c >= 60 ? "text-warning" : "text-destructive";

const getRiskTone = (risk) =>
  risk === "Low"
    ? "bg-success/10 text-success border-success/30"
    : risk === "High"
    ? "bg-destructive/10 text-destructive border-destructive/30"
    : "bg-warning/10 text-warning border-warning/30";

const HTMarketCard = ({ title, pred, delay = 0 }) => {
  if (!pred) return null;
  return (
    <div
      className="nd-card nd-card-hover p-5 nd-fade-up"
      style={{ animationDelay: `${delay}s` }}
      data-testid={`ht-${title.toLowerCase().replace(/[^a-z]/g, "-")}-card`}
    >
      <div className="flex items-center justify-between mb-4">
        <span className="eyebrow">{title}</span>
        <span className={`text-[10px] font-bold uppercase tracking-[0.06em] px-2 py-0.5 rounded-md border ${getRiskTone(pred.risk_level)}`}>
          {pred.risk_level}
        </span>
      </div>
      <div className="flex items-baseline justify-between mb-3 gap-3">
        <span className="font-display text-xl sm:text-2xl font-bold truncate">{pred.prediction}</span>
        <span className={`font-display text-3xl font-bold font-tabular ${getConfidenceColor(pred.confidence)}`}>
          {pred.confidence}%
        </span>
      </div>
      <div className="confidence-track mb-3">
        <div className="confidence-fill" style={{ width: `${pred.confidence}%` }} />
      </div>
      <p className="text-xs text-muted-foreground leading-relaxed">{pred.rationale}</p>
    </div>
  );
};

const HalftimePage = () => {
  const [matches, setMatches] = useState([]);
  const [selectedMatch, setSelectedMatch] = useState(null);
  const [htPredictions, setHtPredictions] = useState(null);
  const [loading, setLoading] = useState(true);
  // Iter 145bs — "Focus mode" tab toggle: Daily slate vs Week's Best.
  const [view, setView] = useState("daily");

  useEffect(() => { fetchMatches(); }, []);

  const fetchMatches = async () => {
    try {
      const response = await axios.get(`${API}/matches/today`);
      setMatches(response.data);
      if (response.data.length > 0) loadHalftimePredictions(response.data[0].id);
      setLoading(false);
    } catch (error) {
      toast.error("Failed to load matches");
      setLoading(false);
    }
  };

  const loadHalftimePredictions = async (matchId) => {
    try {
      const response = await axios.get(`${API}/halftime/${matchId}`);
      setSelectedMatch(response.data.match);
      setHtPredictions(response.data.halftime_predictions);
    } catch (error) {
      toast.error("Failed to load halftime predictions");
    }
  };

  if (loading) {
    return (
      <div className="min-h-screen bg-background flex items-center justify-center">
        <div className="animate-spin rounded-full h-10 w-10 border-b-2 border-foreground" />
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-background text-foreground">
      <TopNav />

      <header className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 pt-10 pb-6 nd-fade-up">
        <span className="eyebrow flex items-center gap-2">
          <Clock className="w-3.5 h-3.5" /> First-half markets
        </span>
        <h1 className="font-display text-4xl sm:text-5xl lg:text-6xl font-bold tracking-[-0.03em] mt-2 max-w-3xl">
          Halftime Predictions.
        </h1>
        <p className="text-muted-foreground mt-3 max-w-2xl">
          HT Result, HT Over/Under 0.5 and HT BTTS — tuned for first-half trends, early-game patterns and team tendencies.
        </p>
      </header>

      <main className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 pb-24">
        {/* Iter 145bs — View toggle: Daily slate vs Week's Best focus mode */}
        <div
          className="flex items-center gap-1 mb-6 border border-border rounded-full p-1 bg-card/50 w-fit"
          role="tablist"
          aria-label="Halftime slate view"
          data-testid="halftime-view-toggle"
        >
          <button
            type="button"
            role="tab"
            aria-selected={view === "daily"}
            onClick={() => setView("daily")}
            data-testid="halftime-view-daily"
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
            data-testid="halftime-view-week-best"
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
          /* Focus mode — show ONLY the Week's Best panel for a clean,
             distraction-free top-of-week view. */
          <WeekBestPanel />
        ) : (
          <>
            {/* Iter 145x — Premium HT betslip slate at the top of the page. */}
            <HalftimeBetslipPanel />
            <DailyDoubleSlipPanel />

            {/* Match selector */}
            <div className="mb-8">
              <span className="eyebrow mb-3 block">Select a match</span>
              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
                {matches.slice(0, 9).map((match) => {
                  const active = selectedMatch?.id === match.id;
                  return (
                    <button
                      key={match.id}
                      onClick={() => loadHalftimePredictions(match.id)}
                      className={`p-4 rounded-xl border transition-colors text-left ${
                        active
                          ? "border-foreground bg-foreground text-background"
                          : "border-border bg-card hover:border-foreground/40"
                      }`}
                  data-testid={`match-select-${match.id}`}
                >
                  <div className="flex items-center justify-between gap-2 text-sm">
                    <div className="flex items-center gap-2 min-w-0">
                      <img src={match.home_team.logo} alt="" className="w-6 h-6 shrink-0" />
                      <span className="font-semibold truncate">{match.home_team.name}</span>
                    </div>
                    <span className={active ? "text-background/70" : "text-muted-foreground"}>vs</span>
                    <div className="flex items-center gap-2 min-w-0">
                      <span className="font-semibold truncate">{match.away_team.name}</span>
                      <img src={match.away_team.logo} alt="" className="w-6 h-6 shrink-0" />
                    </div>
                  </div>
                </button>
              );
            })}
          </div>
        </div>

        {selectedMatch && htPredictions && (
          <div className="space-y-6">
            {/* Match panel */}
            <Card className="border-border bg-card nd-fade-up">
              <CardContent className="p-6 sm:p-8">
                <div className="flex items-center justify-center gap-8 sm:gap-12 mb-4">
                  <div className="text-center">
                    <img src={selectedMatch.home_team?.logo} alt="" className="w-16 h-16 object-contain mx-auto mb-2" />
                    <p className="font-display font-semibold">{selectedMatch.home_team?.name}</p>
                  </div>
                  <div className="font-display text-2xl font-bold text-muted-foreground">VS</div>
                  <div className="text-center">
                    <img src={selectedMatch.away_team?.logo} alt="" className="w-16 h-16 object-contain mx-auto mb-2" />
                    <p className="font-display font-semibold">{selectedMatch.away_team?.name}</p>
                  </div>
                </div>
                <div className="text-center">
                  <Badge variant="outline" className="border-border text-muted-foreground bg-transparent">
                    <span className="mr-1" aria-hidden>{countryToFlag(selectedMatch.league?.country)}</span>
                    {selectedMatch.league?.name}
                  </Badge>
                  <div className="mt-3 flex justify-center">
                    <TVBadge matchId={selectedMatch.fixture_id || selectedMatch.id} />
                  </div>
                </div>
              </CardContent>
            </Card>

            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
              <HTMarketCard title="HT Result" pred={htPredictions.ht_result} delay={0} />
              <HTMarketCard title="HT Over/Under" pred={htPredictions.ht_over_under} delay={0.05} />
              <HTMarketCard title="HT BTTS" pred={htPredictions.ht_btts} delay={0.1} />
            </div>

            <div className="flex items-start gap-3 rounded-xl border border-border bg-subtle p-4">
              <TrendingUp className="w-4 h-4 text-muted-foreground mt-0.5" />
              <p className="text-xs text-muted-foreground">
                Halftime predictions use first-half xG rates, opening-minute trends and each side's H1 scoring tempo
                — surface only when confidence passes our safety thresholds.
              </p>
            </div>
          </div>
        )}
          </>
        )}
      </main>
    </div>
  );
};

export default HalftimePage;
