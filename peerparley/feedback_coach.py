"""Comprehensive scoring of the feedback a student wrote — and coaching on it.

Requested (2.25.0): a third way to score the feedback each student writes,
"a comprehensive evaluation with feedback … specific examples and ways to
improve the feedback to make it more meaningful", so that PeerParley helps the
student give better feedback in future peer evaluations.

The criteria come from the guides the instructor supplied:

* Boud, *Giving and Receiving Feedback* — be specific (concrete, observable,
  with examples), realistic, descriptive and non-judgemental (about the work,
  not the person), direct, and positive about what you appreciate.
* *Giving and Receiving Feedback* workbook — be specific, explain the impact,
  suggest one or two actionable ways to improve.
* *A Guide for Collaborative Practice* (CORBS: clear, owned, regular,
  balanced, specific; Plus / Delta; Stop, Start, Continue, Improve).
* *Intentional Teamwork* — I Like / I Wish / What If.

Everything here is deterministic and offline: it reads only what the student
wrote about their teammates (never anything about them, never confidential
notes) and turns it into a score, per-criterion results, the student's own
strongest and weakest comment as examples, and concrete tips. The score never
touches the grade adjustment.
"""
from __future__ import annotations

import math
import re
from difflib import SequenceMatcher
from typing import Dict, List, Optional, Tuple

from .comments import score_comment

# --------------------------------------------------------------------------- #
# What each criterion looks for
# --------------------------------------------------------------------------- #
# Weights add to 1. Specific and a next step carry the most: they are the two
# things every one of the guides puts first.
CRITERIA: List[Tuple[str, str, float, str]] = [
    ("coverage", "Every teammate", 0.15,
     "a real comment for each teammate, written for that person"),
    ("specific", "Specific", 0.25,
     "names something concrete the teammate did"),
    ("impact", "Impact", 0.15,
     "says what difference it made to the team or the work"),
    ("next_step", "Next step", 0.20,
     "offers an actionable suggestion for next time"),
    ("balanced", "Balanced", 0.10,
     "recognises strengths as well as what could change"),
    ("respectful", "Owned & respectful", 0.10,
     "describes behaviour, not the person, in your own voice"),
    ("distinction", "Tells teammates apart", 0.05,
     "your ratings and points reflect real differences"),
]

MIN_WORDS = 4                 # below this a comment is not a comment
SPECIFIC_Q = 0.55             # score_comment Q at which a comment is specific
COPY_SIMILARITY = 0.85        # comments this alike are the same comment

_IMPACT = re.compile(
    r"\b(because|which (meant|made|helped|let|kept|saved|allowed)|so that|so we|"
    r"so the team|help(ed|s)? (us|the team|me|everyone)|made (it|us|the)|meant|"
    r"result(ed|s)?|led to|allow(ed|s)|enabl(ed|es)|sav(ed|es)|kept (us|the team)|"
    r"thanks to|impact|effect|as a result|without (him|her|them|you)|"
    r"contributed to|improv(ed|es) (our|the))\b", re.I)
_NEXT = re.compile(
    r"\b(next time|could|should|try|suggest|recommend|would (help|be|make)|"
    r"consider|i wish|what if|maybe|perhaps|going forward|in (the )?future|"
    r"keep (doing|up)|continue to|start|stop|work on|focus on|it would be)\b", re.I)
_OWNED = re.compile(r"\b(i|i'm|i've|i'd|my|me)\b", re.I)
# Verdicts on the person, and sweeping "always / never" generalisations about
# them. A bare "never" is not on the list: "we never missed a deadline" is
# praise.
_JUDGING = re.compile(
    r"\b(lazy|useless|terrible|awful|stupid|worthless|pathetic|annoying|rude|"
    r"selfish|incompetent|horrible|garbage|idiot|dumb|hopeless|bad attitude|"
    r"worst|always (late|absent|missing|lazy|complaining|rude)|"
    r"never (did|does|helped|helps|showed|shows|responded|responds|"
    r"contributed|contributes|came|comes|listened|listens)|"
    r"(did|does) (nothing|no work))\b", re.I)
_POSITIVE = re.compile(
    r"\b(thank|great|good|well|helpful|strong|excellent|appreciate|valued|"
    r"reliable|clear|thorough|creative|led|organized|organised|built|wrote|"
    r"designed|researched|presented|supported)\b", re.I)


def _words(text: str) -> int:
    return len((text or "").split())


def _quote(text: str, limit: int = 220) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= limit else t[: limit - 1].rsplit(" ", 1)[0] + "…"


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def _distinct(given: List[dict], expected_share: float) -> bool:
    if len(given) < 2:
        return False
    pts = [x for x in (_num(g.get("points")) for g in given) if x is not None]
    rts = [x for x in (_num(g.get("rating")) for g in given) if x is not None]
    rks = [x for x in (_num(g.get("rank")) for g in given) if x is not None]
    return ((len(pts) > 1 and max(pts) - min(pts) > 0.15 * max(expected_share, 1e-9))
            or (len(rts) > 1 and max(rts) - min(rts) >= 0.5)
            or (len(rks) > 1 and len(set(rks)) > 1))


