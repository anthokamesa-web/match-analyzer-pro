/**
 * Predict page toolbar — 2026-12-16 redesign.
 *
 * Follows /app/design_guidelines.md.  TWO clear zones:
 *   • FILTERS   — league scope + day + tier.  Flat segmented controls
 *                and a plain Select, so filters never read like actions.
 *   • ACTIONS   — Regenerate (primary yellow), Compile tiers and Export
 *                (outlines on desktop; collapsed into "More" below 640px).
 *
 * Features, props, handlers, API calls, data-testids and bet placement
 * code are all unchanged — this is a pure visual + layout refactor.
 */
import { Button } from "../ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
  DropdownMenuLabel,
  DropdownMenuSeparator,
} from "../ui/dropdown-menu";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "../ui/select";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "../ui/alert-dialog";
import {
  RefreshCw,
  Gem,
  Download,
  FileText,
  FileSpreadsheet,
  FileJson,
  Trophy,
  ChevronDown,
  MoreHorizontal,
} from "lucide-react";

export const ELITE_LEAGUES = [
  { slug: "champions-league",  name: "Champions League",  country: "Europe"   },
  { slug: "europa-league",     name: "Europa League",     country: "Europe"   },
  { slug: "conference-league", name: "Conference League", country: "Europe"   },
  { slug: "nations-league",    name: "Nations League",    country: "Europe"   },
  { slug: "premier-league",    name: "Premier League",    country: "England"  },
  { slug: "la-liga",           name: "La Liga",           country: "Spain"    },
  { slug: "serie-a",           name: "Serie A",           country: "Italy"    },
  { slug: "bundesliga",        name: "Bundesliga",        country: "Germany"  },
  { slug: "ligue-1",           name: "Ligue 1",           country: "France"   },
  { slug: "liga-portugal",     name: "Liga Portugal",     country: "Portugal" },
];

export const TIERS = [
  { id: "all",      name: "All",      description: "Top 25 mixed picks" },
  { id: "diamond",  name: "Diamond",  description: "Top 10 highest confidence" },
  { id: "platinum", name: "Platinum", description: "Top 15 premium picks" },
  { id: "gold",     name: "Gold",     description: "Top 20 strong picks" },
  { id: "silver",   name: "Silver",   description: "Top 25 balanced picks" },
  { id: "bronze",   name: "Bronze",   description: "Top 30 with riskier opportunities" },
];

/**
 * Flat segmented control — rounded-md, h-9, text only.
 * No icons, no colour badges; active tab inverts to foreground/background.
 */
const Segmented = ({ options, value, onChange, testidPrefix, ariaLabel }) => (
  <div
    role="tablist"
    aria-label={ariaLabel}
    data-testid={`${testidPrefix}-segmented`}
    className="inline-flex items-stretch rounded-md border border-border bg-card overflow-hidden"
  >
    {options.map((o, i) => {
      const active = value === o.id;
      return (
        <button
          key={o.id}
          role="tab"
          aria-selected={active}
          onClick={() => onChange(o.id)}
          data-testid={`${testidPrefix}-${o.id}-btn`}
          className={[
            "h-9 px-3 sm:px-4 text-xs sm:text-sm font-medium transition-colors whitespace-nowrap inline-flex items-center gap-1.5",
            i > 0 ? "border-l border-border" : "",
            active
              ? "bg-foreground text-background"
              : "text-muted-foreground hover:text-foreground hover:bg-muted/50",
          ].join(" ")}
        >
          {/* Mobile label falls back to a shorter version when provided. */}
          <span className="sm:hidden">{o.labelShort || o.label}</span>
          <span className="hidden sm:inline">{o.label}</span>
          {o.liveDot && (
            <span
              aria-label="Live"
              title="Live"
              className="inline-block h-1.5 w-1.5 rounded-full bg-success"
              data-testid={`${testidPrefix}-${o.id}-live-dot`}
            />
          )}
        </button>
      );
    })}
  </div>
);

