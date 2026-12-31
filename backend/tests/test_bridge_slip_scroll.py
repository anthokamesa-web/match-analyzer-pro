"""Long mixed slip (same-game parlay + singles): the leg check must scroll
Betway's bet-slip panel to see every pick, not just what's visible before
any scroll (Ticket 347646, 26-27 Dec).
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import betway_bridge  # noqa: E402

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_bridge_over_under_line as _ou  # noqa: E402

STAKE, SlipBetway, _sel = _ou.STAKE, _ou.SlipBetway, _ou._sel
run = _ou.run          # shared fixture

LEG = "Arsenal v Chelsea Total Goals Over 2.5 1.85"


class ScrollBetway(SlipBetway):
    """The wanted leg is off-screen: slip_legs only returns it once
    scroll_page has been called ``reveal_after`` times.  Each scroll grows
    the (fake) page height, like a real scrollable panel with more content
    below the fold, until the leg is revealed and the height stops moving.
    """

    def __init__(self, reveal_after=1, **kw):
        super().__init__(legs=["a pick", "b pick"], **kw)
        self.reveal_after = reveal_after
        self.scrolls = 0

    def do(self, a, args):
        if a == "scroll_page":
            self.scrolls += 1
            if self.scrolls >= self.reveal_after and LEG not in self.legs:
                self.legs = self.legs + [LEG]
            # height keeps growing until the leg has been revealed
            return 1000 + min(self.scrolls, self.reveal_after) * 100
        return super().do(a, args)


def test_slip_is_scrolled_until_the_long_slips_leg_is_found(run):
    bw = ScrollBetway(reveal_after=2)
    out = run(bw, [_sel()])
    assert bw.scrolls == 2
    assert out["success"] is True
    assert STAKE & set(bw.actions)


def test_scrolling_stops_after_three_flat_reads_without_the_leg(run):
    # The leg never appears (e.g. a genuinely missing pick) and the page
    # stops growing straight away — scrolling must stop after 3 flat
    # reads, the same rule ``_scan_hub`` uses, rather than spin for
    # SLIP_SCROLL_MAX_TRIES.
    bw = ScrollBetway(reveal_after=999)

    def flat(a, args):
        if a == "scroll_page":
            bw.scrolls += 1
            return 1000
        return SlipBetway.do(bw, a, args)
    bw.do = flat

    out = run(bw, [_sel()])
    # same off-by-one as _scan_hub: the first read always counts as new
    # ground, so "3 in a row that did not grow" takes 4 scrolls total.
    assert bw.scrolls == 4
    assert out["success"] is False and out["stage"] == "slip_leg_mismatch"
    assert not (STAKE & set(bw.actions))


def test_scrolling_is_capped_when_the_page_keeps_growing_without_the_leg(run):
    # A page that keeps growing (new unrelated content loading below) but
    # never reveals the wanted leg must not loop forever — it stops at
    # SLIP_SCROLL_MAX_TRIES.
    class GrowingBetway(SlipBetway):
        def __init__(self, **kw):
            super().__init__(legs=["a pick"], **kw)
            self.scrolls = 0

        def do(self, a, args):
            if a == "scroll_page":
                self.scrolls += 1
                return 1000 + self.scrolls  # always a new height
            return super().do(a, args)

    bw = GrowingBetway()
    out = run(bw, [_sel()])
    assert bw.scrolls == betway_bridge.SLIP_SCROLL_MAX_TRIES
    assert out["success"] is False and out["stage"] == "slip_leg_mismatch"
