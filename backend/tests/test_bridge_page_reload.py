"""Betway reloading while a match is being opened must not drop the slip."""
import asyncio
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import betway_bridge as bb  # noqa: E402

RELOADED = "exception: Error: Frame with ID 0 was removed."
SEL = {"selector": "#pick", "home_team": "Genk", "away_team": "Lommel United"}


class Cli:
    def __init__(self):
        self.clicks = 0

    async def click_first(self, locators):
        self.clicks += 1
        return True

    async def read_int(self, selectors):
        return 1


def _run(monkeypatch, failures, detail=RELOADED):
    opens = []

    async def open_page(cli, sel, target_url):
        opens.append(1)
        if len(opens) <= failures:
            raise bb.BridgeError("exec_failed", detail)
        return "search"

    async def no_sleep(*_a):
        return None

    monkeypatch.setattr(bb, "_open_event_page", open_page)
    monkeypatch.setattr(bb, "_sleep", no_sleep)
    cli = Cli()
    return asyncio.run(bb._add_leg(cli, SEL, "https://example.test")), len(opens), cli.clicks


def test_reload_while_opening_is_retried_and_the_pick_is_clicked_once(monkeypatch):
    r, opens, clicks = _run(monkeypatch, failures=2)
    assert r["ok"] is True and opens == 3 and clicks == 1


def test_a_page_that_keeps_reloading_is_reported_without_a_click(monkeypatch):
    r, opens, clicks = _run(monkeypatch, failures=9)
    assert r == {"ok": False, "reason": f"navigate_failed:{RELOADED}"}
    assert opens == 3 and clicks == 0


def test_other_errors_are_not_retried(monkeypatch):
    r, opens, clicks = _run(monkeypatch, failures=9, detail="no_tab")
    assert r["ok"] is False and opens == 1 and clicks == 0
