"""
2-Agent "Shop-as-Privacy-Filter" idea drafting and coordinator approval gate.

Privacy is enforced structurally, never by regex scrubbing on public text:
  1. Agent 1 (`propose_public_summary`) reads ONE confirmed non-rehearsal interview and writes a
     1-sentence anonymous `public_summary` plus a `consent_question` (`status='pending_consent'`).
  2. The shop itself (`confirm_public_summary` / `decline_public_summary`) edits or approves that
     summary (`status='approved'`) or declines it (`status='declined'`).
  3. Agent 2 (`synthesize_drafts`) reads ONLY `interview_summaries` where `pool_id=? AND status='approved'`
     — never raw `interviews`, never unapproved or declined summaries — and creates `idea_drafts`
     (`status='pending_approval'`), deduplicating per round by normalized title.
  4. A verified shop consents to lead (`record_lead_consent`), and a pool coordinator/treasurer vets
     and promotes the draft (`approve_draft`) in a single atomic transaction into `proposals`, or
     rejects it (`reject_draft`).
"""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import re
from typing import Any, Callable
import unicodedata

from . import core, interview, twin
from .db import j, new_id, now, row, rows, tx

AGENT1_SYSTEM = (
    "You are Agent 1 (Private Listener) for a shared fund among small shops in Goa, India.\n"
    "Given ONE shop's private interview transcript and record:\n"
    "1. Write `public_summary`: ONE short, plain-English sentence describing ONLY the shared business need "
    '(e.g. "Shared cold storage near Mapusa market").\n'
    "   HARD PRIVACY RULES: NEVER include any person's name, family member, phone number, UPI ID, shop name, "
    "personal debt, exact rupee loss, or medical/hospital detail. NEVER use \"[redacted]\" placeholders.\n"
    "2. Write `consent_question`: ONE short WhatsApp message in the owner's language asking if we may share "
    "that exact anonymous summary with the group (Reply YES or tell me what to change).\n"
    'Return ONLY one valid JSON object: {"public_summary": "...", "consent_question": "..."}'
)

AGENT2_SYSTEM = (
    "You are Agent 2 (Idea Synthesizer) for a shared fund among small shops in Goa, India.\n"
    "You receive ONLY shop-approved, anonymous 1-sentence summaries (each with summary_id and public_summary).\n"
    "Group overlapping needs into concrete shared spending ideas. Each idea must have:\n"
    "- `title`: short plain English (3-6 words)\n"
    "- `plain_description`: 1-2 simple sentences anyone can read\n"
    "- `supporting_summary_ids`: list of summary_id values from the input supporting this idea\n"
    "- `suggested_usage_rule`: 1 simple sentence for how shops share it fairly\n"
    "- `cost_rupees`: realistic estimated cost in INR (integer, 0 if unknown)\n"
    'Return ONLY one valid JSON object: {"ideas": [{"title": "...", "plain_description": "...", '
    '"supporting_summary_ids": ["..."], "suggested_usage_rule": "...", "cost_rupees": 50000}]}'
)

_PLACEHOLDERS = {"todo", "tbd", "placeholder", "n/a", "..."}
_MAX_PAISE = 10**15


def _con_lock(con):
    return getattr(con, "lock", None) or nullcontext()


def _strip_zw(s: str) -> str:
    return "".join(ch for ch in s if unicodedata.category(ch) != "Cf")


def _norm_title(title: str) -> str:
    return " ".join(_strip_zw(str(title or "")).lower().split()).strip(" .")


def _clean_text(value: Any, *, max_len: int | None = 2000, single_line: bool = False, strip_zw: bool = True) -> str:
    raw = "" if value is None else str(value)
    if strip_zw:
        raw = _strip_zw(raw)
    cleaned = " ".join(raw.split()) if single_line else raw.strip()
    return cleaned if max_len is None else cleaned[:max_len]


def _require_non_placeholder(
    value: Any, *, field: str, max_len: int | None = 2000, single_line: bool = False, refuse_over_len: bool = False
) -> str:
    cleaned = _clean_text(value, max_len=None if refuse_over_len else max_len, single_line=single_line, strip_zw=True)
    if not cleaned or cleaned.lower() in _PLACEHOLDERS:
        raise core.PBError("bad_text", f"{field} required")
    if refuse_over_len and max_len is not None and len(cleaned) > max_len:
        raise core.PBError("text_too_long", f"{field} exceeds {max_len} chars")
    return cleaned


def _has_devanagari(s: str) -> bool:
    return any("\u0900" <= ch <= "\u097f" for ch in s)