export const HeroActionBar = ({
  viewMode,
  setViewMode,
  bigLeaguesStatus,
  bigLeaguesMeta,
  selectedDay,
  setSelectedDay,
  selectedTier,
  setSelectedTier,
  selectedEliteLeague,
  setSelectedEliteLeague,
  refreshing,
  loading,
  compiling,
  onRefresh,
  onCompile,
  onExport,
}) => {
  const activeElite = ELITE_LEAGUES.find((l) => l.slug === selectedEliteLeague);
  const bigLive = bigLeaguesStatus?.status === "active";
  const showAllControls = viewMode === "all";

  return (
    <div className="space-y-4 mb-8" data-testid="hero-action-bar">
      {/* ── FILTERS zone ───────────────────────────────────────── */}
      <div
        className="rounded-xl border border-border bg-card/40 p-3 sm:p-4"
        data-testid="hero-filters-zone"
      >
        <div className="flex flex-col gap-3">
          {/* Scope — All / Big / Elite (row 1 on mobile) */}
          <div className="flex flex-col gap-1.5">
            <label
              htmlFor="scope-segmented"
              className="text-xs text-muted-foreground"
            >
              League scope
            </label>
            <Segmented
              testidPrefix="scope"
              ariaLabel="League scope"
              value={viewMode}
              onChange={setViewMode}
              options={[
                { id: "all",         label: "All leagues" },
                {
                  id: "big-leagues",
                  label: "Big Leagues Premium",
                  labelShort: "Big leagues",
                  liveDot: bigLive,
                },
                { id: "elite-week",  label: "Elite week" },
              ]}
            />
          </div>

          {/* Day + Tier (row 2 on mobile — side by side) */}
          {showAllControls && (
            <div className="grid grid-cols-2 gap-3">
              <div className="flex flex-col gap-1.5 min-w-0">
                <label className="text-xs text-muted-foreground">Day</label>
                <Segmented
                  testidPrefix="day"
                  ariaLabel="Day"
                  value={selectedDay}
                  onChange={setSelectedDay}
                  options={[
                    { id: "today",    label: "Today" },
                    { id: "tomorrow", label: "Tomorrow" },
                  ]}
                />
              </div>
              <div
                className="flex flex-col gap-1.5 min-w-0"
                data-testid="tier-selector"
              >
                <label className="text-xs text-muted-foreground">Tier</label>
                <Select value={selectedTier} onValueChange={setSelectedTier}>
                  <SelectTrigger
                    data-testid="tier-select-trigger"
                    className="h-9 rounded-md border-border bg-card hover:bg-muted text-sm font-medium w-full min-w-0"
                  >
                    <SelectValue>
                      {(() => {
                        const t = TIERS.find((x) => x.id === selectedTier) || TIERS[0];
                        return (
                          <span className="truncate text-left block">
                            {t.name}
                            <span className="hidden sm:inline text-muted-foreground font-normal">
                              , {t.description.toLowerCase()}
                            </span>
                          </span>
                        );
                      })()}
                    </SelectValue>
                  </SelectTrigger>
                  <SelectContent className="rounded-xl max-w-[min(90vw,360px)]">
                    {TIERS.map((t) => (
                      <SelectItem
                        key={t.id}
                        value={t.id}
                        data-testid={`tier-${t.id}-btn`}
                      >
                        <div className="flex flex-col py-0.5">
                          <span className="font-semibold">{t.name}</span>
                          <span className="text-xs text-muted-foreground">
                            {t.description}
                          </span>
                        </div>
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            </div>
          )}

          {/* Elite league picker */}
          {viewMode === "elite-week" && (
            <div className="flex flex-col gap-1.5">
              <label className="text-xs text-muted-foreground">Competition</label>
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    variant="outline"
                    data-testid="elite-league-dropdown-trigger"
                    className="h-9 rounded-md px-3 border-border bg-card hover:bg-muted text-foreground text-sm font-medium justify-between w-full sm:w-auto sm:min-w-[220px]"
                  >
                    <span className="truncate">
                      {activeElite ? activeElite.name : "Pick a competition"}
                    </span>
                    <ChevronDown className="w-4 h-4 ml-2 opacity-70 shrink-0" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start" className="rounded-xl min-w-[240px]">
                  <DropdownMenuLabel className="text-xs font-medium text-muted-foreground">
                    Elite leagues, 7-day window
                  </DropdownMenuLabel>
                  <DropdownMenuSeparator />
                  {ELITE_LEAGUES.map((lg) => (
                    <DropdownMenuItem
                      key={lg.slug}
                      onClick={() => setSelectedEliteLeague(lg.slug)}
                      data-testid={`elite-league-option-${lg.slug}`}
                      className={selectedEliteLeague === lg.slug ? "bg-muted font-semibold" : ""}
                    >
                      {lg.name}
                      <span className="ml-auto text-[10px] text-muted-foreground">
                        {lg.country}
                      </span>
                    </DropdownMenuItem>
                  ))}
                </DropdownMenuContent>
              </DropdownMenu>
            </div>
          )}
        </div>
      </div>

      {/* ── ACTIONS zone ──────────────────────────────────────── */}
      {showAllControls && (
        <div
          className="flex items-center gap-2"
          data-testid="hero-actions-zone"
        >
          {/* Regenerate — the only primary yellow button */}
          <AlertDialog>
            <AlertDialogTrigger asChild>
              <Button
                disabled={refreshing || loading}
                className="h-9 rounded-md px-4 bg-primary text-primary-foreground hover:bg-primary/90 font-semibold flex-1 sm:flex-none"
                data-testid="regenerate-predictions-btn"
              >
                {refreshing ? (
                  <>
                    <RefreshCw className="w-4 h-4 mr-1.5 animate-spin" />
                    Regenerating
                  </>
                ) : (
                  <>Regenerate</>
                )}
              </Button>
            </AlertDialogTrigger>
            <AlertDialogContent className="rounded-2xl">
              <AlertDialogHeader>
                <AlertDialogTitle className="font-display">
                  Regenerate the entire prediction list?
                </AlertDialogTitle>
                <AlertDialogDescription className="text-sm leading-relaxed">
                  This wipes the prediction cache for{" "}
                  <span className="font-semibold text-foreground">
                    {selectedDay === "today" ? "today" : "tomorrow"}
                  </span>{" "}
                  and recomputes every match from scratch.
                  <br /><br />
                  Takes <span className="font-semibold text-foreground">15 to 90 seconds</span>{" "}
                  depending on fixture count. Continue?
                </AlertDialogDescription>
              </AlertDialogHeader>
              <AlertDialogFooter>
                <AlertDialogCancel data-testid="regenerate-cancel-btn">Cancel</AlertDialogCancel>
                <AlertDialogAction
                  onClick={onRefresh}
                  className="bg-primary text-primary-foreground hover:bg-primary/90"
                  data-testid="regenerate-confirm-btn"
                >
                  Yes, regenerate all
                </AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>

          {/* Desktop ≥sm: Compile + Export as outline buttons */}
          <div className="hidden sm:flex items-center gap-2">
            <Button
              onClick={onCompile}
              disabled={compiling}
              variant="outline"
              className="h-9 rounded-md px-4 border-border bg-transparent hover:bg-muted text-foreground"
              data-testid="compile-tiers-btn"
            >
              <Gem className={`w-4 h-4 mr-1.5 ${compiling ? "animate-pulse" : ""}`} />
              {compiling ? "Compiling" : "Compile tiers"}
            </Button>

            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  variant="outline"
                  className="h-9 rounded-md px-4 border-border bg-transparent hover:bg-muted text-foreground"
                  data-testid="export-btn"
                >
                  <Download className="w-4 h-4 mr-1.5" />
                  Export
                  <ChevronDown className="w-3.5 h-3.5 ml-1.5 opacity-70" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent className="rounded-xl" align="end">
                <DropdownMenuItem onClick={() => onExport("csv")} data-testid="export-csv">
                  <FileText className="w-4 h-4 mr-2" /> CSV
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => onExport("xlsx")} data-testid="export-xlsx">
                  <FileSpreadsheet className="w-4 h-4 mr-2" /> Excel (.xlsx)
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => onExport("json")} data-testid="export-json">
                  <FileJson className="w-4 h-4 mr-2" /> JSON
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => onExport("pdf")} data-testid="export-pdf">
                  <FileText className="w-4 h-4 mr-2" /> PDF
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>

          {/* Mobile <sm: Compile + Export collapsed into one "More" menu */}
          <div className="sm:hidden">
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  variant="outline"
                  className="h-9 rounded-md px-3 border-border bg-transparent hover:bg-muted text-foreground"
                  data-testid="actions-more-btn"
                  aria-label="More actions"
                >
                  <MoreHorizontal className="w-4 h-4 mr-1" />
                  More
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" className="rounded-xl min-w-[200px]">
                <DropdownMenuItem
                  onClick={onCompile}
                  disabled={compiling}
                  data-testid="compile-tiers-btn-mobile"
                >
                  <Gem className={`w-4 h-4 mr-2 ${compiling ? "animate-pulse" : ""}`} />
                  {compiling ? "Compiling" : "Compile tiers"}
                </DropdownMenuItem>
                <DropdownMenuSeparator />
                <DropdownMenuLabel className="text-xs text-muted-foreground font-medium">
                  Export
                </DropdownMenuLabel>
                <DropdownMenuItem onClick={() => onExport("csv")} data-testid="export-csv-mobile">
                  <FileText className="w-4 h-4 mr-2" /> CSV
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => onExport("xlsx")} data-testid="export-xlsx-mobile">
                  <FileSpreadsheet className="w-4 h-4 mr-2" /> Excel (.xlsx)
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => onExport("json")} data-testid="export-json-mobile">
                  <FileJson className="w-4 h-4 mr-2" /> JSON
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => onExport("pdf")} data-testid="export-pdf-mobile">
                  <FileText className="w-4 h-4 mr-2" /> PDF
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        </div>
      )}

      {/* Big Leagues banner — unchanged content, consistent card shell */}
      {viewMode === "big-leagues" && bigLeaguesMeta?.european_status && (
        <div
          className={`rounded-xl border px-4 py-3 text-sm flex items-start gap-2 ${
            bigLeaguesMeta.european_status.has_european_elite
              ? "border-success/40 bg-success/10 text-foreground"
              : "border-border bg-muted text-muted-foreground"
          }`}
          data-testid="big-leagues-banner"
        >
          <Trophy className="w-4 h-4 mt-0.5 shrink-0" />
          <div>
            <div>{bigLeaguesMeta.european_status.message}</div>
            {typeof bigLeaguesMeta.scheduled_fixtures_in_db === "number" && (
              <div className="text-xs opacity-75 mt-0.5">
                {bigLeaguesMeta.scheduled_fixtures_in_db} scheduled ·{" "}
                {bigLeaguesMeta.predictions_built} analysed
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
};

export default HeroActionBar;
