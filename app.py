"""PeerParley — single instructor/administrator application.

Runs on Streamlit Cloud. All student PII is encrypted at rest and persisted
only to the university-controlled vault (M365 / Dropbox / pCloud). The public
host never stores plaintext PII.

Workflow (one app):
    Set up & send survey  →  Collect responses  →  (or Upload a Qualtrics export)
    →  Configure grading   →  Review + PDFs      →  Deliver / draft emails
    plus: save/load encrypted vault bundles.

v2 adds an optional AI step between grading and delivery: each student's written
peer comments are rewritten into a readable narrative, checked against those same
comments, and shown to the instructor for approval. Nothing generated reaches a
student without that approval. See peerparley/feedback_ai.py and docs/AI_FEEDBACK.md.

Students never sign in: a personal ?t=<token> link opens their evaluation form
directly (see peerparley/survey.py), bypassing the instructor password gate.
"""
from __future__ import annotations

import dataclasses
import hashlib
import datetime as dt
import io
import os
import re
import urllib.parse
import zipfile

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from peerparley import __version__
from peerparley import accounts
from peerparley.auth import logout, require_login
from peerparley.config import load_config
from peerparley import ingest
from peerparley import survey
from peerparley import roster_ui
from peerparley import email_ui
from peerparley import emailpack
from peerparley import webmail
from peerparley import ai_ui
from peerparley import setup_wizard
from peerparley import webcontext
from peerparley import workspace
from peerparley import aiconfig
from peerparley.grading import (
    GradeSettings,
    settings_from,
    apply_overrides,
    review_adjustments,
    explain_adjustment,
    compute,
    adjustment_note as grading_note,
    data_warnings as grading_warnings,
    results_to_frame,
    COLUMN_HELP,
    trim_constant_columns,
)
from peerparley import pdfgen
from peerparley import email_delivery as mail
from peerparley.vault import Vault
from peerparley.ui_helpers import (
    FULL_WIDTH,
    as_fragment,
    render_pdf as _render_pdf,
    student_ctx as _ctx,
    build_messages as _build_messages,
    make_mailer as _make_mailer,
)

# --------------------------------------------------------------------------- #
# Brand assets (Parley logo). page_icon falls back to an emoji if the asset
# file wasn't uploaded, so the app never crashes on a missing image.
# --------------------------------------------------------------------------- #
_ASSET_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
_ICON_PNG = os.path.join(_ASSET_DIR, "peerparley_mark.png")

st.set_page_config(
    page_title="PeerParley",
    page_icon=_ICON_PNG if os.path.exists(_ICON_PNG) else "✅",
    layout="wide",
)

# --------------------------------------------------------------------------- #
# Brand header — the Parley mark (two speech bubbles) + wordmark + tagline.
# --------------------------------------------------------------------------- #
st.markdown(
    """
    <div style="display:flex;align-items:center;gap:14px;padding:6px 0 2px">
      <svg width="290" height="60" viewBox="0 0 300 78"
           xmlns="http://www.w3.org/2000/svg" role="img" aria-label="PeerParley">
        <rect x="2" y="10" width="40" height="27" rx="11" fill="#0E2A3B"/>
        <path d="M11 36 L11 48 L24 36 Z" fill="#0E2A3B"/>
        <rect x="22" y="28" width="40" height="27" rx="11" fill="#3FB07A"/>
        <path d="M50 54 L50 66 L38 54 Z" fill="#3FB07A"/>
        <text x="80" y="41" font-family="Helvetica,Arial,sans-serif" font-size="30"
              font-weight="800" fill="#0E2A3B">Peer<tspan fill="#0B7A4B">Parley</tspan></text>
        <text x="82" y="62" font-family="Helvetica,Arial,sans-serif" font-size="13"
              font-style="italic" fill="#6B7A80">evaluation, made clear</text>
      </svg>
    </div>
    """,
    unsafe_allow_html=True,
)

# --------------------------------------------------------------------------- #
# Student form — the only public surface. A valid ?t=<token> link renders the
# student's personal evaluation and records their submission, BEFORE (and
# instead of) the instructor password gate.
# --------------------------------------------------------------------------- #
_token = None
try:
    _token = st.query_params.get("t")
except Exception:
    _qp = st.experimental_get_query_params()
    _token = (_qp.get("t") or [None])[0]
if _token:
    survey.render_student_app(_token)
    st.stop()

# A brand-new deployment cannot be signed into or store anything, and used to
# say so with a shell one-liner and no buttons on the page. The setup screen
# stands in front of the sign-in form in exactly those two states, and nowhere
# else — see peerparley/setup_wizard.py for why that is safe.
# Storage first: a backend that cannot be opened — a missing package, or
# credentials that are not filled in — used to reach the instructor as a raw
# traceback on the sign-in screen, and signing in "successfully" into an app
# that cannot save anything is worse than being told.
_storage_problem = setup_wizard.storage_problem()
if _storage_problem:
    setup_wizard.render_storage_problem(_storage_problem)
    st.stop()

if setup_wizard.needed():
    setup_wizard.render()
    st.stop()

if not require_login():
    st.stop()

cfg = load_config()
S = st.session_state


# --------------------------------------------------------------------------- #
# Two things Streamlit makes easy to get wrong, in one place
# --------------------------------------------------------------------------- #
# Streamlit re-runs this whole file on every click, keystroke and checkbox. Two
# consequences were costing real time on every interaction:
#
#   * `Vault()` builds a backend and, on Microsoft 365 or pCloud, acquires a
#     fresh auth token per instance — and this file used to construct ten per
#     run. One cached instance per session instead.
#   * `compute()` regraded all forty students on every rerun: measured at 1.1
#     to 10 seconds for teams of five and 44 seconds for teams of ten, mostly
#     in the comment-similarity comparisons. Cached on the inputs, a rerun that
#     changes nothing costs milliseconds, and changing any grading setting
#     recomputes exactly as before.
#
# The cache key is the data plus every grading setting, so this changes *when*
# grades are computed and never *what* they are.

@st.cache_resource(show_spinner=False)
def _session_vault() -> Vault:
    return Vault()


def vault_now() -> Vault:
    """The session's vault. Cheap to call as often as the code reads naturally."""
    try:
        return _session_vault()
    except Exception:  # noqa: BLE001 - never let caching break the page
        return Vault()


def _results_sig(teams) -> str:
    """A digest of everything the instructor PDFs put on a page.

    Used as the cache key for those PDFs: a list of dataclasses is not reliably
    hashable, so the signature stands in for it. It has to cover every field the
    PDFs render — change a grading setting or a comment and the key changes, so
    a stale PDF cannot be served.
    """
    import hashlib
    bits = []
    for t in teams:
        for m in t.members:
            bits.append("|".join(str(x) for x in (
                t.team, m.key, m.name, m.team_score, m.individual_score,
                m.signed_pct, m.multiplier, m.A, m.Q, m.pay_grade, m.performance,
                m.comment_points, m.response_points, m.forced_rank_mean,
                m.team_player, m.quantity, m.quality, m.effect,
                m.self_responded, m.no_peer_input,
                len(m.confidential_comments),
                sum(len(c) for c in m.confidential_comments),
                m.response_max, m.response_note,
                hashlib.sha256(repr(m.coaching).encode("utf-8")).hexdigest()[:12],
                len(m.self_contribution or ""))))
    return hashlib.sha256("\n".join(bits).encode("utf-8")).hexdigest()


@st.cache_data(show_spinner=False, max_entries=4)
def _instructor_pdf(which: str, sig: str, course: str, eval_no: str,
                    _teams=None, _settings=None) -> bytes:
    """One of the two instructor PDFs, built once per set of results.

    `_teams` is deliberately outside the cache key — Streamlit skips
    underscore-prefixed arguments — and `sig` stands in for it.
    """
    if which == "confidential":
        return pdfgen.build_confidential_pdf(_teams, course, eval_no)
    return pdfgen.build_section_summary_pdf(_teams, course, eval_no,
                                            settings=_settings)


def _round_grading(slug, current_settings=None):
    """(GradeSettings, overrides) for one evaluation: the one on screen uses
    the rules being edited; any other, what was saved for it."""
    if slug == S.get("_grading_loaded_for"):
        return (S.get("settings") or current_settings or GradeSettings(),
                S.get("grade_overrides") or {})
    g = survey.load_grading(vault_now(), slug)
    return settings_from(g["settings"]), g["overrides"]


def _build_comparison(course, picks, settings, sig) -> dict:
    """Everything the Compare tab shows, built once per press of its button.

    Students are matched across rounds by name key, not by the name as typed,
    so "Ann Apple" in one round and "Apple, Ann" in the next are one row
    rather than two. The spelling shown is the most recent round's.
    """
    vault = vault_now()
    evals = []
    for en in picks:
        slug = survey.slugify(course, en)
        ld = survey.responses_to_long(vault, slug)
        if ld.empty:
            continue
        se = survey.self_evaluations(vault, slug)
        # Each round is graded by its own rules, with its own overrides —
        # the figures the students of that round were actually given.
        rules, ovr = _round_grading(slug, settings)
        evals.append((en, apply_overrides(graded(ld, rules, se), ovr)))

    by_eval, team_of, shown = {}, {}, {}
    for en, tr in evals:
        by_eval[en] = {}
        for t in tr:
            for m in t.members:
                k = ingest.name_key(m.name) or m.name
                by_eval[en][k] = m
                team_of[k] = t.team          # latest round wins
                shown[k] = m.name
    order = sorted(shown, key=lambda k: (str(team_of.get(k, "")),
                                         shown[k].lower()))
    rows = []
    for k in order:
        row = {"Team": team_of.get(k, ""), "Student": shown[k]}
        for en, _ in evals:
            m = by_eval[en].get(k)
            row[f"E{en} Score"] = m.individual_score if m else None
            row[f"E{en} Δ%"] = m.signed_pct if m else None
            row[f"E{en} Perf"] = m.performance if m else ""
        rows.append(row)

    teams = sorted({team_of[k] for k in order}, key=str)
    charts = {}
    for team in teams:
        data = []
        for en, _ in evals:
            d = {"Eval": f"Eval {en}"}
            for k in order:
                if team_of.get(k) == team:
                    m = by_eval[en].get(k)
                    d[shown[k]] = m.individual_score if m else None
            data.append(d)
        charts[team] = pd.DataFrame(data).set_index("Eval")
    return {"sig": sig, "evals": evals, "df": pd.DataFrame(rows),
            "teams": teams, "charts": charts,
            "pdf": pdfgen.build_comparison_pdf(course, evals) if evals else b""}


@st.cache_data(show_spinner=False, max_entries=4)
def _contact_teams(_cdf: pd.DataFrame, sig: str) -> dict:
    """The teams preview for an uploaded contact list, built once per file.

    `sig` is the uploaded file's name and size and stands in for the frame in
    the cache key (Streamlit skips underscore-prefixed arguments). Without it
    the preview was rebuilt on every click while the file sat in the uploader.
    """
    try:
        return survey.build_teams(_cdf)
    except Exception:  # noqa: BLE001
        # contact_list_problems has already vetted the columns; anything still
        # wrong here is reported as "no teams", which the page explains.
        return {}


@st.cache_data(ttl=30, show_spinner=False, max_entries=8)
def _response_status(slug: str) -> list:
    """Who has answered, read at most once every 30 seconds.

    Every call decrypts every stored submission for the section — forty files
    on a full course — and it used to happen on each rerun, so watching the
    progress table cost forty decryptions per click. The refresh button clears
    this, so "has anyone answered in the last minute?" is still one click away.
    """
    return survey.response_status(vault_now(), slug)


def _this_app_url() -> str:
    """Where this page is open, for the student links. See peerparley.webcontext."""
    try:
        return webcontext.app_url(getattr(st, "context", None))
    except Exception:  # noqa: BLE001
        return ""


def _browser_clock_offset():
    """Minutes the viewer's clock is ahead of the server's, or None."""
    try:
        return webcontext.clock_offset_minutes(getattr(st, "context", None))
    except Exception:  # noqa: BLE001
        return None


def _delete_survey_control(entry: dict, user: dict, is_admin: bool) -> None:
    """Remove a finished survey from the list, with everything stored for it.

    Needed because the picker only ever grew: a few semesters of MGT 301 and the
    dropdown is unusable. Deleting is the honest way to shorten it — hiding a
    survey while its responses sit in storage would be a worse answer for
    student records.

    This destroys student data, so it asks first and says exactly what would go.
    Where responses exist it asks for the survey's name to be typed, because a
    section's collected evaluations are not something to lose to a stray click,
    and the vault has no trash to recover them from.
    """
    slug = str(entry.get("slug") or "")
    owner = entry.get("owner") or ""
    if not slug:
        return
    if not survey.can_access(owner, user):
        st.caption(f"Only `{owner or 'its owner'}` or an administrator can delete "
                   f"this survey.")
        return

    flag = f"del_survey_{slug}"
    if not S.get(flag):
        if st.button("🗑 Delete this survey…", key=f"del_open_{slug}",
                     help="Removes it from this list and deletes its questions, "
                          "its student list, every collected response and any AI "
                          "drafts. Not recoverable."):
            S[flag] = True
            st.rerun()
        return

    label = f"{entry.get('course') or '(no course)'} · Eval {entry.get('eval_no')}"
    try:
        info = survey.describe_survey(vault_now(), slug)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Could not read that survey: {exc}")
        S[flag] = False
        return

    bits = [f"{info['students']} student(s) in {info['teams']} team(s)"]
    if info["responses"]:
        bits.append(f"**{info['responses']} collected response(s)**")
    if info["has_drafts"]:
        bits.append("the AI drafts")
    st.warning(f"**Delete {label}?** This removes " + ", ".join(bits)
               + ", the questions and the schedule — "
               f"{len(info['objects'])} stored item(s) in all. It cannot be "
               f"undone.", icon="🗑️")
    if info["responses"]:
        st.caption("If you might want these responses later, cancel and save an "
                   "encrypted backup from the **🔒 Vault** tab first.")
        typed = st.text_input(f"Type the survey's name to confirm: {label}",
                              key=f"del_typed_{slug}",
                              placeholder=label)
        ready = typed.strip() == label
    else:
        st.caption("Nothing has been collected for this survey yet.")
        ready = True

    c1, c2 = st.columns(2)
    if c1.button("Delete it", key=f"del_go_{slug}", type="primary",
                 disabled=not ready):
        deleted, errors = survey.delete_survey(vault_now(), slug)
        S[flag] = False
        # The picker's stored choice, and anything carried in session for this
        # survey, now point at something that no longer exists.
        for key in ("survey_pick", "survey_contact_df", "long_df", "self_evals",
                    "roster", "teams", "pdf_zip", "survey_cfg",
                    "_cfg_loaded_for", "_active_slug", ai_ui.STATE_KEY,
                    "ai_narratives", "ai_reports", ai_ui.FP_KEY,
                    ai_ui.LOADED_KEY):
            S.pop(key, None)
        if errors:
            st.error(f"Deleted {deleted} item(s); {len(errors)} could not be "
                     f"removed: " + "; ".join(errors[:3]))
        else:
            S["_deleted_survey_note"] = (
                f"Deleted **{label}** and its {deleted} stored item(s).")
        st.rerun()
    if c2.button("Cancel", key=f"del_no_{slug}"):
        S[flag] = False
        st.rerun()


def _report_settings(course: str, eval_no: str) -> dict:
    """Which sections a student's report shows.

    Tabs ④ and ⑤ used to read this only from storage, so the "What students see
    in their feedback report" choice on tab ① did nothing until the survey was
    saved — and after resuming a session, with no contact list in the uploader,
    the save button was disabled and the choice could not be applied at all.
    What the instructor has on screen for *this* survey wins; the saved copy is
    the fallback and still governs what students see in their own form.
    """
    cfg_now = S.get("survey_cfg") or {}
    if (str(cfg_now.get("course", course) or course) == course
            and (cfg_now.get("report") or {})):
        return dict(cfg_now["report"])
    try:
        return dict(survey.load_survey(
            vault_now(), survey.slugify(course, eval_no)).get("report") or {})
    except Exception:  # noqa: BLE001
        return {}


@st.cache_data(show_spinner=False, max_entries=8)
def _compute_cached(long_df: pd.DataFrame, settings_tuple: tuple,
                    _self_sig: str, _self_evals: dict):
    return compute(long_df, GradeSettings(*settings_tuple),
                   self_evals=_self_evals or {})


def graded(long_df: pd.DataFrame, settings: GradeSettings, self_evals=None):
    """compute(), but only when something that affects the answer has changed."""
    import hashlib
    sig = hashlib.sha256(
        repr(sorted((str(k), str(v)) for k, v in (self_evals or {}).items()))
        .encode("utf-8")).hexdigest()
    try:
        return _compute_cached(long_df, dataclasses.astuple(settings), sig,
                               self_evals or {})
    except Exception:  # noqa: BLE001 - an uncacheable input must still grade
        return compute(long_df, settings, self_evals=self_evals or {})
def _load_responses(slug: str, submissions: int):
    """Load one evaluation's submissions into grading. Returns (rows, prev).

    `prev` is what was recorded the last time this evaluation was loaded
    ({"count", "at"}), or None — so a caller can say what has arrived since.
    """
    vault = vault_now()
    long_df = survey.responses_to_long(vault, slug)
    if long_df.empty:
        return 0, None
    S["long_df"] = long_df
    S["self_evals"] = survey.self_evaluations(vault, slug)
    snap = survey.load_roster_snapshot(vault, slug)
    S["roster"] = survey.roster_for_matching(snap)
    # Remembered so a later submission does not go unnoticed: loading is a
    # snapshot, and nothing used to say when the snapshot had fallen behind.
    S["loaded_submissions"] = submissions
    S["loaded_slug"] = slug
    prev = None
    try:
        prev = survey.note_loaded(vault, slug, submissions)
    except Exception:  # noqa: BLE001 - a bookkeeping write must not block grading
        pass
    return len(long_df), prev


def _bundle_sig(teams, narratives=None, reports=None) -> str:
    """What a built pack of reports was made from: every figure on every
    student's report, plus the approved AI narratives and report choices."""
    import hashlib
    extra = repr((sorted((narratives or {}).items()),
                  sorted((k, sorted(v.items()) if isinstance(v, dict) else v)
                         for k, v in (reports or {}).items())))
    return _results_sig(teams) + hashlib.sha256(extra.encode("utf-8")).hexdigest()


def _drop_if_stale(state_key: str, sig: str) -> bool:
    """Forget a built pack when the results have changed since it was built.

    The packs — the PDF bundle, the .eml files, the auto-send scripts — are
    built when their button is pressed and kept. An override or a grading
    rule changed afterwards used to leave the old pack downloadable, carrying
    the old figures. Returns True when one was dropped, so the page can say so.
    """
    if S.get(state_key) is not None and S.get(state_key + "_sig") != sig:
        S.pop(state_key, None)
        S.pop(state_key + "_sig", None)
        return True
    return False


