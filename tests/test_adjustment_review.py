"""The grade adjustment: always in order, explained, and reviewed (2.22.0).

Reported: *"The grade adjustment is giving some illogical results. A student
that has a lower allocation receives less of an adjustment than a student with
a higher allocation. Please review the grading adjustment and perhaps provide a
detailed explanation of the grading adjustment in the instructor report and
note any adjustments that should cause concern."*

Cause: each adjustment was multiplied by two per-student weights, agreement A
and comment support Q. Students who contribute little tend to get short
comments ("did little") — low Q — so their deduction shrank most: given 40%
less than the team average, one lost 2%; a teammate given 5% less lost 5%.
The weights are now reported rather than applied (an option keeps them).

Run with:  python -m pytest tests/ -q
"""
from __future__ import annotations

import os
import random
import sys

import pandas as pd
import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from peerparley import pdfgen  # noqa: E402
from peerparley.grading import (  # noqa: E402
    GradeSettings, apply_overrides, compute, explain_adjustment,
    results_to_frame, review_adjustments,
)

GOOD = ("Rebuilt the financial model after the data changed and walked us "
        "through every assumption in Tuesday's meeting.")


def team(gives: dict, about: dict | None = None, team_id="1") -> pd.DataFrame:
    rows = []
    for ev, to in gives.items():
        for ee, pts in to.items():
            rows.append({"evaluator": ev, "evaluator_key": ev.lower(),
                         "evaluator_team": team_id, "evaluatee": ee,
                         "evaluatee_key": ee.lower(), "points": pts,
                         "public_comment": (about or {}).get(ee, GOOD)})
    return pd.DataFrame(rows)


# The reported situation: Cid is given far less than anyone, but his
# teammates wrote only "did little" about him; Eve is given a little less.
REPORTED = {"Ann": {"Bob": 35, "Cid": 10, "Dee": 30, "Eve": 25},
            "Bob": {"Ann": 30, "Cid": 20, "Dee": 25, "Eve": 25},
            "Cid": {"Ann": 30, "Bob": 30, "Dee": 20, "Eve": 20},
            "Dee": {"Ann": 30, "Bob": 30, "Cid": 15, "Eve": 25},
            "Eve": {"Ann": 30, "Bob": 30, "Cid": 15, "Dee": 25}}
THIN = {"Cid": "did little"}


def _by(teams):
    return {m.name: m for t in teams for m in t.members}


def test_the_reported_case_is_in_order_now():
    m = _by(compute(team(REPORTED, THIN), GradeSettings()))
    assert m["Cid"].peer_ratio < m["Eve"].peer_ratio
    assert m["Cid"].signed_pct < m["Eve"].signed_pct      # used to be −2 vs −5
    assert m["Cid"].signed_pct == -30          # sensitivity 0.75 × −40%


def test_the_old_behaviour_is_an_option_and_is_flagged_when_out_of_order():
    st = GradeSettings(rounding_step=1, use_confidence_weights=True)
    teams = review_adjustments(apply_overrides(
        compute(team(REPORTED, THIN), st), {}), st)
    m = _by(teams)
    assert m["Cid"].individual_score > m["Eve"].individual_score  # the inversion
    assert any(c.startswith("Out of order") and "Eve" in c
               for c in m["Cid"].concerns), m["Cid"].concerns


@pytest.mark.parametrize("settings", [
    GradeSettings(),
    GradeSettings(rounding_step=1),
    GradeSettings(rounding_mode="down"),
    GradeSettings(max_multiplier=1.10, sensitivity_B=0.5),
    GradeSettings(normalize_raters=True),
], ids=["defaults", "1pct", "down", "bonus", "normalized"])
def test_a_lower_peer_factor_never_earns_a_better_grade(settings):
    rnd = random.Random(7)
    for trial in range(60):
        names = [f"S{i}" for i in range(rnd.choice([3, 4, 5, 6]))]
        gives = {}
        for ev in names:
            others = [n for n in names if n != ev]
            raw = [rnd.uniform(0.2, 3.0) for _ in others]
            gives[ev] = {n: round(100 * r / sum(raw)) for n, r in zip(others, raw)}
        about = {n: rnd.choice(["", "did little", "ok", GOOD]) for n in names}
        for t in compute(team(gives, about), settings):
            ms = sorted(t.members, key=lambda m: m.peer_ratio)
            for a, b in zip(ms, ms[1:]):
                if a.peer_ratio < b.peer_ratio - 1e-9:
                    assert a.individual_score <= b.individual_score + 1e-9, (
                        trial, a.name, a.peer_ratio, a.individual_score,
                        b.name, b.peer_ratio, b.individual_score)


