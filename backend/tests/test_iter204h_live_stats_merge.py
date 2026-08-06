"""Iter 204h — Always fetch from BOTH API-Sports + BetsAPI for live
stats and merge per-key.  Tests the inline ``_merge_per_side`` helper
contract by re-implementing it locally (the helper itself is closure-
scoped inside ``_build_snapshot``).
"""
import pytest


def _merge_per_side(a, b):
    """Mirror of the helper in routes/live_next_goal_routes.py."""
    merged = dict(a or {})
    for k, v in (b or {}).items():
        if k not in merged or merged[k] in (None, 0, 0.0, "", "0"):
            merged[k] = v
            continue
        try:
            fa = float(merged[k]) if merged[k] is not None else 0.0
            fb = float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            continue
        if fb > fa:
            merged[k] = v
    return merged


class TestPerSideMerge:
    def test_b_fills_missing_keys_in_a(self):
        a = {"dangerous_attacks": 12}
        b = {"shots_on_target": 4, "possession": 55}
        out = _merge_per_side(a, b)
        assert out == {"dangerous_attacks": 12, "shots_on_target": 4, "possession": 55}

    def test_zero_in_a_replaced_by_real_value_in_b(self):
        a = {"shots_on_target": 0}
        b = {"shots_on_target": 5}
        out = _merge_per_side(a, b)
        assert out["shots_on_target"] == 5

    def test_richer_b_wins(self):
        a = {"dangerous_attacks": 10}
        b = {"dangerous_attacks": 18}
        out = _merge_per_side(a, b)
        assert out["dangerous_attacks"] == 18

    def test_richer_a_kept(self):
        a = {"dangerous_attacks": 22}
        b = {"dangerous_attacks": 14}
        out = _merge_per_side(a, b)
        assert out["dangerous_attacks"] == 22

    def test_non_numeric_keeps_a(self):
        a = {"formation": "4-3-3"}
        b = {"formation": "4-2-3-1"}
        out = _merge_per_side(a, b)
        assert out["formation"] == "4-3-3"

    def test_handles_none_inputs(self):
        assert _merge_per_side(None, None) == {}
        assert _merge_per_side(None, {"x": 1}) == {"x": 1}
        assert _merge_per_side({"x": 1}, None) == {"x": 1}

    def test_string_zero_in_a_replaced(self):
        a = {"corners": "0"}
        b = {"corners": 3}
        out = _merge_per_side(a, b)
        assert out["corners"] == 3

    def test_mixed_payload(self):
        """Real-ish scenario: API-Sports has shots, BetsAPI has xG."""
        a = {"shots_on_target": 5, "dangerous_attacks": 28, "xg": 0}
        b = {"shots_on_target": 4, "xg": 1.2, "corners": 6}
        out = _merge_per_side(a, b)
        assert out["shots_on_target"] == 5    # A richer, keep
        assert out["dangerous_attacks"] == 28
        assert out["xg"] == 1.2               # A had zero, B wins
        assert out["corners"] == 6            # only B had it


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
