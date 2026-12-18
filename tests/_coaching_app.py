"""Driver: comprehensive feedback scoring, coaching and the team sheet, in the
real app (2.25.0).

Checks, on the real page: the scoring choice is a dropdown with three
options; comprehensive scoring reaches the results; the Results tab shows the
coaching panel, the instructor's one-line view of a student's feedback, and a
team contribution report preview; and, with the AI feedback writer on (the
model replaced by a stand-in), coaching can be drafted, approved, and lands on
the results every report is built from.

Not named test_* on purpose: pytest must not collect it. It runs in a fresh
process, because Streamlit's secrets are a process-wide singleton.

Usage:  python tests/_coaching_app.py <working-dir>
"""
from __future__ import annotations

import hashlib
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

FAILURES: list = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS" if ok else "FAIL"), "-", name, ("| " + detail) if detail else "")
    if not ok:
        FAILURES.append(name)


GOOD = ("{who} rebuilt the model after the data changed, which let us finish "
        "the analysis a day early.")
NEXT = "Next time could you share the draft two days before the deadline?"


def main(workdir: str) -> int:
    os.makedirs(workdir, exist_ok=True)
    os.chdir(workdir)
    from cryptography.fernet import Fernet
    key = Fernet.generate_key().decode()
    os.environ.update(FERNET_KEY=key, VAULT_BACKEND="local",
                      VAULT_FOLDER="coach-tab")

    import pandas as pd
    from peerparley import survey
    from peerparley.vault import Vault

    rows = [{"First Name": f"F{t}{i}", "Last Name": f"L{t}{i}",
             "Email": f"s{t}{i}@example.edu", "Team": str(t)}
            for t in range(2) for i in range(4)]
    vault = Vault()
    slug, teams = survey.save_setup("QC201", "1", pd.DataFrame(rows),
                                    dict(survey.DEFAULT_SURVEY),
                                    vault=vault, owner="admin")
    for team, members in teams.items():
        for pos, me in enumerate(members):
            answers = {}
            for i in range(len(members)):
                answers[str(i)] = {
                    "ratings": [5, 6, 5, 6],
                    "rank": ["High performer", "Adequate performer",
                             "Low performer"][i % 3],
                    "contribution": (GOOD.format(who=members[i]["name"])
                                     if pos % 2 == 0 else "fine"),
                    "improve": NEXT if pos % 2 == 0 else "",
                }
                if i != pos:
                    answers[str(i)]["alloc"] = [40, 35, 25][
                        [j for j in range(len(members)) if j != pos].index(i)]
            survey.save_response(vault, slug, team, pos, {
                "slug": slug, "team": team, "pos": pos,
                "evaluator": me["name"],
                "evaluator_key": survey.name_key(me["name"]),
                "submitted": "2026-11-04T12:00:00+00:00",
                "members": answers,
                "self_contribution": f"I built section {pos + 1}.",
                "confidential": ""})

    long_df = survey.responses_to_long(vault, slug)
    self_evals = survey.self_evaluations(vault, slug)

    # The model is replaced by a stand-in: no network, and the call is seen.
    from peerparley import coach_ai, feedback_ai
    from peerparley.aiconfig import AISettings
    seen = []

    def fake_draft(client, coaching, max_tokens=600):
        seen.append(coaching)
        return "Name one thing each teammate did, and what it changed."

    coach_ai.draft = fake_draft
    feedback_ai.make_client = lambda settings, on_usage=None: object()
    AISettings.ready = lambda self: (True, "")

    from streamlit.testing.v1 import AppTest
    app = AppTest.from_file(os.path.join(REPO, "app.py"), default_timeout=600)
    app.secrets["fernet_key"] = key
    app.secrets["app_password_sha256"] = hashlib.sha256(b"pw").hexdigest()
    app.secrets["vault"] = {"backend": "local", "folder": "coach-tab"}
    app.session_state["pp_user"] = {"user": "admin", "name": "Admin",
                                    "role": "admin", "source": "secrets"}
    app.session_state["new_course"] = "QC201"
    app.session_state["new_eval"] = "1"
    app.session_state["long_df"] = long_df
    app.session_state["self_evals"] = self_evals
    app.session_state["survey_cfg"] = dict(survey.DEFAULT_SURVEY)
    from peerparley.grading import GradeSettings
    app.session_state["settings"] = GradeSettings(response_scoring="comprehensive",
                                                  max_comment_points=20)
    app.session_state["prev_team_sheet"] = True
    app.session_state["prev_student"] = True
    app.run()
    check("the page renders", not app.exception,
          str([str(e.value)[:300] for e in app.exception]))
    if app.exception:
        print("FAILURES:", FAILURES)
        return 1

    sb = [s for s in app.selectbox
          if s.label == "How to score the feedback each student wrote"]
    check("the scoring choice is a dropdown", len(sb) == 1)
    if sb:
        opts = list(sb[0].options)
        check("three options: rough, quality, comprehensive",
              len(opts) == 3 and opts[0].startswith("Rough")
              and opts[1].startswith("Quality")
              and opts[2].startswith("Comprehensive"), str(opts))
        check("the saved choice is selected", str(sb[0].value).startswith(
            "Comprehensive"), str(sb[0].value))
    nums = [n for n in app.number_input
            if n.label == "Points for the feedback each student writes"]
    check("the instructor sets the points", bool(nums) and nums[0].value == 20,
          str([n.value for n in nums]))

    S = app.session_state
    res = S["teams"]
    ms = [m for t in res for m in t.members]
    check("comprehensive scoring reaches the results",
          all(m.coaching is not None and m.response_max == 20 for m in ms))
    caps = " ".join(str(getattr(c, "value", "")) for c in app.caption)
    check("the Results tab explains the coaching",
          "Comprehensive scoring is on" in caps)
    check("the instructor sees how a student's feedback measured up",
          "Feedback they wrote:" in caps)
    check("a team contribution report can be picked",
          any(s.label == "Team" for s in app.selectbox))
    check("an AI-off note offers the optional coaching",
          "turn on the AI feedback writer" in caps)

    # ---- AI on: draft, approve, attached to the results -----------------
    S["ai_enabled"] = True
    app.run()
    check("the page renders with AI on", not app.exception,
          str([str(e.value)[:300] for e in app.exception]))
    btn = [b for b in app.button if str(b.label).startswith("Draft AI coaching")]
    check("a draft button is offered", bool(btn), str([b.label for b in app.button]))
    if btn:
        btn[0].click().run()
        check("drafting runs", not app.exception,
              str([str(e.value)[:300] for e in app.exception]))
        check("the model saw only anonymised own comments", seen and all(
            "F0" not in c.get("text", "") and "L0" not in c.get("text", "")
            for co in seen for c in co.get("comments", [])),
              str([c.get("comments") for c in seen[:1]]))
        caps = " ".join(str(getattr(c, "value", "")) for c in app.caption)
        check("drafts are counted, none approved yet", "0 approved" in caps, caps[-400:])
        res = app.session_state["teams"]
        check("unapproved drafts are not on the results",
              not any((m.coaching or {}).get("ai") for t in res for m in t.members))
        ok_all = [b for b in app.button if str(b.label).startswith("Approve all")]
        check("approve-all is offered", bool(ok_all))
        if ok_all:
            ok_all[0].click().run()
            res = app.session_state["teams"]
            withai = [m for t in res for m in t.members
                      if (m.coaching or {}).get("ai")]
            check("approved coaching is on the results every report uses",
                  len(withai) == len(seen), f"{len(withai)} of {len(seen)}")
            stored, err = coach_ai.load(Vault(), slug)
            check("drafts and approvals are stored, encrypted, per evaluation",
                  len(stored) == len(seen)
                  and all(d.get("approved") for d in stored.values()), err)

    # ---- switching back to rough ------------------------------------------
    sb = [s for s in app.selectbox
          if s.label == "How to score the feedback each student wrote"]
    if sb:
        sb[0].set_value(sb[0].options[0]).run()
        check("switching to rough renders", not app.exception)
        res = app.session_state["teams"]
        check("rough scoring drops the coaching",
              all(m.coaching is None for t in res for m in t.members))

    print("FAILURES:", ", ".join(FAILURES) or "none")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