_STALE_NOTE = ("Scores or report contents have changed since this pack was "
               "built, so it was cleared — build it again to get the current "
               "figures.")


user = st.session_state.get("pp_user") or {"user": "admin", "name": "Administrator",
                                           "role": "admin", "source": "secrets"}
is_admin = accounts.is_admin(user)

# The handful of objects every page reads — the account list, this
# instructor's saved session and AI settings, and the open survey — fetched
# side by side, rather than one round trip after another as the page reaches
# each of them. Costs nothing when they are already remembered.
try:
    _u0 = str(user.get("user") or "default")
    _first = [accounts.ACCOUNTS_KEY]
    if not S.get("_pp_warmed"):
        # Read once per session (resuming a saved session, the AI settings),
        # so only worth fetching ahead on the first page.
        _first += [workspace.workspace_key(_u0), aiconfig.settings_key(_u0)]
        S["_pp_warmed"] = True
    _v0 = vault_now()
    if S.get("_active_slug"):
        _first.append(survey.key_roster(S["_active_slug"]))
        # Its settings are read only once it is saved: fetching them for a
        # survey that does not exist yet would be a round trip for nothing.
        if _v0.seen(survey.key_roster(S["_active_slug"])):
            _first.append(survey.key_survey(S["_active_slug"]))
        if _v0.seen(survey.key_grading(S["_active_slug"])):
            _first.append(survey.key_grading(S["_active_slug"]))
    _v0.prefetch(_first)
except Exception:  # noqa: BLE001 - a warm-up must never cost the page
    pass

with st.sidebar:
    st.markdown(f"**{user.get('name', 'User')}**")
    st.caption(f"`{user.get('user')}` · "
               + ("administrator — every section" if is_admin
                  else "instructor — your sections only"))
    ok, msg = vault_now().healthcheck()
    (st.success if ok else st.warning)(msg)
    st.caption(f"Storage: **{cfg.vault.backend}** · v{__version__}")
    if st.button("Sign out"):
        logout(); st.rerun()

    # ---- change my own password (vault accounts only) --------------------
    if user.get("source") == "vault":
        with st.expander("Change my password"):
            p1 = st.text_input("New password", type="password", key="own_pw1")
            p2 = st.text_input("Confirm", type="password", key="own_pw2")
            if st.button("Save password", key="own_pw_save"):
                if p1 != p2:
                    st.error("Those don't match.")
                elif len(p1) < 8:
                    st.error("Use at least 8 characters.")
                else:
                    try:
                        accounts.set_password(user["user"], p1, must_change=False)
                        st.success("Changed.")
                    except Exception as exc:  # noqa: BLE001
                        st.error(str(exc))

    st.divider()
    st.markdown("### Working on")

    # ---- Resume an earlier session --------------------------------------
    # The responses, the self-evaluations and the roster all used to live in
    # session state alone, so signing out discarded an evening's work — and
    # because the AI drafts are keyed by the course name, losing the course box
    # made the saved drafts unreachable too. Restoring the workspace as a unit
    # brings the course name back with it, which is what reconnects them.
    _uname = str(user.get("user") or "default")
    if "_ws_checked" not in S:
        S["_ws_checked"] = True
        _st, _err = workspace.load(vault_now(), _uname)
        S["_ws_saved"] = _st
        S["_ws_unreadable"] = bool(_err)
    if S.get("_ws_unreadable"):
        # Autosaving over a session that exists but cannot be decrypted would
        # destroy the only copy. Say so, and hold the autosave off for the rest
        # of this session.
        st.error(
            "**There is a saved session here that cannot be opened**, almost "
            "always because the app's encryption key changed since it was "
            "saved. Automatic saving is paused so that it is not overwritten. "
            "Put the original key back to recover it, or use the Vault tab to "
            "save this session's work under a new name.",
            icon="🔑",
        )
    _saved = S.get("_ws_saved")
    if _saved and "long_df" not in S:
        st.info("**Earlier session found**\n\n" + workspace.describe(_saved),
                icon="💾")
        r1, r2 = st.columns([1.4, 1])
        if r1.button("↩ Resume it", type="primary", **FULL_WIDTH,
                     key="ws_resume"):
            S["long_df"] = _saved["long_df"]
            S["self_evals"] = _saved["self_evals"]
            S["roster"] = _saved["roster"]
            # The grading rules come back too. Resuming into the defaults meant
            # the same students quietly scored differently than the day before.
            if _saved.get("settings"):
                try:
                    S["settings"] = GradeSettings(**_saved["settings"])
                    S["_settings_restored"] = True
                except Exception:  # noqa: BLE001 - an older save without them
                    pass
            # Written to the widget keys, not just to S, so the text boxes below
            # actually show the course again — that is what rebuilds the slug
            # the AI drafts were saved under.
            S["new_course"] = _saved["course"]
            S["new_eval"] = _saved["eval_no"] or "1"
            # Resuming moves the course box, which moves the slug. The
            # cross-survey guard further down reads that as a survey switch and
            # would wipe the data just restored, so the slug is pre-set here to
            # the one being resumed into: a resume is not a switch.
            S["_active_slug"] = survey.slugify(
                _saved["course"], _saved["eval_no"] or "1")
            if _saved.get("settings"):
                # The rules saved with the session are this evaluation's
                # rules: they stand, and are stored for it on the next run.
                S["_grading_loaded_for"] = S["_active_slug"]
            S["_ws_resumed"] = True
            st.rerun()
        if r2.button("Discard", **FULL_WIDTH, key="ws_discard",
                     help="Deletes the saved session permanently."):
            S["ws_confirm_discard"] = True
        if S.get("ws_confirm_discard"):
            st.warning("Delete this saved session? It holds the responses, the "
                       "self-evaluations and the contact details listed above, and "
                       "this cannot be undone.", icon="🗑️")
            d1, d2 = st.columns(2)
            if d1.button("Yes, delete it", key="ws_discard_yes", type="primary"):
                workspace.clear(vault_now(), _uname)
                S["_ws_saved"] = None
                S["ws_confirm_discard"] = False
                st.rerun()
            if d2.button("Keep it", key="ws_discard_no"):
                S["ws_confirm_discard"] = False
                st.rerun()
    elif S.pop("_ws_resumed", False):
        st.success("Session resumed.", icon="↩")

    if S.get("_deleted_survey_note"):
        st.success(S.pop("_deleted_survey_note"), icon="🗑️")

    _all = survey.list_surveys()
    _mine = survey.visible_surveys(_all, user)
    _labels = [f"{(s['course'] or '(no course)')} · Eval {s['eval_no']}"
               + (f" — {s['owner'] or 'unowned'}" if is_admin else "")
               for s in _mine]
    choice = st.selectbox("Survey", ["➕ New survey…"] + _labels, key="survey_pick")
    if choice == "➕ New survey…":
        course = st.text_input("Course / section", S.get("course", ""), key="new_course")
        eval_no = st.text_input("Evaluation #", S.get("eval_no", "1"), key="new_eval")
    else:
        _s = _mine[_labels.index(choice)]
        course, eval_no = _s["course"], str(_s["eval_no"])
        st.caption(f"Editing **{course} · Eval {eval_no}**"
                   + (f" · owner `{_s['owner'] or 'unowned'}`" if is_admin else ""))
        _delete_survey_control(_s, user, is_admin)
    S["course"], S["eval_no"] = course, eval_no

    # ---- Guard against cross-survey contamination ------------------------
    # Switching the selected survey (course + eval) must not leave another
    # survey's data behind, or a downstream tab could pair one survey's
    # responses with another survey's report/config. When the active survey
    # changes, drop the carried-over data/results and bump a navigation token
    # (used by the scroll-to-top component to remount on the switch).
    _active_slug = survey.slugify(course, eval_no)
    if S.get("_active_slug") not in (None, _active_slug):
        for _k in ("survey_contact_df", "long_df", "self_evals", "roster",
                   "teams", "pdf_zip", "inv_autozip", "inv_emlzip",
                   "rem_autozip", "rem_emlzip", "res_autozip", "res_emlzip",
                   # v2: AI drafts are per-survey. Carrying them across a
                   # survey switch would attach one cohort's narratives to
                   # another cohort's students — the same leak the guard above
                   # exists to prevent, with worse consequences.
                   ai_ui.STATE_KEY, "ai_narratives",
                   # Reset the persistence bookkeeping too, so the new survey's
                   # saved drafts are restored rather than the old survey's
                   # fingerprint suppressing the load.
                   ai_ui.FP_KEY, ai_ui.LOADED_KEY, "ai_reports",
                   # The survey config on screen belongs to the survey being
                   # left; the new one's saved settings are loaded instead.
                   "survey_cfg", "_cfg_loaded_for",
                   # The uploaded spreadsheet belongs to the survey being left
                   # too. A new survey starts with an empty uploader.
                   "survey_contact_sig", "survey_contact_error",
                   "survey_contact_warnings", "_save_flash"):
            S.pop(_k, None)
        S["_roster_upload_gen"] = S.get("_roster_upload_gen", 0) + 1
        S["_nav_token"] = S.get("_nav_token", 0) + 1
    S["_active_slug"] = _active_slug

    # ---- This evaluation's own grading rules and overrides ---------------
    # They used to live in the session, so a rule changed while grading Eval 1
    # was still in force when Eval 2 was opened — and every evaluation after
    # it. Each evaluation now has its own, loaded whenever the evaluation in
    # front of the instructor changes and saved whenever they change (end of
    # the Grading rules tab).
    if S.get("_grading_loaded_for") != _active_slug:
        _g = ({"settings": {}, "overrides": {}} if not (course or "").strip()
              else survey.load_grading(vault_now(), _active_slug))
        if S.get("_grading_loaded_for") is None and S.get("settings") \
                and not _g["settings"]:
            pass        # rules restored with a resumed session stand
        else:
            S["settings"] = settings_from(_g["settings"])
        S["grade_overrides"] = dict(_g["overrides"])
        S["_grading_loaded_for"] = _active_slug
        S["_grading_saved_sig"] = repr((dataclasses.asdict(S["settings"]),
                                        sorted(S["grade_overrides"].items())))

    # ---- This evaluation's responses, loaded on the way in ---------------
    # Responses live in storage, but the graded copy of them lived only in
    # the browser session: every visit — every sign-in, every switch between
    # evaluations — began with nothing to grade until "Load responses into
    # grading" was pressed again, even for an evaluation whose feedback had
    # already gone out. Now an evaluation that has submissions is loaded as
    # soon as it is opened. Once per opening: a deliberate reload is still the
    # button on tab ②, and data brought in some other way (a Qualtrics upload,
    # a resumed session) is never replaced.
    if ((course or "").strip() and "long_df" not in S
            and S.get("_autoloaded_for") != _active_slug):
        S["_autoloaded_for"] = _active_slug
        try:
            _v = vault_now()
            _own_al = survey.survey_owner(_v, _active_slug)
            _n_sub = survey.response_count(_v, _active_slug)
            if _n_sub and (_own_al in (None, "")
                           or survey.can_access(_own_al, user)):
                _rows, _prev = _load_responses(_active_slug, _n_sub)
                if _rows:
                    _was = int((_prev or {}).get("count") or 0)
                    S["_autoload_note"] = (
                        f"Loaded all {_n_sub} submission(s) for this evaluation "
                        f"automatically."
                        + (f" **{_n_sub - _was} arrived after you last loaded "
                           f"it** ({(_prev or {}).get('at', '').replace('T', ' ')}"
                           f") and {'is' if _n_sub - _was == 1 else 'are'} now "
                           f"included — if feedback has already "
                           f"gone out, some grades may differ from what "
                           f"students were sent." if _prev and _n_sub > _was
                           else ""))
                    st.rerun()
        except Exception:  # noqa: BLE001 - the button on tab ② still works
            pass

    # ---- admin: manage instructor accounts -------------------------------
    if is_admin:
        st.divider()
        with st.expander("👥 Manage instructors"):
            accts = accounts.load_accounts()
            st.caption(f"{len(accts)} stored account(s), plus the built-in `admin`.")
            st.markdown("**Add an instructor**")
            nu = st.text_input("Username", key="acct_new_user")
            nn = st.text_input("Display name", key="acct_new_name")
            nr = st.selectbox("Role", ["instructor", "admin"], key="acct_new_role")
            npw = st.text_input(
                "Temporary password (optional)", key="acct_new_pw",
                type="password",
                placeholder="Leave blank and one is generated",
                help=f"At least {accounts.MIN_PASSWORD} characters. Leave it "
                     "blank and PeerParley makes a random one and shows it to "
                     "you once. They choose their own at first sign-in.")
            if st.button("Add instructor", key="acct_add"):
                _temp = npw or accounts.new_temp_password()
                try:
                    accounts.add_account(nu, nn, nr, _temp)
                    st.success(f"Added `{nu}`. Give them username `{nu}` and the "
                               f"temporary password below — it is shown this "
                               f"once, and they choose their own at first "
                               f"sign-in.")
                    if not npw:
                        st.code(_temp, language=None)
                except Exception as exc:  # noqa: BLE001
                    st.error(str(exc))
            if accts:
                st.markdown("**Manage an account**")
                who = st.selectbox("Account", list(accts), key="acct_pick")
                # Acting on your own account from here — demoting, deactivating
                # or removing yourself — locks you out of the panel you are
                # standing in. Your own password is changed above.
                _self = who == user.get("user")
                if _self:
                    st.caption("That is your own account. Change your password "
                               "above; the rest is left to another admin.")
                a1, a2 = st.columns(2)
                if a1.button("Reset password", key="acct_reset", disabled=_self):
                    _temp = accounts.new_temp_password()
                    try:
                        accounts.set_password(who, _temp, must_change=True)
                        st.success(f"`{who}`'s password is reset. Give them this "
                                   "temporary one — shown once — and they choose "
                                   "their own at next sign-in.")
                        st.code(_temp, language=None)
                    except Exception as exc:  # noqa: BLE001
                        st.error(str(exc))
                if a2.button("Toggle admin/instructor", key="acct_role",
                             disabled=_self):
                    try:
                        accounts.set_role(who, "instructor"
                                          if accts[who].get("role") == "admin"
                                          else "admin")
                        st.success("Role changed.")
                    except Exception as exc:  # noqa: BLE001
                        st.error(str(exc))
                a3, a4 = st.columns(2)
                if a3.button(("Deactivate" if accts[who].get("active", True)
                              else "Activate"), key="acct_active", disabled=_self):
                    try:
                        accounts.set_active(who, not accts[who].get("active", True))
                        st.success("Updated.")
                    except Exception as exc:  # noqa: BLE001
                        st.error(str(exc))
                # One click used to delete an account outright. It asks now.
                if S.get("acct_confirm_remove") == who:
                    st.warning(f"Remove `{who}` for good? Their surveys stay, "
                               "but they can no longer sign in.", icon="⚠️")
                    r1, r2 = st.columns(2)
                    if r1.button("Yes, remove", key="acct_remove_yes",
                                 type="primary"):
                        accounts.remove_account(who)
                        S.pop("acct_confirm_remove", None)
                        st.success(f"Removed `{who}`.")
                    if r2.button("Keep them", key="acct_remove_no"):
                        S.pop("acct_confirm_remove", None)
                        st.rerun()
                elif a4.button("Remove", key="acct_remove", disabled=_self):
                    S["acct_confirm_remove"] = who
                    st.rerun()

    # ---- v2: AI feedback writer (optional) -------------------------------
    # Rendered last so the sidebar still reads top-to-bottom as identity →
    # storage → survey → admin. Returns a disabled settings object when the
    # instructor has not switched it on, so every call site downstream can treat
    # "off" and "not configured" identically.
    ai_settings = ai_ui.sidebar_settings(
        vault=vault_now(), username=str(user.get("user") or "default"))

DEFAULT_INVITE_BODY = (
    "Hi {first_name},<br><br>"
    "It's time for the peer evaluation for {class} (Evaluation {eval_no}). "
    "Please open your personal link below and split your points across your "
    "teammates. It only takes a few minutes, and you can revise until it "
    "closes.<br><br>"
    '<a href="{link}">Open my peer evaluation</a><br><br>'
    "If the button doesn't work, copy this address into your browser:<br>"
    "{link}<br><br>Thanks,<br>The teaching team"
)


GRADING_EXPLAINER = """
Every number a student sees is produced by one of these steps. Defaults are set so
you can grade without changing anything.

**1. Team score** — the grade the whole team starts with (default **100**). Peer
input then nudges each member up or down from this.

**2. Pay grade — the core signal.** Each student splits **$100** across teammates.
A student's *pay grade* is the average dollars they **received** ÷ the **team
average**. So **100% = exactly the team average**. Above 100% means teammates
valued them more than average; below 100% means less. Because it's measured
against the team's own average, self-allocations or blank answers can never push a
whole team into the negative.

**3. Grade adjustment (the ± %).** This is what moves the grade. You choose *which*
peer signal drives it under **Peer-adjustment method** below — the $100 allocation
(default, the WebPA/CATME factor), the four rating statements, the forced ranking,
or a combination. Whichever you pick, it works the same way:

> adjustment ≈ **sensitivity** × (peer factor − 100%)

The default sensitivity is **0.75** — three quarters of the full effect. So a student **above** the
team average would get a **bonus (+%)**, one **below** gets a **deduction (−%)**,
and one exactly average gets **0%**. The bonus and the deduction are capped
**separately**: by default the bonus cap is **0%** — nobody rises above the team
score — and a low student can fall at most **−50%**. So within a team, a
student given less than a teammate never ends up with a better grade.

Two more measures are worked out for every student and **reported, not
applied**: **agreement (A)** — did the student's raters disagree more than
raters in this section usually do? — and **comment support (Q)** — do the
written comments about the student back up the numbers? Applying them used to
shrink a deduction whenever the evidence looked weak, which rewarded exactly
the students teammates wrote least about ("did little"), and could put a team
out of order. They now feed **Adjustments to review** on the Results tab and in
the instructor summary instead. (*Advanced options* can still apply them.)

Adjustments are rounded to the step and direction you choose on this tab —
**separately for deductions and for increases**, so each can have its own
rule. The default for both is **5% steps, to the nearest**: −2% becomes no
change, −3% becomes −5%, −8% becomes −10%. Choose 1% steps if you want smaller
differences to show.

**4. Feedback points** — each student also earns points (default up to **10**)
for **the feedback *they* wrote** about teammates, out of the points you set.
Three ways to score it: *rough* (the default) — **0** no submission, about
**50%** very little feedback and little distinction between teammates, about
**70%** some feedback but not constructive, **100%** constructive feedback;
*quality* (continuous — length, specifics, and whether it looks copy-pasted);
or *comprehensive* — scored against good-feedback practice (a comment for every
teammate, specific, explains the impact, suggests a next step, balanced, about
behaviour not the person), with coaching in each student's report on how to
write better feedback next time.

**Overrides.** On **④ Results & reports**, under *One student's report*, you
can replace any student's grade adjustment or feedback points by hand. Their
report shows the final figure; the results table marks what you changed.

Every evaluation keeps **its own** grading rules and overrides — changing them
here changes them for this evaluation only.

**5. Dimension letter grades** — the four rating statements (team player, quantity,
quality, effect) each average to a 0–100% score → a letter grade, shown to the
student so they know *where* they're strong or weak.

**6. Performance (High / Adequate / Low)** — when the survey collected the **forced
ranking**, this is the label the student's teammates settled on: their average rank
(High = 1, Adequate = 2, Low = 3) rounded to the nearest of the three. So two
Adequates and one Low is **Adequate**, and a dead tie between two labels lands on
Adequate, because a split verdict is not a clear High or a clear Low. Without a
ranking it comes from the pay grade (above/below the team average by a set band).

**7. Self-evaluation** — the student's own ratings appear next to their peers' on
their feedback sheet, so they can see the gap. The instructor summary puts a number
on it: for each rating statement the student answered about themselves, their own
rating minus their peers' average, averaged across the statements and shown in
points of the 7-point scale. "+1.2 (higher)" means they rated themselves 1.2 points
above their team.
"""


