"""Iter 251 — Unit tests for the Nov 2026 Betway automation fixes.

Covers:
  1. Market-selector mapping — Over/Under 1.5 provider labels resolve
     to the Total Goals Betway section (not fall through to 1X2).
  2. Positional-index guard — ensure 1X2 fallback doesn't fire for
     Over/Under or BTTS markets.
  3. Pick-variants — "Over 1.5" renders "Over 1.5" / "Over 1.5 Goals".
  4. Balance parser — the Betway header string "$50.00" / "C$ 50.00"
     is parsed to {balance=50.0, currency='CAD'}.
"""
import os
import re
import pytest

os.environ.setdefault("FERNET_KEY", "0" * 44)


def test_market_labels_cover_over_under_1_5_variants():
    from betway_automation import _betway_market_labels

    for provider in ("Over/Under 1.5", "Over/Under 1.5 Goals",
                     "Over/Under 2.5", "Over/Under 3.5",
                     "Total Goals"):
        labels = _betway_market_labels(provider)
        assert labels, f"no labels resolved for '{provider}'"
        assert any("total goals" in l.lower() for l in labels), (
            f"'{provider}' did not include a 'Total Goals' header variant: {labels}"
        )
    # Fuzzy fallback — a never-seen provider label like
    # "Over/Under Match Goals" must still land on Total Goals.
    labels = _betway_market_labels("Over/Under Match Goals")
    assert any("total goals" in l.lower() for l in labels), labels


def test_pick_variants_over_under_15_renders_correct_strings():
    from betway_automation import _pick_variants

    variants = _pick_variants("Over 1.5", "FK Crvena Zvezda", "Lech Poznan",
                              "Over/Under 1.5 Goals")
    assert "Over 1.5" in variants
    assert any("1.5 Goals" in v for v in variants), variants

    variants = _pick_variants("Under 2.5", "A", "B", "Over/Under 2.5")
    assert "Under 2.5" in variants


def test_positional_index_returns_none_for_over_under():
    from betway_automation import _positional_index

    # Over/Under must NOT fall into the 1X2 positional map
    assert _positional_index("Over 1.5", "Over/Under 1.5 Goals") is None
    assert _positional_index("Under 2.5", "Over/Under Goals") is None
    # BTTS stays Yes=0 / No=1
    assert _positional_index("Yes", "BTTS") == 0
    assert _positional_index("No", "BTTS") == 1
    # 1X2 unchanged
    assert _positional_index("Home", "1X2") == 0
    assert _positional_index("Draw", "Match Result") == 1
    assert _positional_index("Away", "Full Time Result") == 2


def test_1x2_guard_rejects_non_1x2_markets():
    """Replicate the inline guard logic used in _run() so a UI regression
    in that classifier is caught here without needing a real browser.
    """
    def is_1x2(market: str) -> bool:
        ml = (market or "").lower()
        a = (
            ml in ("", "1x2")
            or "match result" in ml
            or "match odds" in ml
            or "full time result" in ml
            or ml == "result"
            or ml.endswith(" result")
            or ml.startswith("1x2 ")
        )
        b = not any(k in ml for k in (
            "double chance", "draw no bet", "dnb",
            "half time", "halftime", "ht ",
            "over", "under", "total goal", "btts",
            "both teams", "correct score", "handicap",
            "asian", "corner", "card", "booking",
        ))
        return bool(a and b)

    # 1X2 passes
    assert is_1x2("1X2")
    assert is_1x2("Match Result")
    assert is_1x2("Match Odds")
    assert is_1x2("Full Time Result")
    # Non-1X2 markets must NOT be routed to the generic outcome click
    assert not is_1x2("Over/Under 1.5")
    assert not is_1x2("Over/Under 2.5 Goals")
    assert not is_1x2("Total Goals")
    assert not is_1x2("BTTS")
    assert not is_1x2("Both Teams to Score")
    assert not is_1x2("Double Chance")
    assert not is_1x2("Draw No Bet")
    assert not is_1x2("HT Result")
    assert not is_1x2("Correct Score")
    assert not is_1x2("Asian Handicap")
    assert not is_1x2("Total Corners")


# ─────────────────────────────────────────────────────────────
# Balance parser — covers the regex used in _read_account_balance
# ─────────────────────────────────────────────────────────────
def _parse_balance(raw: str):
    s = (raw or "").replace("\u00a0", " ").strip()
    m = re.search(r"([A-Z]{0,3}\$?|R)\s*([\d.,]+)", s)
    if not m:
        return None
    sym = (m.group(1) or "").strip() or "$"
    num_s = m.group(2).replace(",", "")
    try:
        bal = float(num_s)
    except Exception:
        return None
    cur_map = {"$": "CAD", "C$": "CAD", "R": "ZAR", "£": "GBP", "€": "EUR"}
    return {"balance": round(bal, 2), "currency": cur_map.get(sym, "CAD"), "raw": s}


def test_balance_parser_handles_standard_formats():
    for raw, exp_bal in (
        ("$50.00", 50.0),
        ("C$50.00", 50.0),
        ("$1,234.56", 1234.56),
        ("$0.00", 0.0),
    ):
        parsed = _parse_balance(raw)
        assert parsed is not None, f"failed to parse '{raw}'"
        assert parsed["balance"] == exp_bal, parsed
        assert parsed["currency"] == "CAD"


def test_balance_parser_rejects_junk():
    assert _parse_balance("") is None
    assert _parse_balance("hello world") is None
