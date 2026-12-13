// 2026-12-VII — Pure helpers for ConnectBetwayCard.js.
//
// Kept in a standalone module so Jest can import them without
// dragging in axios, sonner, lucide-react and the whole
// component tree.  The React side of these helpers (``useIsMobile``
// hook) is re-exported from ConnectBetwayCard.js for backwards
// compatibility with any consumer that may import it from there.

export const MOBILE_BREAKPOINT_QUERY = "(max-width: 767px)";

/** Opens the Browserless live URL in a new tab with the safe
 *  ``noopener,noreferrer`` rel flags.  Returns ``true`` when the
 *  open actually fired, ``false`` for a missing/empty URL — so
 *  callers can toast instead of silently dropping the click. */
export function openLiveInNewTab(liveUrl) {
  if (!liveUrl || typeof window === "undefined") return false;
  window.open(liveUrl, "_blank", "noopener,noreferrer");
  return true;
}

/** True when ``window.innerWidth < 768``.  Pure snapshot — the
 *  live-updating hook version lives in ConnectBetwayCard.js. */
export function isMobileViewport() {
  if (typeof window === "undefined") return false;
  return window.matchMedia(MOBILE_BREAKPOINT_QUERY).matches;
}