def _mailto(to, subject, body_html):
    """A mailto: URL that opens the computer's default mail app pre-filled.
    Body is converted to plain text (mailto can't carry HTML or attachments)."""
    q = urllib.parse.urlencode({"subject": subject or "",
                                "body": webmail.plain_text(body_html)},
                               quote_via=urllib.parse.quote)
    return f"mailto:{to}?{q}"


def _webmail_panel(key, items, results=False):
    """One "open in web mail" button per student, with a tick to keep count.

    `items` are finished messages — ``{"name", "email", "subject", "body"}``
    with every placeholder already filled — so this shows exactly what each
    student gets. Nothing is sent from here: each button opens a new message
    in Outlook on the web or Gmail, in the instructor's own mailbox, and they
    press Send there. With forty students that is forty clicks, so the ticks
    (session-only) say which ones are done when a tab gets closed half way.
    """
    provider = st.radio("Which web mail do you use?", list(webmail.PROVIDERS),
                        key=f"{key}_wm_p", horizontal=True,
                        captions=list(webmail.PROVIDERS.values()))
    st.caption(
        "✓ Nothing is sent by this method. Each button opens a new message in "
        f"{provider}, in a new browser tab, with the address, subject and text "
        "filled in — read it and press **Send** there. Sign in to the right "
        "account first. The message is plain text: formatting is dropped, but "
        "every link is written out in full so it still works.")
    if results:
        st.warning(
            "**No PDF is attached this way** — web mail cannot take an "
            "attachment from a link, so each student gets only the text of "
            "this message. Send the reports another way (the .eml files or the "
            "auto-send scripts attach them), or make sure the message does not "
            "tell them a report is attached.", icon="📎")
        if any(re.search(r"\battach", (it.get("body") or "") + " "
                         + (it.get("subject") or ""), re.I) for it in items[:1]):
            st.warning("Your message says something is **attached**. With web "
                       "mail nothing will be — change the wording first.",
                       icon="⚠️")
    sendable = [it for it in items if it.get("email")]
    missing = [it["name"] for it in items if not it.get("email")]
    if not sendable:
        st.info("No recipients with an email address.")
        return
    done_keys = []
    for it in sendable:
        tick = (f"{key}_wm_sent_"
                + hashlib.sha1(it["email"].strip().lower().encode()).hexdigest()[:12])
        done_keys.append(tick)
        c1, c2 = st.columns([4, 1], vertical_alignment="center")
        c1.link_button(f"✉️ {it['name']} — {it['email']}",
                       webmail.compose_url(provider, it["email"], it["subject"],
                                           it["body"]),
                       **FULL_WIDTH)
        c2.checkbox("Sent", key=tick)
    n_done = sum(1 for k in done_keys if st.session_state.get(k))
    st.caption(f"**{n_done} of {len(sendable)}** ticked as sent. The ticks are "
               "only a checklist for this visit — they are not saved, and they "
               "don't check your mailbox.")
    if missing:
        st.caption("No email address for: " + ", ".join(missing[:10])
                   + ("…" if len(missing) > 10 else ""))


def _mail_app_links(recipients, subject_t, body_t, course, eval_no, limit=80):
    """Render clickable 'open in your mail app' links for link-only emails."""
    st.caption("Opens your computer's default email app (Outlook, Apple Mail, …) with the "
               "message pre-filled — you just press Send. No attachments this way; for the "
               "results emails with PDFs, use the .eml pack.")
    shown = 0
    for r in recipients:
        if not r.get("email"):
            continue
        ctx = {"first_name": (r.get("name", "").split(" ") or [""])[0],
               "last_name": r.get("name", "").split(" ")[-1], "name": r.get("name", ""),
               "team": r.get("team", ""), "eval_no": eval_no, "class": course,
               "link": r.get("link", "")}
        url = _mailto(r["email"], mail.render_template(subject_t, ctx),
                      mail.render_template(body_t, ctx))
        st.markdown(f"- [✉️ {r['name']} &lt;{r['email']}&gt;]({url})")
        shown += 1
        if shown >= limit:
            st.caption(f"Showing the first {limit}.")
            break
    if shown == 0:
        st.info("No recipients with an email address.")


# Auto-send first, because it is the method that works for everybody: it needs
# no app registration, no SMTP password and no decision about this app's mail
# settings — it uses the Outlook or Mail already signed in on the instructor's
# own computer, and the messages then come from their own address.
_LINK_METHODS = ["Download auto-send scripts (Mac / Windows)",
                 "Microsoft 365 — send now", "SMTP — send now",
                 "Open in web mail — Outlook or Gmail",
                 "Open in my mail app (mailto)", "Download .eml files",
                 "Download links CSV"]
_RESULT_METHODS = ["Download auto-send scripts (Mac / Windows)",
                   "Microsoft 365 — send now", "SMTP — send now",
                   "Open in web mail — Outlook or Gmail (no PDF)",
                   "Download .eml files", "Download recipients CSV"]

# Ticked by default, on every method. "Prepare" means different machinery in
# each case — Outlook drafts, a .eml pack, scripts that save instead of send —
# but the promise is the same one everywhere: nothing has gone out yet.
REVIEW_LABEL = "Prepare them for me to look over first — don't send yet"


def _review_first(key: str, how: str) -> bool:
    """The review checkbox, with the explanation that fits this method."""
    return st.checkbox(
        REVIEW_LABEL, value=True, key=f"{key}_d", help=how)


def _api_and_drafts(method_label, key):
    """Pick the transport, and offer the safety net on both of them.

    Microsoft 365 defaulted to writing drafts for review; SMTP had no
    equivalent, so one click there sent forty real emails with no way to look
    first. SMTP cannot make drafts in a mailbox it does not own, so ticking the
    box hands back a .eml pack instead — same promise ("nothing has gone out
    yet"), different mechanism.
    """
    api = "graph" if method_label.startswith("Microsoft") else "smtp"
    drafts = _review_first(
        key,
        "Creates them as drafts in your Outlook, ready for you to send."
        if api == "graph" else
        "Builds a zip of ready-to-send email files you can open and check "
        "first, because SMTP has no drafts folder of its own.")
    return api, drafts


def _link_delivery(key, recipients, subj, body, course, eval_no, base_ok, label):
    """One dropdown for how to send an invitation/reminder (link-only) email."""
    if not base_ok:
        # Four of the six paths used to skip this check entirely, so the links
        # went out as bare "?t=..." query strings with no host in front of them.
        st.warning("Paste this app's web address above before sending anything — "
                   "without it, the links in the email go nowhere.", icon="🔗")
        return
    m = st.selectbox("How do you want to send?", _LINK_METHODS, key=f"{key}_m")
    if m.startswith(("Microsoft", "SMTP")):
        api, drafts = _api_and_drafts(m, key)
        _n = sum(1 for r in recipients if r.get("email"))
        if st.button(("Prepare " if drafts else "Send ") + f"{_n} email(s) to students",
                     type="primary", key=f"{key}_go"):
            if not base_ok:
                st.error("Enter this app's web address above first — the links need "
                         "a destination.")
            else:
                msgs = []
                for r in recipients:
                    if not r.get("email"):
                        continue
                    ctx = {"first_name": r["name"].split(" ")[0], "last_name": r["name"].split(" ")[-1],
                           "name": r["name"], "team": r["team"], "eval_no": eval_no,
                           "class": course, "link": r.get("link", "")}
                    msgs.append(mail.Message(
                        to_email=r["email"], to_name=r["name"], team=r["team"],
                        subject=mail.render_template(subj, ctx),
                        body=mail.render_template(body, ctx), attachments=[]))
                _deliver(msgs, api, drafts, ok_label=f"{label} delivered",
                         key=key)
    elif m.startswith("Open in web mail"):
        items = []
        for r in recipients:
            _nm = r.get("name", "") or ""
            ctx = {"first_name": (_nm.split() or [""])[0],
                   "last_name": _nm.split()[-1] if len(_nm.split()) > 1 else "",
                   "name": _nm, "team": str(r.get("team", "")),
                   "eval_no": eval_no, "class": course, "link": r.get("link", "")}
            items.append({"name": r.get("name", ""), "email": r.get("email", ""),
                          "subject": mail.render_template(subj, ctx),
                          "body": mail.render_template(body, ctx)})
        _webmail_panel(key, items)
    elif m.startswith("Open in my mail app"):
        st.caption("✓ Nothing is sent by this method: each link opens a message "
                   "in your own mail app for you to read and send.")
        _mail_app_links(recipients, subj, body, course, eval_no)
    elif m.startswith("Download .eml"):
        st.caption("✓ Nothing is sent by this method: you get a file per student "
                   "to open, read and send from your own mail app.")
        if st.button("Build the email files", key=f"{key}_eml", type="primary"):
            st.session_state[f"{key}_emlzip"] = emailpack.zip_folders(
                {label: emailpack.invite_items(recipients, subj, body, course, eval_no)})
        if st.session_state.get(f"{key}_emlzip"):
            st.download_button("⬇ Download .eml zip", st.session_state[f"{key}_emlzip"],
                               f"{label.lower()}_eml.zip", "application/zip",
                               key=f"{key}_emldl")
    elif m.startswith("Download auto-send"):
        drafts = _review_first(
            key,
            "The scripts put every message in your Drafts folder instead of "
            "sending it, so you can read them in Outlook or Mail and send them "
            "yourself.")
        if st.button("Build the scripts", key=f"{key}_auto", type="primary"):
            st.session_state[f"{key}_autozip"] = emailpack.send_all_pack(
                emailpack.invite_parts(recipients, subj, body, course, eval_no),
                label, drafts=drafts)
            st.session_state[f"{key}_autodrafts"] = drafts
        if st.session_state.get(f"{key}_autozip"):
            _was_drafts = st.session_state.get(f"{key}_autodrafts", True)
            st.download_button(
                "⬇ Download the zip", st.session_state[f"{key}_autozip"],
                f"{label.lower()}_{'drafts' if _was_drafts else 'autosend'}.zip",
                "application/zip", key=f"{key}_autodl")
            st.caption(
                ("Unzip it, then **double-click** `Prepare drafts (Windows).cmd` "
                 "on Windows, or `send_all_mac.applescript` on Mac. Every message "
                 "lands in your Drafts folder — nothing is sent until you send it."
                 if _was_drafts else
                 "Unzip it, then **double-click** `Send emails (Windows).cmd` on "
                 "Windows, or `send_all_mac.applescript` on Mac. This sends them "
                 "straight from your own Outlook or Apple Mail.")
                + " On Windows, right-click the zip and choose **Extract All** "
                  "first — the launcher can't run from inside the zip.")
    else:  # links CSV
        df = pd.DataFrame([{"Team": r["team"], "Name": r["name"],
                            "Email": r.get("email", ""), "Link": r.get("link", "")}
                           for r in recipients])
        st.download_button("⬇ Download links CSV", df.to_csv(index=False),
                           f"{label.lower()}_links.csv", "text/csv",
                           key=f"{key}_linkscsv")


def _results_delivery(key, teams, roster, subj, body, attach_team, course, eval_no,
                      report, narratives=None, reports=None):
    """One dropdown for how to send the feedback (results, with PDF attachments).

    `narratives` carries the approved AI summaries (v2) into every delivery path,
    so switching send method cannot change what a student receives.
    """
    narratives = narratives or {}
    reports = reports or {}
    # A pack built before a score changed carries the old figures: drop it.
    # The email text and attachment choice count too, since they are in it.
    _psig = _bundle_sig(teams, narratives, reports) + repr(
        (subj, body, bool(attach_team), sorted((report or {}).items())))
    _stale = [_drop_if_stale(f"{key}_emlzip", _psig),
              _drop_if_stale(f"{key}_autozip", _psig)]
    if any(_stale):
        st.info(_STALE_NOTE, icon="🔄")
    m = st.selectbox("How do you want to send the feedback?", _RESULT_METHODS, key=f"{key}_m")
    if m.startswith(("Microsoft", "SMTP")):
        api, drafts = _api_and_drafts(m, key)
        _n = sum(1 for tm in teams for _m in tm.members
                 if (roster.by_key.get(_m.key, {}) or {}).get("email"))
        if st.button(("Prepare " if drafts else "Send ")
                     + f"{_n} feedback report(s) to students",
                     type="primary", key=f"{key}_go"):
            msgs = _build_messages(teams, roster, subj, body, attach_team, course, eval_no,
                                   report=report, narratives=narratives,
                                   reports=reports)
            _deliver(msgs, api, drafts, ok_label="Feedback delivered", key=key)
    elif m.startswith("Open in web mail"):
        items = []
        for t in teams:
            for mm in t.members:
                cx = _ctx(mm, course, eval_no)
                rec = roster.match(mm.name) if roster else None
                items.append({"name": mm.name,
                              "email": (rec or {}).get("email", ""),
                              "subject": mail.render_template(subj, cx),
                              "body": mail.render_template(body, cx)})
        _webmail_panel(key, items, results=True)
    elif m.startswith("Download .eml"):
        st.caption("✓ Nothing is sent by this method: you get a file per student "
                   "to open, read and send from your own mail app.")
        if st.button("Build the email files", key=f"{key}_eml", type="primary"):
            st.session_state[f"{key}_emlzip"] = emailpack.zip_folders({"Results":
                emailpack.results_items(teams, roster, subj, body, attach_team,
                                        course, eval_no, report=report,
                                        narratives=narratives,
                                        reports=reports)})
            st.session_state[f"{key}_emlzip_sig"] = _psig
        if st.session_state.get(f"{key}_emlzip"):
            st.download_button("⬇ Download .eml zip", st.session_state[f"{key}_emlzip"],
                               "results_eml.zip", "application/zip",
                               key=f"{key}_emldl")
    elif m.startswith("Download auto-send"):
        drafts = _review_first(
            key,
            "The scripts put every message in your Drafts folder instead of "
            "sending it, with the student's PDF already attached, so you can "
            "read them in Outlook or Mail and send them yourself.")
        if st.button("Build the scripts", key=f"{key}_auto", type="primary"):
            st.session_state[f"{key}_autozip"] = emailpack.send_all_pack(
                emailpack.results_parts(teams, roster, subj, body, attach_team,
                                        course, eval_no, report=report,
                                        narratives=narratives,
                                        reports=reports), "Results", drafts=drafts)
            st.session_state[f"{key}_autozip_sig"] = _psig
            st.session_state[f"{key}_autodrafts"] = drafts
        if st.session_state.get(f"{key}_autozip"):
            _was_drafts = st.session_state.get(f"{key}_autodrafts", True)
            st.download_button(
                "⬇ Download the zip", st.session_state[f"{key}_autozip"],
                f"results_{'drafts' if _was_drafts else 'autosend'}.zip",
                "application/zip", key=f"{key}_autodl")
            st.caption(
                ("Unzip it, then **double-click** `Prepare drafts (Windows).cmd` "
                 "on Windows, or `send_all_mac.applescript` on Mac. Every message "
                 "lands in your Drafts folder with the student's PDF attached — "
                 "nothing is sent until you send it."
                 if _was_drafts else
                 "Unzip it, then **double-click** `Send emails (Windows).cmd` on "
                 "Windows, or `send_all_mac.applescript` on Mac. Each student's "
                 "PDF is attached automatically.")
                + " On Windows, right-click the zip and choose **Extract All** "
                  "first — the launcher can't run from inside the zip.")
    else:  # recipients CSV
        rows = []
        for t in teams:
            for mm in t.members:
                cx = _ctx(mm, course, eval_no)
                rec = roster.match(mm.name) if roster else None
                rows.append({"Team": t.team, "Name": mm.name, "Email": (rec or {}).get("email", ""),
                             "Subject": mail.render_template(subj, cx),
                             "Body": mail.render_template(body, cx)})
        st.download_button("⬇ Download recipients CSV", pd.DataFrame(rows).to_csv(index=False),
                           "results_recipients.csv", "text/csv",
                           key=f"{key}_recipcsv")


# ---- The three email composers -------------------------------------------
# Each runs as a fragment (see ui_helpers.as_fragment): typing in the subject
# or the body reruns the composer — editor, warnings, preview and send
# options — and nothing else. The formatting toolbar reports the text 200 ms
# after every pause in typing, and each report used to rerun all seven tabs,
# with every storage read and table on them, greying the page while it did.
# Everything a composer needs from storage is read by the caller and passed
# in, so an edit does no storage I/O at all. A send, a save or anything else
# that changes stored data still reruns the whole app, as it should.

@as_fragment
def _invite_composer(links, course, eval_no, base_ok, saved_cfg, screen_cfg):
    subj = st.text_input("Email subject",
                         "Your peer evaluation for {class} (Eval {eval_no})",
                         key="inv_subj")
    body = _email_body(DEFAULT_INVITE_BODY, key="inv_body")
    email_ui.warn_unfilled(subj, body)
    email_ui.warn_dates([subj, body], saved_cfg, screen_cfg)
    subj, body = email_ui.with_dates(saved_cfg, subj, body)
    email_ui.preview(subj, body, email_ui.sample_ctx(course, eval_no, links))
    _link_delivery("inv", links, subj, body, course, eval_no, base_ok,
                   "Invitations")


