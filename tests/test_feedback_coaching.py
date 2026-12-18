"""Comprehensive feedback scoring, coaching, and the redesigned student report.

Requested (2.25.0): *"put the following selection in a drop down How to score
the feedback each student wrote / Rough … / Quality … - and allow for a
comprehensive evaluation with feedback. In this new option feedback include
specific examples and ways to improve the feedback to make it more meaningful
… The scoring of feedback should be based on an allocation of points that the
instructor inputs (for all options …) … The final report should give a clear
indication of the peer performance score and the peer feedback score (with
explanations of each - do not reveal how they were calculated). Make changes
to the student report to make it more informative and helpful with quality
graphics."* Plus: the instructor can see the team contribution report on
Results & reports.

Run with:  python -m pytest tests/ -q
"""
from __future__ import annotations

import os
import sys

import pandas as pd
import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from peerparley import coach_ai, feedback_coach, pdfgen, survey  # noqa: E402
from peerparley.grading import GradeSettings, compute, ROUGH_TIERS  # noqa: E402
from peerparley.vault import Vault  # noqa: E402

GOOD = {
    "Bob": ("Bob built the survey and analysed the results, which gave us the "
            "data for section 3.",
            "Next time could you share drafts a day earlier so I can review them?"),
    "Cid": ("Cid organised our meetings and kept the timeline, so we never "
            "missed a deadline.",
            "I wish you had spoken up more in brainstorming; what if you led one "
            "session?"),
    "Dee": ("Dee wrote the financial model, which made our recommendation "
            "credible.",
            "It would help if you explained the assumptions to the team before "
            "the presentation."),
    "Ann": ("Ann researched the competitors and wrote the market section, "
            "which shaped our strategy.",
            "Could you start the research a week earlier next time?"),
}


def _rows(written, points=None):
    rows = []
    for ev, to in written.items():
        for ee, (c, i) in to.items():
            rows.append(dict(
                evaluator=ev, evaluator_key=ev.lower(), evaluator_team="1",
                evaluatee=ee, evaluatee_key=ee.lower(),
                points=(points or {}).get(ev, {}).get(ee, 100 / 3),
                public_comment=(c + " " + i).strip(),
                contribution_text=c, improve_text=i,
                r0=5, r1=5, r2=5, r3=5, rank=2))
    return pd.DataFrame(rows)


NAMES = ["Ann", "Bob", "Cid", "Dee"]


def _team(kind):
    """Ann writes `kind` feedback; everyone else writes good feedback."""
    written = {}
    for ev in NAMES:
        to = {}
        for ee in NAMES:
            if ee == ev:
                continue
            if ev == "Ann" and kind == "vague":
                to[ee] = ("good", "")
            elif ev == "Ann" and kind == "copied":
                to[ee] = ("Great teammate, always reliable.", "Keep it up.")
            elif ev == "Ann" and kind == "harsh":
                to[ee] = (f"{ee} is lazy and never did anything for the project.", "")
            else:
                to[ee] = GOOD[ee]
        written[ev] = to
    pts = {"Ann": {"Bob": 40, "Cid": 35, "Dee": 25}}
    return _rows(written, pts)


def _ann(kind, scoring="comprehensive", max_points=10):
    teams = compute(_team(kind), GradeSettings(response_scoring=scoring,
                                               max_comment_points=max_points))
    return next(m for t in teams for m in t.members if m.name == "Ann")


def _text(pdf: bytes) -> str:
    import fitz
    return "\n".join(p.get_text() for p in fitz.open(stream=pdf, filetype="pdf"))


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #
def test_good_feedback_scores_high_and_has_no_rework_example():
    m = _ann("good")
    assert m.response_points >= 8
    assert m.coaching["submitted"] and m.coaching["best"]
    assert m.coaching["weakest"] is None
    assert len(m.coaching["strengths"]) >= 3


def test_vague_feedback_scores_low_with_tips_and_a_quote_to_rework():
    m = _ann("vague")
    assert m.response_points <= 2
    assert m.coaching["weakest"]["quote"] == "good"
    assert any("specific" in t.lower() for t in m.coaching["tips"])
    assert any("impact" in t.lower() for t in m.coaching["tips"])
    assert 1 <= len(m.coaching["tips"]) <= 5


