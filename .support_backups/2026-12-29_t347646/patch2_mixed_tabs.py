"""Ticket 347646, follow-up.

The first cut treated "two tabs both marked active" as a refusal.  That
is a contradictory DOM, not a wrong period, and refusing there would
block legitimate picks whenever Betway leaves a stale marker behind.
Enforce strictly only when exactly ONE period tab reads active; when the
markers disagree, fall through to the button-level period check.

The reported failure is unaffected: there only "1st half" was active, so
the set has exactly one member and a full-time pick is still refused.
"""
import pathlib
import sys

JS = pathlib.Path("/app/companion/extension/dom_actions.js")
src = JS.read_text()

OLD = """  let activePeriod = null;
  for (const n of periodTabs) {
    if (!isActive(n)) continue;
    const p = periodOf(tagOf(n));
    if (!p) continue;
    activePeriod = activePeriod && activePeriod !== p ? "mixed" : p;
  }
  if (periodTabs.length && activePeriod && activePeriod !== wantPeriod) {
"""

NEW = """  const activeSet = new Set();
  for (const n of periodTabs) {
    if (!isActive(n)) continue;
    const p = periodOf(tagOf(n));
    if (p) activeSet.add(p);
  }
  // Exactly one active tab is a reading we can trust.  If the markers
  // disagree (a stale aria-selected left on the old tab), the period is
  // simply unknown, and the button check below is what guards the click.
  const activePeriod = activeSet.size === 1 ? [...activeSet][0] : null;
  if (periodTabs.length && activePeriod && activePeriod !== wantPeriod) {
"""

if src.count(OLD) != 1:
    sys.exit("FAILED: found %d occurrences" % src.count(OLD))
JS.write_text(src.replace(OLD, NEW))
print("patch2 applied")