@as_fragment
def _reminder_composer(nonresp, course, eval_no, slug, url_default,
                       saved_teams, saved_cfg, screen_cfg):
    base_url = st.text_input("Public app URL", url_default, key="rem_url")
    subj = st.text_input("Subject",
                         "Reminder: your peer evaluation for {class}",
                         key="rem_subj")
    body = _email_body(DEFAULT_INVITE_BODY, key="rem_body", height=150)
    # Built by the same function that builds the invitations, so a reminder
    # carries the student's permanent id exactly as their first link did. This
    # used to mint its own token from team and position — the scheme 2.16.0
    # replaced — so a reminder sent after any roster edit pointed at the wrong
    # student, or at nobody.
    _by_name = {l["name"]: l for l in survey.student_links(
        base_url, slug, saved_teams, survey.token_secret(cfg))}
    _recips = []
    for r in nonresp:
        if not r["email"] or r.get("unassigned"):
            continue
        _link = _by_name.get(r["name"], {}).get("link", "")
        _recips.append({"name": r["name"], "email": r["email"],
                        "team": r["team"], "link": _link})
    _missing = [r["name"] for r in _recips if not r["link"]]
    if _missing:
        st.warning(
            "No current link for " + ", ".join(_missing[:5])
            + ("…" if len(_missing) > 5 else "")
            + " — they are not on a team at the moment. Give them "
              "one under **👥 Teams** on tab ① and their link "
              "starts working.", icon="🔗")
        _recips = [r for r in _recips if r["link"]]
    email_ui.warn_unfilled(subj, body)
    email_ui.warn_dates([subj, body], saved_cfg, screen_cfg)
    subj, body = email_ui.with_dates(saved_cfg, subj, body)
    email_ui.preview(subj, body, email_ui.sample_ctx(course, eval_no, _recips))
    _link_delivery("rem", _recips, subj, body, course, eval_no,
                   bool(base_url.strip()), "Reminders")


@as_fragment
def _results_composer(course, eval_no, saved_cfg, screen_cfg, report):
    default_subject = "Your peer evaluation feedback — Eval {eval_no}"
    default_body = (
        "Hi {first_name},<br><br>"
        "Your peer feedback for {class} (Evaluation {eval_no}) is attached. "
        "It reflects anonymous input from your teammates.<br><br>"
        "Best,<br>The teaching team"
    )
    subject_t = st.text_input("Subject template", default_subject, key="res_subj")
    body_t = _email_body(default_body, key="results_body", height=200)
    attach_team = st.checkbox("Attach team-contribution PDF", value=True,
                              key="res_attach_team",
                              help="Every member of a team gets the same sheet: "
                                   "what each of them said they contributed, "
                                   "from their self-evaluation, under their "
                                   "name. No dollars, scores or labels.")
    # Surveys saved before 2.24.0 told students this answer was anonymous.
    _prompt = str((saved_cfg or {}).get("self_contribution_prompt") or "")
    if attach_team and "anonym" in _prompt.lower():
        st.warning("This survey told students their own-contribution answer "
                   "would be **shared anonymously**, but the team contribution "
                   "PDF shows each statement under the student's name. Untick "
                   "the attachment to keep that promise, or reword the question "
                   "on tab ① before collecting answers.", icon="👥")

    # The same preview the invitation and reminder get: one real student's
    # message, rendered.
    sample = S["teams"][0].members[0]
    email_ui.warn_unfilled(subject_t, body_t)
    email_ui.warn_dates([subject_t, body_t], saved_cfg, screen_cfg)
    subject_t, body_t = email_ui.with_dates(saved_cfg, subject_t, body_t)
    email_ui.preview(subject_t, body_t, _ctx(sample, course, eval_no))

    _results_delivery("res", S["teams"], S.get("roster"), subject_t, body_t,
                      attach_team, course, eval_no, report,
                      S.get("ai_narratives") or {},
                      S.get("ai_reports") or {})


def _email_body(default_html, key, height=220):
    """The message body, written as it will look. See peerparley/email_ui.py.

    Kept as a one-line shim because three tabs call it; the editor itself,
    the rendered preview and the HTML escape hatch live in `email_ui` so all
    three get the same thing.
    """
    return email_ui.body_editor(default_html, key, height=height)


def _mailer_for(method, key="mail"):
    """Build a mailer for the chosen method, overriding the secrets default."""
    c = dataclasses.replace(cfg, email=dataclasses.replace(cfg.email, mode=method))
    return _make_mailer(c, key=key)


def _deliver(messages, method, drafts_only, ok_label="Done", key="dl"):
    """Shared send routine for invite/reminder emails (reuses the app mailer).

    `key` namespaces the widgets: this runs up to three times in a single pass
    (invitations, reminders, results), because Streamlit renders every tab's
    body on every run — so a download button with no key of its own collides
    with the one two tabs away as soon as their bytes happen to match, and the
    duplicate-id error is raised while the page is being drawn.
    """
    if not messages:
        st.warning("No recipients with an email address.")
        return
    st.write(f"Prepared {len(messages)} message(s).")
    if drafts_only and method != "graph":
        # SMTP cannot put a draft in the instructor's mailbox, and batch_send
        # silently *sent* when asked to draft over SMTP — so the checkbox used
        # to promise a review step it did not provide. A zip of .eml files is
        # the version of that promise SMTP can keep.
        items = emailpack.message_items(messages)
        st.download_button(
            f"⬇ Download {len(items)} ready-to-send email(s)",
            emailpack.zip_folders({ok_label: items}),
            f"{ok_label.lower().replace(' ', '_')}_to_review.zip", "application/zip",
            type="primary", key=f"{key}_reviewzip",
        )
        st.success(f"Nothing has been sent. {len(items)} email(s) are in the zip — "
                   "open one to check it, then send them from your own mail "
                   "program. Untick the box above to send directly instead.")
        return
    mailer = _mailer_for(method, key=key)
    if mailer is None:
        return
    prog = st.progress(0.0)
    log = st.empty()
    lines = []

    def _cb(i, total, status):
        prog.progress(i / total)
        lines.append(status)
        log.code("\n".join(lines[-12:]))

    result = mail.batch_send(messages, mailer, drafts_only=drafts_only, progress=_cb)
    st.success(f"{ok_label} — sent {result['sent']}, drafted {result['drafted']}, "
               f"failed {len(result['failed'])} of {result['total']}.")
    if result["failed"]:
        st.dataframe(pd.DataFrame(result["failed"]))


def _embed_html(markup: str) -> None:
    """Put a snippet of HTML on the page, as invisibly as possible.

    Only used for the scroll-to-top helper. It exists because
    `st.components.v1.html` is deprecated with a removal date that has already
    passed, so shipping a release that calls it invites a future Streamlit
    upgrade to break the app. `st.iframe` is the replacement — but it rejects
    `height=0`, which the old call accepted, so the two cannot simply be
    swapped (found by booting the app against both versions). Whichever is
    available is used, and if neither works the only consequence is that the
    page does not scroll itself.
    """
    iframe = getattr(st, "iframe", None)
    if iframe is not None:
        try:
            iframe(markup, height=1)
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        components.html(markup, height=0)
    except Exception:  # noqa: BLE001
        pass


def _scroll_to_top():
    """Send the viewport to the top on navigation.

    Two triggers are covered. (1) Server-side navigation (e.g. switching the
    selected survey) bumps `_nav_token`; embedding that token makes the injected
    HTML unique each time, so Streamlit remounts this iframe and re-runs the
    scroll once. (2) Tab switches are purely client-side (no rerun), so a single
    delegated click listener on the tab bar scrolls to top when a tab changes.
    All DOM work is best-effort inside the component iframe and can never raise
    into the Python app.
    """
    token = S.get("_nav_token", 0)
    _embed_html(
        f"""
        <script>
        /* nav-token:{token} — a changed token forces a remount + re-scroll */
        (function() {{
          var doc = window.parent.document;
          function toTop() {{
            try {{
              window.parent.scrollTo(0, 0);
              var sels = ['section.main', '[data-testid="stMain"]',
                          '[data-testid="stAppViewContainer"]'];
              for (var i = 0; i < sels.length; i++) {{
                var el = doc.querySelector(sels[i]);
                if (el) el.scrollTo(0, 0);
              }}
            }} catch (e) {{}}
          }}
          toTop();
          if (!window.parent.__ppTabScrollHooked) {{
            window.parent.__ppTabScrollHooked = true;
            doc.addEventListener('click', function(e) {{
              if (e.target.closest('button[role="tab"]')) setTimeout(toTop, 40);
            }}, true);
          }}
        }})();
        </script>
        """
    )


_scroll_to_top()

# ---- Start here: the four steps, ticked off from what is actually true ----
# A prose route map told a first-time instructor the order but not where they
# were in it, and nothing in the app said which step was unfinished. Each line
# below is driven by real state and names the one thing that completes it, so
# the sequence is visible without reading anything.
def _start_here(course: str, eval_no: str, chosen: bool = True) -> None:
    if not chosen:
        # Nothing picked yet — the state every instructor is in right after
        # signing in. Ticks here used to come from things that are not about
        # any survey (the app's address is known, a blank course slug that
        # happened to exist), so the panel showed progress on a survey nobody
        # had chosen. Until one is chosen, the only step is choosing.
        with st.expander("**Start here — choose a survey**", expanded=True):
            st.markdown(
                "👈 **Pick a survey in the sidebar** to carry on with it, or "
                "choose **➕ New survey…** and type the course / section to "
                "start one. Your progress on that survey appears here.")
            st.caption("Then: upload the contact list and save the survey "
                       "(tab ①), email the links, collect responses (tab ②), "
                       "and grade and send the reports (tabs ④ and ⑤).")
        return
    slug_now = survey.slugify(course, eval_no)
    try:
        snap = survey.load_roster_snapshot(vault_now(), slug_now)
    except Exception:  # noqa: BLE001
        snap = None
    have_list = S.get("survey_contact_df") is not None or bool(snap)
    saved = bool(snap)
    have_url = bool((S.get("inv_url") or getattr(cfg, "public_url", "")
                     or _this_app_url() or "").strip())
    try:
        responses = survey.response_count(vault_now(), slug_now) if saved else 0
    except Exception:  # noqa: BLE001
        responses = 0
    loaded = "long_df" in S

    steps = [
        (have_list, "Upload your contact list",
         "tab ① — names, emails and teams, one row per student"),
        (saved, "Save the survey",
         "tab ① — the button under the questions; this is what makes the "
         "student links work"),
        (responses > 0, f"Collect responses ({responses} in so far)"
         if saved else "Collect responses",
         "tab ② — watch who has answered and remind the rest"),
        (loaded, "Grade and send the reports",
         "tab ② to load the answers, then ④ for grades and ⑤ to send feedback"),
    ]
    # The app's address is read from the browser, so on any normal visit it is
    # already known and this step was a permanent tick that asked nothing of
    # anybody. It is listed only when it really is missing (an unusual host,
    # or an old Streamlit that cannot see the page address) — then it is the
    # one thing standing between the saved survey and working links.
    if not have_url:
        steps.insert(2, (False, "Enter this app's web address",
                         "tab ① — copy it from your browser's address bar, "
                         "then email the links"))
    done = sum(1 for ok, *_ in steps if ok)
    # The step you are on is the first one not done — not "how many are done,
    # plus one": the address is often known before anything else is, which
    # made a brand-new survey read "step 2 of 5" with step 1 still open.
    current = next((i for i, (ok, *_) in enumerate(steps) if not ok),
                   len(steps) - 1) + 1
    with st.expander(f"**Start here — step {current} of "
                     f"{len(steps)}**", expanded=done < len(steps)):
        for ok, label, where in steps:
            st.markdown(f"{'✅' if ok else '⬜️'} **{label}** — {where}"
                        if not ok else f"✅ **{label}**")
        st.caption("*Compare* and *Vault* are optional. So is the AI feedback "
                   "writer in the sidebar: it turns each student's peer comments "
                   "into a short summary that you read and approve before anyone "
                   "sees it. It stays off until you switch it on.")


def _override_changed(student_key: str, field: str, wkey: str) -> None:
    """A per-student override box changed: record it (saved with the rules)."""
    v = st.session_state.get(wkey)
    ov = {k: dict(v2) for k, v2 in (S.get("grade_overrides") or {}).items()}
    entry = ov.get(student_key, {})
    if v is None:
        entry.pop(field, None)
    else:
        entry[field] = float(v) if field == "adjust" else int(v)
    if entry:
        ov[student_key] = entry
    else:
        ov.pop(student_key, None)
    S["grade_overrides"] = ov


def _override_clear(keys, wkeys) -> None:
    ov = {k: dict(v) for k, v in (S.get("grade_overrides") or {}).items()}
    for k in keys:
        ov.pop(k, None)
    for w in wkeys:
        st.session_state[w] = None
    S["grade_overrides"] = ov


def _ov_wkeys(slug: str, student_key: str):
    import hashlib
    h = hashlib.sha1(f"{slug}|{student_key}".encode("utf-8")).hexdigest()[:12]
    return f"ov_adj_{h}", f"ov_pts_{h}"


def _coaching_panel(teams, ai_settings, course, eval_no) -> dict:
    """Comprehensive feedback scoring: built-in coaching is always in the
    reports; with the AI feedback writer on, the instructor can also have it
    draft personal coaching for each student, edit it, and approve it.

    Returns {student key: approved text}. Only approved drafts written from
    the student's current comments are returned, so nothing unreviewed or out
    of date reaches a report.
    """
    from peerparley import coach_ai
    st.markdown("##### Coaching on the feedback students wrote")
    st.caption("Comprehensive scoring is on, so every student's report shows "
               "how their feedback measured up, what they did well, their own "
               "comments as examples and how to improve them. Nothing about "
               "how the score was calculated is shown.")
    if not ai_settings.enabled:
        st.caption("Optional: turn on the AI feedback writer in the sidebar to "
                   "also draft a personal paragraph of coaching for each "
                   "student, for you to review before it is sent.")
        return {}
    slug = survey.slugify(course, eval_no)
    if S.get("_coach_slug") != slug:
        drafts, err = coach_ai.load(vault_now(), slug)
        S["ai_coaching"] = drafts
        S["_coach_slug"] = slug
        if err:
            st.warning(err)
    drafts = S.setdefault("ai_coaching", {})
    members = [m for t in teams for m in t.members if coach_ai.can_draft(m.coaching)]
    if not members:
        st.caption("No student wrote any feedback yet, so there is nothing to coach.")
        return {}
    ready, why = ai_settings.ready()
    todo = [m for m in members if coach_ai.current(drafts, m) is None]
    if not ready:
        st.warning(why)
    elif todo:
        st.caption("The model sees only each student's own comments, with "
                   "teammates' names removed: never comments about them, "
                   "scores, or confidential notes.")
        if st.button(f"Draft AI coaching for {len(todo)} student(s)",
                     key="coach_draft"):
            from peerparley import feedback_ai as _fai
            client = _fai.make_client(ai_settings)
            bar = st.progress(0.0)
            failed = []
            for i, m in enumerate(todo, 1):
                try:
                    text = coach_ai.draft(client, m.coaching)
                    drafts[m.key] = {"text": text, "approved": False,
                                     "fp": coach_ai.fingerprint(m.coaching)}
                except Exception as exc:  # noqa: BLE001
                    failed.append(f"{m.name}: {exc}")
                bar.progress(i / len(todo))
            ok, err = coach_ai.save(vault_now(), slug, drafts)
            if not ok:
                st.warning(f"Drafted, but not saved: {err}")
            if failed:
                st.warning("Could not draft for " + str(len(failed))
                           + " student(s): " + "; ".join(failed[:3]))
            st.rerun()
    have = [m for m in members if coach_ai.current(drafts, m)]
    n_ok = sum(1 for m in have if coach_ai.current(drafts, m).get("approved"))
    if not have:
        return {}
    st.caption(f"{len(have)} drafted · {n_ok} approved. Only approved coaching "
               "goes into the reports.")
    labels = [("✓ " if coach_ai.current(drafts, m).get("approved") else "• ")
              + m.name for m in have]
    j = st.selectbox("Review a student's coaching", range(len(have)),
                     format_func=lambda k: labels[k], key="coach_pick")
    m = have[j or 0]
    d = coach_ai.current(drafts, m)

    def _save_one(key, tkey, akey):
        cur = drafts.get(key) or {}
        cur["text"] = st.session_state.get(tkey, cur.get("text", ""))
        cur["approved"] = bool(st.session_state.get(akey, False))
        drafts[key] = cur
        coach_ai.save(vault_now(), slug, drafts)

    tkey, akey = f"coach_txt_{m.key}", f"coach_ok_{m.key}"
    st.session_state.setdefault(tkey, d.get("text", ""))
    st.session_state.setdefault(akey, bool(d.get("approved")))
    st.text_area("Coaching (edit freely)", key=tkey, height=170,
                 on_change=_save_one, args=(m.key, tkey, akey))
    c1, c2 = st.columns(2)
    c1.checkbox("Approved for this student's report", key=akey,
                on_change=_save_one, args=(m.key, tkey, akey))

    def _approve_all():
        for mm in have:
            dd = drafts.get(mm.key) or {}
            dd["approved"] = True
            drafts[mm.key] = dd
            st.session_state[f"coach_ok_{mm.key}"] = True
        coach_ai.save(vault_now(), slug, drafts)

    if n_ok < len(have):
        c2.button(f"Approve all {len(have)} drafted", key="coach_ok_all",
                  on_click=_approve_all)
    return coach_ai.approved(drafts, members)