def test_copy_pasted_feedback_counts_once():
    m = _ann("copied")
    crit = feedback_coach.criteria_dict(m.coaching)
    assert crit["coverage"] == pytest.approx(1 / 3, abs=0.01)
    assert any("each comment for that person" in t for t in m.coaching["tips"])


def test_judging_the_person_is_flagged_but_praise_with_never_is_not():
    harsh = _ann("harsh")
    assert feedback_coach.criteria_dict(harsh.coaching)["respectful"] < 0.6
    assert "behaviour, not the person" in harsh.coaching["tips"][0]
    good = _ann("good")       # "we never missed a deadline" is praise
    assert feedback_coach.criteria_dict(good.coaching)["respectful"] >= 0.8


def test_no_submission_scores_zero_with_a_nudge():
    df = _team("good")
    df = df[df.evaluator != "Ann"]
    teams = compute(df, GradeSettings(response_scoring="comprehensive"))
    m = next(m for t in teams for m in t.members if m.name == "Ann")
    assert m.response_points == 0
    assert m.coaching["submitted"] is False
    assert "Submit your peer evaluation" in m.coaching["tips"][0]


@pytest.mark.parametrize("scoring", ["rough", "quality", "comprehensive"])
def test_every_method_scores_out_of_the_instructors_points(scoring):
    for mx in (10, 25):
        m = _ann("good", scoring, mx)
        assert m.response_max == mx
        assert 0 <= m.response_points <= mx


def test_rough_tiers_are_shares_of_the_instructors_points():
    assert ROUGH_TIERS == {"none": 0.0, "minimal": 0.5, "some": 0.7,
                           "constructive": 1.0} or set(ROUGH_TIERS.values()) == {
        0.0, 0.5, 0.7, 1.0}
    m = _ann("good", "rough", 20)
    assert m.response_points == 20


def test_coaching_only_under_comprehensive():
    assert _ann("good", "rough").coaching is None
    assert _ann("good", "quality").coaching is None


def test_comments_for_the_model_have_no_names():
    m = _ann("good")
    blob = " ".join(c["text"] for c in m.coaching["comments"])
    for n in ("Bob", "Cid", "Dee"):
        assert n not in blob
    assert "a teammate" in blob


# --------------------------------------------------------------------------- #
# The student report
# --------------------------------------------------------------------------- #
def test_report_shows_both_scores_with_explanations_and_no_arithmetic():
    m = _ann("vague")
    txt = _text(pdfgen.build_individual_pdf(m, "1", "MGT 490C"))
    assert "Peer performance score" in txt and "Peer feedback score" in txt
    assert f"out of {m.response_max} points" in txt
    assert "out of a team score of" in txt
    assert "Points for the feedback you wrote" in txt
    # how it was calculated stays out of the student's report
    for word in ("multiplier", "sensitivity", "weight", "formula", "Q score",
                 "Written-comment support", "%  of the feedback criteria"):
        assert word not in txt


def test_report_coaching_section_with_own_words():
    m = _ann("vague")
    txt = _text(pdfgen.build_individual_pdf(m, "1", "MGT 490C"))
    assert "Your feedback to your teammates" in txt
    assert "one to rework" in txt and "\u201cgood\u201d" in txt
    assert "To make your feedback more useful next time" in txt
    assert "I like" in txt and "I wish" in txt and "What if" in txt
    assert "Not yet" in txt


def test_report_coaching_can_be_switched_off():
    m = _ann("vague")
    txt = _text(pdfgen.build_individual_pdf(m, "1", "X", report={"coaching": False}))
    assert "Your feedback to your teammates" not in txt


def test_report_scores_can_be_switched_off():
    m = _ann("good")
    txt = _text(pdfgen.build_individual_pdf(
        m, "1", "X", report={"grade_adjustment": False, "response_quality": False}))
    assert "Peer performance score" not in txt
    assert "Peer feedback score" not in txt


def test_rough_report_gets_general_feedback_habits():
    m = _ann("vague", "rough")
    txt = _text(pdfgen.build_individual_pdf(m, "1", "X"))
    assert "Making your feedback count" in txt
    assert "Your feedback to your teammates" not in txt


