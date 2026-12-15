// 2026-12-VIII — Local Companion status card.
//
// Shown on the Account > Betway tab alongside the "Connect Betway"
// (live view) and credentials cards.  Lets the user:
//   • generate a one-time pairing code (5-min TTL)
//   • see the companion's live status (offline / online / signed-in)
//   • unpair when they want to stop using it
//
// The server does the heavy lifting; this card is pure state
// display + two actions.

import { useEffect, useState, useCallback } from "react";
import axios from "axios";
import { API } from "../App";
import { Button } from "@/components/ui/button";
import {
  Laptop, KeyRound, Copy, Loader2, CheckCircle2, AlertTriangle,
  RefreshCcw, PlugZap,
} from "lucide-react";
import { toast } from "sonner";

const STATUS_TONE = {
  signed_in: { label: "Online · Signed in",
                cls: "border-emerald-500/40 bg-emerald-500/10 text-emerald-200" },
  online:    { label: "Online",
                cls: "border-cyan-500/40 bg-cyan-500/10 text-cyan-200" },
  offline:   { label: "Offline",
                cls: "border-slate-500/40 bg-slate-500/10 text-slate-300" },
  signed_out:{ label: "Signed out",
                cls: "border-amber-500/40 bg-amber-500/10 text-amber-200" },
  not_paired:{ label: "Not paired",
                cls: "border-slate-500/40 bg-slate-500/10 text-slate-300" },
  unpaired:  { label: "Unpaired",
                cls: "border-slate-500/40 bg-slate-500/10 text-slate-300" },
};

export default function CompanionCard() {
  const [status, setStatus] = useState(null);
  const [pair, setPair] = useState(null);           // {code, expires_at, ttl}
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    try {
      const r = await axios.get(`${API}/companion/status`);
      setStatus(r.data);
    } catch { /* non-fatal */ }
  }, []);

  // Light 10-second poll so the "online" badge flips in close to
  // real-time without hammering the server.  The underlying route
  // reads one Mongo doc — well below our rate limit.
  useEffect(() => {
    load();
    const t = setInterval(load, 10_000);
    return () => clearInterval(t);
  }, [load]);

  const createPair = async () => {
    setLoading(true);
    try {
      const r = await axios.post(`${API}/companion/pair`);
      setPair({
        code: r.data.code,
        expires_at: r.data.expires_at,
        ttl: r.data.ttl_seconds,
      });
      toast.success("Pairing code created — valid for 5 minutes.");
    } catch (e) {
      toast.error(e?.response?.data?.detail || "Could not create pairing code.");
    } finally { setLoading(false); }
  };

  const unpair = async () => {
    if (!window.confirm("Unpair the Local Companion? You can re-pair any time.")) return;
    setLoading(true);
    try {
      await axios.delete(`${API}/companion/unpair`);
      toast.success("Companion unpaired.");
      setPair(null);
      await load();
    } catch (e) {
      toast.error(e?.response?.data?.detail || "Unpair failed.");
    } finally { setLoading(false); }
  };

  const copyCode = () => {
    if (!pair?.code) return;
    navigator.clipboard?.writeText(pair.code);
    toast.success("Copied.");
  };

  const tone = STATUS_TONE[status?.status || "not_paired"] || STATUS_TONE.offline;

  return (
    <div className="rounded-2xl border border-border bg-card p-4 sm:p-5"
         data-testid="companion-card">
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-2 min-w-0">
          <Laptop className="w-5 h-5 text-cyan-300 shrink-0" />
          <h3 className="text-base font-display font-semibold">
            Local Companion (optional)
          </h3>
          <span
            data-testid="companion-status-badge"
            className={`inline-flex items-center gap-1 text-[10px] font-semibold uppercase tracking-wide
                        px-2 py-0.5 rounded-full border ${tone.cls}`}
          >
            {status?.signed_in
              ? <CheckCircle2 className="w-3 h-3" />
              : <PlugZap className="w-3 h-3" />}
            {tone.label}
          </span>
        </div>
        <Button variant="ghost" size="sm" onClick={load}
                data-testid="companion-refresh-btn">
          <RefreshCcw className="w-4 h-4 mr-1.5" /> Refresh
        </Button>
      </div>

      <p className="text-sm text-muted-foreground mt-2 max-w-2xl">
        Run Betway from a real Chrome on <strong>your own computer</strong> and
        your own internet connection, so Betway sees a normal human
        session instead of a shared data-centre IP. Install steps and the
        companion code are in <code>/companion/README.md</code>.
      </p>

      {status?.paired && status?.last_seen_at && (
        <p className="text-[11px] text-muted-foreground mt-2 font-mono"
           data-testid="companion-last-seen">
          Last seen: {new Date(status.last_seen_at).toLocaleString()}
          {status?.owner_pod && <> · pod {status.owner_pod}</>}
        </p>
      )}

      <div className="mt-4 flex items-center gap-2 flex-wrap">
        {!pair && !status?.paired && (
          <Button onClick={createPair} disabled={loading}
                  data-testid="companion-pair-btn"
                  className="bg-cyan-500 hover:bg-cyan-500/90 text-slate-900">
            {loading
              ? <Loader2 className="w-4 h-4 mr-1.5 animate-spin" />
              : <KeyRound className="w-4 h-4 mr-1.5" />}
            Create pairing code
          </Button>
        )}
        {!pair && status?.paired && (
          <>
            <Button onClick={createPair} disabled={loading}
                    variant="outline"
                    data-testid="companion-repair-btn">
              <KeyRound className="w-4 h-4 mr-1.5" />
              Re-pair (new code)
            </Button>
            <Button onClick={unpair} disabled={loading}
                    variant="outline"
                    className="border-rose-500/40 text-rose-200"
                    data-testid="companion-unpair-btn">
              Unpair
            </Button>
          </>
        )}
      </div>

      {pair && (
        <div className="mt-4 rounded-xl border border-cyan-500/40 bg-cyan-500/5 p-4"
             data-testid="companion-pair-panel">
          <div className="text-xs text-cyan-200 font-semibold uppercase tracking-wide mb-1">
            Pairing code
          </div>
          <div className="flex items-center gap-3 flex-wrap">
            <code className="text-2xl font-mono tracking-widest text-white"
                  data-testid="companion-pair-code">
              {pair.code}
            </code>
            <Button variant="outline" size="sm" onClick={copyCode}
                    data-testid="companion-copy-btn">
              <Copy className="w-4 h-4 mr-1.5" /> Copy
            </Button>
          </div>
          <p className="text-[11px] text-muted-foreground mt-2">
            Paste this into the companion terminal when prompted. The
            code expires {new Date(pair.expires_at).toLocaleTimeString()}
             (~5 minutes).
          </p>
        </div>
      )}

      {status?.status === "signed_out" && (
        <div className="mt-3 rounded-lg border border-amber-500/40 bg-amber-500/5 p-3 text-xs text-amber-200"
             data-testid="companion-signed-out-banner">
          <AlertTriangle className="w-4 h-4 inline mr-1.5" />
          Your companion is online but Betway signed it out. Open your
          companion's Chrome window and sign back in — Autopilot is paused
          until then.
        </div>
      )}
    </div>
  );
}