def test_the_explanation_shows_the_arithmetic():
    st = GradeSettings()
    m = _by(compute(team(REPORTED, THIN), st))
    text = explain_adjustment(m["Cid"], st)
    for bit in ("$10, $20, $15 and $15", "$15.0 on average",
                "team average of $25.0", "peer factor is 0.60",
                "sensitivity 0.75 × (0.60 − 1) = -30.0%", "Score 70 of 100"):
        assert bit in text, (bit, text)
    ann = explain_adjustment(m["Ann"], st)
    assert "Capped at +0%" in ann and "no increase above the team score" in ann
    eve = explain_adjustment(m["Eve"], st)
    assert "Score 95 of 100" in eve


def test_the_explanation_names_rounding_weights_and_overrides():
    st = GradeSettings(use_confidence_weights=True)
    m = _by(compute(team(REPORTED, THIN), st))
    text = explain_adjustment(m["Cid"], st)
    assert "agreement" in text and "comment support" in text
    assert "Rounded by the rule for deductions (nearest, 5% steps)" in text
    o = _by(apply_overrides(compute(team(REPORTED, THIN), GradeSettings()),
                            {"cid": {"adjust": -20}}))
    assert "You overrode this to -20%" in explain_adjustment(o["Cid"], GradeSettings())


def _review(gives, about=None, settings=None, overrides=None, self_evals=None):
    st = settings or GradeSettings()
    teams = compute(team(gives, about), st, self_evals=self_evals)
    return _by(review_adjustments(apply_overrides(teams, overrides or {}), st))


def _has(m, tag):
    return any(c.startswith(tag) for c in m.concerns)


def test_concerns_large_deduction_and_little_support():
    m = _review(REPORTED, THIN)
    assert _has(m["Cid"], "Large deduction")
    assert _has(m["Cid"], "Little written support")
    assert not _has(m["Ann"], "Large deduction")


def test_concern_one_rater_decides_it():
    m = _review(REPORTED, THIN)
    # Eve's −5% comes entirely from the one teammate who gave her $20.
    assert _has(m["Eve"], "One rater decides it"), m["Eve"].concerns


def test_concern_raters_disagreed_and_cap():
    gives = {"Ann": {"Bob": 60, "Cid": 2, "Dee": 38},
             "Bob": {"Ann": 40, "Cid": 50, "Dee": 10},
             "Cid": {"Ann": 45, "Bob": 45, "Dee": 10},
             "Dee": {"Ann": 45, "Bob": 45, "Cid": 10}}
    m = _review(gives, settings=GradeSettings(min_multiplier=0.8))
    assert _has(m["Cid"], "Raters disagreed"), m["Cid"].concerns
    assert _has(m["Dee"], "At the cap"), m["Dee"].concerns


def test_concern_borderline_rounding_and_override():
    gives = {"Ann": {"Bob": 34, "Cid": 33, "Dee": 33},
             "Bob": {"Ann": 31, "Cid": 34, "Dee": 35},
             "Cid": {"Ann": 31, "Bob": 34, "Dee": 35},
             "Dee": {"Ann": 31, "Bob": 33, "Cid": 36}}
    m = _review(gives, settings=GradeSettings(sensitivity_B=1.0))
    assert any(_has(x, "Borderline rounding") for x in m.values()), \
        {k: v.concerns for k, v in m.items()}
    o = _review(REPORTED, THIN, overrides={"ann": {"adjust": -10}})
    assert _has(o["Ann"], "Overridden")


def test_concern_no_peer_input():
    gives = {"Ann": {"Bob": 50, "Cid": 50}, "Bob": {"Ann": 50, "Cid": 50},
             "Cid": {"Ann": 50, "Bob": 50}}
    df = team(gives)
    df = pd.concat([df, pd.DataFrame([{
        "evaluator": "Dee", "evaluator_key": "dee", "evaluator_team": "1",
        "evaluatee": "Dee", "evaluatee_key": "dee", "points": float("nan"),
        "public_comment": ""}])], ignore_index=True)
    st = GradeSettings()
    m = _by(review_adjustments(apply_overrides(compute(df, st), {}), st))
    assert _has(m["Dee"], "No peer input")
    assert "No teammate evaluated Dee" in explain_adjustment(m["Dee"], st)