def analyse(given: List[dict], others_written: List[str],
            expected_share: float, max_points: int) -> Tuple[int, Optional[dict]]:
    """(points, coaching) for one student's submission.

    `given` has one entry per teammate the student evaluated:
    ``{"name", "comment", "contribution", "improve", "points", "rating",
    "rank"}``. A student who submitted nothing scores 0 and gets coaching
    that says so.
    """
    if not given:
        return 0, {
            "submitted": False, "fraction": 0.0, "criteria": [],
            "strengths": [],
            "tips": ["Submit your peer evaluation next time. Your teammates "
                     "learn from what you notice about their work, and your "
                     "own feedback score depends on it."],
            "best": None, "weakest": None, "model": MODEL,
        }

    slots = len(given)
    rows = []
    for g in given:
        contrib = (g.get("contribution") or "").strip()
        improve = (g.get("improve") or "").strip()
        full = (g.get("comment") or " ".join(x for x in (contrib, improve) if x)).strip()
        sc = score_comment(full, others_written, 10) if full else None
        rows.append({
            "name": g.get("name") or "",
            "text": full, "contribution": contrib, "improve": improve,
            "words": _words(full),
            "q": sc.q if sc else 0.0,
            "keywords": sc.keyword_count if sc else 0,
            "specific": bool(sc and _words(full) >= MIN_WORDS
                             and (sc.q >= SPECIFIC_Q or sc.keyword_count >= 2)),
            "impact": bool(full and _IMPACT.search(full)),
            "next": bool((_words(improve) >= MIN_WORDS)
                         or (full and _NEXT.search(full))),
            "positive": bool((_words(contrib) >= MIN_WORDS)
                             or (full and _POSITIVE.search(full))
                             or (sc and sc.keyword_count >= 2
                                 and not _JUDGING.search(full))),
            "owned": bool(full and _OWNED.search(full)),
            "judging": len(_JUDGING.findall(full)) if full else 0,
        })

    written = [r for r in rows if r["words"] >= MIN_WORDS]
    # The same sentence pasted for everyone tells no one anything: only the
    # first of a set of near-identical comments counts towards coverage.
    unique: List[str] = []
    for r in written:
        t = r["text"].lower()
        if not any(SequenceMatcher(None, t, u).ratio() >= COPY_SIMILARITY
                   for u in unique):
            unique.append(t)
    copies = len(written) - len(unique)
    coverage = len(unique) / slots

    def share(key):
        return sum(1 for r in rows if r[key]) / slots

    judging = sum(r["judging"] for r in rows)
    respectful = max(0.0, 1.0 - 0.5 * judging / max(1, len(written)))
    if written and respectful == 1.0 and share("owned") == 0:
        respectful = 0.85                     # fine, but not in their own voice
    balanced = sum(1 for r in rows if r["positive"] and r["next"]) / slots
    scores = {
        "coverage": coverage,
        "specific": share("specific"),
        "impact": share("impact"),
        "next_step": share("next"),
        "balanced": balanced,
        "respectful": respectful if written else 0.0,
        "distinction": 1.0 if _distinct(given, expected_share) else (
            1.0 if slots == 1 else 0.0),
    }
    fraction = sum(w * scores[k] for k, _l, w, _d in CRITERIA)
    points = int(round(fraction * max_points))

    # ---- what went well, and what to do next time -------------------------
    strengths, tips = [], []
    if scores["coverage"] >= 0.99:
        strengths.append("You wrote a comment for every teammate.")
    if scores["specific"] >= 0.75:
        strengths.append("Your comments point to concrete things your "
                         "teammates did — that is what makes feedback usable.")
    if scores["impact"] >= 0.5:
        strengths.append("You explained the difference your teammates' work "
                         "made, not just what they did.")
    if scores["next_step"] >= 0.75:
        strengths.append("You offered practical suggestions your teammates "
                         "can act on next time.")
    if scores["balanced"] >= 0.75:
        strengths.append("You balanced appreciation with ideas for "
                         "improvement.")

    if judging:
        tips.append("Describe the behaviour, not the person. Words like "
                    "\u201clazy\u201d or \u201cnever did anything\u201d "
                    "judge the person rather than describe what happened. "
                    "Say what happened and own your view: \u201cI "
                    "noticed\u2026\u201d, \u201cI felt\u2026 when\u2026\u201d.")
    if scores["coverage"] < 0.99:
        if copies:
            tips.append("Write each comment for that person. When the same "
                        "sentence goes to everyone, none of them learns "
                        "anything about their own work.")
        else:
            tips.append("Write something for every teammate — even two "
                        "specific sentences are more useful than a blank.")
    if scores["specific"] < 0.75:
        tips.append("Be specific. Point to something concrete your teammate "
                    "did — a task, a meeting, a piece of work — instead of a "
                    "general impression like \u201cgood team member\u201d. "
                    "Give an example.")
    if scores["impact"] < 0.5:
        tips.append("Explain the impact. Say what difference it made: "
                    "\u201cBecause you rebuilt the model, we could finish "
                    "the analysis a day early.\u201d")
    if scores["next_step"] < 0.75:
        tips.append("Suggest one next step. Offer one or two actions your "
                    "teammate can realistically take next time: \u201cCould "
                    "you share your draft a day before the deadline?\u201d")
    if scores["balanced"] < 0.5 and written:
        tips.append("Balance it. Say what you appreciate as well as what "
                    "could change — aim for balance across your comments.")
    if not judging and written and share("owned") == 0 and len(tips) < 4:
        tips.append("Own your view. Phrases like \u201cI noticed\u2026\u201d or "
                    "\u201cI found it helpful when\u2026\u201d are easier to "
                    "hear and harder to argue with than verdicts.")
    if scores["distinction"] < 1.0 and slots > 1 and len(tips) < 5:
        tips.append("Let your ratings and points tell teammates apart when "
                    "their contributions really differed.")
    tips = tips[:5]

    # ---- the student's own words, as examples -----------------------------
    def merit(r):
        return (r["q"] + 0.3 * r["impact"] + 0.3 * r["next"]
                + 0.2 * r["specific"] - 0.3 * r["judging"])

    ranked = sorted([r for r in rows if r["words"] >= MIN_WORDS], key=merit,
                    reverse=True)
    best = None
    if ranked and (ranked[0]["specific"] or ranked[0]["impact"] or ranked[0]["next"]):
        r = ranked[0]
        why = [w for w, ok in (("names something concrete", r["specific"]),
                               ("explains the impact", r["impact"]),
                               ("suggests a next step", r["next"])) if ok]
        best = {"quote": _quote(r["text"]),
                "why": "It " + (", ".join(why[:-1]) + " and " + why[-1]
                                if len(why) > 1 else why[0]) + "."}
    weakest = None
    pool = sorted(rows, key=merit)
    if pool and (best is None or pool[0]["text"] != (ranked[0]["text"] if ranked else "")):
        r = pool[0]
        missing = [w for w, ok in (("what they actually did", r["specific"]),
                                   ("the difference it made", r["impact"]),
                                   ("one thing to try next time", r["next"]))
                   if not ok]
        if r["judging"]:
            weakest = {
                "quote": _quote(r["text"]), "to": r["name"],
                "how": ("Describe what happened rather than judging the "
                        "person (\u201cI noticed the slides arrived the night "
                        "before\u2026\u201d), say the effect on the team, "
                        "and suggest one thing to try next time."),
            }
        elif r["words"] < MIN_WORDS or missing:
            weakest = {
                "quote": _quote(r["text"]) if r["text"] else "",
                "to": r["name"],
                "how": ("Add " + (", ".join(missing[:-1]) + " and " + missing[-1]
                                  if len(missing) > 1 else missing[0]) + "."
                        if missing else "Say more: two specific sentences "
                                        "help more than a few words."),
            }
    # The student's own comments, teammates' names replaced, for the optional
    # AI coaching step (coach_ai). Never printed whole in a report.
    names = [r["name"] for r in rows if r["name"]]
    own = [{"to": f"Teammate {i}", "text": anonymise(r["text"], names)}
           for i, r in enumerate(rows, 1) if r["text"]]
    return points, {
        "submitted": True, "fraction": round(fraction, 3), "comments": own,
        "criteria": [{"key": k, "label": lab, "score": round(scores[k], 3),
                      "what": desc} for k, lab, _w, desc in CRITERIA],
        "strengths": strengths[:4], "tips": tips,
        "best": best, "weakest": weakest, "model": MODEL,
    }