def _student_report_panel(teams, course, eval_no, report, ai_reports,
                          narratives, settings) -> None:
    """Pick a student; override their adjustment or points; preview the report.

    The boxes are empty unless an override is set, with the computed figure as
    the placeholder, so "use what was computed" is the natural state and
    clearing a box undoes an override. The figures the student sees are the
    final ones; what was computed stays visible here and in the table's
    Overridden column.
    """
    slug = survey.slugify(course, eval_no)
    pairs = [(t, m) for t in teams for m in t.members]
    if not pairs:
        return
    ov_all = S.get("grade_overrides") or {}
    labels = [f"{t.team} · {m.name}" for t, m in pairs]
    i = st.selectbox("Student", range(len(pairs)), format_func=lambda j: labels[j],
                     key="report_pick")
    t, m = pairs[i or 0]
    ts = m.team_score or 100.0
    comp_signed = (m.computed_signed_pct if m.adjustment_overridden
                   else m.signed_pct)
    comp_pct = (comp_signed / ts * 100.0) if ts else comp_signed
    comp_pts = (m.computed_response_points if m.points_overridden
                else m.response_points)
    st.caption(
        f"Computed: grade adjustment **{comp_pct:+g}%** (score "
        f"{ts + comp_signed:g}) · response points **{comp_pts}** of "
        f"{settings.max_comment_points}"
        + (f" — {m.response_note}" if m.response_note else ""))
    st.caption("**How the adjustment was reached:** "
               + explain_adjustment(m, settings).replace("$", "\\$"))
    if m.coaching and m.coaching.get("criteria"):
        _marks = {True: "✓", None: "◐", False: "✗"}
        st.caption("**Feedback they wrote:** " + " · ".join(
            f"{c['label']} {_marks[True if c['score'] >= 0.8 else (None if c['score'] >= 0.4 else False)]}"
            for c in m.coaching["criteria"]))
    for _c in (m.concerns or []):
        st.caption("⚑ " + _c.replace("$", "\\$"))
    wa, wp = _ov_wkeys(slug, m.key)
    mine = ov_all.get(m.key, {})
    if wa not in st.session_state:
        st.session_state[wa] = mine.get("adjust")
    if wp not in st.session_state:
        st.session_state[wp] = mine.get("points")
    c1, c2, c3 = st.columns([1.2, 1.2, 0.8], vertical_alignment="bottom")
    c1.number_input("Grade adjustment override (%)", min_value=-100.0,
                    max_value=100.0, value=None, step=1.0, format="%g",
                    key=wa, placeholder=f"computed {comp_pct:+g}%",
                    on_change=_override_changed, args=(m.key, "adjust", wa),
                    help="Replaces the computed adjustment: −10 makes this "
                         "student's score 90% of the team score. Empty = use "
                         "the computed figure.")
    c2.number_input("Response points override", min_value=0, max_value=100,
                    value=None, step=1, key=wp,
                    placeholder=f"computed {comp_pts}",
                    on_change=_override_changed, args=(m.key, "points", wp),
                    help="Replaces the points for the feedback this student "
                         "wrote. Empty = use the computed figure.")
    if mine:
        c3.button("Clear", key=f"ov_clear_{wa}", on_click=_override_clear,
                  args=([m.key], [wa, wp]),
                  help="Back to the computed figures for this student.")
    adj = mine.get("adjust")
    if adj is not None:
        hi = (settings.max_multiplier - 1) * 100.0
        lo = (settings.min_multiplier - 1) * 100.0
        if adj > hi + 1e-9 or adj < lo - 1e-9:
            st.warning(f"This override ({adj:+g}%) is outside the caps on the "
                       f"Grading rules tab ({lo:+g}% to {hi:+g}%). It is "
                       f"applied as you set it.", icon="✏️")
    if len(ov_all):
        names = [mm.name for _t, mm in pairs if ov_all.get(mm.key)]
        stale = [k for k in ov_all if k not in {mm.key for _t, mm in pairs}]
        cc1, cc2 = st.columns([3, 1], vertical_alignment="center")
        cc1.caption(f"✎ {len(names)} student(s) with overrides in this "
                    f"evaluation: " + ", ".join(names[:8])
                    + ("…" if len(names) > 8 else "")
                    + (f" (and {len(stale)} for student(s) no longer in "
                       f"these results)" if stale else ""))
        cc2.button("Clear all overrides", key="ov_clear_all",
                   on_click=_override_clear,
                   args=(list(ov_all), [w for _t, mm in pairs
                                        for w in _ov_wkeys(slug, mm.key)]))

    # Opt-in: building a PDF and rasterising it pushes a few hundred
    # kilobytes to the browser, so it happens only when asked for.
    if st.checkbox("Show this student's report on screen", key="prev_student",
                   help="Builds and shows one report, with any override "
                        "applied. The zip above has all of them."):
        pdf = pdfgen.build_individual_pdf(
            m, eval_no, course, report=ai_reports.get(m.key, report),
            narrative=narratives.get(m.key, ""))
        if narratives.get(m.key):
            st.caption("This preview includes the approved AI narrative.")
        _render_pdf(pdf, key="student_preview", label=f"{m.name}'s report (PDF)")


def _grading_sig() -> str:
    return repr((dataclasses.asdict(S.get("settings") or GradeSettings()),
                 sorted((S.get("grade_overrides") or {}).items())))


def _save_grading_if_changed(course: str, eval_no: str) -> None:
    """Store this evaluation's grading rules and overrides when they change.

    Written only when something actually changed, only for an evaluation that
    has a course name, and only by someone allowed to change it. A failure is
    said once and never takes the page down: the rules still apply for this
    visit.
    """
    if not (course or "").strip():
        return
    slug = survey.slugify(course, eval_no)
    if S.get("_grading_loaded_for") != slug:
        return
    sig = _grading_sig()
    if S.get("_grading_saved_sig") == sig:
        return
    try:
        _own = survey.survey_owner(vault_now(), slug)
        if _own not in (None, "") and not survey.can_access(_own, user):
            return
        survey.save_grading(vault_now(), slug,
                            dataclasses.asdict(S.get("settings") or GradeSettings()),
                            S.get("grade_overrides") or {})
        S["_grading_saved_sig"] = sig
    except Exception as exc:  # noqa: BLE001
        if not S.get("_grading_save_warned"):
            S["_grading_save_warned"] = True
            st.warning(f"These grading rules could not be saved for this "
                       f"evaluation ({exc}). They apply for this visit.",
                       icon="⚠️")


_start_here(course, eval_no,
            chosen=(choice != "➕ New survey…") or bool((course or "").strip()))

tabs = st.tabs([
    "① Set up survey", "② Collect responses", "③ Grading rules",
    "④ Results & reports", "⑤ Send feedback", "📈 Compare", "🔒 Vault",
])

