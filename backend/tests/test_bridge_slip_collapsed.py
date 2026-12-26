"""Collapsed Betway slip: the leg check opens it first, and an old pick that
only shows after the first add is cleared and the pick added again."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_bridge_over_under_line import STAKE, SlipBetway, _sel, run  # noqa: E402,F401

LEG = "Arsenal v Chelsea Total Goals Over 2.5 1.85"


class Collapsed(SlipBetway):
    def __init__(self, opens=True, **kw):
        super().__init__(legs=["1 Pick Parlay Over View All"], **kw)
        self.opens = opens

    def do(self, a, args):
        if a == "slip_legs" and args.get("expand"):
            if self.opens:
                self.legs = [LEG]
            return {"v": 1, "legs": [], "expanded": "view_all"}
        return super().do(a, args)


class Hidden(SlipBetway):
    """An old pick the closed slip hides until something is added."""

    def __init__(self, stuck_after=False):
        super().__init__(legs=[LEG])
        self.old = True
        self.open = False
        self.stuck_after = stuck_after

    def do(self, a, args):
        if a == "click_market_outcome":
            out = super().do(a, args)
            if self.old:
                self.slip.insert(0, "old pick")
                self.old, self.open = False, True
                if self.stuck_after:
                    self.stuck = len(self.slip)
            return out
        if a == "slip_state" and not self.open:
            return {"v": 1, "count": None, "deletes": 0}
        return super().do(a, args)


def test_collapsed_slip_is_opened_before_the_leg_check(run):
    out = run(Collapsed(), [_sel()])
    assert out["stage"] != "slip_leg_mismatch"


def test_slip_that_stays_collapsed_is_never_staked(run):
    bw = Collapsed(opens=False)
    out = run(bw, [_sel()])
    assert out["stage"] == "slip_leg_mismatch" and not (STAKE & set(bw.actions))


def test_hidden_old_pick_is_cleared_and_pick_added_again(run):
    bw = Hidden()
    out = run(bw, [_sel()])
    assert bw.actions.count("click_market_outcome") == 2
    assert out["slip_count"] == 1 and "old pick" not in bw.slip


def test_old_pick_that_cannot_be_removed_stops_the_slip(run):
    bw = Hidden(stuck_after=True)
    out = run(bw, [_sel()])
    assert out["success"] is False and not (STAKE & set(bw.actions)) and bw.place_clicks == 0