def _build_consent_question(public_summary: str, *, owner_devanagari: bool = False) -> str:
    """Build the shop's consent question directly from the exact public_summary in code."""
    # The words to reply with (SHARE, PRIVATE, EDIT) are the same in both languages. The Hindi has not been read by a speaker yet.
    if owner_devanagari or _has_devanagari(public_summary):
        return ("एक और बात। हम आपके व्यवसाय के बारे में यह वाक्य फंड के लिए विचार लिखने में इस्तेमाल करना चाहते हैं। "
                f'दूसरे व्यवसाय इसे पढ़ सकते हैं। इस पर आपका नाम नहीं है।\n\n"{public_summary}"\n\n'
                "ठीक है तो SHARE भेजें। निजी रखना है तो PRIVATE भेजें। वाक्य बदलना है तो EDIT और अपने शब्द भेजें।")
    return ('One more thing. We would like to use this sentence about your business to write ideas for the fund. '
            f'Other businesses may read it. Your name is not on it.\n\n"{public_summary}"\n\n'
            "Reply SHARE if that is fine. Reply PRIVATE to keep it private. To change the sentence, reply EDIT and your own words.")


_CONTACT = re.compile(r"(\d[\s\-]?){7,}|https?://|www\.|wa\.me|\b[\w.+-]+@[\w-]+", re.I)


def has_contact_details(text: str) -> bool:
    """A phone number, a link, an email address or a UPI id in a sentence meant to be shared without a name."""
    return bool(_CONTACT.search(text or ""))


def approved_ideas_using(con, summary_id: str) -> list[dict]:
    """Ideas a person has already approved that were written from this business's sentence. Taking the sentence back
    cannot take these back: they are on the list, and the business should be told so, truthfully."""
    out = []
    for d in rows(con.execute("SELECT id, title, pool_id, source_summary_ids FROM idea_drafts WHERE status='approved'").fetchall()):
        if summary_id in set(j(d["source_summary_ids"], [])):
            out.append(d)
    return out


_LINK = re.compile(r"(https?://\S+|www\.\S+|wa\.me/\S+)", re.I)


def plain(text: str) -> str:
    """Model-written text, as it may be shown to a business before a person has checked it: no links, no WhatsApp formatting."""
    return " ".join(_LINK.sub("[link removed]", str(text or "")).replace("*", "").replace("_", " ").replace("~", "").replace("`", "").split())