# =========================================================================== #
# TAB 1 — Survey setup (upload contact list, configure, send links)
# =========================================================================== #
with tabs[0]:
    st.subheader("Set up & send the survey")
    st.caption("Step 1 of 5. Upload the **contact list** (names, emails, teams) — the only "
               "input needed. PeerParley builds a personal evaluation link for every "
               "student; their answers become the grading input directly. When you've "
               "sent the links, move to **② Collect responses**.")
    slug = survey.slugify(course, eval_no)
    st.caption(f"Everything on this page is filed under **{course or '(no course yet)'} "
               f"· Evaluation {eval_no}**. Change either one in the sidebar to work on a "
               f"different section or round.")
    # Read once, used by the preview below and by the save and link sections
    # further down. On a second visit this is the student list — the uploader is
    # empty, because the file was uploaded the first time.
    _saved_snap = survey.load_roster_snapshot(vault_now(), slug)
    _is_saved = _saved_snap is not None

    if S.get("_round_flash"):
        st.success(S.pop("_round_flash"), icon="🔁")

    # ---- A new round, started from an earlier one ---------------------------
    # Changing the evaluation number used to open an empty survey: the
    # spreadsheet again (without any 👥 Teams edits since), and the default
    # questions. Offered only for a survey not saved yet, and only from the
    # surveys this instructor can see — the list the sidebar already read.
    _rounds = ([] if (_is_saved or not (course or "").strip()) else
               survey.round_candidates(_mine, course, exclude_slug=slug))
    if _rounds:
        with st.container(border=True):
            st.markdown(f"**🔁 Start {course} · Evaluation {eval_no} from an "
                        f"earlier round**")
            st.caption("Copies the teams **as they are now** — including every "
                       "change made under 👥 Teams — and that survey's questions, "
                       "report settings and grading rules. Not copied: the open "
                       "and close dates, the responses, and any grade "
                       "overrides. Every student gets a new link, "
                       "so the two rounds never mix. Or skip this and upload a "
                       "contact list below.")
            _rlabels = [f"{(r['course'] or '(no course)')} · Eval {r['eval_no']} — "
                        f"{r['teams']} team(s), {r['students']} student(s)"
                        for r in _rounds]
            rc1, rc2 = st.columns([3, 2], vertical_alignment="bottom")
            _ri = rc1.selectbox("Copy from", range(len(_rounds)),
                                format_func=lambda i: _rlabels[i], key="round_src")
            if rc2.button(f"Copy into Eval {eval_no}", type="primary",
                          key="round_copy", **FULL_WIDTH):
                _src = _rounds[_ri or 0]
                try:
                    _, _sum = survey.start_round_from(
                        vault_now(), _src["slug"], course, eval_no,
                        owner=user["user"])
                except Exception as exc:  # noqa: BLE001
                    st.error(f"Nothing was copied: {exc}")
                else:
                    # Load the new round's saved settings onto the page, and
                    # leave the uploader empty: the stored list is the list.
                    for _k in ("survey_cfg", "_cfg_loaded_for",
                               "survey_contact_df", "survey_contact_sig",
                               "survey_contact_warnings", "survey_contact_error"):
                        S.pop(_k, None)
                    S["_roster_upload_gen"] = S.get("_roster_upload_gen", 0) + 1
                    vault_now().refresh()
                    S["_round_flash"] = (
                        f"Started **{course} · Evaluation {eval_no}** from "
                        f"{_src['course']} · Eval {_src['eval_no']}: "
                        f"{_sum['teams']} team(s), {_sum['students']} student(s)"
                        + (f", plus {_sum['unassigned']} on no team"
                           if _sum["unassigned"] else "")
                        + ". The questions and report settings came across; "
                          "the dates did not. Next: set the open and close "
                          "dates under **Schedule**, press **Save these "
                          "settings**, then email the new links.")
                    st.rerun()

    # ---- Downloadable starter template --------------------------------------
    _tpl_path = os.path.join(_ASSET_DIR, "ContactList_Template.xlsx")
    if os.path.exists(_tpl_path):
        with open(_tpl_path, "rb") as _f:
            _tpl_bytes = _f.read()
        c_tpl, c_note = st.columns([1, 2])
        with c_tpl:
            st.download_button(
                "⬇️ Download contact list template",
                _tpl_bytes,
                file_name="ContactList_Template.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="dl_contact_template",
            )
        with c_note:
            st.caption("🟡 **Fill in the yellow cells only** — first name, last name, "
                       "email, class, section, and team. The green header and the grey "
                       "columns fill in automatically; don't edit them. Then upload the "
                       "saved file below.")
    else:
        st.caption("🟡 Tip: your contact list needs first name, last name, email, class, "
                   "section, and team for every student.")

    # The key carries a generation number so the uploader can be emptied —
    # Streamlit offers no other way to clear a file_uploader. It is bumped
    # after a spreadsheet is saved and when the instructor moves to another
    # survey. Before, the file stayed put: every later Save rebuilt the teams
    # from it, undoing every change made under 👥 Teams, and a new survey
    # opened with the previous survey's spreadsheet already in it.
    contact_file = st.file_uploader(
        "Contact list (CSV/XLSX)", type=["csv", "xlsx", "xls"],
        key=f"survey_roster_{S.get('_roster_upload_gen', 0)}")
    # Parsed once per file, not on every click. Streamlit hands the uploader's
    # file back on every rerun, and this used to re-read it each time — for a
    # workbook, a fresh openpyxl parse on every press of every button on every
    # tab. The Qualtrics uploader below already guarded itself this way.
    #
    # And guarded. A bad file used to raise straight out of here, and because
    # every tab renders on every run, the traceback replaced the entire app.
    # `ingest.InputError` carries a message written for the instructor.
    _csig = (f"{getattr(contact_file, 'name', '')}:{getattr(contact_file, 'size', 0)}"
             if contact_file is not None else "")
    if contact_file is None:
        S.pop("survey_contact_sig", None)
        S.pop("survey_contact_error", None)
    elif S.get("survey_contact_sig") != _csig:
        S["survey_contact_sig"] = _csig
        S.pop("survey_contact_error", None)
        try:
            _df = ingest.read_table(contact_file, contact_file.name)
            _errs, _warns = survey.contact_list_problems(_df)
            if _errs:
                raise ingest.InputError(" ".join(_errs))
            S["survey_contact_df"] = _df
            S["survey_contact_warnings"] = _warns
        except ingest.InputError as exc:
            S.pop("survey_contact_df", None)
            S["survey_contact_error"] = str(exc)
        except Exception as exc:  # noqa: BLE001
            S.pop("survey_contact_df", None)
            S["survey_contact_error"] = (
                "That file could not be read. Open it in Excel or Google Sheets, "
                "save it again as CSV or .xlsx, and upload the saved copy. "
                f"({type(exc).__name__}: {str(exc)[:160]})")
    if S.get("survey_contact_error"):
        st.error(S["survey_contact_error"], icon="📄")
    elif contact_file is not None:
        for _w in S.get("survey_contact_warnings") or []:
            st.warning(_w, icon="⚠️")
    cdf = S.get("survey_contact_df") if contact_file is not None else None

    # Either the list just uploaded, or — on a second visit, when the uploader is
    # empty — the one already saved for this survey. Without the fallback the
    # page looked unset up: no teams, no student count, nothing to send.
    teams_preview = (_contact_teams(cdf, S.get("survey_contact_sig", ""))
                     if cdf is not None
                     else dict((_saved_snap or {}).get("teams", {}) or {}))
    if teams_preview:
        nstud = sum(len(v) for v in teams_preview.values())
        if cdf is not None:
            st.success(f"{len(teams_preview)} team(s), {nstud} student(s) with teammates.")
        else:
            st.success(f"Saved earlier: {len(teams_preview)} team(s), {nstud} "
                       f"student(s). Nothing to upload again unless the list "
                       f"itself has changed.")
        with st.expander("Teams preview"):
            for _tname, members in teams_preview.items():
                st.write(f"**Team {_tname}** — "
                         + ", ".join(m["name"] for m in members))
        no_email = [m["name"] for members in teams_preview.values()
                    for m in members if not m.get("email")]
        if no_email:
            st.warning(f"{len(no_email)} student(s) have no email and can't be sent a "
                       "link: " + ", ".join(no_email[:8]) + ("…" if len(no_email) > 8 else ""))

    # ---- edit the saved teams -------------------------------------------------
    # Only once a roster is saved: before that the contact list is the roster,
    # and the thing to change is the spreadsheet. Afterwards the saved snapshot
    # is what links and answers are attached to, so changing it is an edit
    # rather than an upload — and until 2.16.0 there was no safe way to make
    # one. Rosters are now keyed by permanent student ids, so there is.
    if _is_saved:
        # A toggle, not a collapsed expander. Streamlit runs the body of an
        # expander whether or not it is open, and this one builds five widgets
        # per student: measured as the single most expensive thing on a
        # steady rerun — a quarter of a second at 40 students, growing with
        # the class — paid on every click anywhere in the app, for a panel
        # nobody had opened. Off, it costs nothing.
        _owner_now = survey.survey_owner(vault_now(), slug)
        if st.toggle("👥 Teams — add, move or remove a student",
                     key="roster_open",
                     help="Changes here take effect immediately. Every student "
                          "keeps the same personal link, and an edit that "
                          "would affect answers already collected says so and "
                          "asks first."):
            with st.container(border=True):
                st.caption("Changes here take effect immediately. Every student "
                           "keeps the same personal link, and an edit that would "
                           "affect answers already collected says so and asks "
                           "first.")
                roster_ui.render_fragment(
                    vault_now(), slug,
                    read_only=not survey.can_access(_owner_now, user))

    # ---- Already collected in Qualtrics? Upload the raw export instead -------
    with st.expander("Already have responses? Upload a Qualtrics / raw export - Optional - RARELY USED"):
        st.caption("Use this if you ran the evaluation in Qualtrics instead of the built-in "
                   "survey. Upload the raw export (CSV or XLSX) — PeerParley reads the "
                   "standard peer-evaluation layout (ratings, ranking, $ allocation, "
                   "comments) and grades it exactly like collected responses. No column "
                   "mapping needed.")
        qfile = st.file_uploader("Qualtrics raw export (CSV/XLSX)",
                                 type=["csv", "xlsx", "xls"], key="qualtrics_upload")
        # Streamlit hands this uploader's file back on every rerun, so without a
        # guard the export was re-parsed and re-installed on every click —
        # silently overwriting responses loaded on tab ② or a bundle opened from
        # the vault, and then autosaving the clobbered copy. Parse once per file.
        _qsig = (f"{getattr(qfile, 'name', '')}:{getattr(qfile, 'size', 0)}"
                 if qfile is not None else "")
        if qfile is not None and S.get("qualtrics_sig") != _qsig:
            try:
                q_long, q_self, q_roster, q_rep = ingest.parse_qualtrics_export(
                    qfile, qfile.name)
            except ingest.InputError as exc:
                # Written for the instructor already — shown as it stands.
                st.error(str(exc), icon="📄")
                q_long = None
            except Exception as exc:  # noqa: BLE001
                st.error("That export could not be read. In Qualtrics, use Data "
                         "& Analysis → Export → CSV, and upload the file it "
                         f"gives you. ({type(exc).__name__}: {str(exc)[:160]})",
                         icon="📄")
                q_long = None
            if q_long is not None and not q_long.empty:
                S["qualtrics_sig"] = _qsig
                S["qualtrics_report"] = q_rep
                S["long_df"] = q_long
                S["self_evals"] = q_self
                S["roster"] = q_roster
                m1, m2, m3 = st.columns(3)
                m1.metric("Evaluation rows", q_rep["rows"])
                m2.metric("Respondents", q_rep["evaluators"])
                m3.metric("Teams", q_rep["teams"])
                st.success("Parsed the export. Open **④ Results & reports** to see the "
                           "grades, then **⑤ Send feedback**.")
                with st.expander("Preview parsed rows"):
                    st.dataframe(q_long.head(30), **FULL_WIDTH)
            elif q_long is not None:
                st.warning("No evaluation rows found in that file. Use the file "
                           "Qualtrics gives you under Export → CSV, with its "
                           "original first row of question codes still in place.")
        elif qfile is not None and S.get("qualtrics_report"):
            _r = S["qualtrics_report"]
            m1, m2, m3 = st.columns(3)
            m1.metric("Evaluation rows", _r["rows"])
            m2.metric("Respondents", _r["evaluators"])
            m3.metric("Teams", _r["teams"])
            st.caption("Already loaded. Open **④ Results & reports** for the grades. "
                       "To load a different file, remove this one first.")

    # On a second visit this page must show what was SAVED, not the factory
    # defaults. Without this, a returning instructor saw default questions and an
    # empty schedule — and "Save these settings" would then have written those
    # defaults over their real ones. Loaded once per survey, so edits made
    # during the session are never clobbered by a rerun.
    if S.get("_cfg_loaded_for") != slug:
        S["_cfg_loaded_for"] = slug
        if _is_saved:
            S["survey_cfg"] = survey.load_survey(vault_now(), slug)
            S.pop("survey_cfg_dirty", None)
    cur = {**survey.DEFAULT_SURVEY, **(S.get("survey_cfg") or {})}

    with st.expander("Questions — turn each on or off"):
        st.caption("Modelled on the MGT 301 peer evaluation. Switch any block off and "
                   "students won't see it.")
        cur["ask_ratings"] = st.checkbox("Rating matrix — 4 statements, 7-point agree/disagree",
                                         value=cur["ask_ratings"])
        cur["ask_improve"] = st.checkbox("Qualitative — how to increase their contribution",
                                         value=cur["ask_improve"])
        cur["ask_contribution"] = st.checkbox("Qualitative — their most significant contributions",
                                              value=cur["ask_contribution"])
        cur["ask_ranking"] = st.checkbox("Forced ranking — High / Adequate / Low performer",
                                         value=cur["ask_ranking"])
        cur["ask_allocation"] = st.checkbox(
            "Pay allocation — split $100 among teammates (not themselves)",
            value=cur["ask_allocation"])
        cur["ask_self_contribution"] = st.checkbox("Your own contribution — free text",
                                                   value=cur["ask_self_contribution"])
        cur["ask_confidential"] = st.checkbox("Confidential note to the instructor",
                                              value=cur["ask_confidential"])
        cur["show_header"] = st.checkbox("Header — name, class, section, team-member list",
                                         value=cur["show_header"])
        if not cur["ask_allocation"]:
            st.warning("With pay allocation off, the $ peer-ratio can't be computed — grade "
                       "adjustments will be flat. Leave it on unless you have a reason.")
        if not (cur["ask_improve"] or cur["ask_contribution"]):
            st.warning("With both written questions off, students write nothing, so "
                       "there is no comment quality to measure — written feedback "
                       "will not affect anyone's grade.")

    with st.expander("Wording"):
        cur["title"] = st.text_input("Title", cur["title"])
        cur["intro"] = st.text_area("Intro (markdown)", cur["intro"], height=80)
        if cur["ask_ratings"]:
            cur["ratings_prompt"] = st.text_input("Rating-matrix prompt", cur["ratings_prompt"])
            _sts = list(cur.get("rating_statements") or survey.RATING_STATEMENTS)
            _sts += [""] * (4 - len(_sts))
            for _k in range(4):
                _sts[_k] = st.text_input(f"Statement {_k + 1}", _sts[_k], key=f"stmt_{_k}")
            cur["rating_statements"] = [s for s in _sts if s.strip()]
        if cur["ask_improve"]:
            cur["improve_prompt"] = st.text_input(
                "‘Increase contribution’ prompt (use {member} for the name)", cur["improve_prompt"])
        if cur["ask_contribution"]:
            cur["contribution_prompt"] = st.text_input(
                "‘Most significant contributions’ prompt (use {member})", cur["contribution_prompt"])
        if cur["ask_ranking"]:
            cur["ranking_prompt"] = st.text_input("Forced-ranking prompt", cur["ranking_prompt"])
        if cur["ask_allocation"]:
            cur["allocation_prompt"] = st.text_input("Pay-allocation prompt", cur["allocation_prompt"])
            cur["points_total"] = int(st.number_input("Dollars to allocate", 10, 1000,
                                                       int(cur["points_total"]), 10))
        if cur["ask_self_contribution"]:
            cur["self_contribution_prompt"] = st.text_input("Your-contribution prompt",
                                                           cur["self_contribution_prompt"])
        if cur["ask_confidential"]:
            cur["confidential_prompt"] = st.text_input("Confidential-note prompt",
                                                       cur["confidential_prompt"])

    cur.setdefault("report", dict(getattr(survey, "REPORT_DEFAULTS", {
        "performance": True, "grade_adjustment": True, "dimensions": True,
        "pay_grade": True, "valued": True, "focus": True, "response_quality": True,
        "coaching": True})))
    with st.expander("What students see in their feedback report"):
        st.caption("Choose which sections appear on each student's feedback PDF. "
                   "Grading is unaffected — this only changes what's shown to students.")
        rp = dict(cur["report"])
        rp["performance"] = st.checkbox("Performance label (High / Adequate / Low)",
                                        value=rp.get("performance", True))
        rp["grade_adjustment"] = st.checkbox(
            "Peer performance score (their score, with a plain explanation)",
            value=rp.get("grade_adjustment", True))
        rp["dimensions"] = st.checkbox("Rating meters + dimension letter grades",
                                       value=rp.get("dimensions", True))
        rp["pay_grade"] = st.checkbox("Pay grade", value=rp.get("pay_grade", True))
        rp["response_quality"] = st.checkbox(
            "Peer feedback score (points for the feedback they wrote)",
            value=rp.get("response_quality", True))
        rp["coaching"] = st.checkbox(
            "Coaching on the feedback they wrote (comprehensive scoring)",
            value=rp.get("coaching", True),
            help="Shown when feedback is scored Comprehensive on ③ Grading "
                 "rules: how their feedback measured up, what they did well, "
                 "their own comments as examples and how to improve them.")

        # ---- written feedback: narrative, raw comments, or both ----------
        st.markdown("###### Written feedback")
        st.caption("What each student receives in words. The AI narrative only "
                   "appears for students whose draft you approved on the "
                   "④ Results tab.")
        _WF_BOTH = "Summary **and** their teammates' comments"
        _WF_SUMMARY = "Summary only"
        _WF_RAW = "Their teammates' comments only"
        _WF_NONE = "No written feedback"

        def _written_mode(flags):
            narr = flags.get("narrative", True)
            raw = flags.get("valued", True) or flags.get("focus", True)
            if narr and raw:
                return _WF_BOTH
            if narr:
                return _WF_SUMMARY
            if raw:
                return _WF_RAW
            return _WF_NONE

        _wf = st.radio(
            "Written feedback", [_WF_BOTH, _WF_SUMMARY, _WF_RAW, _WF_NONE],
            index=[_WF_BOTH, _WF_SUMMARY, _WF_RAW, _WF_NONE].index(
                _written_mode(rp)),
            label_visibility="collapsed", key="report_written_mode")

        if _wf == _WF_BOTH:
            rp["narrative"], rp["valued"], rp["focus"] = True, True, True
            st.caption("The summary sits above the bullets it was written from, "
                       "so a student can check it against what was actually said.")
        elif _wf == _WF_SUMMARY:
            rp["narrative"], rp["valued"], rp["focus"] = True, False, False
            st.caption(
                "Cleaner to read, and it spares students the blunter phrasings. "
                "Worth knowing the trade: they cannot check the summary against "
                "the source, so it rests entirely on your review of it — and a "
                "student who received no approved draft gets no written "
                "feedback at all.")
        elif _wf == _WF_RAW:
            rp["narrative"], rp["valued"], rp["focus"] = False, True, True
            st.caption("Their teammates' own words, unedited. This is what "
                       "PeerParley sent before the AI writer existed.")
        else:
            rp["narrative"], rp["valued"], rp["focus"] = False, False, False
            st.caption("Numbers only — no comments and no summary.")

        with st.expander("Fine-grained control"):
            rp["valued"] = st.checkbox(
                "“What your teammates valued” (contributions)",
                value=rp.get("valued", True), key="report_valued")
            rp["focus"] = st.checkbox(
                "“Where to focus next” (improvements)",
                value=rp.get("focus", True), key="report_focus")
            rp["narrative"] = st.checkbox(
                "“Summary of your peer feedback” (AI narrative, when approved)",
                value=rp.get("narrative", True), key="report_narrative")

        cur["report"] = rp

    cur["is_open"] = st.toggle("Accept submissions (master switch)", value=cur["is_open"],
                               help="Turn off to close the survey immediately, regardless "
                                    "of the dates below.")

    with st.expander("Schedule — open / close dates (optional)"):
        # ---- whose clock? ------------------------------------------------
        # The app's own clock is the server's, which on Streamlit Cloud is UTC.
        # An instructor in Arizona setting "closes Friday 5pm" was setting 5pm
        # UTC — 10am their time — and the survey shut mid-morning. The clock is
        # now something they state, and every open/close time is read against
        # it. The browser offers the right answer, so the usual case is one
        # click of confirmation rather than arithmetic.
        _browser_offset = _browser_clock_offset()
        if cur.get(survey.CLOCK_KEY) is None and _browser_offset is not None:
            # Nobody has chosen yet, and the browser knows its own zone — so the
            # usual case is that this is already right and the instructor only
            # has to glance at it.
            cur[survey.CLOCK_KEY] = _browser_offset
        st.caption(survey.describe_clock(cur))
        _server_now = dt.datetime.now()
        ck1, ck2 = st.columns([1, 1.3])
        _stated = ck1.time_input(
            "What time is it where you are?",
            survey.local_now(cur).time().replace(second=0, microsecond=0),
            key="clock_now",
            help="PeerParley compares your open and close times against this "
                 "clock. Set it once per evaluation and the schedule means what "
                 "it says — otherwise the times are read in the server's own "
                 "time zone, which is usually UTC.")
        if ck2.button("Set this as my clock", key="clock_set",
                      **FULL_WIDTH):
            cur[survey.CLOCK_KEY] = survey.offset_from_wall_clock(
                dt.datetime.combine(_server_now.date(), _stated), _server_now)
            S["survey_cfg"] = cur
            st.rerun()
        if survey.clock_offset(cur) and ck2.button(
                "Use the server's clock instead", key="clock_reset",
                **FULL_WIDTH):
            cur[survey.CLOCK_KEY] = 0
            S["survey_cfg"] = cur
            st.rerun()
        if _browser_offset is not None and survey.clock_offset(cur) != _browser_offset:
            st.caption(f"Your browser says it is "
                       f"{(_server_now + dt.timedelta(minutes=_browser_offset)):%I:%M %p} "
                       f"where you are.")
        st.caption("Every time below is on that clock — so is what students see.")
        st.divider()

        _local_now = survey.local_now(cur)
        use_open = st.checkbox("Set an OPEN date", value=bool(cur.get("opens_at")))
        if use_open:
            _o = survey.parse_dt(cur.get("opens_at")) or _local_now
            co1, co2 = st.columns(2)
            od = co1.date_input("Opens on", _o.date(), key="open_d")
            ot = co2.time_input("Opens at", _o.time().replace(microsecond=0), key="open_t")
            cur["opens_at"] = dt.datetime.combine(od, ot).isoformat()
        else:
            cur["opens_at"] = ""
        use_close = st.checkbox("Set a CLOSE date", value=bool(cur.get("closes_at")))
        if use_close:
            _c = survey.parse_dt(cur.get("closes_at")) or (_local_now + dt.timedelta(days=7))
            cc1, cc2 = st.columns(2)
            cd = cc1.date_input("Closes on", _c.date(), key="close_d")
            ct = cc2.time_input("Closes at", _c.time().replace(microsecond=0), key="close_t")
            cur["closes_at"] = dt.datetime.combine(cd, ct).isoformat()
        else:
            cur["closes_at"] = ""
        st.caption("Write `{open_date}` or `{close_date}` in an email to "
                   "students and these dates are filled in — e.g. *Please "
                   "finish by {close_date}.* The emails quote the **saved** "
                   "schedule, so save after changing a date.")
    S["survey_cfg"] = cur

    _state = survey.window_state(cur)
    _badge = {"open": "🟢 Open", "not_yet": "🟡 Scheduled — not open yet",
              "closed": "🔴 Closed (past the close date)",
              "disabled": "🔴 Closed (master switch off)"}[_state]
    st.caption(f"Current status for students: **{_badge}** · {survey.window_message(cur)}")

    _own = survey.survey_owner(vault_now(), slug)
    if _own not in (None, "") and is_admin is False and not survey.can_access(_own, user):
        st.warning(f"A survey with this course/eval already exists and belongs to "
                   f"`{_own}`. Choose a different course or evaluation number.")
    # Is this survey stored, and does it match what is on screen? Tabs ④ and ⑤
    # read the saved copy, and students open the saved copy, so "saved" is the
    # difference between settings that apply and settings that only look set.
    _shift = (survey.roster_shift(vault_now(), slug, cdf)
              if (cdf is not None and _is_saved) else
              {"teams": [], "responses": 0, "safe": True})

    # Coming back to a survey that is already saved is the ordinary case, and the
    # file uploader is empty then — the contact list was uploaded last week. The
    # stored roster is the list, so the page works from it: the save button
    # writes the questions, schedule and report settings and leaves the roster
    # exactly as students' links expect, and the links themselves are rebuilt
    # from that same stored list. Both used to be greyed out, which left no way
    # to change a closing date or re-send a link on a second visit.
    _saved_team_list = dict((_saved_snap or {}).get("teams", {}) or {})
    _config_only = cdf is None and _is_saved
    _not_safe_to_resave_note = ""
    if cdf is not None and _is_saved and _shift["teams"]:
        _not_safe_to_resave_note = (
            "These links come from the student list already saved here, which is "
            "what they open. The list you have uploaded differs — save it to make "
            "it the live one.")

    if cdf is None and not _is_saved:
        st.info("Upload a contact list above, then save — that is what makes the "
                "student links work.", icon="⬆️")
    if _config_only:
        _n_saved = sum(len(v) for v in _saved_team_list.values())
        st.caption(
            f"Working from the student list already saved here: "
            f"{len(_saved_team_list)} team(s), {_n_saved} student(s). Saving "
            f"updates the questions, the schedule and what students see — it "
            f"leaves that list alone, so the links already sent keep working. "
            f"Upload a contact list above only if the list itself has changed.")
    if not _shift["safe"]:
        # This used to block the save outright, because re-saving renumbered
        # students and handed their answers to a teammate. Identity is now a
        # permanent id that survives the re-upload, so it is a caution rather
        # than a stop: the upload will move people, but it moves them *without*
        # the per-student confirmation the Teams editor gives.
        st.warning(
            f"**This contact list changes who is on "
            f"{'a team' if len(_shift['teams']) == 1 else 'some teams'} that "
            f"already has answers in.** {_shift['responses']} submission(s) are "
            f"stored for "
            f"{'team' if len(_shift['teams']) == 1 else 'teams'} "
            f"{', '.join(_shift['teams'])}. Everyone keeps their own link and "
            f"their own answers — but a bulk upload will not tell you which "
            f"answers stop applying, the way **👥 Teams** above does for one "
            f"student at a time. For a change of one or two students, use that "
            f"instead.",
            icon="⚠️",
        )
    # A deliberate re-upload over a saved roster is allowed — it is how a
    # corrected spreadsheet gets in — but it replaces the saved teams wholesale,
    # edits included. Said before the button, not discovered after it.
    if cdf is not None and _is_saved:
        st.info("Saving will **replace the saved teams with this spreadsheet** — "
                "including any changes made under **👥 Teams**. Every student "
                "keeps their link. To keep the teams as they are, remove the "
                "file from the uploader (✕) and save.", icon="📄")
    if S.get("_save_flash"):
        st.success(S.pop("_save_flash"), icon="✅")
    if st.button(("💾 Save these settings" if _config_only
                  else "💾 Save — and make the student links live"),
                 type="primary",
                 disabled=(cdf is None and not _is_saved),
                 help=("Writes the questions, the schedule and the report settings. "
                       "The saved student list is left as it is, so links already "
                       "sent keep working." if _config_only else
                       "Writes the questions, the schedule, the report settings and "
                       "the team list to your storage. Until you do this, the links "
                       "do not open for students and tabs ④ and ⑤ use the last "
                       "saved version.")):
        if _own not in (None, "") and not survey.can_access(_own, user):
            st.error(f"Can't save — this course/eval belongs to `{_own}`.")
        else:
            try:
                if _config_only:
                    sl, teams = survey.save_config(course, eval_no, cur,
                                                   vault_now())
                    nstud = sum(len(v) for v in teams.values())
                    S["_save_flash"] = (
                        f"Saved. The questions, schedule and report settings are "
                        f"updated for all {nstud} student(s); the teams are as "
                        f"you left them and every link still works.")
                else:
                    stamp = user["user"] if _own in (None, "") else None
                    sl, teams = survey.save_setup(course, eval_no, cdf, cur,
                                                  owner=stamp)
                    nstud = sum(len(v) for v in teams.values())
                    S["_save_flash"] = (
                        f"Saved: {len(teams)} team(s), {nstud} student(s). The "
                        f"student links are now live. From here on, change "
                        f"teams under **👥 Teams** — the spreadsheet has been "
                        f"set aside so that saving again cannot undo those "
                        f"changes."
                        + ("" if cfg.vault.backend != "local" else
                           " ⚠️ Storage is set to 'local', which means this "
                           "server's own disk — fine for trying things out, but "
                           "it can be wiped at any time. Use your university "
                           "storage before collecting real responses."))
                    # The spreadsheet has done its job: the stored roster is
                    # the list now. Empty the uploader, or the next press of
                    # Save rebuilds the teams from the file and throws away
                    # every move, addition and removal made since.
                    S["_roster_upload_gen"] = S.get("_roster_upload_gen", 0) + 1
                    for _k in ("survey_contact_df", "survey_contact_sig",
                               "survey_contact_warnings", "survey_contact_error"):
                        S.pop(_k, None)
                    vault_now().refresh()
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(f"Could not save: {exc}")

    st.divider()
    st.markdown("##### Send personal links")
    _detected_url = _this_app_url()
    base_url = st.text_input(
        "This app's web address",
        (getattr(cfg, "public_url", "") or "") or _detected_url,
        key="inv_url",
        placeholder="https://your-peerparley-address",
        help="Filled in from the address you are using right now. Each student's "
             "link is this address plus a private code that opens only their own "
             "form. Change it only if students should reach a different address "
             "from the one you are on.")
    if _detected_url and base_url.strip().rstrip("/") == _detected_url:
        st.caption(f"Taken from the address you are using: `{_detected_url}`")
    elif _detected_url and base_url.strip():
        st.caption(f"Note: you are using `{_detected_url}` right now — the links "
                   f"will point somewhere else.")
    _base_ok = bool(base_url.strip())
    # Two ways to email forty students a link that cannot work, both of which
    # used to pass without a word: sending before the survey is saved (the link
    # opens "this evaluation isn't available"), and sending with no address (the
    # link is a bare query string that points nowhere). Neither reports an error
    # to the instructor, and both are only discovered by a student.
    if not _is_saved:
        st.warning("Save the survey first (the button above). Until it is saved, "
                   "a student opening their link is told the evaluation is not "
                   "available.", icon="🛑")
    if not _base_ok:
        st.warning("Paste this app's web address above. Without it the links have "
                   "no destination.", icon="🔗")
    if _is_saved and _base_ok:
        # Built from the SAVED team list, always — not from whatever happens to
        # be in the uploader. A link token carries a team and a position in that
        # stored list, so the stored list is what a link resolves against;
        # building them from a fresh upload would hand a student someone else's
        # form if the two had drifted. It is also why this works on a second
        # visit, when the uploader is empty.
        links = survey.student_links(base_url, slug, _saved_team_list,
                                     survey.token_secret(cfg))
        if cdf is not None and _not_safe_to_resave_note:
            st.caption(_not_safe_to_resave_note)
        with st.expander(f"Preview {len(links)} links"):
            st.dataframe(pd.DataFrame(links), **FULL_WIDTH, height=280)
        # {open_date}/{close_date} come from the SAVED schedule — the one the
        # links obey. Read here, outside the composer, so typing in it never
        # waits on storage.
        _invite_composer(links, course, eval_no, bool(base_url.strip()),
                         survey.load_survey(vault_now(), slug), dict(cur))