# A structure to use next time, from *Intentional Teamwork* (I Like / I Wish /
# What If), with the workbook's "specific · impact · suggestion" in each line.
MODEL = {
    "title": "A simple model to use next time",
    "lines": [
        ("I like\u2026", "something specific your teammate did, and the "
                         "difference it made"),
        ("I wish\u2026", "one behaviour you would like to see change, "
                         "described as what happened, not who they are"),
        ("What if\u2026", "a concrete idea to try next time"),
    ],
    "example": ("\u201cI like how you rebuilt the cost model after the data "
                "changed \u2014 it let us finish a day early. I wish we had "
                "seen your draft before the night it was due. What if you "
                "shared drafts two days ahead?\u201d"),
}


def anonymise(text: str, names: List[str]) -> str:
    """`text` with each of `names` (and each first name in them) replaced by
    "a teammate", so a comment can go to a model without naming anyone."""
    out = text or ""
    parts = set()
    for n in names:
        n = (n or "").strip()
        if not n:
            continue
        parts.add(n)
        parts.update(p for p in re.split(r"[\s,]+", n) if len(p) >= 2)
    for p in sorted(parts, key=len, reverse=True):
        out = re.sub(r"\b" + re.escape(p) + r"\b", "a teammate", out, flags=re.I)
    return out


def criteria_dict(coaching: Optional[dict]) -> Dict[str, float]:
    return {c["key"]: c["score"] for c in (coaching or {}).get("criteria", [])}
