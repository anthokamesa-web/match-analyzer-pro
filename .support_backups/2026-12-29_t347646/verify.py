"""Ticket 347646 verification.

Reuses the fake-Betway-DOM harness that already lives in
backend/tests/test_bridge_market_and_stake.py, and runs the same six
scenarios against the OLD and the NEW dom_actions.js, so the regression
and the fix are both demonstrated rather than asserted.
"""
import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path("/app")
TEST = ROOT / "backend/tests/test_bridge_market_and_stake.py"
WORK = ROOT / ".support_backups/2026-12-29_t347646"
OLD = WORK / "dom_actions.before_period_guard.js"
NEW = ROOT / "companion/extension/dom_actions.js"

text = TEST.read_text()
start = text.index('JS = r"""') + len('JS = r"""')
harness = text[start:text.index("const out = {};", start)]
harness = "\n".join(l for l in harness.splitlines()
                    if not l.startswith("import { DOM_ACTIONS }"))

SCENARIOS = r"""
const out = {};
const rec = (k, r, btns) => { out[k] = { r, clicks: btns.map((b) => b.clicked) }; };

// 1. THE CUSTOMER'S CASE (FC Porto vs Nacional, 2026-12-28).
//    Three HT legs ran first and left Betway's "1st Half" tab active.
//    The next leg is the FULL-TIME 1X2 Match Result - Home Win, matched
//    by position because Betway shows only odds on those buttons.
let s1 = market("Win/Draw/Win", [[null, "1.20"], [null, "6.50"], [null, "11.0"]],
                { tabs: [["full time", false], ["1st half", true]] });
ROOT = node().add(s1.sec);
rec("inherited_ht_tab", A.click_market_outcome(
  { labels: ["Win/Draw/Win", "1X2"], variants: ["Home Win", "Home", "FC Porto"], pos: 0,
    half: false, tabTries: 3 }), s1.o);

// 2. Full-time pick with the Full Time tab already active -> must click.
let s2 = market("Win/Draw/Win", [[null, "1.20"], [null, "6.50"], [null, "11.0"]],
                { tabs: [["full time", true], ["1st half", false]] });
ROOT = node().add(s2.sec);
rec("ft_tab_active", A.click_market_outcome(
  { labels: ["Win/Draw/Win", "1X2"], variants: ["Home Win", "Home"], pos: 0,
    half: false, tabTries: 3 }), s2.o);

// 3. Half-time pick with the 1st Half tab active -> must click.
let s3 = market("Win/Draw/Win", [[null, "1.70"], [null, "2.90"], [null, "7.00"]],
                { tabs: [["full time", false], ["1st half", true]] });
ROOT = node().add(s3.sec);
rec("ht_tab_active", A.click_market_outcome(
  { labels: ["Win/Draw/Win"], variants: ["Home Win", "Home"], pos: 0,
    half: true, tabTries: 3 }), s3.o);

// 4. A market with no period tabs at all (most markets) -> unchanged.
let s4 = market("Both Teams to Score", [["Yes", "1.80"], ["No", "1.95"]]);
ROOT = node().add(s4.sec);
rec("no_tabs", A.click_market_outcome(
  { labels: ["Both Teams to Score"], variants: ["No"], pos: 1, half: false }), s4.o);

// 5. Full Time tab present but NOT yet active, tab clicks not spent ->
//    must switch the tab rather than read the other table.
let s5 = market("Win/Draw/Win", [[null, "1.20"], [null, "6.50"], [null, "11.0"]],
                { tabs: [["full time", false], ["1st half", true]] });
ROOT = node().add(s5.sec);
const r5 = A.click_market_outcome(
  { labels: ["Win/Draw/Win", "1X2"], variants: ["Home Win"], pos: 0, half: false, tabTries: 0 });
out.switches_tab = { r: r5, clicks: s5.o.map((b) => b.clicked),
                     ftTabClicked: s5.sec.kids.filter((k) => k.attrs["data-testid"] === "full time")[0].clicked };

// 6. No readable tab state, but the button itself names the other period.
let s6 = market("Win/Draw/Win", [["Porto 1st Half", "1.20"], ["Draw 1st Half", "6.50"]]);
ROOT = node().add(s6.sec);
rec("button_names_other_period", A.click_market_outcome(
  { labels: ["Win/Draw/Win"], variants: ["Porto 1st Half"], pos: 0, half: false }), s6.o);

console.log(JSON.stringify(out, null, 1));
"""


def run(mod, label):
    js = ('import { DOM_ACTIONS } from "%s";\n' % mod.as_posix()) + harness + SCENARIOS
    p = WORK / ("scn_%s.mjs" % label)
    p.write_text(js)
    r = subprocess.run(["node", str(p)], capture_output=True, text=True)
    if r.returncode:
        print("%s: node failed\n%s" % (label, r.stderr[:2000]))
        sys.exit(1)
    return json.loads(r.stdout)


old = run(OLD, "old")
new = run(NEW, "new")

NAMES = ["inherited_ht_tab", "ft_tab_active", "ht_tab_active", "no_tabs",
         "switches_tab", "button_names_other_period"]


def describe(v):
    r = v["r"]
    verdict = ("CLICKED %s via %s" % (r.get("name"), r.get("via"))) if r.get("ok") \
        else ("refused: %s" % r.get("reason"))
    return "%-34s clicks=%s" % (verdict, v["clicks"])


print("%-28s | %-52s | %s" % ("scenario", "OLD (before fix)", "NEW (after fix)"))
print("-" * 132)
for n in NAMES:
    print("%-28s | %-52s | %s" % (n, describe(old[n]), describe(new[n])))
print()
print("switches_tab: Full Time tab clicked -> old=%s new=%s"
      % (old["switches_tab"]["ftTabClicked"], new["switches_tab"]["ftTabClicked"]))
