"""
Iter 61 — Journalist-style Expert Analysis generator.

Produces a ~350–450 word Markdown narrative that reads like a senior
football analyst wrote it. Zero AI-tell phrasing, transparent about
conflicting signals, sample-size caveats woven natively into prose.

Sections:
    1. Match Snapshot        — 1–2 sentence framing
    2. Form & Momentum       — recent runs, streaks, opponent-adjusted context
    3. Home vs Away          — venue split
    4. Head-to-Head          — dominance / rivalry / patterns
    5. Tactical Read         — clash + press/build/transition angle
    6. Key Factors           — data quality vetoes + hardening in human words
    7. Verdict               — bold pick + honest conviction level

Pure deterministic pipeline. Optional translation is layered on top by
`expert_translation.translate_commentary(...)`.
"""

from __future__ import annotations

import random
from typing import Any, Dict, List, Optional

# ── forbidden robotic phrases (asserted in tests) ──────────────────────────
_FORBIDDEN_SNIPPETS = (
    "as an ai",
    "it is worth noting",
    "it should be noted",
    "in conclusion",
    "furthermore",
    "moreover,",
    "in summary",
    "please note",
    "i cannot",
)


# ────────────────────────────────────────────────────────────────────────────
# Small helpers
# ────────────────────────────────────────────────────────────────────────────
def _num(x: Any, default: float = 0.0) -> float:
    try:
        if x is None:
            return default
        return float(x)
    except (TypeError, ValueError):
        return default


def _int(x: Any, default: int = 0) -> int:
    try:
        if x is None:
            return default
        return int(x)
    except (TypeError, ValueError):
        return default


def _form_streak(form_seq: str) -> Optional[str]:
    """Detect a hot/cold streak from a WWWDL-style string (most recent first)."""
    s = (form_seq or "").upper()
    if len(s) < 3:
        return None
    if s[:3] == "WWW":
        return "three straight wins"
    if s[:4] == "WWWW":
        return "a four-match winning run"
    if s[:3] == "LLL":
        return "three losses on the bounce"
    if s[:3] == "DDD":
        return "three straight draws"
    wins = s[:5].count("W")
    losses = s[:5].count("L")
    if wins >= 4:
        return "four wins in their last five"
    if losses >= 4:
        return "four defeats in their last five"
    if wins == 0 and len(s[:5]) >= 4:
        return "no wins in their last five"
    return None


def _pace_word(avg_goals: float) -> str:
    if avg_goals >= 3.4:
        return "wide-open"
    if avg_goals >= 2.75:
        return "goal-heavy"
    if avg_goals >= 2.2:
        return "moderately open"
    if avg_goals >= 1.5:
        return "tight"
    return "low-tempo"


def _conviction_word(conf: float, dampened: bool) -> str:
    if dampened:
        return "cautious lean"
    if conf >= 78:
        return "high-conviction call"
    if conf >= 65:
        return "confident pick"
    if conf >= 55:
        return "measured lean"
    return "coin-flip lean"


def _pick_from_probs(probs: Dict[str, Any], hn: str, an: str) -> Dict[str, Any]:
    p_home = _num(probs.get("home")) * 100
    p_draw = _num(probs.get("draw")) * 100
    p_away = _num(probs.get("away")) * 100
    trio = [("home", p_home, hn), ("draw", p_draw, "the draw"), ("away", p_away, an)]
    trio.sort(key=lambda t: t[1], reverse=True)
    top = trio[0]
    gap = top[1] - trio[1][1]
    return {
        "key": top[0],
        "label": top[2],
        "confidence": top[1],
        "gap_pp": gap,
        "p_home": p_home,
        "p_draw": p_draw,
        "p_away": p_away,
    }


