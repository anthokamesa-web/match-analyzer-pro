"""Smoke test for the BetsAPI live stats fallback."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

def test_name_match_handles_transliteration_drift():
    """Iter 203g regression — Betway gives "KAC Marrakech" but BetsAPI
    lists the same club as "KACM Marrakesh" (city spelled with -kesh).
    The matcher must catch this 1-edit drift without merging unrelated
    same-city clubs."""
    from betsapi_live_stats import _name_match
    # Positive cases that must now match.
    assert _name_match("KAC Marrakech", "KACM Marrakesh") is True
    assert _name_match("Marrakech FC", "Marrakesh") is True
    assert _name_match("Wydad Casablanca", "Wydad AC") is True
    assert _name_match("Manchester United", "Man United") is True
    # Negative cases — distinct clubs that share a city/country word must
    # NOT collapse via the fuzzy rule.
    assert _name_match("Real Madrid", "Atletico Madrid") is False
    assert _name_match("Real Madrid", "Real Sociedad") is False
    assert _name_match("Manchester United", "Manchester City") is False
    assert _name_match("Bayern Munich", "Borussia Monchengladbach") is False
    assert _name_match("Lens", "Lyon") is False
    assert _name_match("Olympic Safi", "Olympic Marseille") is False
    assert _name_match("Ajax", "Ajaccio") is False


def test_edit_distance_caps_correctly():
    from betsapi_live_stats import _edit_distance
    assert _edit_distance("marrakech", "marrakesh") == 1
    assert _edit_distance("madrid", "milan", cap=3) == 4   # caps out at cap+1
    assert _edit_distance("foo", "foo") == 0





def test_normalise_stats_block_basic():
    from betsapi_live_stats import _normalise_stats_block
    raw = {
        "attacks": ["78", "97"],
        "dangerous_attacks": ["45", "52"],
        "on_target": ["3", "3"],
        "off_target": ["1", "1"],
        "corners": ["4", "3"],
        "possession_rt": ["47", "53"],
        "redcards": ["1", "0"],
        "yellowcards": ["3", "1"],
    }
    out = _normalise_stats_block(raw)
    assert 0 in out and 1 in out
    assert out[0]["dangerous_attacks"] == 45
    assert out[1]["dangerous_attacks"] == 52
    assert out[0]["shots_on_target"] == 3
    assert out[0]["total_shots"] == 4   # on_target + off_target
    assert out[0]["ball_possession"] == 47
    assert out[1]["red_cards"] == 0
    assert out[0]["red_cards"] == 1


def test_normalise_stats_handles_missing_keys():
    from betsapi_live_stats import _normalise_stats_block
    out = _normalise_stats_block({})
    assert out[0]["dangerous_attacks"] == 0
    assert out[1]["shots_on_target"] == 0


def test_name_match_fuzzy():
    from betsapi_live_stats import _name_match
    # Realistic cross-source variations.
    assert _name_match("FC Barcelona", "Barcelona")
    assert _name_match("Brazil", "Brazil")
    assert _name_match("Atlanta United II", "Atlanta United 2")
    assert _name_match("Real Madrid", "Real Madrid")
    # Iter 203c regression — acronym-vs-fullname aliases between Betway
    # and BetsAPI for African club football.
    assert _name_match("Wydad Casablanca", "WAC Casablanca")
    assert _name_match("Olympic Safi", "OC Safi")
    # Negative: distinct clubs sharing a city/region must not match.
    assert not _name_match("Arsenal", "Chelsea")
    assert not _name_match("Real Madrid", "Atletico Madrid")


def test_extract_minute_and_score():
    from betsapi_live_stats import _extract_minute, _extract_score, _extract_status
    ev = {"timer": {"tm": 89, "tt": "2"}, "ss": "2-2"}
    assert _extract_minute(ev) == 89
    assert _extract_score(ev) == {"home": 2, "away": 2}
    assert _extract_status(ev) == "2H"

    ev2 = {"timer": {"tm": 42, "tt": "1"}, "ss": "0-1"}
    assert _extract_status(ev2) == "1H"
    assert _extract_score(ev2) == {"home": 0, "away": 1}


def test_find_event_handles_reversed_home_away(monkeypatch):
    """BetsAPI sometimes lists matches with home/away swapped relative to
    the bookmaker (Iter 203d regression — Niger vs Mauritania on Betway
    appeared as Mauritania vs Niger on BetsAPI inplay)."""
    import betsapi_live_stats as bs
    fake_events = [
        {"id": "ev1",
         "home": {"name": "Mauritania"},
         "away": {"name": "Niger"},
         "ss": "0-0",
         "timer": {"tm": 7, "tt": "1"}},
    ]
    monkeypatch.setattr(bs, "_fetch_inplay", lambda: fake_events)
    # Slip order matches BetsAPI — not reversed.
    found = bs._find_event("Mauritania", "Niger")
    assert found is not None
    ev, reversed_sides = found
    assert ev["id"] == "ev1"
    assert reversed_sides is False
    # Slip order opposite of BetsAPI — must still resolve & flag reversed.
    found = bs._find_event("Niger", "Mauritania")
    assert found is not None
    ev, reversed_sides = found
    assert ev["id"] == "ev1"
    assert reversed_sides is True


def test_fetch_live_stats_swaps_when_reversed(monkeypatch):
    """When BetsAPI is reversed, per-team stats must be swapped so engine
    team 0 stays our home and team 1 stays our away."""
    import betsapi_live_stats as bs
    monkeypatch.setattr(bs, "B365_TOKEN", "test-token")
    fake_events = [
        {"id": "ev2", "home": {"name": "Mauritania"}, "away": {"name": "Niger"},
         "ss": "0-1", "timer": {"tm": 22, "tt": "1"}},
    ]
    fake_stats = {
        # BetsAPI lists Mauritania first → big_chances higher for Mauritania.
        "on_target": ["4", "1"],
        "off_target": ["2", "0"],
        "dangerous_attacks": ["55", "20"],
        "possession_rt": ["65", "35"],
    }
    monkeypatch.setattr(bs, "_fetch_inplay", lambda: fake_events)
    monkeypatch.setattr(bs, "_fetch_event_stats", lambda _id: fake_stats)
    # Caller order matches BetsAPI: no swap.
    out = bs.fetch_live_stats_with_meta("Mauritania", "Niger")
    assert out["reversed_sides"] is False
    assert out["stats"][0]["shots_on_target"] == 4  # Mauritania
    assert out["stats"][1]["shots_on_target"] == 1  # Niger
    assert out["score"] == {"home": 0, "away": 1}
    # Caller order reversed: swap stats + score.
    out = bs.fetch_live_stats_with_meta("Niger", "Mauritania")
    assert out["reversed_sides"] is True
    assert out["stats"][0]["shots_on_target"] == 1  # Niger (our home)
    assert out["stats"][1]["shots_on_target"] == 4  # Mauritania
    assert out["score"] == {"home": 1, "away": 0}


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])
