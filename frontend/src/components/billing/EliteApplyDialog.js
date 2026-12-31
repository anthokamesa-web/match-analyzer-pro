import React, { useState } from "react";
import { toast } from "sonner";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription } from "../ui/dialog";
import { Textarea } from "../ui/textarea";
import { applyElite, errorText } from "../../lib/billing";

export const EliteApplyDialog = ({ open, onOpenChange, status, onDone }) => {
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);
  const submit = async () => {
    setBusy(true);
    try {
      await applyElite(msg);
      toast.success("Request sent. We'll reply with your private quote.");
      onOpenChange(false);
      onDone?.();
    } catch (e) { toast.error(errorText(e)); } finally { setBusy(false); }
  };
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent data-testid="elite-apply-dialog" className="bg-[#111113] border-[#1f1f23] text-zinc-200">
        <DialogHeader>
          <DialogTitle className="text-white">Apply for Élite</DialogTitle>
          <DialogDescription className="text-zinc-400">
            Élite starts at $149 per 30 days and is priced privately. An admin reviews each request; once approved,
            you’ll see your price on your account and can pay by card.
          </DialogDescription>
        </DialogHeader>
        {status === "pending" ? (
          <p data-testid="elite-apply-pending" className="text-sm text-[#FACC15]">Your request is being reviewed.</p>
        ) : (
          <>
            <Textarea data-testid="elite-apply-message" value={msg} onChange={(e) => setMsg(e.target.value)} maxLength={2000}
                      placeholder="Tell us how you bet and what you need (optional)"
                      className="min-h-[110px] bg-[#09090b] border-[#27272a]" />
            <button data-testid="elite-apply-submit" type="button" disabled={busy} onClick={submit}
                    className="rounded-md bg-[#dc2626] px-4 py-2 text-sm font-semibold text-white hover:bg-[#b91c1c] disabled:opacity-50">
              {busy ? "Sending…" : "Send request"}
            </button>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
};
