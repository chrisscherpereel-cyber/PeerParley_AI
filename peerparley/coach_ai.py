"""AI coaching on the feedback a student wrote (2.25.0, optional).

Under comprehensive feedback scoring every student's report already carries
built-in coaching (feedback_coach). When the AI feedback writer is switched
on, the instructor can also have a model draft a short, personal paragraph of
coaching for each student, from that student's *own* written comments only,
and approve it before it goes out.

What the model sees, per student: their own comments to teammates with every
teammate's name replaced by "a teammate", and the built-in findings (which
qualities the comments showed). Never: the comments teammates wrote about the
student, any rating or score, the instructor's confidential notes, or a name.

Drafts are stored encrypted in the vault (``coaching__<slug>.ppj``) and carry a
fingerprint of the comments they were written from, so a draft written before
the comments changed is shown as out of date and never sent.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

SYSTEM = """You coach university students on writing peer feedback for teammates.
Ground your advice in these principles from established guides on giving feedback:
- Be specific: describe what the teammate actually did, with an example.
- Explain the impact: say what difference it made to the team or the work.
- Suggest a next step: one concrete, realistic action for next time.
- Be descriptive, not judgemental: talk about behaviour, not the person; own the view ("I noticed...").
- Balance: say what to keep doing as well as what to change.
- Useful models: "I like / I wish / What if"; "Stop / Start / Continue".

Write 90 to 160 words of coaching addressed to the student as "you", in two short
paragraphs: first what their feedback did well (quote a few of their own words
where it helps); then the one or two changes that would make it most useful next
time, including a rewrite of one of their weaker comments as an example.
Rules: plain text only, no headings or bullet symbols. Never mention scores,
points, grades, criteria, percentages or how anything was calculated. Never use
or guess any person's name; say "a teammate". Be warm, direct and practical."""


def fingerprint(coaching: Optional[dict]) -> str:
    """Digest of what a draft is written from: the student's own comments."""
    comments = [(c.get("to", ""), c.get("text", ""))
                for c in (coaching or {}).get("comments") or []]
    return hashlib.sha256(json.dumps(comments, ensure_ascii=False)
                          .encode("utf-8")).hexdigest()[:16]


def build_prompt(coaching: dict) -> str:
    lines = ["The student's own comments to teammates (names removed):"]
    for c in coaching.get("comments") or []:
        lines.append(f"- To {c.get('to', 'a teammate')}: \u201c{c.get('text', '')}\u201d")
    good = [c["label"] for c in coaching.get("criteria") or [] if c.get("score", 0) >= 0.8]
    weak = [c["label"] for c in coaching.get("criteria") or [] if c.get("score", 0) < 0.4]
    if good:
        lines.append("Already done well: " + ", ".join(good) + ".")
    if weak:
        lines.append("Most room to improve: " + ", ".join(weak) + ".")
    lines.append("Write the coaching now.")
    return "\n".join(lines)


def can_draft(coaching: Optional[dict]) -> bool:
    return bool(coaching and coaching.get("submitted") and coaching.get("comments"))


def draft(client: Any, coaching: dict, max_tokens: int = 600) -> str:
    """One student's coaching paragraph, or raises on a model error."""
    text = client.complete(SYSTEM, build_prompt(coaching), max_tokens=max_tokens)
    return (text or "").strip()


# --------------------------------------------------------------------------- #
# Storage: {student key: {"text", "approved", "fp"}}
# --------------------------------------------------------------------------- #
def key(slug: str) -> str:
    return f"coaching__{slug}.ppj"


def load(vault: Any, slug: str) -> Tuple[Dict[str, dict], str]:
    """Saved drafts for one evaluation. ({}, "") when none are saved."""
    if not slug or vault is None:
        return {}, ""
    try:
        raw = vault.get_bytes(key(slug))
    except Exception as exc:  # noqa: BLE001
        from . import workspace
        try:
            if workspace.stored(vault, key(slug)):
                return {}, (f"Saved AI coaching for this evaluation could not be "
                            f"opened ({exc}). Nothing has been overwritten.")
        except Exception:  # noqa: BLE001
            pass
        return {}, ""
    try:
        data = json.loads(raw.decode("utf-8"))
        return {str(k): dict(v) for k, v in (data.get("drafts") or {}).items()
                if isinstance(v, dict)}, ""
    except Exception as exc:  # noqa: BLE001
        return {}, f"Saved AI coaching could not be read: {exc}"


def save(vault: Any, slug: str, drafts: Dict[str, dict]) -> Tuple[bool, str]:
    if not slug or vault is None:
        return False, "No evaluation selected, so there is nowhere to save."
    try:
        vault.put_bytes(key(slug), json.dumps(
            {"version": 1, "drafts": drafts}, ensure_ascii=False).encode("utf-8"))
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def current(drafts: Dict[str, dict], m: Any) -> Optional[dict]:
    """The draft for student `m` if it was written from their current
    comments; None when there is none or it is out of date."""
    d = drafts.get(m.key)
    if not d or d.get("fp") != fingerprint(m.coaching):
        return None
    return d


def approved(drafts: Dict[str, dict], members: List[Any]) -> Dict[str, str]:
    """{student key: approved text} for drafts that are approved and current."""
    out = {}
    for m in members:
        d = current(drafts, m)
        if d and d.get("approved") and (d.get("text") or "").strip():
            out[m.key] = d["text"].strip()
    return out


def attach(teams: List[Any], texts: Dict[str, str]) -> None:
    """Put approved coaching on each student's results, for every report path.

    The results passed in are the per-run copies (``apply_overrides`` returns
    copies), so the cached computation is not touched.
    """
    for t in teams:
        for m in t.members:
            if m.coaching and texts.get(m.key):
                m.coaching = {**m.coaching, "ai": texts[m.key]}
