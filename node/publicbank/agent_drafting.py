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
import json
from typing import Any, Callable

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
    "You receive ONLY shop-approved, anonymous 1-sentence summaries (each with summary_id and node_id).\n"
    "Group overlapping needs into concrete shared spending ideas. Each idea must have:\n"
    "- `title`: short plain English (3-6 words)\n"
    "- `plain_description`: 1-2 simple sentences anyone can read\n"
    "- `supporting_ids`: list of node_id or summary_id values from the input supporting this idea\n"
    "- `suggested_usage_rule`: 1 simple sentence for how shops share it fairly\n"
    "- `cost_rupees`: realistic estimated cost in INR (integer, 0 if unknown)\n"
    'Return ONLY one valid JSON object: {"ideas": [{"title": "...", "plain_description": "...", '
    '"supporting_ids": ["..."], "suggested_usage_rule": "...", "cost_rupees": 50000}]}'
)

_PLACEHOLDERS = {"todo", "tbd", "placeholder", "n/a", "..."}


def _con_lock(con):
    return getattr(con, "lock", None) or nullcontext()


def _norm_title(title: str) -> str: return " ".join(str(title or "").lower().split()).strip(" .")


def _clean_text(value: Any, *, max_len: int = 2000, single_line: bool = False) -> str:
    raw = "" if value is None else str(value)
    return (" ".join(raw.split()) if single_line else raw.strip())[:max_len]


def _require_non_placeholder(value: Any, *, field: str, max_len: int = 2000, single_line: bool = False) -> str:
    cleaned = _clean_text(value, max_len=max_len, single_line=single_line)
    if not cleaned or cleaned.lower() in _PLACEHOLDERS:
        raise core.PBError("bad_text", f"{field} required")
    return cleaned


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
    consent_question = _clean_text(out.get("consent_question"), max_len=500, single_line=True) or (
        f'May we share this anonymous summary with the group: "{public_summary}"? Reply YES or tell me what to change.'
    )

    with _con_lock(con):
        existing = row(con.execute("SELECT * FROM interview_summaries WHERE interview_id=?", (interview_id,)).fetchone())
        if existing:
            return existing
        sid, ts = new_id("is_"), now()
        with tx(con):
            con.execute(
                "INSERT INTO interview_summaries (id,interview_id,pool_id,node_id,public_summary,consent_question,status,approved_by,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (sid, interview_id, iv["pool_id"], iv["node_id"], public_summary, consent_question, "pending_consent", None, ts, ts),
            )
        return get_summary(con, sid)


# ----------------------------------------------------------------------------
# Shop Consent Gate: only an active verified member of the shop may approve/edit/decline
# ----------------------------------------------------------------------------
def confirm_public_summary(con, summary_id: str, member_id: str, *, edited_text: str | None = None) -> dict:
    """Shop owner/member confirms (or edits and confirms) their 1-sentence summary."""
    with _con_lock(con):
        s = get_summary(con, summary_id)
        core.require_active(con, s["node_id"], member_id)
        _require_verified_node(con, s["node_id"])
        if s["status"] == "declined":
            raise core.PBError("summary_declined")
        summary_text = (
            _require_non_placeholder(edited_text, field="edited_text", max_len=500, single_line=True)
            if edited_text is not None else s["public_summary"]
        )
        with tx(con):
            con.execute(
                "UPDATE interview_summaries SET public_summary=?, status='approved', approved_by=?, updated_at=? WHERE id=?",
                (summary_text, member_id, now(), summary_id),
            )
        return get_summary(con, summary_id)


def decline_public_summary(con, summary_id: str, member_id: str) -> dict:
    """Shop owner/member declines sharing their summary with Agent 2 or the group."""
    with _con_lock(con):
        s = get_summary(con, summary_id)
        core.require_active(con, s["node_id"], member_id)
        _require_verified_node(con, s["node_id"])
        with tx(con):
            con.execute(
                "UPDATE interview_summaries SET status='declined', approved_by=NULL, updated_at=? WHERE id=?",
                (now(), summary_id),
            )
        return get_summary(con, summary_id)