# ────────────────────────────────────────────────────────────────────────────
# Section builders
# ────────────────────────────────────────────────────────────────────────────
def _snapshot(hn: str, an: str, league: Optional[str], venue: Optional[str],
              pick: Dict[str, Any]) -> str:
    league = (league or "").strip()
    venue = (venue or "").strip()
    lead_phrases = [
        f"**{hn}** host **{an}**",
        f"**{hn}** welcome **{an}**",
        f"**{hn}** meet **{an}**",
    ]
    lead = random.choice(lead_phrases)
    where = f" at {venue}" if venue and venue.lower() not in {"unknown", "n/a", ""} else ""
    comp = f" in {league}" if league else ""
    if pick["gap_pp"] >= 20:
        angle = f"with the numbers leaning firmly toward {pick['label']}"
    elif pick["gap_pp"] >= 8:
        angle = f"with a modest edge to {pick['label']}"
    else:
        angle = "with the model treating this as genuinely tight"

    # Second, framing sentence — sets up the storyline.
    if pick["gap_pp"] >= 20:
        frame = (
            "Everything on the sheet points one way, but the fixture still needs an "
            "hour and a half of football to sign off on it — the question is whether "
            "the underdog can drag it into the mud."
        )
    elif pick["gap_pp"] >= 8:
        frame = (
            "There is a lean, not a lock. The model has picked a side, and the story "
            "beneath the number is what tells you how firmly to lean with it."
        )
    else:
        frame = (
            "Two sides essentially at the same address, and the winner will almost "
            "certainly be decided by the moment — a set-piece, a substitution, a lapse."
        )
    return f"{lead}{where}{comp}, {angle}. {frame}"


def _form_momentum(hn: str, an: str, hf: Dict[str, Any], af: Dict[str, Any]) -> str:
    h_form = str(hf.get("form_string") or hf.get("form") or "").upper()[:5]
    a_form = str(af.get("form_string") or af.get("form") or "").upper()[:5]
    h_mp = _int(hf.get("matches_played"))
    a_mp = _int(af.get("matches_played"))
    h_wp = _num(hf.get("win_percentage"))
    a_wp = _num(af.get("win_percentage"))

    parts: List[str] = []

    # Home line
    h_streak = _form_streak(h_form)
    if h_streak:
        parts.append(f"{hn} arrive on **{h_streak}** ({h_form or '—'}), and their {h_wp:.0f}% win rate says the shape is real.")
    elif h_mp >= 5:
        parts.append(f"{hn} are running at **{h_wp:.0f}%** wins over {h_mp} matches, with a {h_form or '—'} snapshot of recent nights.")
    else:
        parts.append(f"{hn} have only **{h_mp} settled matches** on the ledger, so their {h_wp:.0f}% headline number carries a real asterisk.")

    # Away line
    a_streak = _form_streak(a_form)
    if a_streak:
        parts.append(f"{an} answer with **{a_streak}** ({a_form or '—'}) and a {a_wp:.0f}% clip — form the pundits are talking about.")
    elif a_mp >= 5:
        parts.append(f"{an} sit at **{a_wp:.0f}%** across {a_mp} outings, most recently {a_form or '—'}.")
    else:
        parts.append(f"{an} bring a **{a_mp}-match sample**, which is thin enough that their {a_wp:.0f}% rate needs seasoning.")

    # Momentum swing narrative
    delta = h_wp - a_wp
    if delta >= 25:
        parts.append(f"On paper, momentum is decisively with {hn}.")
    elif delta <= -25:
        parts.append(f"Momentum is running the other way — {an} look the fitter side coming in.")
    elif abs(delta) <= 8 and (h_mp >= 4 or a_mp >= 4):
        parts.append("Neither side has grabbed the form book by the throat lately.")
    return " ".join(parts)