def _lead_consent_hash(title: str, text: str, cost_paise: int, usage_rule: str) -> str:
    """Bind leader consent to the exact (title, text, cost_paise, usage_rule) tuple."""
    payload = json.dumps(
        [
            _clean_text(title, max_len=None, single_line=True, strip_zw=True),
            _clean_text(text, max_len=None, single_line=False, strip_zw=True),
            int(cost_paise),
            _clean_text(usage_rule, max_len=None, single_line=True, strip_zw=True),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _require_exact_int(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise core.PBError("bad_amounts")
    return value


def _safe_nonneg_paise(value: Any, *, scale: int = 1) -> int:
    if isinstance(value, bool):
        return 0
    try:
        n = int(value or 0) * scale
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(_MAX_PAISE, n))


def _require_verified_node(con, node_id: str) -> None:
    app = core.application_of_node(con, node_id)
    if app is not None and app["status"] != "verified":
        raise core.PBError("not_verified")


def _require_verified_in_pool(con, pool_id: str, member_id: str) -> dict:
    via = core.require_in_tree(con, pool_id, member_id)
    _require_verified_node(con, via["id"])
    return via


def _fetch_one(con, table: str, row_id: str, err_code: str) -> dict:
    with _con_lock(con):
        rec = row(con.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone())
        if not rec:
            raise core.PBError(err_code)
        return rec


def _fetch_list(con, table: str, key_col: str, key_val: str, status: str | None) -> list[dict]:
    with _con_lock(con):
        q, args = f"SELECT * FROM {table} WHERE {key_col}=?", [key_val]
        if status is not None:
            q += " AND status=?"
            args.append(status)
        return rows(con.execute(q + " ORDER BY created_at, id", args).fetchall())


def get_summary(con, summary_id: str) -> dict: return _fetch_one(con, "interview_summaries", summary_id, "summary_not_found")
def list_summaries(con, pool_id: str, *, status: str | None = None) -> list[dict]: return _fetch_list(con, "interview_summaries", "pool_id", pool_id, status)
def get_draft(con, draft_id: str) -> dict: return _fetch_one(con, "idea_drafts", draft_id, "draft_not_found")
def list_drafts(con, round_id: str, *, status: str | None = None) -> list[dict]: return _fetch_list(con, "idea_drafts", "round_id", round_id, status)


# ----------------------------------------------------------------------------
# Agent 1: Private Listener -> 1-sentence pending_consent summary
# ----------------------------------------------------------------------------
def propose_public_summary(con, interview_id: str, *, ask_fn: Callable[[dict], dict] | None = None) -> dict:
    """Propose a 1-sentence anonymous public summary from one confirmed non-rehearsal interview.
    Idempotent on `interview_id`. Never copies raw private transcripts into `public_summary`."""
    with _con_lock(con):
        iv = row(con.execute("SELECT * FROM interviews WHERE id=?", (interview_id,)).fetchone())
        if not iv:
            raise core.PBError("interview_not_found")
        if int(iv.get("rehearsal") or 0) != 0:
            raise core.PBError("rehearsal_interview")
        if iv["status"] != "confirmed":
            raise core.PBError("interview_not_confirmed")
        if not iv.get("pool_id") or not iv.get("node_id"):
            raise core.PBError("interview_missing_node")

        existing = row(con.execute("SELECT * FROM interview_summaries WHERE interview_id=?", (interview_id,)).fetchone())
        if existing:
            return existing

        iv_turns = rows(con.execute(
            "SELECT n, role, text, via FROM interview_turns WHERE interview_id=? ORDER BY n", (interview_id,)
        ).fetchall())
        payload = {
            "interview_id": iv["id"],
            "pool_id": iv["pool_id"],
            "node_id": iv["node_id"],
            "confirmed": j(iv["confirmed"], iv["confirmed"]),
            "turns": [{"n": t["n"], "role": t["role"], "text": t["text"], "via": t["via"]} for t in iv_turns],
        }

    if ask_fn is not None:
        out = ask_fn(payload)
    elif interview.available():
        try:
            out = interview._ask(
                con, "summary_propose", interview_id, interview._turn_model(), AGENT1_SYSTEM,
                [{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}], 500,
            )
        except interview.Unavailable as exc:
            raise core.PBError("ai_unavailable", str(exc)) from exc
    else:
        raise core.PBError("ai_unavailable")

    if not isinstance(out, dict):
        raise core.PBError("bad_summary")
    public_summary = _clean_text(out.get("public_summary"), max_len=500, single_line=True)
    if not public_summary:
        raise core.PBError("bad_summary")
    # Never trust AI's consent_question text: always embed exact public_summary verbatim in code.
    owner_devanagari = (
        any(_has_devanagari(t["text"]) for t in iv_turns if t["role"] == "owner")
        or _has_devanagari(public_summary)
    )
    consent_question = _build_consent_question(public_summary, owner_devanagari=owner_devanagari)

    with _con_lock(con):
        sid, ts = new_id("is_"), now()
        with tx(con):
            con.execute(
                "INSERT OR IGNORE INTO interview_summaries (id,interview_id,pool_id,node_id,public_summary,consent_question,status,approved_by,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (sid, interview_id, iv["pool_id"], iv["node_id"], public_summary, consent_question, "pending_consent", None, ts, ts),
            )
            rec = row(con.execute("SELECT * FROM interview_summaries WHERE interview_id=?", (interview_id,)).fetchone())
        return rec


def _withdraw_pending_drafts_for_summary(con, pool_id: str, summary_id: str, ts: int) -> None:
    pending = rows(con.execute(
        "SELECT id, source_summary_ids, input_summary_ids FROM idea_drafts WHERE pool_id=? AND status='pending_approval'",
        (pool_id,),
    ).fetchall())
    for d in pending:
        tracked = set(j(d["source_summary_ids"], [])) | set(j(d.get("input_summary_ids"), []))
        if summary_id in tracked:
            con.execute(
                "UPDATE idea_drafts SET status='withdrawn', updated_at=? WHERE id=? AND status='pending_approval'",
                (ts, d["id"]),
            )


def _check_source_summaries_approved(con, source_summary_ids: list[str], input_summary_ids: list[str] | None = None) -> None:
    if not source_summary_ids:
        raise core.PBError("source_summary_not_approved")
    all_ids = set(source_summary_ids) | set(input_summary_ids or [])
    for sid in all_ids:
        s_row = row(con.execute("SELECT status FROM interview_summaries WHERE id=?", (sid,)).fetchone())
        if not s_row or s_row["status"] != "approved":
            raise core.PBError("source_summary_not_approved")


# ----------------------------------------------------------------------------
# Shop Consent Gate: only an active verified member of the shop may approve/edit/decline
# ----------------------------------------------------------------------------
def confirm_public_summary(
    con, summary_id: str, member_id: str, *, edited_text: str | None = None, expected_summary: str | None = None
) -> dict:
    """Shop owner/member confirms (or edits and confirms) their 1-sentence summary."""
    with _con_lock(con):
        s = get_summary(con, summary_id)
        core.require_active(con, s["node_id"], member_id)
        _require_verified_node(con, s["node_id"])
        if s["status"] == "declined":
            raise core.PBError("summary_declined")
        edited_clean = (
            _require_non_placeholder(edited_text, field="edited_text", max_len=500, single_line=True)
            if edited_text is not None else None
        )
        if edited_clean is not None and has_contact_details(edited_clean):
            raise core.PBError("contact_in_summary")      # the sentence goes to other businesses: no numbers, links or addresses
        with tx(con):
            cur_s = row(con.execute(
                "SELECT interview_id, status, public_summary, consent_question FROM interview_summaries WHERE id=?",
                (summary_id,),
            ).fetchone())
            if not cur_s:
                raise core.PBError("summary_not_found")
            if cur_s["status"] == "declined":
                raise core.PBError("summary_declined")
            if expected_summary is not None and expected_summary != cur_s["public_summary"]:
                raise core.PBError("summary_changed")
            if edited_text is None and expected_summary is None:
                if (
                    cur_s["status"] != "pending_consent"
                    or f'"{cur_s["public_summary"]}"' not in (cur_s.get("consent_question") or "")
                ):
                    raise core.PBError("summary_changed")
            summary_text = edited_clean if edited_clean is not None else cur_s["public_summary"]
            owner_turns = rows(con.execute(
                "SELECT text FROM interview_turns WHERE interview_id=? AND role='owner'",
                (cur_s["interview_id"],),
            ).fetchall())
            owner_devanagari = (
                any(_has_devanagari(t["text"]) for t in owner_turns)
                or _has_devanagari(cur_s.get("consent_question") or "")
                or _has_devanagari(summary_text)
            )
            consent_question = _build_consent_question(summary_text, owner_devanagari=owner_devanagari)
            ts = now()
            con.execute(
                "UPDATE interview_summaries SET public_summary=?, consent_question=?, status='approved', approved_by=?, updated_at=? WHERE id=?",
                (summary_text, consent_question, member_id, ts, summary_id),
            )
            if cur_s["status"] == "approved" and summary_text != cur_s["public_summary"]:
                _withdraw_pending_drafts_for_summary(con, s["pool_id"], summary_id, ts)
        return get_summary(con, summary_id)


def decline_public_summary(con, summary_id: str, member_id: str) -> dict:
    """Shop owner/member declines sharing their summary with Agent 2 or the group."""
    with _con_lock(con):
        s = get_summary(con, summary_id)
        core.require_active(con, s["node_id"], member_id)
        _require_verified_node(con, s["node_id"])
        with tx(con):
            ts = now()
            con.execute(
                "UPDATE interview_summaries SET status='declined', approved_by=NULL, updated_at=? WHERE id=?",
                (ts, summary_id),
            )
            _withdraw_pending_drafts_for_summary(con, s["pool_id"], summary_id, ts)
        return get_summary(con, summary_id)


# ----------------------------------------------------------------------------
# Agent 2: Idea Synthesizer -> reads ONLY approved summaries
# ----------------------------------------------------------------------------
def _deterministic_synthesize(approved: list[dict]) -> list[dict]:
    items = [{"id": s["id"], "text": s["public_summary"]} for s in approved]
    out = []
    for grp in twin.cluster_plain(items):
        if len(grp) == 1:
            title = grp[0]["text"].strip().rstrip(".")[:120]
        else:
            t = twin.title_plain(grp)
            title = t if t and t != "Shared need" else grp[0]["text"].strip().rstrip(".")[:120]
        out.append({
            "title": title,
            "plain_description": " ".join(m["text"].strip() for m in grp)[:2000],
            "supporting_summary_ids": [m["id"] for m in grp],
            "suggested_usage_rule": "",
            "cost_paise": 0,
        })
    return out


def _normalize_ideas(raw: Any, approved: list[dict]) -> list[dict]:
    if isinstance(raw, dict):
        candidates = raw.get("ideas") or raw.get("drafts") or []
    elif isinstance(raw, list):
        candidates = raw
    else:
        raise core.PBError("bad_drafts")

    by_summary = {s["id"]: s for s in approved}
    out = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        title = _clean_text(item.get("title"), max_len=120, single_line=True)
        text = _clean_text(
            item.get("text") if item.get("text") is not None else (item.get("plain_description") or item.get("description")),
            max_len=2000,
        )
        if not title or not text:
            continue

        sup_nodes, src_summaries = [], []
        for field in ("supporting_summary_ids", "source_summary_ids", "summary_ids", "supporting_ids"):
            for raw_sid in (item.get(field) or []):
                s = by_summary.get(str(raw_sid))
                if s:
                    if s["node_id"] not in sup_nodes:
                        sup_nodes.append(s["node_id"])
                    if s["id"] not in src_summaries:
                        src_summaries.append(s["id"])

        cost_paise = (
            _safe_nonneg_paise(item.get("cost_paise"), scale=1)
            if item.get("cost_paise") is not None
            else _safe_nonneg_paise(item.get("cost_rupees"), scale=100)
        )
        usage_rule = _clean_text(
            item.get("usage_rule") if item.get("usage_rule") is not None else item.get("suggested_usage_rule"),
            max_len=500, single_line=True,
        )
        out.append({
            "title": title, "text": text, "cost_paise": cost_paise, "usage_rule": usage_rule,
            "supporting_nodes": sup_nodes, "source_summary_ids": src_summaries,
        })
    return out


def synthesize_drafts(con, pool_id: str, round_id: str, *, ask_fn: Callable[[list[dict]], Any] | None = None) -> list[dict]:
    """Synthesize `idea_drafts` from ONLY verified in-pool shop-approved 1-sentence summaries in `pool_id`.
    Deduplicates against existing `idea_drafts` in `round_id` by normalized title."""
    with _con_lock(con):
        core.get_node(con, pool_id)
        rnd = core.get_round(con, round_id)
        if rnd["node_id"] != pool_id:
            raise core.PBError("round_not_found")
        if rnd["status"] != "proposals":
            raise core.PBError("proposals_closed")
        raw_approved = rows(con.execute(
            """SELECT s.id, s.pool_id, s.node_id, s.public_summary
               FROM interview_summaries s
               JOIN nodes n ON n.id = s.node_id
               WHERE s.pool_id=? AND s.status='approved' AND n.parent_id=?
               ORDER BY s.created_at, s.id""",
            (pool_id, pool_id),
        ).fetchall())
        approved = [s for s in raw_approved if not core.is_unverified_child(con, s["node_id"])]

    if not approved:
        return []

    snapshot = {s["id"]: s["public_summary"] for s in approved}
    agent_input = [{"summary_id": s["id"], "public_summary": s["public_summary"]} for s in approved]
    if ask_fn is not None:
        raw_out = ask_fn(agent_input)
    elif interview.available():
        try:
            raw_out = interview._ask(
                con, "draft_synthesize", pool_id, interview._turn_model(), AGENT2_SYSTEM,
                [{"role": "user", "content": json.dumps(agent_input, ensure_ascii=False)}], 1500,
            )
        except interview.Unavailable:
            raw_out = _deterministic_synthesize(approved)
    else:
        raw_out = _deterministic_synthesize(approved)

    candidates = _normalize_ideas(raw_out, approved)
    if not candidates:
        return []

    input_summary_ids = [s["id"] for s in approved]
    created: list[dict] = []
    with _con_lock(con):
        ts = now()
        with tx(con):
            if core.get_round(con, round_id)["status"] != "proposals":
                raise core.PBError("proposals_closed")
            for sid, expected_text in snapshot.items():
                sr = row(con.execute(
                    """SELECT s.status, s.public_summary, s.pool_id, s.node_id, n.parent_id
                       FROM interview_summaries s
                       LEFT JOIN nodes n ON n.id = s.node_id
                       WHERE s.id=?""",
                    (sid,),
                ).fetchone())
                if (
                    sr is None
                    or sr["status"] != "approved"
                    or sr["public_summary"] != expected_text
                    or sr["pool_id"] != pool_id
                    or sr["parent_id"] != pool_id
                    or core.is_unverified_child(con, sr["node_id"])
                ):
                    return []
            seen = {
                (r["norm_title"] or _norm_title(r["title"]))
                for r in rows(con.execute(
                    "SELECT title, norm_title FROM idea_drafts WHERE round_id=? AND status != 'withdrawn'",
                    (round_id,),
                ).fetchall())
            }
            for c in candidates:
                nt = _norm_title(c["title"])
                if not nt or nt in seen or not c["source_summary_ids"]:
                    continue
                seen.add(nt)
                did = new_id("id_")
                cur = con.execute(
                    """INSERT OR IGNORE INTO idea_drafts (id,pool_id,round_id,title,norm_title,text,cost_paise,lead_node_id,lead_consented_by,
                       lead_consent_hash,usage_rule,supporting_nodes,source_summary_ids,input_summary_ids,status,approved_by,proposal_id,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (did, pool_id, round_id, c["title"], nt, c["text"], c["cost_paise"], None, None, None, c["usage_rule"],
                     json.dumps(c["supporting_nodes"]), json.dumps(c["source_summary_ids"]),
                     json.dumps(input_summary_ids), "pending_approval", None, None, ts, ts),
                )
                if cur.rowcount == 1:
                    created.append(row(con.execute("SELECT * FROM idea_drafts WHERE id=?", (did,)).fetchone()))
    return created


# ----------------------------------------------------------------------------
# Coordinator Approval Gate: lead consent + atomic approve/reject
# ----------------------------------------------------------------------------
def update_draft(
    con,
    draft_id: str,
    editor_member_id: str,
    *,
    title: str | None = None,
    text: str | None = None,
    cost_paise: int | None = None,
    usage_rule: str | None = None,
) -> dict:
    """Coordinator/treasurer edits a pending `idea_draft`; clears lead consent if any term changes."""
    with _con_lock(con):
        draft = get_draft(con, draft_id)
        if not core.is_role(con, draft["pool_id"], editor_member_id, ("coordinator", "treasurer")):
            raise core.PBError("not_coordinator")
        if core.get_round(con, draft["round_id"])["status"] != "proposals":
            raise core.PBError("proposals_closed")
        if draft["status"] != "pending_approval":
            raise core.PBError("already_decided")

        title_clean = (
            _require_non_placeholder(title, field="title", max_len=200, single_line=True, refuse_over_len=True)
            if title is not None else None
        )
        text_clean = (
            _require_non_placeholder(text, field="text", max_len=2000, single_line=False, refuse_over_len=True)
            if text is not None else None
        )
        usage_clean: str | None = None
        if usage_rule is not None:
            usage_clean = _clean_text(usage_rule, max_len=None, single_line=True, strip_zw=True)
            if usage_clean.lower() in _PLACEHOLDERS:
                raise core.PBError("bad_text", "usage_rule required")
            if len(usage_clean) > 500:
                raise core.PBError("text_too_long", "usage_rule exceeds 500 chars")
        cost_clean: int | None = None
        if cost_paise is not None:
            cost_clean = _require_exact_int(cost_paise)
            if cost_clean < 0 or cost_clean > _MAX_PAISE:
                raise core.PBError("bad_amounts", "cost_paise must be in [0, 10**15]")

        with tx(con):
            cur_d = row(con.execute(
                """SELECT pool_id, round_id, status, title, norm_title, text, cost_paise, usage_rule,
                          lead_node_id, lead_consented_by, lead_consent_hash
                   FROM idea_drafts WHERE id=?""",
                (draft_id,),
            ).fetchone())
            if not cur_d:
                raise core.PBError("draft_not_found")
            if not core.is_role(con, cur_d["pool_id"], editor_member_id, ("coordinator", "treasurer")):
                raise core.PBError("not_coordinator")
            if core.get_round(con, cur_d["round_id"])["status"] != "proposals":
                raise core.PBError("proposals_closed")
            if cur_d["status"] != "pending_approval":
                raise core.PBError("already_decided")

            new_title = cur_d["title"] if title_clean is None else title_clean
            new_text = cur_d["text"] if text_clean is None else text_clean
            new_cost = cur_d["cost_paise"] if cost_clean is None else cost_clean
            new_usage = cur_d["usage_rule"] if usage_clean is None else usage_clean

            if len(new_title) > 200:
                raise core.PBError("text_too_long", "title exceeds 200 chars")
            if len(new_text) > 2000:
                raise core.PBError("text_too_long", "text exceeds 2000 chars")
            if len(new_usage) > 500:
                raise core.PBError("text_too_long", "usage_rule exceeds 500 chars")
            prop_text = new_text if (not new_usage or new_usage in new_text) else f"{new_text}\n\nUsage rule: {new_usage}"
            if len(prop_text) > 2000:
                raise core.PBError("text_too_long", "proposal text + usage rule exceeds 2000 chars")

            new_norm = _norm_title(new_title)
            if not new_norm:
                raise core.PBError("bad_text", "title required")
            if new_norm != cur_d["norm_title"]:
                dup = row(con.execute(
                    "SELECT id FROM idea_drafts WHERE round_id=? AND norm_title=? AND status!='withdrawn' AND id!=?",
                    (cur_d["round_id"], new_norm, draft_id),
                ).fetchone())
                if dup:
                    raise core.PBError("duplicate_title", "another active draft has this title")

            changed = (
                new_title != cur_d["title"]
                or new_text != cur_d["text"]
                or new_cost != cur_d["cost_paise"]
                or new_usage != cur_d["usage_rule"]
            )
            new_lead_node = None if changed else cur_d["lead_node_id"]
            new_lead_by = None if changed else cur_d["lead_consented_by"]
            new_lead_hash = "" if changed else cur_d["lead_consent_hash"]

            cur = con.execute(
                """UPDATE idea_drafts
                   SET title=?, norm_title=?, text=?, cost_paise=?, usage_rule=?,
                       lead_node_id=?, lead_consented_by=?, lead_consent_hash=?, updated_at=?
                   WHERE id=? AND status='pending_approval'""",
                (new_title, new_norm, new_text, new_cost, new_usage,
                 new_lead_node, new_lead_by, new_lead_hash, now(), draft_id),
            )
            if cur.rowcount != 1:
                raise core.PBError("already_decided")
        return get_draft(con, draft_id)


def record_lead_consent(
    con,
    draft_id: str,
    lead_member_id: str,
    *,
    title: str | None = None,
    text: str | None = None,
    cost_paise: int | None = None,
    usage_rule: str | None = None,
) -> dict:
    """Record explicit consent from a verified active member in `draft['pool_id']` to lead the draft."""
    with _con_lock(con):
        draft = get_draft(con, draft_id)
        if draft["status"] != "pending_approval":
            raise core.PBError("already_decided")
        _require_verified_in_pool(con, draft["pool_id"], lead_member_id)
        if draft["lead_consented_by"] and draft["lead_consented_by"] != lead_member_id:
            raise core.PBError("already_led")
        if cost_paise is not None:
            c = _require_exact_int(cost_paise)
            if c < 0 or c > _MAX_PAISE:
                raise core.PBError("bad_amounts")
        with tx(con):
            via = _require_verified_in_pool(con, draft["pool_id"], lead_member_id)
            cur_d = row(con.execute(
                "SELECT status, lead_consented_by, title, text, cost_paise, usage_rule FROM idea_drafts WHERE id=?",
                (draft_id,),
            ).fetchone())
            if not cur_d:
                raise core.PBError("draft_not_found")
            if cur_d["status"] != "pending_approval":
                raise core.PBError("already_decided")
            if cur_d["lead_consented_by"] and cur_d["lead_consented_by"] != lead_member_id:
                raise core.PBError("already_led")
            eff_title = cur_d["title"] if title is None else _clean_text(title, max_len=None, single_line=True)
            eff_text = cur_d["text"] if text is None else _clean_text(text, max_len=None, single_line=False)
            eff_cost = cur_d["cost_paise"] if cost_paise is None else _require_exact_int(cost_paise)
            eff_usage = cur_d["usage_rule"] if usage_rule is None else _clean_text(usage_rule, max_len=None, single_line=True)
            consent_hash = _lead_consent_hash(eff_title, eff_text, eff_cost, eff_usage)
            cur = con.execute(
                """UPDATE idea_drafts SET lead_node_id=?, lead_consented_by=?, lead_consent_hash=?, updated_at=?
                   WHERE id=? AND status='pending_approval' AND (lead_consented_by IS NULL OR lead_consented_by=?)""",
                (via["id"], lead_member_id, consent_hash, now(), draft_id, lead_member_id),
            )
            if cur.rowcount != 1:
                latest = row(con.execute("SELECT status, lead_consented_by FROM idea_drafts WHERE id=?", (draft_id,)).fetchone())
                if latest and latest["lead_consented_by"] and latest["lead_consented_by"] != lead_member_id:
                    raise core.PBError("already_led")
                raise core.PBError("already_decided")
        return get_draft(con, draft_id)


def approve_draft(
    con, draft_id: str, approver_member_id: str, *, title: str, text: str,
    lead_member_id: str, cost_paise: int, usage_rule: str, min_paise: int | None = None,
) -> dict:
    """Coordinator/treasurer vets and atomically promotes a pending `idea_draft` into `proposals`."""
    with _con_lock(con):
        draft = get_draft(con, draft_id)
        if not core.is_role(con, draft["pool_id"], approver_member_id, ("coordinator", "treasurer")):
            raise core.PBError("not_coordinator")
        if core.get_round(con, draft["round_id"])["status"] != "proposals":
            raise core.PBError("proposals_closed")
        if draft["status"] in ("approved", "rejected"):
            raise core.PBError("already_decided")
        if draft["status"] == "withdrawn":
            _check_source_summaries_approved(
                con, j(draft["source_summary_ids"], []), j(draft.get("input_summary_ids"), [])
            )
            raise core.PBError("already_decided")
        if not draft["lead_consented_by"] or draft["lead_consented_by"] != lead_member_id:
            raise core.PBError("lead_not_consented")
        lead_via = _require_verified_in_pool(con, draft["pool_id"], lead_member_id)
        _check_source_summaries_approved(
            con, j(draft["source_summary_ids"], []), j(draft.get("input_summary_ids"), [])
        )

        title_clean = _require_non_placeholder(title, field="title", max_len=None, single_line=True)
        text_clean = _require_non_placeholder(text, field="text", max_len=None, single_line=False)
        usage_clean = _require_non_placeholder(usage_rule, field="usage_rule", max_len=None, single_line=True)

        cost = _require_exact_int(cost_paise)
        final_min = 0 if min_paise is None else _require_exact_int(min_paise)
        if cost <= 0 or cost > _MAX_PAISE or final_min < 0 or final_min > cost:
            raise core.PBError("bad_amounts", "cost_paise must be in (0, 10**15] and 0 <= min_paise <= cost_paise")
        fund = core.spendable_budget(con, core.get_round(con, draft["round_id"]))
        if cost > fund:       # an idea that costs more than the whole fund can never be paid for, and must not reach the vote
            raise core.PBError("cost_above_fund", f"costs {cost // 100}, the fund is {fund // 100}")

        final_hash = _lead_consent_hash(title_clean, text_clean, cost, usage_clean)
        if not draft.get("lead_consent_hash") or final_hash != draft["lead_consent_hash"]:
            raise core.PBError("lead_reconsent_required")

        if len(title_clean) > 120:
            raise core.PBError("text_too_long", "title exceeds 120 chars")
        if len(usage_clean) > 500:
            raise core.PBError("text_too_long", "usage_rule exceeds 500 chars")
        if len(text_clean) > 2000:
            raise core.PBError("text_too_long", "text exceeds 2000 chars")
        prop_text = text_clean if usage_clean in text_clean else f"{text_clean}\n\nUsage rule: {usage_clean}"
        if len(prop_text) > 2000:
            raise core.PBError("text_too_long", "proposal text + usage rule exceeds 2000 chars")

        scheme_json = core._co_funding_json(title_clean, prop_text)
        pid, ts = new_id("p_"), now()

        with tx(con):
            if not core.is_role(con, draft["pool_id"], approver_member_id, ("coordinator", "treasurer")):
                raise core.PBError("not_coordinator")
            if core.get_round(con, draft["round_id"])["status"] != "proposals":
                raise core.PBError("proposals_closed")
            lead_via = _require_verified_in_pool(con, draft["pool_id"], lead_member_id)
            signs = [lead_via["id"]] if (lead_via["id"] != draft["pool_id"] and core.is_role(con, lead_via["id"], lead_member_id, ("coordinator",))) else []
            prop_status = core._proposal_status(con, draft["pool_id"], lead_member_id, signs)
            cur_d = row(con.execute(
                "SELECT status, lead_consented_by, lead_consent_hash, source_summary_ids, input_summary_ids FROM idea_drafts WHERE id=?",
                (draft_id,),
            ).fetchone())
            if not cur_d:
                raise core.PBError("draft_not_found")
            if cur_d["status"] in ("approved", "rejected"):
                raise core.PBError("already_decided")
            _check_source_summaries_approved(
                con, j(cur_d["source_summary_ids"], []), j(cur_d.get("input_summary_ids"), [])
            )
            if cur_d["status"] != "pending_approval":
                raise core.PBError("already_decided")
            if cur_d["lead_consented_by"] != lead_member_id:
                raise core.PBError("lead_not_consented")
            if not cur_d.get("lead_consent_hash") or final_hash != cur_d["lead_consent_hash"]:
                raise core.PBError("lead_reconsent_required")
            cur = con.execute(
                """UPDATE idea_drafts
                   SET status='approved', title=?, text=?, cost_paise=?, usage_rule=?, approved_by=?, updated_at=?
                   WHERE id=? AND status='pending_approval'""",
                (title_clean, text_clean, cost, usage_clean, approver_member_id, ts, draft_id),
            )
            if cur.rowcount != 1:
                raise core.PBError("already_decided")
            con.execute(
                """INSERT INTO proposals
                   (id, round_id, title, text, min_paise, ideal_paise, lead_id, source, cosign_nodes, status, created_by, created_at, scheme_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pid, draft["round_id"], title_clean, prop_text, final_min, cost, lead_member_id,
                 "agent", json.dumps(signs), prop_status, approver_member_id, ts, scheme_json),
            )
            con.execute("UPDATE idea_drafts SET proposal_id=? WHERE id=?", (pid, draft_id))
        return get_draft(con, draft_id)


def reject_draft(con, draft_id: str, approver_member_id: str) -> dict:
    """Coordinator/treasurer atomically rejects a pending `idea_draft`. Refuses rejecting after approval."""
    with _con_lock(con):
        draft = get_draft(con, draft_id)
        if not core.is_role(con, draft["pool_id"], approver_member_id, ("coordinator", "treasurer")):
            raise core.PBError("not_coordinator")
        with tx(con):
            cur = con.execute(
                "UPDATE idea_drafts SET status='rejected', approved_by=?, updated_at=? WHERE id=? AND status='pending_approval'",
                (approver_member_id, now(), draft_id),
            )
            if cur.rowcount != 1:
                raise core.PBError("already_decided")
        return get_draft(con, draft_id)