# ----------------------------------------------------------------------------
# Agent 2: Idea Synthesizer -> reads ONLY approved summaries
# ----------------------------------------------------------------------------
def _deterministic_synthesize(approved: list[dict]) -> list[dict]:
    items = [{"id": s["id"], "node_id": s["node_id"], "text": s["public_summary"]} for s in approved]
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
            "supporting_ids": sorted({m["node_id"] for m in grp}),
            "source_summary_ids": [m["id"] for m in grp],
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
    by_node = {s["node_id"]: s for s in approved}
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

        def add_ref(s: dict) -> None:
            if s["node_id"] not in sup_nodes:
                sup_nodes.append(s["node_id"])
            if s["id"] not in src_summaries:
                src_summaries.append(s["id"])

        for raw_id in (item.get("supporting_nodes") or item.get("supporting_ids") or []):
            s = by_summary.get(str(raw_id)) or by_node.get(str(raw_id))
            if s:
                add_ref(s)
        for raw_sid in (item.get("source_summary_ids") or item.get("summary_ids") or []):
            s = by_summary.get(str(raw_sid))
            if s:
                add_ref(s)

        cost_paise = (
            max(0, int(item.get("cost_paise") or 0))
            if item.get("cost_paise") is not None
            else max(0, int(item.get("cost_rupees") or 0) * 100)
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
    """Synthesize `idea_drafts` from ONLY shop-approved 1-sentence summaries in `pool_id`.
    Deduplicates against existing `idea_drafts` in `round_id` by normalized title."""
    with _con_lock(con):
        core.get_node(con, pool_id)
        rnd = core.get_round(con, round_id)
        if rnd["node_id"] != pool_id:
            raise core.PBError("round_not_found")
        if rnd["status"] != "proposals":
            raise core.PBError("proposals_closed")
        approved = rows(con.execute(
            "SELECT id, pool_id, node_id, public_summary FROM interview_summaries WHERE pool_id=? AND status='approved' ORDER BY created_at, id",
            (pool_id,),
        ).fetchall())

    if not approved:
        return []

    agent_input = [{"id": s["id"], "summary_id": s["id"], "node_id": s["node_id"], "public_summary": s["public_summary"]} for s in approved]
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

    created: list[dict] = []
    with _con_lock(con):
        seen = {_norm_title(r["title"]) for r in rows(con.execute("SELECT title FROM idea_drafts WHERE round_id=?", (round_id,)).fetchall())}
        ts = now()
        with tx(con):
            for c in candidates:
                nt = _norm_title(c["title"])
                if not nt or nt in seen:
                    continue
                seen.add(nt)
                did = new_id("id_")
                con.execute(
                    """INSERT INTO idea_drafts (id,pool_id,round_id,title,text,cost_paise,lead_node_id,lead_consented_by,
                       usage_rule,supporting_nodes,source_summary_ids,status,approved_by,proposal_id,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (did, pool_id, round_id, c["title"], c["text"], c["cost_paise"], None, None, c["usage_rule"],
                     json.dumps(c["supporting_nodes"]), json.dumps(c["source_summary_ids"]), "pending_approval", None, None, ts, ts),
                )
                created.append(row(con.execute("SELECT * FROM idea_drafts WHERE id=?", (did,)).fetchone()))
    return created


# ----------------------------------------------------------------------------
# Coordinator Approval Gate: lead consent + atomic approve/reject
# ----------------------------------------------------------------------------
def record_lead_consent(con, draft_id: str, lead_member_id: str) -> dict:
    """Record explicit consent from a verified active member in `draft['pool_id']` to lead the draft."""
    with _con_lock(con):
        draft = get_draft(con, draft_id)
        if draft["status"] != "pending_approval":
            raise core.PBError("already_decided")
        via = _require_verified_in_pool(con, draft["pool_id"], lead_member_id)
        with tx(con):
            cur = con.execute(
                "UPDATE idea_drafts SET lead_node_id=?, lead_consented_by=?, updated_at=? WHERE id=? AND status='pending_approval'",
                (via["id"], lead_member_id, now(), draft_id),
            )
            if cur.rowcount != 1:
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
        if draft["status"] != "pending_approval":
            raise core.PBError("already_decided")
        if not draft["lead_consented_by"] or draft["lead_consented_by"] != lead_member_id:
            raise core.PBError("lead_not_consented")
        lead_via = _require_verified_in_pool(con, draft["pool_id"], lead_member_id)

        title_clean = _require_non_placeholder(title, field="title", max_len=120, single_line=True)
        text_clean = _require_non_placeholder(text, field="text", max_len=2000, single_line=False)
        usage_clean = _require_non_placeholder(usage_rule, field="usage_rule", max_len=500, single_line=True)

        if isinstance(cost_paise, bool) or isinstance(min_paise, bool):
            raise core.PBError("bad_amounts")
        try:
            cost = int(cost_paise)
            final_min = 0 if min_paise is None else int(min_paise)
        except (TypeError, ValueError) as exc:
            raise core.PBError("bad_amounts") from exc
        if cost <= 0 or final_min < 0 or final_min > cost:
            raise core.PBError("bad_amounts", "cost_paise must be > 0 and 0 <= min_paise <= cost_paise")

        signs = [lead_via["id"]] if (lead_via["id"] != draft["pool_id"] and core.is_role(con, lead_via["id"], lead_member_id, ("coordinator",))) else []
        prop_status = core._proposal_status(con, draft["pool_id"], lead_member_id, signs)
        prop_text = text_clean if usage_clean in text_clean else f"{text_clean}\n\nUsage rule: {usage_clean}"[:2000]
        scheme_json = core._co_funding_json(title_clean, prop_text)
        pid, ts = new_id("p_"), now()

        with tx(con):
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
