"""
Post-purchase delivery tracking & follow-up check-ins (`bought`, `used`, `impact`).

Coordinators/treasurers open check-ins on funded proposals; verified shops reply once
per check-in (idempotent upsert by `(checkin_id, node_id)`). `pool_summary` exports
aggregate yes/no counts only — never member IDs, phone numbers, shop names, or raw notes.
"""
from __future__ import annotations

import unicodedata
from typing import Any

from . import core, db

KINDS = ("bought", "used", "impact")
STATUSES = ("open", "closed")
ANSWERS = ("yes", "no")
MAX_NOTE_LEN = 500

_DELIVERY_CHECKIN_FUNDED_STATUSES = ("approved", "funded", "paid")
_PAYOUT_FUNDED_STATUSES = ("paid", "receipt_ok", "sent", "funded", "approved")


def _clean_note(raw: Any) -> str:
    """Replace whitespace control chars, strip remaining control/format chars, and cap at 500 chars."""
    s = "" if raw is None else str(raw)
    cleaned = "".join(" " if ch in ("\t", "\n", "\r") else ch for ch in s)
    cleaned = "".join(ch for ch in cleaned if not unicodedata.category(ch).startswith("C"))
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > MAX_NOTE_LEN:
        raise core.PBError("text_too_long", f"note exceeds {MAX_NOTE_LEN} chars")
    return cleaned


def _proposal_is_funded(con, proposal: dict) -> bool:
    if (proposal.get("status") or "").lower() in _DELIVERY_CHECKIN_FUNDED_STATUSES:
        return True
    ph = ",".join("?" * len(_PAYOUT_FUNDED_STATUSES))
    hit = con.execute(
        f"SELECT 1 FROM payouts WHERE proposal_id=? AND amount_paise > 0 AND status IN ({ph}) LIMIT 1",
        (proposal["id"], *_PAYOUT_FUNDED_STATUSES),
    ).fetchone()
    return bool(hit)


def get_checkin(con, checkin_id: str) -> dict:
    r = db.row(con.execute("SELECT * FROM delivery_checkins WHERE id=?", (checkin_id,)).fetchone())
    if not r:
        raise core.PBError("checkin_not_found")
    return r


def list_checkins(con, pool_id: str, *, status: str | None = None) -> list[dict]:
    q, args = "SELECT * FROM delivery_checkins WHERE pool_id=?", [pool_id]
    if status is not None:
        q += " AND status=?"
        args.append(status)
    return db.rows(con.execute(q + " ORDER BY created_at, id", args).fetchall())


def create_checkin(con, pool_id: str, proposal_id: str, kind: str, actor_member_id: str) -> dict:
    """Open a post-purchase check-in (`bought` | `used` | `impact`) for a funded proposal in `pool_id`."""
    core.get_node(con, pool_id)
    if not core.is_role(con, pool_id, actor_member_id, ("coordinator", "treasurer")):
        raise core.PBError("not_coordinator")
    norm_kind = (kind or "").strip().lower()
    if norm_kind not in KINDS:
        raise core.PBError("bad_checkin_kind", norm_kind)
    proposal = core.get_proposal(con, proposal_id)
    rnd = core.get_round(con, proposal["round_id"])
    if rnd["node_id"] != pool_id:
        raise core.PBError("proposal_not_funded")
    if not _proposal_is_funded(con, proposal):
        raise core.PBError("proposal_not_funded")
    cid = db.new_id("ci_")
    ts = db.now()
    with db.tx(con):
        con.execute(
            """INSERT INTO delivery_checkins (id, pool_id, proposal_id, kind, status, created_by, created_at)
               VALUES (?, ?, ?, ?, 'open', ?, ?)""",
            (cid, pool_id, proposal_id, norm_kind, actor_member_id, ts),
        )
    return get_checkin(con, cid)


