/**
 * Iter 145bo — FIFA World Cup 2026 dedicated page.
 *
 * Layout:
 *   1. Hero with trophy + predicted champion banner
 *   2. Stage tabs: Group / R16 / Quarter-Finals (q8) / Semi-Finals (q4) / Final (q2) / Champion
 *   3. Each stage tab renders match cards with Classic + Quantum picks
 *      side-by-side and a HIT / MISS / VOID chip once settled.
 *   4. Click any card → opens the deep-dive MatchAnalysisModal (same
 *      analysis surface as Today's picks).
 *   5. "Show markets" drawer reveals the full top-6 markets per engine.
 *
 * Backend:
 *   GET /api/world-cup/overview
 *   GET /api/world-cup/round/{stage}
 *   GET /api/world-cup/champion
 *   GET /api/predictions/{fid}/analysis
 */
import { useEffect, useState, useCallback } from "react";
import axios from "axios";
import { API } from "../App";
import {
  Trophy, Globe2, Award, CheckCircle2, XCircle, MinusCircle,
  Clock as ClockIcon, ChevronDown, ChevronUp, Loader2, Search,
} from "lucide-react";
import { toast } from "sonner";
import TopNav from "../components/TopNav";
import MatchAnalysisModal from "../components/MatchAnalysisModal";

const STAGE_LABELS = {
  group: "Group Stage",
  r32: "Round of 32",
  r16: "Round of 16",
  qf: "Quarter-Finals · q8",
  sf: "Semi-Finals · q4",
  final: "Final · q2",
  champion: "Predicted Champion",
};

const STAGE_ORDER = ["group", "r32", "r16", "qf", "sf", "final", "champion"];

const formatKickoff = (iso) => {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleString(undefined, {
      weekday: "short", month: "short", day: "numeric",
      hour: "2-digit", minute: "2-digit",
    });
  } catch {
    return iso;
  }
};

const HitChip = ({ outcome, engine }) => {
  if (!outcome) return null;
  const cfg = outcome === "hit" ? { Icon: CheckCircle2, cls: "text-emerald-300 border-emerald-500/40 bg-emerald-500/10" }
    : outcome === "miss" ? { Icon: XCircle, cls: "text-rose-300 border-rose-500/40 bg-rose-500/10" }
    : { Icon: MinusCircle, cls: "text-slate-300 border-slate-500/40 bg-slate-500/10" };
  const { Icon, cls } = cfg;
  return (
    <span
      className={`inline-flex items-center gap-1 text-[9px] font-bold uppercase tracking-[0.14em] px-1.5 py-0.5 rounded border ${cls}`}
      data-testid={`wc-pick-${engine}-${outcome}`}
    >
      <Icon className="w-2.5 h-2.5" />
      {outcome}
    </span>
  );
};

// Full top-markets drawer per engine — same shape Today's picks use.
const MarketsDrawer = ({ classic, quantum }) => {
  const renderList = (engine, picks, color) => {
    if (!picks || picks.length === 0) return (
      <div className="text-[10px] text-muted-foreground italic">No {engine} markets yet.</div>
    );
    return (
      <ul className="space-y-1" data-testid={`wc-markets-${engine}`}>
        {picks.map((m, i) => (
          <li key={`${engine}-${i}`} className="flex items-start justify-between gap-2 text-[11px]">
            <div className="flex-1 min-w-0">
              <div className="text-muted-foreground text-[9px] uppercase tracking-[0.12em]">
                {m.market_type}
              </div>
              <div className="font-semibold truncate">{m.prediction}</div>
            </div>
            <div className={`tabular-nums font-bold ${color}`}>
              {Math.round(m.confidence)}%
            </div>
          </li>
        ))}
      </ul>
    );
  };
  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-3 border-t border-border/40 mt-3">
      <div className="rounded-lg border border-amber-500/20 bg-amber-500/5 p-3">
        <div className="text-[9px] uppercase tracking-[0.18em] font-bold text-amber-300 mb-2">
          Classic top markets
        </div>
        {renderList("classic", classic?.top_predictions, "text-amber-200")}
      </div>
      <div className="rounded-lg border border-cyan-500/20 bg-cyan-500/5 p-3">
        <div className="text-[9px] uppercase tracking-[0.18em] font-bold text-cyan-300 mb-2">
          Quantum top markets
        </div>
        {renderList("quantum", quantum?.top_predictions, "text-cyan-200")}
      </div>
    </div>
  );
};