# =========================================================================== #
# TAB 2 — Responses (monitor + load into grading)
# =========================================================================== #
with tabs[1]:
    st.subheader("Collect responses")
    st.caption("Step 2 of 5. Watch who has responded, send reminders to those who "
               "haven't, and when you're ready click **Load responses into grading** at "
               "the bottom — then go to **④ Results & reports**.")
    slug = survey.slugify(course, eval_no)
    vault = vault_now()
    _owner = survey.survey_owner(vault, slug)
    _blocked = _owner is not None and not survey.can_access(_owner, user)
    status = [] if _blocked else _response_status(slug)
    if not _blocked:
        if st.button("↻ Check for new responses", key="resp_refresh"):
            # Both layers: the progress table's own cache, and the vault's
            # short-lived read cache that makes every other click fast.
            _response_status.clear()
            vault_now().refresh(prefixes=(f"resp__{slug}__",
                                          survey.key_roster(slug),
                                          survey.key_survey(slug)))
            st.rerun()
    if _blocked:
        st.error(f"This section belongs to another instructor (`{_owner or 'unowned'}`). "
                 "Only its owner or an administrator can see its responses.")
    elif not status:
        st.info("No saved survey for this course/eval yet — set one up in step 1.")
    else:
        got = sum(1 for r in status if r["responded"])
        m1, m2 = st.columns(2)
        m1.metric("Responded", f"{got} / {len(status)}")
        m2.metric("Outstanding", len(status) - got)

        _svy = survey.load_survey(vault, slug)
        _st = survey.window_state(_svy)
        _badge = {"open": "🟢 Open", "not_yet": "🟡 Not open yet",
                  "closed": "🔴 Closed", "disabled": "🔴 Closed (switch off)"}[_st]
        st.caption(f"Survey status: **{_badge}** · {survey.window_message(_svy)}")

        sdf = pd.DataFrame(status)
        by_team = (sdf.groupby("team")["responded"]
                   .agg(["sum", "count"]).reset_index()
                   .rename(columns={"sum": "responded", "count": "students"}))
        st.dataframe(by_team, **FULL_WIDTH)
        with st.expander("Per-student status"):
            st.dataframe(sdf, **FULL_WIDTH, height=320)

        nonresp = [r for r in status if not r["responded"]]
        if nonresp:
            st.download_button("⬇ non-responders.csv",
                               pd.DataFrame(nonresp).to_csv(index=False),
                               f"{slug}_nonresponders.csv", "text/csv")
            with st.expander("Send a reminder to non-responders"):
                # Reuse the URL entered on the ① Set up tab (single source of truth);
                # fall back to the configured public_url secret.
                _reminder_composer(
                    nonresp, course, eval_no, slug,
                    (st.session_state.get("inv_url")
                     or getattr(cfg, "public_url", "") or _this_app_url() or ""),
                    survey.saved_teams(vault_now(), slug), _svy,
                    dict(S.get("survey_cfg") or {}))

        st.divider()
        st.markdown("##### Grade the collected responses")
        st.caption("Every submission is loaded into grading automatically when you "
                   "open this evaluation. Press **Reload responses** to bring in "
                   "ones that arrive while you are working.")
        if S.get("_autoload_note"):
            st.info(S.pop("_autoload_note"), icon="📥")
        _btn = ("🔄 Reload responses" if S.get("loaded_slug") == slug
                else "⬇ Load responses into grading")
        if st.button(_btn, type="primary", key="load_responses"):
            n_rows, _ = _load_responses(slug, got)
            if not n_rows:
                st.warning("No responses collected yet.")
            else:
                st.success(f"Loaded {n_rows} evaluation rows from {got} submission(s). "
                           "Open **④ Results & reports** to grade, then **⑤ Send feedback**.")
        elif (S.get("loaded_slug") == slug
              and got > int(S.get("loaded_submissions") or 0)):
            _new = got - int(S.get("loaded_submissions") or 0)
            st.info(f"**{_new} new submission(s)** have arrived since you loaded "
                    f"these responses. The grades on tab ④ do not include them yet "
                    f"— click **Reload responses** above to bring them in.",
                    icon="🆕")

# =========================================================================== #
# TAB 3 — Configure grading
# =========================================================================== #
with tabs[2]:
    st.subheader("Grading settings")
    st.caption("Step 3 of 5. The defaults are sensible — you can skip straight to "
               "**Results** without changing anything. The panel below explains exactly "
               "how each grade is produced.")

    with st.expander("📖 How grading works (plain English)", expanded=True):
        st.markdown(GRADING_EXPLAINER)

    # Every control below starts from the settings in play — which, after a
    # resumed session, are the ones that were saved with it rather than the
    # factory defaults.
    _gs0 = S.get("settings") or GradeSettings()
    if S.pop("_settings_restored", False):
        st.info("These are the grading rules saved with the session you resumed.",
                icon="↩")
    if S.pop("_settings_defaulted", False):
        st.success("Every grading rule is back to its default.", icon="↩")

    # A way back. Eleven controls, several of them behind an expander, and no
    # way to tell which had been nudged — an instructor who had experimented
    # could not get back to a known state except by re-reading the
    # documentation and setting each one by hand. Offered only when something
    # actually differs from the defaults, so it is never a button that does
    # nothing, and it names what would change before it changes it.
    _defaults = GradeSettings()
    _changed = [(f, getattr(_gs0, f), getattr(_defaults, f))
                for f in _defaults.__dataclass_fields__
                if getattr(_gs0, f) != getattr(_defaults, f)]
    if _changed:
        _rc1, _rc2 = st.columns([1, 2.4])
        if _rc1.button("↩ Restore defaults", key="gs_restore",
                       help="Puts every setting on this tab back to the value "
                            "PeerParley ships with. Nothing else is touched — "
                            "not your survey, your responses or your roster — "
                            "and grades are simply recomputed."):
            S["settings"] = GradeSettings()
            S["_settings_defaulted"] = True
            S["_gs_gen"] = S.get("_gs_gen", 0) + 1
            st.rerun()
        _rc2.caption(
            f"{len(_changed)} setting(s) differ from the defaults: "
            + ", ".join(f"`{f}` {old!r} → default {new!r}"
                        for f, old, new in _changed[:4])
            + (f", +{len(_changed) - 4} more" if len(_changed) > 4 else ""))

    # Keyed by evaluation (and by a generation number that "Restore
    # defaults" moves on), so every control shows *this* evaluation's rules:
    # opening another evaluation, or restoring the defaults, starts the
    # controls afresh from the rules in force rather than carrying over the
    # last position of the slider.
    _gk = (survey.slugify(course, eval_no).replace("-", "_")
           + f"_{S.get('_gs_gen', 0)}")
    st.markdown("##### Peer-adjustment method")
    _sources = ["allocation", "rating", "ranking", "combined"]
    adj_source = st.selectbox(
        "How to measure each student's peer contribution",
        _sources, key=f"gs_src_{_gk}",
        index=_sources.index(_gs0.adjustment_source)
        if _gs0.adjustment_source in _sources else 0,
        format_func=lambda x: {
            "allocation": "Points shared — the $100 allocation (WebPA / CATME family) · default",
            "rating": "Average of the four rating statements (CATME-style)",
            "ranking": "Forced ranking tiers — High / Adequate / Low",
            "combined": "Combined — average of the points and rating measures",
        }[x],
        help="Each one compares a student with their own team's average, so 100% "
             "means exactly average and the adjustment moves up or down from there. "
             "The explainer above and GRADING.md cover the research behind each.")

    st.markdown("##### Main settings")
    c1, c2 = st.columns(2)
    with c1:
        B = st.slider("Sensitivity (how strongly peers move the grade)",
                      0.0, 1.5, float(_gs0.sensitivity_B), 0.05,
                      key=f"gs_B_{_gk}",
                      help="0 means peers do not move the grade at all; 1 means the "
                           "full effect of their ratings. Default 0.75.")
    with c2:
        maxpts = st.number_input("Points for the feedback each student writes",
                                 1, 100, int(_gs0.max_comment_points),
                                 key=f"gs_pts_{_gk}",
                                 help="The points a student can earn for the "
                                      "feedback THEY wrote about teammates. "
                                      "Every scoring method below scores out "
                                      "of this number. Default 10.")
    # Plain labels as the options: a keyed selectbox with a format_func is
    # awkward to drive in tests, and the labels are what the instructor reads.
    _resp_labels = {
        "rough": "Rough — four tiers: 0 / 50 / 70 / 100% of the points (default)",
        "quality": "Quality — continuous, from how specific and substantive "
                   "each comment is",
        "comprehensive": "Comprehensive — scored against good-feedback "
                         "practice, with coaching in each student's report",
    }
    _resp_by_label = {v: k for k, v in _resp_labels.items()}
    _resp_opts = list(_resp_labels.values())
    _resp_pick = st.selectbox(
        "How to score the feedback each student wrote", _resp_opts,
        key=f"gs_resp_{_gk}",
        index=_resp_opts.index(_resp_labels.get(_gs0.response_scoring,
                                                _resp_labels["rough"])),
        help="All three score out of the points above. Rough: 0 no submission · "
             "50% very little feedback and little distinction between "
             "teammates · 70% some feedback but not constructive · 100% "
             "constructive feedback (specific comments for at least half of "
             "their teammates). Quality: the average specificity of their "
             "comments. Comprehensive: how well their comments follow "
             "good-feedback practice — a comment for every teammate, "
             "specific, explaining the impact, suggesting a next step, "
             "balanced, about behaviour rather than the person — and each "
             "student's report coaches them on writing better feedback next "
             "time.")
    resp_scoring = _resp_by_label.get(_resp_pick, "rough")
    _m = int(maxpts)
    if resp_scoring == "rough":
        st.caption(
            f"Rough tiers at {_m} points: **0** no submission · "
            f"**{round(_m * 0.5)}** submitted, but under five words per teammate "
            f"and about the same numbers for everyone · **{round(_m * 0.7)}** "
            f"some feedback, not constructive · **{_m}** constructive — a specific, "
            f"substantive comment for at least half of their teammates. Each "
            f"student's reason is on their row in the results.")
    elif resp_scoring == "quality":
        st.caption(f"Scored 0–{_m} from how specific and substantive each "
                   f"student's comments are, averaged over their teammates.")
    else:
        st.caption(
            f"Scored 0–{_m} against seven qualities of useful feedback: a "
            f"comment for every teammate, specific, explains the impact, "
            f"suggests a next step, balanced, about behaviour not the person, "
            f"and ratings that tell teammates apart. Each student's report "
            f"shows how their feedback measured up (without the arithmetic), "
            f"what they did well, quotes from their own comments and how to "
            f"improve them, and a simple model to use next time. With the AI "
            f"feedback writer on, you can also have it draft personal "
            f"coaching for you to approve on **④ Results & reports**.")
    c3, c4 = st.columns(2)
    with c3:
        max_inc = st.slider("Maximum INCREASE (bonus cap, %)", 0, 50,
                            int(round((_gs0.max_multiplier - 1) * 100)), 1,
                            key=f"gs_inc_{_gk}",
                            help="The most a top student's grade can rise above the team "
                                 "score. Default 0% — nobody rises above it.")
    with c4:
        max_dec = st.slider("Maximum DECREASE (deduction cap, %)", 0, 100,
                            int(round((1 - _gs0.min_multiplier) * 100)), 1,
                            key=f"gs_dec_{_gk}",
                            help="The most a low student's grade can fall below the team "
                                 "score. Default 50%.")

    with st.expander("Advanced options (most instructors leave these alone)"):
        team_default = st.number_input("Default team score (before peer adjustment)",
                                       0.0, 200.0, float(_gs0.team_score_default),
                                       key=f"gs_team_{_gk}")
        normalize = st.checkbox("Correct for easy and harsh graders",
                                value=bool(_gs0.normalize_raters),
                                key=f"gs_norm_{_gk}",
                                help="Some students spread their $100 evenly and others "
                                     "swing it wildly. This puts every rater on the same "
                                     "scale before comparing students, so one generous or "
                                     "one severe teammate counts no more than the rest. "
                                     "Applies to the $100 and combined methods.")
        weights = st.checkbox(
            "Soften adjustments when the evidence is weak (agreement A × "
            "comment support Q)", value=bool(_gs0.use_confidence_weights),
            key=f"gs_weights_{_gk}",
            help="Off by default. On, each student's adjustment is multiplied "
                 "by A and Q, so disagreement between raters or thin comments "
                 "shrink it — which can leave a student given less than a "
                 "teammate with the better grade. Results & reports lists any "
                 "such case under Adjustments to review.")
        guard = st.checkbox("Agreement guard — soften a forced 'Low' when evaluators "
                            "strongly disagree", value=bool(_gs0.agreement_guard),
                            key=f"gs_guard_{_gk}")
        _perf_methods = ["allocation_ratio", "rank_linear", "rank_one_mean"]
        perf_method = st.selectbox(
            "Performance label when there's NO forced ranking",
            _perf_methods, key=f"gs_perf_{_gk}",
            index=_perf_methods.index(_gs0.performance_method)
            if _gs0.performance_method in _perf_methods else 0,
            format_func=lambda x: {
                "allocation_ratio": "Above / below the team average (± band)",
                "rank_linear": "Top third High · bottom third Low",
                "rank_one_mean": "Only the single top contributor is High",
            }[x],
            help="Forced ranking is used automatically when the survey collected it; "
                 "this only applies otherwise.")
        band = st.slider("Performance band ± (for the average-based label)",
                         0.0, 0.25, float(_gs0.performance_band), 0.01,
                         key=f"gs_band_{_gk}")
        # Rounding, separately for each direction (2.23.0): how a deduction
        # is rounded and how an increase is rounded are independent.
        # Labels rather than numbers with a formatter: Streamlit's test
        # harness mangles a "%" produced by format_func on a keyed widget.
        _modes = ["nearest", "up", "down"]
        _mode_help = ("Nearest rounds to the closest step. Up always rounds "
                      "toward the higher grade, down toward the lower grade. "
                      "The rounded figure is what goes in the gradebook as "
                      "well as in the report.")
        st.markdown("**Rounding — deductions** (the score moves down)")
        rd1, rd2 = st.columns(2)
        rstep = int(rd1.selectbox(
            "Round deductions to", ["1%", "5%"],
            index=1 if int(_gs0.rounding_step) == 5 else 0,
            key=f"gs_step_{_gk}", help="Default 5%.").rstrip("%"))
        rmode = rd2.selectbox(
            "Deduction rounding direction", _modes,
            index=_modes.index(_gs0.rounding_mode)
            if _gs0.rounding_mode in _modes else 0,
            key=f"gs_mode_{_gk}",
            help=_mode_help + " Default nearest: −2% becomes 0%, −3% becomes −5%.")
        st.markdown("**Rounding — increases** (the score moves up)")
        ri1, ri2 = st.columns(2)
        istep = int(ri1.selectbox(
            "Round increases to", ["1%", "5%"],
            index=1 if int(_gs0.increase_rounding_step) == 5 else 0,
            key=f"gs_istep_{_gk}",
            help="Default 5%. Only matters when the maximum increase is above "
                 "0%.").rstrip("%"))
        imode = ri2.selectbox(
            "Increase rounding direction", _modes,
            index=_modes.index(_gs0.increase_rounding_mode)
            if _gs0.increase_rounding_mode in _modes else 0,
            key=f"gs_imode_{_gk}",
            help=_mode_help + " Default nearest: +2% becomes 0%, +3% becomes +5%.")

    S["settings"] = GradeSettings(
        team_score_default=team_default, sensitivity_B=B,
        min_multiplier=1 - max_dec / 100.0, max_multiplier=1 + max_inc / 100.0,
        max_comment_points=int(maxpts), rounding_step=int(rstep), rounding_mode=rmode,
        increase_rounding_step=int(istep), increase_rounding_mode=imode,
        performance_method=perf_method, performance_band=band, agreement_guard=guard,
        adjustment_source=adj_source, normalize_raters=normalize,
        response_scoring=resp_scoring, use_confidence_weights=bool(weights),
    )
    _save_grading_if_changed(course, eval_no)
    _method_words = {
        "allocation": "the $100 each student shares out",
        "rating": "the four rating statements",
        "ranking": "the High / Adequate / Low ranking",
        "combined": "the $100 allocation and the ratings together",
    }[adj_source]
    st.success(f"Grades will be adjusted using **{_method_words}**. A top student can "
               f"rise at most **+{max_inc}%** and a struggling one can fall at most "
               f"**−{max_dec}%** from the team score. Deductions are rounded "
               f"{rmode} in {rstep}% steps"
               + (f", increases {imode} in {istep}% steps." if max_inc > 0 else
                  " (no increases are possible at a 0% cap)."))
    if int(rstep) == 5 and rmode == "down":
        # The consequence of the default, in words, before anyone sees results.
        st.caption("Rounded **down** in 5% steps: −3% becomes −5%, and any "
                   "shortfall at all — even −0.4% — costs a full 5%. A student "
                   "exactly at the team average, or above it, keeps the team "
                   "score. Choose *nearest* or 1% steps for a gentler scale.")
    elif int(rstep) == 5:
        # Rounding now decides the grade rather than only the label on it, so
        # the step size has a consequence worth stating before anyone sees the
        # results: at 5%, anything under ±2.5% becomes no change at all.
        st.caption("In 5% steps to the nearest, a deduction smaller than 2.5% "
                   "rounds to no change — which is most students in a typical "
                   "section. Choose 1% steps if you want the smaller "
                   "differences to show up in the grade.")
    st.caption(f"These rules belong to **{course or '(no course)'} · Evaluation "
               f"{eval_no}** only. Other evaluations keep their own.")

