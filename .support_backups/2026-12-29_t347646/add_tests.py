"""Ticket 347646: add the period-guard regression tests to the repo suite."""
import pathlib
import sys

T = pathlib.Path("/app/backend/tests/test_bridge_market_and_stake.py")
txt = T.read_text()


def sub(old, new, label):
    global txt
    if txt.count(old) != 1:
        sys.exit("FAILED %s: %d occurrences" % (label, txt.count(old)))
    txt = txt.replace(old, new)


# --- JS scenarios ------------------------------------------------------
OLD_JS = 'out.missing = A.click_market_outcome({ labels: ["Double Chance"], variants: [], pos: 0 });\n'
NEW_JS = OLD_JS + """
// ticket 347646: a same-game parlay mixing full-time and half-time picks.
// The half-time legs leave Betway's "1st Half" tab active; the full-time
// 1X2 leg is matched by POSITION and the 1st Half table holds the same
// three buttons, so the period must be confirmed before any click.
const wdwTabs = (active) => market("Win/Draw/Win",
  [[null, "1.20"], [null, "6.50"], [null, "11.0"]],
  { tabs: [["full time", active === "full"], ["1st half", active === "half"]] });
let pIn = wdwTabs("half");                 // FC Porto vs Nacional, 2026-12-28
ROOT = node().add(pIn.sec);
out.periodInherited = A.click_market_outcome({ labels: ["Win/Draw/Win", "1X2"],
  variants: ["Home Win", "Home", "FC Porto"], pos: 0, half: false, tabTries: 3 });
out.periodInheritedClicks = pIn.o.map((b) => b.clicked);
let pFt = wdwTabs("full");                 // Full Time tab active -> allowed
ROOT = node().add(pFt.sec);
out.periodFt = A.click_market_outcome({ labels: ["Win/Draw/Win", "1X2"],
  variants: ["Home Win"], pos: 0, half: false, tabTries: 3 });
out.periodFtClicks = pFt.o.map((b) => b.clicked);
let pHt = wdwTabs("half");                 // 1st Half tab active, HT pick -> allowed
ROOT = node().add(pHt.sec);
out.periodHt = A.click_market_outcome({ labels: ["Win/Draw/Win"],
  variants: ["Home Win"], pos: 0, half: true, tabTries: 3 });
out.periodHtClicks = pHt.o.map((b) => b.clicked);
// the Full Time tab is switched back to while clicks remain
let pSw = wdwTabs("half");
ROOT = node().add(pSw.sec);
out.periodSwitch = A.click_market_outcome({ labels: ["Win/Draw/Win", "1X2"],
  variants: ["Home Win"], pos: 0, half: false, tabTries: 0 });
out.periodSwitchTab = pSw.sec.kids.filter((k) => k.attrs["data-testid"] === "full time")[0].clicked;
out.periodSwitchClicks = pSw.o.map((b) => b.clicked);
// no readable tab state, but the button itself names the other period
let pBtn = market("Win/Draw/Win", [["Porto 1st Half", "1.20"], ["Draw 1st Half", "6.50"]]);
ROOT = node().add(pBtn.sec);
out.periodByButton = A.click_market_outcome({ labels: ["Win/Draw/Win"],
  variants: ["Porto 1st Half"], pos: 0, half: false });
out.periodByButtonClicks = pBtn.o.map((b) => b.clicked);
"""
sub(OLD_JS, NEW_JS, "js-scenarios")

# --- python assertions -------------------------------------------------
OLD_PY = '''    assert out["focusMulti"]["ok"] and out["markParlay"] == "1" and out["markSingle"] is None
'''
NEW_PY = OLD_PY + '''

@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_full_time_pick_is_never_taken_from_the_1st_half_table(tmp_path):
    """Ticket 347646 (FC Porto vs Nacional, 2026-12-28).

    Three half-time legs left Betway's "1st Half" tab active.  The next
    leg was the full-time "1X2 Match Result - Home Win", matched by
    position because Betway shows only odds on those buttons, so it was
    added from the 1st Half table and reached the slip as "Porto 1st Half
    - Win/Draw/Win".  Nothing may be clicked unless the active period is
    the one the pick asked for.
    """
    f = tmp_path / "h.mjs"
    f.write_text(JS.replace("EXT/", (ROOT / "companion" / "extension").as_uri() + "/"))
    out = json.loads(subprocess.run(["node", str(f)], capture_output=True, text=True,
                                    check=True).stdout)

    # the reported failure: refused, and no button touched
    assert out["periodInherited"]["ok"] is False
    assert out["periodInherited"]["reason"] == "period_tab_unconfirmed"
    assert out["periodInherited"]["want"] == "full" and out["periodInherited"]["active"] == "half"
    assert out["periodInheritedClicks"] == [0, 0, 0]

    # the matching period still clicks, both ways round
    assert out["periodFt"]["ok"] and out["periodFtClicks"] == [1, 0, 0]
    assert out["periodHt"]["ok"] and out["periodHtClicks"] == [1, 0, 0]

    # while tab clicks remain, the Full Time tab is switched back to
    assert out["periodSwitch"] == {"ok": False, "reason": "tab_switched", "pending": True}
    assert out["periodSwitchTab"] == 1 and out["periodSwitchClicks"] == [0, 0, 0]

    # no readable tab state: the button's own wording still blocks it
    assert out["periodByButton"]["ok"] is False
    assert out["periodByButton"]["reason"] == "period_tab_unconfirmed"
    assert out["periodByButtonClicks"] == [0, 0]
'''
sub(OLD_PY, NEW_PY, "py-asserts")

T.write_text(txt)
print("tests added")
