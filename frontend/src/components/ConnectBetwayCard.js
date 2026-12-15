// 2026-12-V — "Connect Betway" live-view login card.
//
// Opens a Browserless-powered live view inside an iframe where the
// user can sign into their Betway account AND pass the Cloudflare
// Turnstile "Verify you are human" challenge with their own
// clicks.  Polls /api/betway/connect/status every 2 s; once the
// backend sees a logged-in page it saves the session (encrypted
// in Mongo) and tears the live view down.
//
// Shows "Reconnect Betway" instead of "Connect Betway" when the
// server reports `connect_status === 'needs_reconnect'`.
//
// READ-ONLY on the iframe side — we never auto-click anything in
// the live view.  Every mouse/key action is the user's own.

import { useEffect, useRef, useState, useCallback } from "react";
import axios from "axios";
import { API } from "../App";
import { Button } from "@/components/ui/button";
import {
  Globe, Link2, Loader2, CheckCircle2, AlertTriangle,
  X as XIcon, RefreshCcw, ExternalLink,
} from "lucide-react";
import { toast } from "sonner";
import {
  MOBILE_BREAKPOINT_QUERY,
  isMobileViewport,
  openLiveInNewTab,
} from "./connectBetwayHelpers";

const POLL_INTERVAL_MS = 2000;

// 2026-12-VII — Re-export the pure helpers so any consumer that
// imports from ``ConnectBetwayCard.js`` keeps working.  The unit
// tests target ``connectBetwayHelpers.js`` directly so they don't
// have to drag in the component's React + axios + sonner deps.
export { MOBILE_BREAKPOINT_QUERY, openLiveInNewTab };

/** React hook: live-updating ``window.innerWidth < 768`` flag. */
export function useIsMobile() {
  const [isMobile, setIsMobile] = useState(() =>
    typeof window !== "undefined"
      ? window.matchMedia(MOBILE_BREAKPOINT_QUERY).matches
      : false,
  );
  useEffect(() => {
    if (typeof window === "undefined") return;
    const mql = window.matchMedia(MOBILE_BREAKPOINT_QUERY);
    const onChange = (e) => setIsMobile(e.matches);
    mql.addEventListener("change", onChange);
    return () => mql.removeEventListener("change", onChange);
  }, []);
  return isMobile;
}

