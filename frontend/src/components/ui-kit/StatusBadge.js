/**
 * 2026-12-16 unified member-area status badge.
 *
 * ONE badge style for every page.  Four semantic variants drive
 * four colours taken straight from /app/design_guidelines.md:
 *
 *   Pending → neutral (text-muted-foreground, hairline border)
 *   Won     → win green  (success)
 *   Lost    → loss red   (destructive)
 *   Failed  → loss red + warning-style border (so the user can
 *            tell a "placement failed" apart from a "pick lost")
 *
 * Usage:
 *   <StatusBadge status="pending" />
 *   <StatusBadge status="won" label="Won" />
 *
 *   // Freely map any status string from the backend into one of
 *   // the four variants:
 *   <StatusBadge status={mapAutopilotStateToVariant(slip.state)} />
 */
import React from "react";
import { Clock, CheckCircle2, XCircle, AlertTriangle } from "lucide-react";

const VARIANTS = {
  pending: {
    label: "Pending",
    cls: "bg-muted/60 text-muted-foreground border-border",
    Icon: Clock,
  },
  won: {
    label: "Won",
    cls: "bg-success/15 text-success border-success/40",
    Icon: CheckCircle2,
  },
  lost: {
    label: "Lost",
    cls: "bg-destructive/15 text-destructive border-destructive/40",
    Icon: XCircle,
  },
  failed: {
    label: "Failed",
    cls: "bg-destructive/10 text-destructive border-destructive/60",
    Icon: AlertTriangle,
  },
};

export const StatusBadge = ({ status = "pending", label, size = "md", icon = true, className = "", ...rest }) => {
  const v = VARIANTS[status] || VARIANTS.pending;
  const Icon = v.Icon;
  const sizeCls = size === "sm"
    ? "text-[11px] px-2 py-0.5"
    : "text-xs px-2.5 py-1";
  return (
    <span
      className={`app-status-badge inline-flex items-center gap-1 rounded-full border font-semibold whitespace-nowrap ${sizeCls} ${v.cls} ${className}`}
      data-testid={`status-badge-${status}`}
      data-status={status}
      {...rest}
    >
      {icon && <Icon size={size === "sm" ? 11 : 12} />}
      {label || v.label}
    </span>
  );
};

/**
 * Map the many backend status/state strings to the four variants.
 * Keep this small and well-known; anything not listed defaults to
 * "pending" so the badge still renders.
 */
export const mapStatusToVariant = (raw) => {
  const s = String(raw || "").toLowerCase();
  if (!s) return "pending";
  // Happy-path / completed
  if (s === "won" || s === "win") return "won";
  if (s === "placed" || s === "placed_booking" || s === "booking_code"
      || s === "completed" || s === "settled_win") return "won";
  // Loss / rejected
  if (s === "lost" || s === "loss" || s === "settled_lost"
      || s === "void_lost") return "lost";
  // Hard failures / needs attention
  if (s === "failed" || s === "error" || s === "rejected"
      || s === "needs_review" || s === "cancelled"
      || s === "insufficient_balance" || s === "invalid_credentials") return "failed";
  // Everything else → pending (queued, placing, in-flight, settling, etc.)
  return "pending";
};

export default StatusBadge;