def _home_vs_away(hn: str, an: str, hf: Dict[str, Any], af: Dict[str, Any]) -> str:
    h_gs = _num(hf.get("home_avg_scored") or hf.get("avg_goals_scored"))
    h_gc = _num(hf.get("home_avg_conceded") or hf.get("avg_goals_conceded"))
    a_gs = _num(af.get("away_avg_scored") or af.get("avg_goals_scored"))
    a_gc = _num(af.get("away_avg_conceded") or af.get("avg_goals_conceded"))
    h_cs = _num(hf.get("clean_sheet_percentage"))
    a_cs = _num(af.get("clean_sheet_percentage"))

    lines: List[str] = []
    lines.append(
        f"At home, {hn} score **{h_gs:.2f}** and concede **{h_gc:.2f}** per game; "
        f"on the road, {an} manage **{a_gs:.2f}** for and **{a_gc:.2f}** against."
    )
    if h_gs and a_gc and h_gs - a_gc >= 0.4:
        lines.append(f"That is a matchup {hn}'s attack should relish, and the pressure on the visitors will start early.")
    elif a_gs and h_gc and a_gs - h_gc >= 0.4:
        lines.append(f"That is precisely the profile {an} have punished on the road this season, and the away side will fancy their chances of biting first.")
    elif h_cs >= 45 or a_cs >= 45:
        stronger = hn if h_cs >= a_cs else an
        lines.append(f"{stronger}'s clean-sheet rate is the standout defensive number in this fixture, and it will shape how open the game feels.")
    else:
        lines.append("Neither side has a defensive number that jumps off the page, so expect both benches to plan around limiting the other's transitions.")

    # Second angle: clean-sheet / goal-line texture
    if h_cs and a_cs:
        lines.append(
            f"{hn} keep a clean sheet in **{h_cs:.0f}%** of home matches; {an} manage it in **{a_cs:.0f}%** on the road — "
            f"useful shorthand for whether this game trends open or compact."
        )
    return " ".join(lines)