def record_reply(con, checkin_id: str, member_id: str, answer: str, note: str = "") -> dict:
    """Record or update a verified active shop's yes/no reply to an open check-in."""
    ci = get_checkin(con, checkin_id)
    if ci["status"] != "open":
        raise core.PBError("checkin_closed")
    via = core.require_verified_actor(con, ci["pool_id"], member_id)
    norm_ans = (answer or "").strip().lower()
    if norm_ans not in ANSWERS:
        raise core.PBError("bad_checkin_answer", norm_ans)
    clean_note = _clean_note(note)
    rid = db.new_id("cr_")
    ts = db.now()
    with db.tx(con):
        q = "SELECT * FROM delivery_checkins WHERE id=? FOR UPDATE" if hasattr(con, "_pg") else "SELECT * FROM delivery_checkins WHERE id=?"
        cur_ci = db.row(con.execute(q, (checkin_id,)).fetchone())
        if not cur_ci:
            raise core.PBError("checkin_not_found")
        if cur_ci["status"] != "open":
            raise core.PBError("checkin_closed")
        con.execute(
            """INSERT INTO checkin_replies (id, checkin_id, node_id, member_id, answer, note, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(checkin_id, node_id) DO UPDATE SET
                 member_id=excluded.member_id,
                 answer=excluded.answer,
                 note=excluded.note,
                 updated_at=excluded.updated_at""",
            (rid, checkin_id, via["id"], member_id, norm_ans, clean_note, ts, ts),
        )
    return db.row(
        con.execute(
            "SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?",
            (checkin_id, via["id"]),
        ).fetchone()
    )


def close_checkin(con, checkin_id: str, actor_member_id: str) -> dict:
    """Close a check-in so no further replies are accepted (coordinator/treasurer only)."""
    ci = get_checkin(con, checkin_id)
    if not core.is_role(con, ci["pool_id"], actor_member_id, ("coordinator", "treasurer")):
        raise core.PBError("not_coordinator")
    with db.tx(con):
        con.execute("UPDATE delivery_checkins SET status='closed' WHERE id=?", (checkin_id,))
    return get_checkin(con, checkin_id)


def pool_summary(con, pool_id: str) -> dict[str, Any]:
    """Aggregate per-proposal bought/used/impact yes/no counts for `pool_id` (zero PII, zero raw notes)."""
    core.get_node(con, pool_id)
    ci_rows = db.rows(
        con.execute(
            """SELECT dc.id, dc.proposal_id, dc.kind, p.title, p.round_id, p.created_at AS prop_created_at
               FROM delivery_checkins dc
               JOIN proposals p ON p.id = dc.proposal_id
               WHERE dc.pool_id=?
               ORDER BY p.created_at, p.id, dc.created_at, dc.id""",
            (pool_id,),
        ).fetchall()
    )
    if not ci_rows:
        return {"pool_id": pool_id, "checkin_count": 0, "proposals": []}

    by_prop: dict[str, dict[str, Any]] = {}
    ci_to_meta: dict[str, tuple[str, str]] = {}
    for c in ci_rows:
        pid = c["proposal_id"]
        ci_to_meta[c["id"]] = (pid, c["kind"])
        if pid not in by_prop:
            by_prop[pid] = {
                "proposal_id": pid,
                "title": c["title"],
                "round_id": c["round_id"],
                "bought": {"yes": 0, "no": 0, "total": 0},
                "used": {"yes": 0, "no": 0, "total": 0},
                "impact": {"yes": 0, "no": 0, "total": 0},
            }

    reply_rows = db.rows(
        con.execute(
            """SELECT cr.checkin_id, cr.answer
               FROM checkin_replies cr
               JOIN delivery_checkins dc ON dc.id = cr.checkin_id
               WHERE dc.pool_id=?""",
            (pool_id,),
        ).fetchall()
    )
    for r in reply_rows:
        meta = ci_to_meta.get(r["checkin_id"])
        if not meta:
            continue
        pid, kind = meta
        if kind not in KINDS:
            continue
        bucket = by_prop[pid][kind]
        ans = r["answer"]
        if ans in ("yes", "no"):
            bucket[ans] += 1
            bucket["total"] += 1

    return {
        "pool_id": pool_id,
        "checkin_count": len(ci_rows),
        "proposals": list(by_prop.values()),
    }