const MatchCard = ({ m, onAnalyze, analysisLoadingFid }) => {
  const [marketsOpen, setMarketsOpen] = useState(false);
  const home = m.home_team?.name || "TBD";
  const away = m.away_team?.name || "TBD";
  const isPlayed = ["FT", "AET", "PEN"].includes(m.status);
  const pickClassic = m.picks?.classic;
  const pickQuantum = m.picks?.quantum;
  const hasAnyPick = pickClassic || pickQuantum;
  const isLoadingAnalysis = analysisLoadingFid === m.fixture_id;

  return (
    <article
      className="rounded-xl border border-border bg-card/40 p-4 hover:bg-card/60 hover:border-amber-500/40 transition-colors"
      data-testid={`wc-match-${m.fixture_id}`}
    >
      <div className="flex items-center justify-between text-[10px] uppercase tracking-[0.18em] text-muted-foreground mb-2">
        <span>{m.round || "—"}</span>
        <span className="inline-flex items-center gap-1">
          <ClockIcon className="w-3 h-3" />
          {formatKickoff(m.kickoff)}
        </span>
      </div>
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2 flex-1 min-w-0">
          {m.home_team?.logo && <img src={m.home_team.logo} alt="" className="w-6 h-6" />}
          <span className="font-semibold truncate">{home}</span>
        </div>
        <div className="text-center min-w-[60px]">
          {isPlayed ? (
            <span className="font-display text-2xl font-bold tabular-nums">
              {m.goals_home}-{m.goals_away}
            </span>
          ) : (
            <span className="text-[10px] uppercase tracking-wider text-muted-foreground">vs</span>
          )}
        </div>
        <div className="flex items-center gap-2 flex-1 min-w-0 justify-end">
          <span className="font-semibold truncate">{away}</span>
          {m.away_team?.logo && <img src={m.away_team.logo} alt="" className="w-6 h-6" />}
        </div>
      </div>
      {hasAnyPick && (
        <div className="mt-3 pt-3 border-t border-border/40 space-y-1.5">
          {pickClassic && (
            <div className="flex items-center gap-2 text-[11px]" data-testid={`wc-match-${m.fixture_id}-classic`}>
              <span className="text-[9px] uppercase tracking-[0.16em] font-bold text-amber-300/90 w-16">Classic</span>
              <span className="font-semibold flex-1 truncate">{pickClassic.winner}</span>
              <span className="tabular-nums font-bold text-amber-200">{pickClassic.confidence}%</span>
              <HitChip outcome={m.hit?.classic} engine="classic" />
            </div>
          )}
          {pickQuantum && (
            <div className="flex items-center gap-2 text-[11px]" data-testid={`wc-match-${m.fixture_id}-quantum`}>
              <span className="text-[9px] uppercase tracking-[0.16em] font-bold text-cyan-300/90 w-16">Quantum</span>
              <span className="font-semibold flex-1 truncate">{pickQuantum.winner}</span>
              <span className="tabular-nums font-bold text-cyan-200">{pickQuantum.confidence}%</span>
              <HitChip outcome={m.hit?.quantum} engine="quantum" />
            </div>
          )}
        </div>
      )}
      {/* Iter 145bo — Action row: Show markets + Deep analysis */}
      <div className="flex items-center gap-2 mt-3 pt-3 border-t border-border/30">
        {hasAnyPick && (
          <button
            type="button"
            onClick={() => setMarketsOpen((v) => !v)}
            data-testid={`wc-match-${m.fixture_id}-toggle-markets`}
            className="flex-1 inline-flex items-center justify-center gap-1.5 text-[10px] uppercase tracking-[0.14em] font-bold text-muted-foreground hover:text-foreground transition-colors py-1.5 rounded-md hover:bg-card/60"
          >
            {marketsOpen ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
            {marketsOpen ? "Hide markets" : "Show markets"}
          </button>
        )}
        <button
          type="button"
          onClick={() => onAnalyze(m.fixture_id)}
          disabled={isLoadingAnalysis}
          data-testid={`wc-match-${m.fixture_id}-analyze`}
          className="flex-1 inline-flex items-center justify-center gap-1.5 text-[10px] uppercase tracking-[0.14em] font-bold text-amber-300 hover:text-amber-200 transition-colors py-1.5 rounded-md border border-amber-500/30 hover:bg-amber-500/10 disabled:opacity-60"
        >
          {isLoadingAnalysis ? <Loader2 className="w-3 h-3 animate-spin" /> : <Search className="w-3 h-3" />}
          Deep analysis
        </button>
      </div>
      {marketsOpen && hasAnyPick && (
        <MarketsDrawer classic={pickClassic} quantum={pickQuantum} />
      )}
    </article>
  );
};

const ChampionView = ({ overview }) => {
  const proj = overview?.champion_projection;
  if (!proj || !proj.champion) {
    return (
      <div className="rounded-2xl border border-dashed border-border/60 bg-card/30 p-8 text-center">
        <Trophy className="w-10 h-10 mx-auto text-muted-foreground/40 mb-3" />
        <p className="text-sm text-muted-foreground">
          Champion projection unavailable yet — knockouts haven't been scheduled by FIFA.
        </p>
      </div>
    );
  }
  return (
    <div className="rounded-2xl border border-amber-500/30 bg-gradient-to-b from-amber-500/10 via-amber-500/5 to-transparent p-8">
      <div className="text-center" data-testid="wc-champion-card">
        <Trophy className="w-12 h-12 mx-auto text-amber-300 mb-3" />
        <div className="text-[11px] uppercase tracking-[0.22em] text-amber-300/80 mb-2">
          Predicted Champion
        </div>
        <div className="font-display text-4xl sm:text-5xl font-extrabold text-amber-200 mb-2">
          {proj.champion}
        </div>
        <div className="inline-flex items-center gap-3 text-xs">
          <span className="text-muted-foreground">Compound confidence:</span>
          <span className="font-bold tabular-nums text-amber-300">
            {proj.champion_confidence}%
          </span>
          <span className="text-muted-foreground">
            · {proj.matches_to_win} matches to win
          </span>
        </div>
      </div>
      {proj.path?.length > 0 && (
        <div className="mt-6 grid grid-cols-1 sm:grid-cols-2 md:grid-cols-4 gap-2">
          {["r32", "r16", "qf", "sf", "final"].map((st) => {
            const stageMatches = proj.path.filter((p) => p.stage === st);
            if (!stageMatches.length) return null;
            return (
              <div key={st} className="rounded-lg border border-border/40 bg-background/30 p-3">
                <div className="text-[10px] uppercase tracking-[0.16em] font-bold text-muted-foreground mb-2">
                  {STAGE_LABELS[st]}
                </div>
                <ul className="space-y-1.5 text-[11px]">
                  {stageMatches.slice(0, 8).map((m) => (
                    <li key={m.fixture_id} className="flex items-center justify-between gap-2">
                      <span className={`truncate ${m.settled ? "text-emerald-300" : ""}`}>
                        {m.winner}
                      </span>
                      <span className="tabular-nums text-muted-foreground shrink-0">
                        {m.confidence}%
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};

export default function WorldCupPage() {
  const [overview, setOverview] = useState(null);
  const [stage, setStage] = useState("group");
  const [stageData, setStageData] = useState(null);
  const [loading, setLoading] = useState(true);

  // Iter 145bo — click-to-analyze: opens the platform's MatchAnalysisModal
  // for a World Cup fixture, mirroring the Halftime + Today's picks flow.
  const [analysisOpen, setAnalysisOpen] = useState(false);
  const [analysisData, setAnalysisData] = useState(null);
  const [analysisLoadingFid, setAnalysisLoadingFid] = useState(null);

  const openAnalysis = useCallback(async (fixtureId) => {
    if (!fixtureId) return;
    setAnalysisLoadingFid(fixtureId);
    try {
      const { data } = await axios.get(
        `${API}/predictions/${fixtureId}/analysis`,
        { timeout: 30000 }
      );
      setAnalysisData(data);
      setAnalysisOpen(true);
    } catch (e) {
      const status = e?.response?.status;
      if (status === 404) {
        toast.error("Analysis not yet available — predictions are still being compiled for this fixture.");
      } else {
        toast.error("Failed to load match analysis");
      }
    } finally {
      setAnalysisLoadingFid(null);
    }
  }, []);

  useEffect(() => {
    (async () => {
      try {
        const r = await axios.get(`${API}/world-cup/overview`);
        setOverview(r.data);
      } catch {}
      setLoading(false);
    })();
  }, []);

  useEffect(() => {
    if (stage === "champion") return;
    let cancelled = false;
    (async () => {
      setStageData(null);
      try {
        const r = await axios.get(`${API}/world-cup/round/${stage}`);
        if (!cancelled) setStageData(r.data);
      } catch {}
    })();
    return () => { cancelled = true; };
  }, [stage]);

  // Iter 145bo — if lazy backfill is still in flight, auto-refresh the
  // stage every 30s so users see the new Classic picks land in real time
  // without manually reloading.
  useEffect(() => {
    if (stage === "champion" || !stageData) return;
    const pendingClassic = stageData.lazy_pending?.classic || 0;
    const pendingQuantum = stageData.lazy_pending?.quantum || 0;
    if (pendingClassic === 0 && pendingQuantum === 0) return;
    const t = setTimeout(async () => {
      try {
        const r = await axios.get(`${API}/world-cup/round/${stage}`);
        setStageData(r.data);
      } catch {}
    }, 30000);
    return () => clearTimeout(t);
  }, [stage, stageData]);

  const pending = stageData?.lazy_pending;

  return (
    <div className="min-h-screen bg-background" data-testid="world-cup-page">
      <TopNav />
      <main className="container mx-auto px-3 sm:px-6 py-6 sm:py-10 space-y-6 max-w-6xl">
        <header className="space-y-3">
          <div className="inline-flex items-center gap-2 text-[11px] uppercase tracking-[0.2em] text-amber-300/80">
            <Globe2 className="w-3.5 h-3.5" />
            FIFA World Cup 2026
          </div>
          <h1 className="font-display text-4xl sm:text-5xl lg:text-6xl font-bold tracking-[-0.03em]">
            World Cup — full bracket, every pick.
          </h1>
          <p className="text-sm text-muted-foreground max-w-2xl">
            Group stage and every knockout round predicted by both engines side-by-side.
            Tap any match for full deep-dive analysis. History is kept forever with
            HIT / MISS / VOID outcomes per pick.
            {overview?.total_fixtures
              ? ` Currently tracking ${overview.total_fixtures} fixtures.`
              : ""}
          </p>
        </header>

        {/* Stage tabs */}
        <nav
          className="flex flex-wrap gap-1 border-b border-border pb-1"
          data-testid="wc-stage-tabs"
        >
          {STAGE_ORDER.map((s) => {
            const count = s === "champion"
              ? null
              : overview?.by_stage?.[s]?.count ?? 0;
            const settled = s === "champion"
              ? null
              : overview?.by_stage?.[s]?.settled ?? 0;
            return (
              <button
                key={s}
                type="button"
                onClick={() => setStage(s)}
                data-testid={`wc-tab-${s}`}
                className={`px-3 py-1.5 text-xs font-bold uppercase tracking-[0.12em] rounded-t-lg transition-colors ${
                  stage === s
                    ? "bg-foreground text-background"
                    : "text-muted-foreground hover:text-foreground"
                }`}
              >
                {STAGE_LABELS[s]}
                {count != null && (
                  <span className="ml-1.5 text-[9px] font-mono opacity-70">
                    {settled}/{count}
                  </span>
                )}
              </button>
            );
          })}
        </nav>

        {/* Lazy generation hint */}
        {pending && (pending.classic > 0 || pending.quantum > 0) && (
          <div
            className="rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-[11px] flex items-center gap-2 text-amber-200/90"
            data-testid="wc-lazy-pending"
          >
            <Loader2 className="w-3.5 h-3.5 animate-spin" />
            <span>
              Compiling fresh picks in the background — {pending.classic} Classic + {pending.quantum} Quantum predictions still being calculated.
              They'll appear within ~2 minutes; this page auto-refreshes.
            </span>
          </div>
        )}

        {/* Content */}
        {stage === "champion" ? (
          <ChampionView overview={overview} />
        ) : loading || !stageData ? (
          <div className="text-center py-12 text-muted-foreground text-sm">
            <Award className="w-8 h-8 mx-auto mb-2 opacity-50" />
            Loading {STAGE_LABELS[stage].toLowerCase()}…
          </div>
        ) : stageData.items?.length === 0 ? (
          <div className="rounded-xl border border-dashed border-border/60 bg-card/20 p-10 text-center">
            <p className="text-sm text-muted-foreground">
              No fixtures yet for {STAGE_LABELS[stage]}.
              {(stage === "r32" || stage === "r16" || stage === "qf" || stage === "sf" || stage === "final") &&
                " Knockouts get scheduled by FIFA after the group stage concludes."}
            </p>
          </div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3" data-testid={`wc-stage-${stage}-grid`}>
            {stageData.items.map((m) => (
              <MatchCard
                key={m.fixture_id}
                m={m}
                onAnalyze={openAnalysis}
                analysisLoadingFid={analysisLoadingFid}
              />
            ))}
          </div>
        )}
      </main>
      {analysisOpen && analysisData && (
        <MatchAnalysisModal
          analysis={analysisData}
          onClose={() => { setAnalysisOpen(false); setAnalysisData(null); }}
        />
      )}
    </div>
  );
}