# =========================================================================== #
# TAB 4 — Review + PDFs
# =========================================================================== #
with tabs[3]:
    st.subheader("Results & reports")
    st.caption("Step 4 of 5. Review the grades, download the instructor summary and the "
               "student feedback PDFs, then move to **⑤ Send feedback**.")
    if "long_df" not in S:
        st.info("No responses loaded yet. Go to **② Collect responses** and click "
                "*Load responses into grading* — or upload a Qualtrics export on the "
                "**① Set up survey** tab.")
    else:
        settings = S.get("settings", GradeSettings())
        # The instructor's per-student overrides go on top of the computed
        # grades here, once, so the table, every PDF and every email below
        # carry the same figures.
        teams = apply_overrides(graded(S["long_df"], settings, S.get("self_evals")),
                                S.get("grade_overrides"))
        # Reasons to look at an adjustment again, on the final figures.
        teams = review_adjustments(teams, settings)
        S["teams"] = teams
        if not teams:
            st.warning("No teams were found in the responses. Every student needs a "
                       "value in the Team column, and a team needs at least two "
                       "students in it.")
        else:
            frame = results_to_frame(teams)
            # Problems that change the grades but raise no exception: a name
            # spelled two ways becomes two students, somebody on two teams
            # merges them, and a student nobody evaluated has no basis for an
            # adjustment. Each is handled conservatively, and the instructor is
            # the only one who can fix the cause — so it is said here, above the
            # numbers, rather than nowhere.
            _roster_names = [
                str(v.get("name") or "") for v in
                (getattr(S.get("roster"), "by_key", None) or {}).values()
            ]
            for _w in grading_warnings(S["long_df"], teams,
                                       _roster_names or None):
                st.warning(_w, icon="⚠️")
            # When every adjustment is zero the table looks broken. It usually
            # is not: say which of the instructor's own settings produced it.
            _flat = grading_note(teams, settings)
            if _flat:
                st.info(_flat, icon="📐")
            # Hover help on every heading, from the one glossary in grading.py.
            # Streamlit only grew `column_config` in 1.23 and the `help` field
            # after that, so a version that does not understand it must get a
            # plain dataframe rather than a traceback.
            # A column with one value in it says nothing about any individual,
            # and it takes width from the columns that do. So it comes out of
            # the table — and comes back as a caption, because "every student
            # scored the same" is itself worth knowing.
            _shown, _dropped = trim_constant_columns(frame)
            try:
                _cc = {c: st.column_config.Column(c, help=COLUMN_HELP[c])
                       for c in _shown.columns if c in COLUMN_HELP}
                st.dataframe(_shown, **FULL_WIDTH, height=380, column_config=_cc)
            except Exception:  # noqa: BLE001
                st.dataframe(_shown, **FULL_WIDTH, height=380)
            if _dropped:
                st.caption(
                    "**Not shown, because every student in this section has the "
                    "same value:** "
                    + ", ".join(f"*{c}* = {v or '—'}" for c, v in _dropped.items())
                    + ". A column goes flat when the survey never asked the "
                      "question, when the rounding step on the Grading rules "
                      "tab is wider than the differences between students, or "
                      "when the students genuinely were indistinguishable on "
                      "it. The Results CSV below keeps every column.")
            with st.expander("What does each column mean?"):
                st.caption("Hover any column heading in the table for the same "
                           "text. It is also printed on the last page of the "
                           "instructor summary PDF.")
                for _c in frame.columns:
                    if _c in COLUMN_HELP:
                        st.markdown(f"**{_c}** — {COLUMN_HELP[_c]}")
            st.download_button("⬇ Results CSV", frame.to_csv(index=False),
                               "peerparley_results.csv", "text/csv")

            # ---- Adjustments to review --------------------------------------
            _flagged = [(t.team, m) for t in teams for m in t.members if m.concerns]
            # Closed by default (requested): the count in the heading says
            # whether there is anything to look at.
            with st.expander(f"⚑ Adjustments to review ({len(_flagged)})",
                             expanded=False):
                if not _flagged:
                    st.caption("Nothing stands out: no adjustment is out of "
                               "order, decided by one rater, at a cap, or "
                               "without written support.")
                else:
                    st.caption("Worth a second look before grades go out. "
                               "Nothing is changed automatically — use *One "
                               "student's report* below to override a figure. "
                               "The same list, and the arithmetic for every "
                               "student, is in the instructor summary PDF.")
                    for _tm, _m in _flagged:
                        st.markdown(
                            f"**{_m.name}** · Team {_tm} · score "
                            f"{_m.individual_score:g}\n"
                            + "\n".join("- " + x.replace("$", "\\$")
                                        for x in _m.concerns))

            report = _report_settings(course, eval_no)

            # ---- v2: AI narrative drafting + instructor review ------------
            # Sits above the downloads on purpose: the PDFs built below embed
            # whatever is approved here, so the review has to happen first for
            # the buttons underneath to include it.
            st.markdown("##### AI feedback narrative (optional)")
            narratives = ai_ui.render_review_panel(
                teams, ai_settings, course, eval_no,
                vault=vault_now(), slug=survey.slugify(course, eval_no))
            # Tab 5 builds its own PDFs for the email attachments and needs the
            # same approvals. Streamlit renders tabs in order within one run, so
            # this is always set before tab 5 reads it; it is kept in session
            # state rather than a module global so the survey-switch guard above
            # can clear it.
            S["ai_narratives"] = narratives
            # Per-student delivery choices made during review. Computed here so
            # every path below — zip, preview, email, .eml, auto-send — reads
            # the same decisions.
            from peerparley import feedback_ai as _fai
            ai_reports = _fai.report_overrides(S.get(ai_ui.STATE_KEY) or {}, report)
            S["ai_reports"] = ai_reports
            if narratives:
                st.caption(f"{len(narratives)} approved narrative(s) will be "
                           "included in the PDFs and emails below.")
            if settings.response_scoring == "comprehensive":
                # Approved AI coaching goes onto these (per-run) results, so
                # every report path below and on ⑤ carries it.
                from peerparley import coach_ai as _cai
                _cai.attach(teams, _coaching_panel(teams, ai_settings,
                                                   course, eval_no))
            st.divider()

            st.markdown("##### Instructor reports")
            st.caption("The section summary lists every student's dimension grades, pay "
                       "grade, grade adjustment, the points they earned for the quality of "
                       "the feedback they wrote, and the confidential comments.")
            # Streamlit needs a download button's bytes up front, so both of
            # these were rebuilt on every rerun. Cached on the results they are
            # built from instead.
            _sig = _results_sig(teams)
            _summary_pdf = _instructor_pdf(
                "summary", _sig + repr(dataclasses.astuple(settings)), course,
                eval_no, _teams=teams, _settings=settings)
            _conf_pdf = _instructor_pdf("confidential", _sig, course, eval_no,
                                        _teams=teams)
            r1, r2 = st.columns(2)
            r1.download_button(
                "⬇ Instructor summary (PDF)", _summary_pdf,
                f"peerparley_{course or 'section'}_eval{eval_no}_summary.pdf",
                "application/pdf", type="primary")
            r2.download_button(
                "⬇ Confidential feedback (PDF)", _conf_pdf,
                f"peerparley_{course or 'section'}_eval{eval_no}_confidential.pdf",
                "application/pdf")
            # "The confidential feedback is empty" has two very different
            # causes — nobody wrote one, or the box was never asked — and a
            # blank report cannot tell them apart. So count them here.
            _n_conf = sum(1 for t in teams for m in t.members
                          if any(x.strip() for x in m.confidential_comments))
            if _n_conf:
                r2.caption(f"{_n_conf} student(s) wrote a confidential note.")
            else:
                _asked = bool((S.get("survey_cfg") or {}).get("ask_confidential",
                                                              True))
                r2.caption(
                    "No confidential notes — nobody used that box."
                    if _asked else
                    "No confidential notes: this survey does not ask for one "
                    "(see “Confidential note to the instructor” in Survey "
                    "design).")
            # Rendering a preview rasterises every page and pushes well over a
            # megabyte of images to the browser; inside an expander it happened
            # whether or not the expander was open. Now it is opt-in.
            if st.checkbox("Preview the instructor reports on screen",
                           key="prev_instructor",
                           help="Only needed if you want to look without "
                                "downloading. The PDFs above are the same thing."):
                with st.expander("Instructor summary", expanded=True):
                    _render_pdf(_summary_pdf, key="instructor_summary",
                                label="instructor summary (PDF)")
                with st.expander("Confidential feedback", expanded=False):
                    _render_pdf(_conf_pdf, key="instructor_confidential",
                                label="confidential feedback (PDF)")

            st.markdown("##### Student & team PDFs")
            _zsig = _bundle_sig(teams, narratives, ai_reports)
            if _drop_if_stale("pdf_zip", _zsig):
                st.info(_STALE_NOTE, icon="🔄")
            colA, colB = st.columns(2)
            if colA.button("Build all PDFs (zip)"):
                zbuf = io.BytesIO()
                with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
                    z.writestr("section_summary.pdf",
                               pdfgen.build_section_summary_pdf(
                                   teams, course, eval_no, settings=settings))
                    z.writestr("confidential_feedback.pdf",
                               pdfgen.build_confidential_pdf(teams, course, eval_no))
                    for t in teams:
                        z.writestr(f"team_{t.team}/team_contribution.pdf",
                                   pdfgen.build_team_contribution_pdf(t, eval_no))
                        for m in t.members:
                            safe = m.name.replace(" ", "_").replace("/", "-")
                            z.writestr(
                                f"team_{t.team}/{safe}_feedback.pdf",
                                pdfgen.build_individual_pdf(
                                    m, eval_no, course,
                                    report=ai_reports.get(m.key, report),
                                    narrative=narratives.get(m.key, "")))
                S["pdf_zip"] = zbuf.getvalue()
                S["pdf_zip_sig"] = _zsig
                st.success("PDFs built.")
            if S.get("pdf_zip"):
                colB.download_button("⬇ Download PDF bundle (zip)", S["pdf_zip"],
                                     f"peerparley_{course or 'section'}_eval{eval_no}.zip",
                                     "application/zip")
            # The sheet each team can receive with their results (⑤), so the
            # instructor can read it before sending.
            if st.checkbox("Show a team contribution report on screen",
                           key="prev_team_sheet",
                           help="What each member said they contributed, in "
                                "their own words and under their name. It can "
                                "be attached to every team member's results "
                                "email on ⑤."):
                _tnames = [t.team for t in teams]
                _ti = st.selectbox("Team", range(len(teams)),
                                   format_func=lambda k: f"Team {_tnames[k]}",
                                   key="team_sheet_pick")
                _tt = teams[_ti or 0]
                _tpdf = pdfgen.build_team_contribution_pdf(_tt, eval_no)
                st.download_button("⬇ This team's contribution report (PDF)",
                                   _tpdf, f"team_{_tt.team}_contributions.pdf",
                                   "application/pdf", key="team_sheet_dl")
                _render_pdf(_tpdf, key="team_sheet_preview",
                            label=f"Team {_tt.team} contribution report (PDF)")

            # ---- One student's report: overrides and preview ---------------
            st.markdown("##### One student's report")
            st.caption("Pick a student to set their grade adjustment or feedback "
                       "points by hand, or to see their report. Leave a box empty "
                       "to use the computed figure. Overrides belong to this "
                       "evaluation only.")
            _student_report_panel(teams, course, eval_no, report, ai_reports,
                                  narratives, settings)

# =========================================================================== #
# TAB 5 — Email
# =========================================================================== #
with tabs[4]:
    st.subheader("Send feedback")
    st.caption("Step 5 of 5. Email each student their feedback PDF, or download a ready-to-"
               "send email pack. Prefer to send yourself? Use the CSV or the email pack.")
    if not S.get("teams"):
        st.info("No results yet — open **④ Results & reports** first so the grades are "
                "computed.")
    else:
        _results_composer(course, eval_no,
                          survey.load_survey(vault_now(),
                                             survey.slugify(course, eval_no)),
                          dict(S.get("survey_cfg") or {}),
                          _report_settings(course, eval_no))

# =========================================================================== #
# TAB 6 — Compare rounds (eval 1 vs 2 vs 3 for the same students)
# =========================================================================== #
with tabs[5]:
    st.subheader("Compare evaluations")
    st.caption("See how the same students' peer-evaluation results change across "
               "evaluation rounds for this course.")
    if not course:
        st.info("Pick or enter a course in the sidebar first.")
    else:
        vault = vault_now()
        _mine = [s for s in survey.visible_surveys(survey.list_surveys(vault), user)
                 if s["course"] == course]
        eval_nos = sorted({str(s["eval_no"]) for s in _mine}, key=lambda x: (len(x), x))
        if not eval_nos:
            st.info("No saved evaluations for this course yet.")
        else:
            picks = st.multiselect("Evaluations to compare", eval_nos,
                                   default=eval_nos, key="cmp_picks")
            settings = S.get("settings", GradeSettings())
            # What the comparison was built from. It reads, decrypts and
            # regrades every response of every round — measured at twelve
            # seconds for three rounds — so it is built when the button is
            # pressed and *kept*. It used to set a flag that was never cleared,
            # so after the first press it was rebuilt on every click anywhere
            # in the app for the rest of the session, PDF included.
            _sig = (course, tuple(picks), tuple(
                repr((dataclasses.astuple(_r), sorted(_o.items())))
                for _r, _o in (_round_grading(survey.slugify(course, _en),
                                              settings) for _en in picks)))
            _built = S.get("cmp_result")
            if _built and _built.get("sig") != _sig:
                st.info("Your choice of rounds or grading rules has changed — "
                        "press **Build the comparison** to compare these.",
                        icon="🔄")
                _built = None
            elif not _built:
                st.caption(f"Reads and regrades {len(picks)} round(s). This takes a "
                           f"few seconds for a large course.")
            if st.button("Build the comparison", key="cmp_go", type="primary",
                         disabled=not picks):
                _built = _build_comparison(course, picks, settings, _sig)
                S["cmp_result"] = _built
            if not picks:
                st.caption("Choose at least one evaluation to compare.")
            elif _built and not _built["evals"]:
                st.warning("None of the selected evaluations have responses yet.")
            elif _built:
                cmp_df = _built["df"]
                st.dataframe(cmp_df, **FULL_WIDTH, height=360)
                st.download_button("⬇ comparison.csv", cmp_df.to_csv(index=False),
                                   f"peerparley_{course}_comparison.csv", "text/csv",
                                   key="cmp_csv")
                if _built["teams"]:
                    tsel = st.selectbox("Chart a team's individual score across rounds",
                                        _built["teams"], key="cmp_team")
                    st.line_chart(_built["charts"][tsel])
                st.download_button(
                    "⬇ Comparison report (PDF)", _built["pdf"],
                    f"peerparley_{course}_comparison.pdf", "application/pdf",
                    type="primary", key="cmp_pdf")


# =========================================================================== #
# TAB 7 — Vault (encrypted save / load behind the firewall)
# =========================================================================== #
with tabs[6]:
    st.subheader("Encrypted vault — behind the firewall")
    st.caption("Bundles are AES-encrypted locally, then written to "
               f"**{cfg.vault.backend}**. The cloud host never stores plaintext PII.")
    vault = vault_now()

    c1, c2 = st.columns(2)
    with c1:
        st.markdown("**Save current dataset**")
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M")
        default_key = f"{(course or 'section').replace(' ', '')}_eval{eval_no}_{stamp}.ppx"
        key = st.text_input("Bundle name", default_key)
        st.caption("A bundle now holds the responses **and** the self-evaluations, "
                   "the roster, the course name, and any AI drafts with your "
                   "approvals — everything needed to pick up where you left off. "
                   "Older bundles held the responses only; they still load.")
        if st.button("🔒 Encrypt & save to vault"):
            if "long_df" not in S:
                st.warning("Nothing to save yet.")
            else:
                try:
                    _drafts = {
                        k: d.to_dict()
                        for k, d in (S.get(ai_ui.STATE_KEY) or {}).items()
                    }
                    vault.put_bytes(key, workspace.bundle_bytes(
                        S["long_df"], S.get("self_evals"), S.get("roster"),
                        course, eval_no, _drafts))
                    _extra = (f" · {len(_drafts)} AI draft(s)" if _drafts else "")
                    st.success(f"Saved `{key}` to {cfg.vault.backend} — "
                               f"{len(S['long_df'])} rows{_extra}.")
                except Exception as exc:
                    st.error(f"Save failed: {exc}")
    with c2:
        st.markdown("**Load a saved bundle**")
        try:
            items = [x for x in vault.list() if x.endswith(".ppx")]
        except Exception as exc:
            items = []
            st.error(f"Vault list failed: {exc}")
        pick = st.selectbox("Bundle", items) if items else None
        if pick and st.button("🔓 Load & decrypt"):
            try:
                state, note = workspace.read_bundle(vault.get_bytes(pick))
                S["long_df"] = state["long_df"]
                if state.get("self_evals"):
                    S["self_evals"] = state["self_evals"]
                if state.get("roster") is not None:
                    S["roster"] = state["roster"]
                if state.get("course"):
                    # Restoring the course name is what reconnects the AI drafts,
                    # which are keyed by it. Set on the widget keys and pre-set
                    # the slug so the cross-survey guard doesn't read the change
                    # as a switch and wipe what was just loaded.
                    S["new_course"] = state["course"]
                    S["new_eval"] = state.get("eval_no") or "1"
                    S["_active_slug"] = survey.slugify(
                        state["course"], state.get("eval_no") or "1")
                if state.get("drafts"):
                    from peerparley import feedback_ai as _fai
                    S[ai_ui.STATE_KEY] = {
                        k: _fai.Draft.from_dict(v)
                        for k, v in state["drafts"].items()
                    }
                    S.pop(ai_ui.FP_KEY, None)
                _bits = [f"{len(state['long_df'])} rows"]
                if state.get("self_evals"):
                    _bits.append(f"{len(state['self_evals'])} self-evals")
                if state.get("drafts"):
                    _bits.append(f"{len(state['drafts'])} AI draft(s)")
                st.success(f"Loaded `{pick}` — " + " · ".join(_bits)
                           + ". Open **④ Results & reports**.")
                if note:
                    st.info(note, icon="ℹ️")
                st.rerun()
            except Exception as exc:
                st.error(f"Load failed: {exc}")

    st.divider()
    st.markdown("**Danger zone**")
    if items:
        dele = st.selectbox("Delete bundle", ["(choose)"] + items)
        if dele != "(choose)" and st.button("Delete permanently"):
            vault.delete(dele)
            st.warning(f"Deleted `{dele}`.")


# =========================================================================== #
# Autosave the working dataset
# =========================================================================== #
# Runs last, after every tab has had its chance to change things. Guarded by a
# fingerprint so an idle rerun does not re-upload the frame, and wrapped so a
# storage failure can never take down a page the instructor is working in — a
# best-effort autosave that crashes the app would be worse than none.
#
# This is what makes the sidebar's "Resume it" possible: the responses, the
# self-evaluations, the roster and the course name are saved together, and the
# course name is what rebuilds the slug the AI drafts live under.
# One exception: when the stored session exists but cannot be decrypted, saving
# over it would destroy the only copy. That case holds the autosave off (the
# sidebar says so) rather than trading the instructor's old work for their new.
if "long_df" in S and not S.get("_ws_unreadable"):
    _gs = S.get("settings") or GradeSettings()
    _ws_fp = workspace.fingerprint(S.get("long_df"), course, eval_no) + "|" + \
        str(dataclasses.astuple(_gs))
    if _ws_fp and S.get("_ws_fingerprint") != _ws_fp:
        _ws_ok, _ws_err = workspace.save(
            vault_now(), str(user.get("user") or "default"),
            long_df=S.get("long_df"), self_evals=S.get("self_evals"),
            roster=S.get("roster"), course=course, eval_no=eval_no,
            settings=dataclasses.asdict(_gs),
        )
        if _ws_ok:
            S["_ws_fingerprint"] = _ws_fp
            S["_ws_saved"] = None          # the live session is now the truth
        elif not S.get("_ws_warned"):
            # Once per session. Repeating it on every rerun would train the
            # instructor to ignore it.
            S["_ws_warned"] = True
            st.sidebar.warning(
                f"Could not autosave this session, so it will not survive "
                f"signing out: {_ws_err}", icon="⚠️")