def test_approved_ai_coaching_prints_and_unapproved_does_not():
    teams = compute(_team("vague"), GradeSettings(response_scoring="comprehensive"))
    ann = next(m for t in teams for m in t.members if m.name == "Ann")
    drafts = {ann.key: {"text": "Name one thing each teammate did.",
                        "approved": False, "fp": coach_ai.fingerprint(ann.coaching)}}
    members = [m for t in teams for m in t.members]
    assert coach_ai.approved(drafts, members) == {}
    drafts[ann.key]["approved"] = True
    coach_ai.attach(teams, coach_ai.approved(drafts, members))
    txt = _text(pdfgen.build_individual_pdf(ann, "1", "X"))
    assert "Coaching on your feedback" in txt
    assert "Name one thing each teammate did." in txt


def test_out_of_date_ai_coaching_is_not_used():
    ann = _ann("vague")
    drafts = {ann.key: {"text": "old", "approved": True, "fp": "stale"}}
    assert coach_ai.approved(drafts, [ann]) == {}


def test_long_reports_break_pages_cleanly():
    m = _ann("vague")
    m.improvements = ["A long suggestion about the work. " * 6] * 8
    m.contributions = ["A long note on what they valued. " * 6] * 8
    import fitz
    doc = fitz.open(stream=pdfgen.build_individual_pdf(m, "1", "X"), filetype="pdf")
    assert doc.page_count >= 2
    for page in doc:
        for b in page.get_text("blocks"):
            assert b[3] <= page.rect.height - 20      # nothing off the bottom


# --------------------------------------------------------------------------- #
# AI coaching: prompt contents and storage
# --------------------------------------------------------------------------- #
class _FakeClient:
    def __init__(self):
        self.calls = []

    def complete(self, system, user, max_tokens=None, json_mode=False):
        self.calls.append((system, user))
        return "  You wrote something for everyone.  "


def test_ai_prompt_carries_only_own_anonymised_comments():
    teams = compute(_team("good"), GradeSettings(response_scoring="comprehensive"))
    ann = next(m for t in teams for m in t.members if m.name == "Ann")
    ann.confidential_comments = ["SECRET NOTE"]
    fake = _FakeClient()
    out = coach_ai.draft(fake, ann.coaching)
    assert out == "You wrote something for everyone."
    system, user = fake.calls[0]
    for leak in ("Bob", "Cid", "Dee", "SECRET NOTE", "researched the competitors"):
        assert leak not in user          # names, confidential, comments about Ann
    assert "Never mention scores" in system


def test_ai_coaching_round_trips_through_the_vault_and_is_deleted_with_survey(
        tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from peerparley import vault as vmod
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FERNET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("VAULT_BACKEND", "local")
    monkeypatch.setenv("VAULT_FOLDER", "coach")
    vmod.clear_cache()
    try:
        v = Vault()
        slug = survey.slugify("MGT 490C", "1")
        ok, err = coach_ai.save(v, slug, {"ann": {"text": "x", "approved": True,
                                                  "fp": "f"}})
        assert ok, err
        got, err = coach_ai.load(v, slug)
        assert got["ann"]["text"] == "x" and not err
        assert coach_ai.key(slug) in survey.survey_objects(v, slug)
        folder = tmp_path / "vault_cache" / "coach"
        raw = b"".join(f.read_bytes() for f in folder.iterdir())
        assert b"approved" not in raw         # encrypted at rest
    finally:
        vmod.clear_cache()


def test_the_real_page(tmp_path):
    """The dropdown, the coaching panel, the team sheet preview and AI coaching
    approval, driven in the real app (tests/_coaching_app.py), in a separate
    process because Streamlit's secrets are process-wide."""
    import subprocess
    done = subprocess.run(
        [sys.executable, os.path.join(REPO, "tests", "_coaching_app.py"),
         str(tmp_path / "app")], capture_output=True, text=True, timeout=900,
        cwd=REPO)
    assert "FAILURES: none" in done.stdout, done.stdout[-4000:]
    assert done.returncode == 0, done.stdout[-4000:]