def _head_to_head(hn: str, an: str, h2h: Dict[str, Any]) -> Optional[str]:
    if not h2h:
        return None
    n = _int(h2h.get("total_meetings") or h2h.get("_sample_size"))
    if n < 2:
        if n == 1:
            return (
                f"With just **one prior meeting** on record, head-to-head is more anecdote than trend — "
                f"the model treats it as background noise."
            )
        return None

    hw = _int(h2h.get("home_wins") or h2h.get("team1_wins"))
    aw = _int(h2h.get("away_wins") or h2h.get("team2_wins"))
    dr = _int(h2h.get("draws"))
    avg_g = _num(h2h.get("avg_goals") or h2h.get("avg_goals_per_game"))
    btts = _num(h2h.get("btts_percentage"))

    parts: List[str] = []
    if hw > aw and hw >= max(2, n // 2 + 1):
        parts.append(f"Across **{n} meetings**, {hn} lead the head-to-head **{hw}–{dr}–{aw}** — this is familiar ground.")
    elif aw > hw and aw >= max(2, n // 2 + 1):
        parts.append(f"Historically, {an} own this fixture: **{hw}–{dr}–{aw}** across **{n} meetings**.")
    elif dr >= max(hw, aw):
        parts.append(f"The two sides have shared the spoils more often than not — **{dr} draws** in {n} games ({hw}–{dr}–{aw}).")
    else:
        parts.append(f"The head-to-head sits balanced at **{hw}–{dr}–{aw}** across {n} meetings.")

    if avg_g:
        parts.append(f"Total goals in those games averaged **{avg_g:.2f}** — a {_pace_word(avg_g)} pattern.")
    if btts >= 55:
        parts.append(f"Both teams scored in **{btts:.0f}%** of them.")
    elif btts and btts <= 30:
        parts.append(f"BTTS landed in only **{btts:.0f}%** of those meetings.")

    if n < 4:
        parts.append("Sample is small, so read the trend as flavour rather than a floor.")
    return " ".join(parts)


def _tactical_read(hn: str, an: str, hf: Dict[str, Any], af: Dict[str, Any],
                   tactical: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Prefer real tactical-matchup output when supplied; otherwise infer."""
    if tactical and isinstance(tactical, dict):
        notes = tactical.get("notes") or tactical.get("summary")
        if notes:
            first = notes[0] if isinstance(notes, list) else str(notes)
            return f"Tactically, {first}"

    h_gs = _num(hf.get("home_avg_scored") or hf.get("avg_goals_scored"))
    h_gc = _num(hf.get("home_avg_conceded") or hf.get("avg_goals_conceded"))
    a_gs = _num(af.get("away_avg_scored") or af.get("avg_goals_scored"))
    a_gc = _num(af.get("away_avg_conceded") or af.get("avg_goals_conceded"))

    if h_gs >= 1.8 and a_gc >= 1.5:
        return (
            f"{hn}'s home attack is prolific enough (**{h_gs:.2f} per game**) that {an}'s soft "
            f"road defence (**{a_gc:.2f} conceded**) looks like the pressure point. Expect chances early."
        )
    if a_gs >= 1.5 and h_gc >= 1.5:
        return (
            f"{an} carry a genuine away threat (**{a_gs:.2f} scored on the road**), and {hn}'s home "
            f"defence (**{h_gc:.2f} conceded**) has looked breakable — the game state is where this tilts."
        )
    if h_gc <= 0.9 and a_gc <= 0.9:
        return (
            "Both defences travel well and keep games compact. The tactical read is a chess match — "
            "first goal probably decides it."
        )
    return (
        f"Neither side has an obvious tactical mismatch to exploit; execution on set-pieces and "
        f"the middle-third battle will likely settle it."
    )


def _key_factors_section(key_factors: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    if not key_factors:
        return None
    picks = []
    for f in key_factors[:3]:
        name = (f.get("factor") or "").strip()
        desc = (f.get("description") or "").strip()
        if not name or not desc:
            continue
        # Trim trailing punctuation so it flows in a bullet
        if desc.endswith("."):
            desc = desc[:-1]
        picks.append(f"- **{name}** — {desc}.")
    return "\n".join(picks) if picks else None


def _hardening_line(veto: Optional[Dict[str, Any]]) -> Optional[str]:
    """Translate the veto object into a human sentence."""
    if not veto:
        return None
    dampen = _num(veto.get("dampen_pct"))
    if dampen <= 0:
        return None
    rules = veto.get("rules_fired") or []
    if rules:
        readable = ", ".join(r.replace("_", " ") for r in rules[:2])
        return (
            f"Our hardening layer trims the confidence by **{dampen:.1f} points** here — "
            f"the model flagged {readable}. Read this as a real signal, not a rounding note."
        )
    return f"Confidence has been trimmed by **{dampen:.1f} points** by our hardening layer to reflect data-quality gaps."


def _verdict(hn: str, an: str, pick: Dict[str, Any], veto: Optional[Dict[str, Any]]) -> str:
    dampened = bool(veto and _num(veto.get("dampen_pct")) > 0)
    conviction = _conviction_word(pick["confidence"], dampened)
    line1 = (
        f"Our model settles on **{pick['label']}** at **{pick['confidence']:.1f}%** — a {conviction}."
    )
    trio = (
        f"Full split: {hn} **{pick['p_home']:.1f}%** · Draw **{pick['p_draw']:.1f}%** · "
        f"{an} **{pick['p_away']:.1f}%**."
    )
    if pick["gap_pp"] < 5:
        note = (
            "Margins are wafer-thin — treat this as a punt only if the price offers "
            "value, and consider double chance if you want the exposure without the "
            "coin-flip risk."
        )
    elif dampened:
        note = (
            "Take the pick, size the stake down. The dampening is telling you why — "
            "the underlying evidence isn't dense enough to warrant a full-throttle play."
        )
    elif pick["confidence"] >= 75:
        note = (
            "The number and the story agree. Treat this as one of the cleaner reads "
            "on the card and price accordingly — the risk here is complacency, not the pick."
        )
    else:
        note = (
            "The lean is real; the conviction is measured. A staking plan that reflects "
            "the model's confidence — rather than chasing shorter prices — will do the work over time."
        )
    return f"{line1} {trio} {note}"


def _conflict_note(hn: str, an: str, hf: Dict[str, Any], af: Dict[str, Any],
                   h2h: Dict[str, Any], pick: Dict[str, Any]) -> Optional[str]:
    """Flag when H2H and form disagree with the pick, and reconcile."""
    h_wp = _num(hf.get("win_percentage"))
    a_wp = _num(af.get("win_percentage"))
    form_leader = hn if h_wp > a_wp + 8 else (an if a_wp > h_wp + 8 else None)

    hw = _int((h2h or {}).get("home_wins") or (h2h or {}).get("team1_wins"))
    aw = _int((h2h or {}).get("away_wins") or (h2h or {}).get("team2_wins"))
    n = _int((h2h or {}).get("total_meetings") or (h2h or {}).get("_sample_size"))
    if n < 3:
        return None
    h2h_leader = hn if hw >= aw + 2 else (an if aw >= hw + 2 else None)

    if form_leader and h2h_leader and form_leader != h2h_leader:
        picked = pick["label"]
        return (
            f"There is a real tension here: recent form points to **{form_leader}**, but the "
            f"head-to-head belongs to **{h2h_leader}**. The model's **{picked}** call lands on the "
            f"side of the stronger signal — read the caveats above before you press."
        )
    return None


# ────────────────────────────────────────────────────────────────────────────
# Public API
# ────────────────────────────────────────────────────────────────────────────
def build_expert_narrative(
    home_team: str,
    away_team: str,
    league: Optional[str],
    venue: Optional[str],
    home_form: Dict[str, Any],
    away_form: Dict[str, Any],
    h2h: Dict[str, Any],
    prediction_data: Dict[str, Any],
    key_factors: Optional[List[Dict[str, Any]]] = None,
    hardening_veto: Optional[Dict[str, Any]] = None,
    tactical: Optional[Dict[str, Any]] = None,
) -> str:
    """Return the full journalist-style Markdown analysis (English)."""
    hf = home_form or {}
    af = away_form or {}
    probs = (prediction_data or {}).get("probabilities") or {}
    pick = _pick_from_probs(probs, home_team, away_team)

    # Deterministic-ish seed keyed on the fixture so the same match always
    # renders the same opener but different matches feel varied.
    seed_material = f"{home_team}::{away_team}::{league or ''}"
    random.seed(hash(seed_material) & 0xFFFFFFFF)

    blocks: List[str] = []

    # Title
    blocks.append(f"## {home_team} vs {away_team}")

    # 1. Match Snapshot
    blocks.append("### Match Snapshot")
    blocks.append(_snapshot(home_team, away_team, league, venue, pick))

    # 2. Form & Momentum
    blocks.append("### Form & Momentum")
    blocks.append(_form_momentum(home_team, away_team, hf, af))

    # 3. Home vs Away
    blocks.append("### Home vs Away")
    blocks.append(_home_vs_away(home_team, away_team, hf, af))

    # 4. Head-to-Head
    h2h_block = _head_to_head(home_team, away_team, h2h or {})
    if h2h_block:
        blocks.append("### Head-to-Head")
        blocks.append(h2h_block)

    # 5. Tactical Read
    tac = _tactical_read(home_team, away_team, hf, af, tactical)
    if tac:
        blocks.append("### Tactical Read")
        blocks.append(tac)

    # 6. Key Factors + hardening
    kf_body = _key_factors_section(key_factors)
    hard_line = _hardening_line(hardening_veto)
    if kf_body or hard_line:
        blocks.append("### Key Factors")
        if hard_line:
            blocks.append(hard_line)
        if kf_body:
            blocks.append(kf_body)

    # 7. Conflict note (only when signals disagree)
    conflict = _conflict_note(home_team, away_team, hf, af, h2h or {}, pick)
    if conflict:
        blocks.append("### Where the Signals Disagree")
        blocks.append(conflict)

    # 8. Verdict
    blocks.append("### Verdict")
    blocks.append(_verdict(home_team, away_team, pick, hardening_veto))

    text = "\n\n".join(blocks).strip()
    return text


def contains_forbidden_phrases(text: str) -> List[str]:
    """Used by tests to guarantee no robotic AI phrasing slips in."""
    low = (text or "").lower()
    return [snippet for snippet in _FORBIDDEN_SNIPPETS if snippet in low]