def test_the_table_has_a_review_column():
    m = _review(REPORTED, THIN)
    teams = [type("T", (), {"team": "1", "members": list(m.values())})()]
    frame = results_to_frame(teams)
    row = dict(zip(frame["Name"], frame["Review"]))
    assert "Large deduction" in row["Cid"]


def test_the_summary_pdf_explains_and_lists_concerns():
    fitz = pytest.importorskip("fitz")
    st = GradeSettings()
    teams = review_adjustments(apply_overrides(
        compute(team(REPORTED, THIN), st), {}), st)
    pdf = pdfgen.build_section_summary_pdf(teams, "QA101", "1", settings=st)
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        text = " ".join(p.get_text() for p in doc)
    text = " ".join(text.split())
    assert "Adjustments to review" in text
    assert "How each adjustment was reached" in text
    assert "Large deduction" in text
    assert "peer factor is 0.60" in text
    assert "reported, not applied" in text


# --------------------------------------------------------------------------- #
# Rounding set separately for increases and deductions (2.23.0)
# --------------------------------------------------------------------------- #
# Requested: "a different rounding capability when moving the score up
# (similar to moving it down) but they should be independent."

def test_increases_and_deductions_round_independently():
    from peerparley.grading import round_adjustment
    st = GradeSettings(rounding_step=1, rounding_mode="nearest",
                       increase_rounding_step=5, increase_rounding_mode="down")
    assert round_adjustment(-3.4, st) == -3          # deduction: 1%, nearest
    assert round_adjustment(-3.6, st) == -4
    assert round_adjustment(3.4, st) == 0            # increase: 5%, down
    assert round_adjustment(7.9, st) == 5
    st2 = GradeSettings(rounding_step=5, rounding_mode="down",
                        increase_rounding_step=1, increase_rounding_mode="up")
    assert round_adjustment(-0.4, st2) == -5         # deduction: 5%, down
    assert round_adjustment(0.2, st2) == 1           # increase: 1%, up
    assert round_adjustment(0.0, st2) == 0


def test_a_rule_never_rounds_across_zero():
    from peerparley.grading import round_adjustment
    st = GradeSettings(rounding_step=5, rounding_mode="up",
                       increase_rounding_step=5, increase_rounding_mode="down")
    assert round_adjustment(-2.0, st) == 0           # up for a deduction: to 0
    assert round_adjustment(2.0, st) == 0            # down for an increase: to 0
    assert str(round_adjustment(-2.0, st)) == "0.0"  # never "-0"


def test_the_increase_rule_reaches_the_grade():
    gives = {"Ann": {"Bob": 30, "Cid": 40, "Dee": 30},
             "Bob": {"Ann": 37, "Cid": 33, "Dee": 30},
             "Cid": {"Ann": 37, "Bob": 33, "Dee": 30},
             "Dee": {"Ann": 37, "Bob": 33, "Cid": 30}}
    base = dict(max_multiplier=1.20, sensitivity_B=1.0, rounding_step=1,
                rounding_mode="nearest")
    a = _by(compute(team(gives), GradeSettings(**base, increase_rounding_step=1,
                                              increase_rounding_mode="nearest")))
    b = _by(compute(team(gives), GradeSettings(**base, increase_rounding_step=5,
                                              increase_rounding_mode="up")))
    assert a["Ann"].signed_pct > 0 and b["Ann"].signed_pct % 5 == 0
    assert b["Ann"].signed_pct >= a["Ann"].signed_pct
    # Deductions are untouched by the increase rule.
    assert a["Dee"].signed_pct == b["Dee"].signed_pct < 0
    st = GradeSettings(**base, increase_rounding_step=5,
                       increase_rounding_mode="up")
    assert "rule for increases (up, 5% steps)" in explain_adjustment(b["Ann"], st)


@pytest.mark.parametrize("settings", [
    GradeSettings(max_multiplier=1.10, increase_rounding_step=5,
                  increase_rounding_mode="up", rounding_step=1,
                  rounding_mode="down"),
    GradeSettings(max_multiplier=1.10, increase_rounding_step=1,
                  increase_rounding_mode="down", rounding_step=5,
                  rounding_mode="up"),
], ids=["up5-down1", "down1-up5"])
def test_mixed_rounding_keeps_teams_in_order(settings):
    test_a_lower_peer_factor_never_earns_a_better_grade(settings)