const StateBadge = ({ status, needsReconnect }) => {
  if (needsReconnect) {
    return (
      <span className="inline-flex items-center gap-1 text-[10px] font-semibold uppercase tracking-wide
                        px-2 py-0.5 rounded-full border border-amber-500/40 bg-amber-500/10 text-amber-200"
            data-testid="connect-betway-status-badge">
        <AlertTriangle className="w-3 h-3" />
        Reconnect needed
      </span>
    );
  }
  if (status === "active") {
    return (
      <span className="inline-flex items-center gap-1 text-[10px] font-semibold uppercase tracking-wide
                        px-2 py-0.5 rounded-full border border-emerald-500/40 bg-emerald-500/10 text-emerald-200"
            data-testid="connect-betway-status-badge">
        <CheckCircle2 className="w-3 h-3" />
        Connected
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 text-[10px] font-semibold uppercase tracking-wide
                      px-2 py-0.5 rounded-full border border-slate-500/40 bg-slate-500/10 text-slate-300"
          data-testid="connect-betway-status-badge">
      Not connected
    </span>
  );
};

export default function ConnectBetwayCard({ linked }) {
  const [connectState, setConnectState] = useState(null);     // from /state
  const [session, setSession] = useState(null);                // {session_id, live_url, expires_at, state}
  const [phase, setPhase] = useState("idle");                   // idle | starting | live | connected | error
  const [errMsg, setErrMsg] = useState(null);
  const [remainingSec, setRemainingSec] = useState(null);
  const pollerRef = useRef(null);
  const countdownRef = useRef(null);

  // 2026-12-VII — On mobile (< 768px) the Browserless live view
  // is rendered full-screen with a floating Cancel button; on
  // desktop it stays as an inline card.  See ``useIsMobile``
  // helper above for the media query.
  const isMobile = useIsMobile();

  const loadState = useCallback(async () => {
    try {
      const r = await axios.get(`${API}/betway/connect/state`);
      setConnectState(r.data);
    } catch {
      /* non-fatal */
    }
  }, []);

  useEffect(() => { loadState(); }, [loadState]);

  // Stop the pollers when the component unmounts or phase goes terminal.
  const stopPollers = useCallback(() => {
    if (pollerRef.current) clearInterval(pollerRef.current);
    if (countdownRef.current) clearInterval(countdownRef.current);
    pollerRef.current = null;
    countdownRef.current = null;
  }, []);
  useEffect(() => () => stopPollers(), [stopPollers]);

  // Countdown from `expires_at`.
  const startCountdown = useCallback((expiresIso) => {
    if (countdownRef.current) clearInterval(countdownRef.current);
    const tick = () => {
      const left = Math.max(
        0,
        Math.floor((new Date(expiresIso).getTime() - Date.now()) / 1000),
      );
      setRemainingSec(left);
      if (left <= 0 && countdownRef.current) {
        clearInterval(countdownRef.current);
        countdownRef.current = null;
      }
    };
    tick();
    countdownRef.current = setInterval(tick, 1000);
  }, []);

  const notFoundCountRef = useRef(0);

  const startPolling = useCallback((sid) => {
    if (pollerRef.current) clearInterval(pollerRef.current);
    notFoundCountRef.current = 0;
    pollerRef.current = setInterval(async () => {
      try {
        const r = await axios.get(`${API}/betway/connect/status/${sid}`);
        notFoundCountRef.current = 0;
        const st = r.data.state;
        if (st === "connected") {
          stopPollers();
          setPhase("connected");
          toast.success("Betway connected — session saved.");
          setSession(null);
          await loadState();
        } else if (st === "expired" || st === "error") {
          stopPollers();
          setErrMsg(r.data.message || "Session ended.");
          setPhase("error");
          setSession(null);
          await loadState();
        }
      } catch (e) {
        // 2026-12-VI — production runs 2 backend replicas and
        // the poll may transiently hit the non-owning replica
        // before Mongo replication catches up.  A single 404
        // is NOT fatal; only give up after 5 in a row (~10 s).
        if (e?.response?.status === 404) {
          notFoundCountRef.current += 1;
          if (notFoundCountRef.current >= 5) {
            stopPollers();
            setPhase("error");
            setErrMsg("Live view ended.");
            setSession(null);
            await loadState();
          }
        }
      }
    }, POLL_INTERVAL_MS);
  }, [stopPollers, loadState]);

  const start = async () => {
    setErrMsg(null);
    setPhase("starting");
    try {
      const r = await axios.post(`${API}/betway/connect/start`, null, {
        params: { mobile: isMobileViewport() },
      });
      setSession(r.data);
      setPhase("live");
      startCountdown(r.data.expires_at);
      startPolling(r.data.session_id);
    } catch (e) {
      const detail = e?.response?.data?.detail || e.message;
      setErrMsg(typeof detail === "string" ? detail : "Could not start live view.");
      setPhase("error");
      toast.error(detail);
    }
  };

  const cancel = async () => {
    stopPollers();
    const sid = session?.session_id;
    setSession(null);
    setPhase("idle");
    setRemainingSec(null);
    if (sid) {
      try { await axios.post(`${API}/betway/connect/cancel/${sid}`); }
      catch { /* best-effort */ }
    }
    await loadState();
  };

  const needsReconnect = connectState?.needs_reconnect;
  const status = connectState?.connect_status || "never";
  const ctaLabel =
    needsReconnect ? "Reconnect Betway"
    : status === "active" ? "Reconnect Betway"
    : "Connect Betway";

  const disabled = !linked || phase === "starting" || phase === "live";

  return (
    <div className="rounded-2xl border border-border bg-card p-4 sm:p-5"
         data-testid="connect-betway-card">
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-2 min-w-0">
          <Globe className="w-5 h-5 text-cyan-300 shrink-0" />
          <h3 className="text-base font-display font-semibold">
            Connect Betway (live view)
          </h3>
          <StateBadge status={status} needsReconnect={needsReconnect} />
        </div>
        {phase === "live" && remainingSec != null && (
          <span className="text-xs text-muted-foreground font-mono"
                data-testid="connect-betway-countdown">
            Expires in {Math.floor(remainingSec / 60)}:
            {String(remainingSec % 60).padStart(2, "0")}
          </span>
        )}
      </div>

      <p className="text-sm text-muted-foreground mt-2 max-w-2xl">
        Click the button below to open Betway's login page inside a remote
        browser you can interact with. Enter your Betway details and
        complete the "Verify you are human" challenge yourself; we'll save
        the session (encrypted) and Autopilot will reuse it until Betway
        signs it out.
        {!linked && (
          <span className="block mt-1 text-amber-300">
            Save your Betway username + password above first — we need
            the username to key the saved session.
          </span>
        )}
      </p>

      {/* Metadata strip */}
      {connectState && (
        <div className="mt-3 text-[11px] text-muted-foreground font-mono flex flex-wrap items-center gap-x-4 gap-y-1">
          {connectState.last_connected_at && (
            <span data-testid="connect-betway-last-connected">
              Last connected: {new Date(connectState.last_connected_at).toLocaleString()}
            </span>
          )}
          {connectState.last_failure_at && (
            <span className="text-amber-300" data-testid="connect-betway-last-failure">
              Signed out: {new Date(connectState.last_failure_at).toLocaleString()}
              {connectState.last_failure_reason &&
                ` (${connectState.last_failure_reason.slice(0, 60)})`}
            </span>
          )}
        </div>
      )}

      {/* Action row */}
      <div className="mt-4 flex items-center gap-2 flex-wrap">
        {phase !== "live" && (
          <Button
            onClick={start}
            disabled={disabled}
            data-testid="connect-betway-start-btn"
            className={needsReconnect
              ? "bg-amber-500 hover:bg-amber-500/90 text-slate-900"
              : "bg-cyan-500 hover:bg-cyan-500/90 text-slate-900"}
          >
            {phase === "starting"
              ? <Loader2 className="w-4 h-4 mr-1.5 animate-spin" />
              : <Link2 className="w-4 h-4 mr-1.5" />}
            {ctaLabel}
          </Button>
        )}
        {phase === "live" && (
          <>
            <Button
              variant="outline"
              onClick={() => {
                // 2026-12-VII — open the Browserless live view in a
                // new tab for users who prefer it standalone (bigger
                // window, no iframe sandbox).  The session keeps
                // running on the backend either way; this is purely
                // a view affordance.  See ``openLiveInNewTab`` for
                // the actual window.open call (easier to unit-test).
                openLiveInNewTab(session?.live_url);
              }}
              data-testid="connect-betway-open-tab-btn"
            >
              <ExternalLink className="w-4 h-4 mr-1.5" />
              Open in new tab
            </Button>
            <Button
              variant="outline"
              onClick={cancel}
              data-testid="connect-betway-cancel-btn"
            >
              <XIcon className="w-4 h-4 mr-1.5" />
              Cancel
            </Button>
          </>
        )}
        <Button
          variant="ghost"
          size="sm"
          onClick={loadState}
          data-testid="connect-betway-refresh-btn"
        >
          <RefreshCcw className="w-4 h-4 mr-1.5" />
          Refresh status
        </Button>
      </div>

      {errMsg && phase === "error" && (
        <div className="mt-3 rounded-lg border border-rose-500/40 bg-rose-500/5 p-3 text-xs text-rose-200"
             data-testid="connect-betway-error">
          {errMsg}
        </div>
      )}
      {phase === "connected" && (
        <div className="mt-3 rounded-lg border border-emerald-500/40 bg-emerald-500/5 p-3 text-xs text-emerald-200"
             data-testid="connect-betway-success">
          Logged in — your Betway session is saved. Autopilot will reuse it
          until Betway signs it out.
        </div>
      )}

      {/* Live-view iframe.
          - Mobile (< 768px): rendered OUTSIDE this card as a full-screen
            fixed overlay (see below) so the 'Verify you are human'
            widget has room to breathe.
          - Desktop: inline card with a tall iframe. */}
      {phase === "live" && session?.live_url && !isMobile && (
        <div className="mt-4 rounded-xl overflow-hidden border border-cyan-500/30 bg-slate-950"
             data-testid="connect-betway-live-wrap">
          <iframe
            title="Betway live login"
            src={session.live_url}
            data-testid="connect-betway-iframe"
            className="w-full"
            style={{ height: "640px", border: "0" }}
            // The Browserless live view needs same-origin + scripts to
            // proxy your clicks and keystrokes.  No sensitive data from
            // this app ever leaves this iframe.
            sandbox="allow-same-origin allow-scripts allow-forms"
            allow="clipboard-read; clipboard-write"
          />
          <div className="text-[11px] text-muted-foreground px-3 py-2 border-t border-cyan-500/20 bg-slate-950/60">
            Type your Betway details and complete the human-check inside
            this window. We'll close it automatically the moment Betway
            logs you in.
          </div>
        </div>
      )}

      {/* 2026-12-VII — Mobile-only full-screen live view.
          Rendered as a portal-free fixed overlay so the Turnstile
          widget has room to render AND the keyboard doesn't push
          anything off-screen.  There is NO overlay ON TOP of the
          live view — the Cancel button is a floating pill in the
          top-right that sits BESIDE (z-index-wise) the iframe,
          never obscuring the challenge area. */}
      {phase === "live" && session?.live_url && isMobile && (
        <div
          className="fixed inset-0 z-50 bg-slate-950 flex flex-col"
          style={{ height: "100dvh" }}
          data-testid="connect-betway-live-fullscreen"
        >
          <iframe
            title="Betway live login"
            src={session.live_url}
            data-testid="connect-betway-iframe"
            className="flex-1 w-full"
            style={{ border: "0", minHeight: 0 }}
            sandbox="allow-same-origin allow-scripts allow-forms"
            allow="clipboard-read; clipboard-write"
          />
          <button
            type="button"
            onClick={cancel}
            data-testid="connect-betway-cancel-fullscreen-btn"
            aria-label="Cancel live view"
            className="fixed top-3 right-3 h-10 px-4 rounded-full
                        bg-slate-900/90 text-white text-sm font-semibold
                        border border-white/20 shadow-lg
                        active:scale-[0.98]"
          >
            <span className="inline-flex items-center gap-1.5">
              <XIcon className="w-4 h-4" />
              Cancel
            </span>
          </button>
          {remainingSec != null && (
            <div className="fixed top-3 left-3 h-10 px-3 rounded-full
                            bg-slate-900/90 text-xs font-mono text-slate-200
                            border border-white/20 flex items-center"
                 data-testid="connect-betway-mobile-countdown">
              {Math.floor(remainingSec / 60)}:
              {String(remainingSec % 60).padStart(2, "0")}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
