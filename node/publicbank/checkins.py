"""
Post-purchase delivery tracking & follow-up check-ins (`bought`, `used`, `impact`).

Coordinators/treasurers open check-ins on funded proposals; verified shops reply once
per check-in (idempotent upsert by `(checkin_id, node_id)`). `pool_summary` exports
aggregate yes/no counts only (deduplicated per shop using each shop's latest reply per
`(proposal_id, kind)`) — never member IDs, phone numbers, shop names, or raw notes.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from . import core, db, rehearse

KINDS = ("bought", "used", "impact")
STATUSES = ("open", "closed")
ANSWERS = ("yes", "no")
MAX_NOTE_LEN = 500

_DELIVERY_CHECKIN_FUNDED_STATUSES = ("approved", "funded", "paid")
_PAYOUT_FUNDED_STATUSES = ("paid", "receipt_ok", "sent", "funded", "approved")

_BOUND = r"(?:^|[\s,!?.।;:\"'()\[\]-])"
_END_BOUND = r"(?=$|[\s,!?.।;:\"'()\[\]-])"

_PLAIN_NO_1WORD = frozenset({
    "no", "n", "nope", "nah", "never", "nahi", "nahin", "na", "naa", "nako", "nakko",
    "नको", "नक्को", "नाही", "नहीं", "ना", "नही", "न", "❌", "👎",
})
_PLAIN_NO_START_RE = re.compile(
    r"^(?:"
    r"(?:bilkul\s+nahi|ji\s+nahi|बिल्कुल\s+नहीं|जी\s+नहीं|nahi\s+ji|na\s+re)(?=$|[\s,!?.।;:-])"
    r"|(?:nope|nah|nahi|nahin|nako|nakko|नको|नक्को|नाही|नहीं|नही)(?=$|[\s,!?.।;:-])"
    r"|(?:❌|👎)"
    r"|(?:no|na|naa)\s*[,!?.।;:-]"
    r")",
    re.I,
)
_CI_NEG_PHRASE_RE = re.compile(
    _BOUND + r"(?:not\s+yet|not\s+used|not\s+arrived|not\s+delivered|not\s+bought|not\s+received|"
    r"not\s+working|not\s+helpful|not\s+now|"
    r"never\s+used|never\s+bought|never\s+arrived|never\s+delivered|never\s+received|never\s+got|never\s+worked|"
    r"did\s+not\s+buy|didn'?t\s+buy|did\s+not\s+get|didn'?t\s+get|did\s+not\s+arrive|didn'?t\s+arrive|"
    r"did\s+not\s+receive|didn'?t\s+receive|did\s+not\s+use|didn'?t\s+use|"
    r"did\s+not\s+help|didn'?t\s+help|did\s+not\s+work|didn'?t\s+work|"
    r"haven'?t\s+bought|haven'?t\s+used|haven'?t\s+received|haven'?t\s+got|hasn'?t\s+arrived|"
    r"abhi\s+nahi|abhi\s+tak\s+nahi|kabhi\s+nahi|bilkul\s+nahi|ji\s+nahi|बिल्कुल\s+नहीं|जी\s+नहीं|"
    r"nahi\s+ji|na\s+re|still\s+waiting)" + _END_BOUND,
    re.I,
)
_CI_YES_TOK_RE = re.compile(
    _BOUND + r"(?:yes|yeah|yep|ya|sure|ok|okay|ha|haan|han|hoi|हां|हाँ|होय|हो|✅|👍)" + _END_BOUND,
    re.I,
)
_CI_MIXED_NO_RE = re.compile(
    _BOUND + r"(?:no|nope|nah|never|nahi|nahin|naa|nako|nakko|नको|नक्को|नाही|नहीं|ना|नही|❌|👎)" + _END_BOUND,
    re.I,
)
_CI_GOOD_NEWS_RE = re.compile(
    _BOUND + r"(?:not\s+bad|no\s+(?:complaints?|problems?|issues?|worries|doubt|objections?|trouble|regrets?|downsides?|flaws?)|"
    r"nothing\s+but\s+good|can'?t\s+live\s+without|cannot\s+live\s+without|better\s+than\s+nothing)" + _END_BOUND,
    re.I,
)
_CI_HEDGE_RE = re.compile(
    _BOUND + r"(?:maybe|unsure|unclear|confused|idk|not\s+sure|depends|can'?t\s+say|cannot\s+say|"
    r"pata\s+nahi|ho\s+sakta\s+hai|dekhte\s+hain|dekhte\s+hai|sochte\s+hain|sochte\s+hai|"
    r"shayad|shayed|let'?s\s+see|we'?ll\s+see|lekin|magar|par|लेकिन|मगर|पर|"
    r"if|agar|provided|unless|depending|only\s+if)" + _END_BOUND,
    re.I,
)
_CI_DELIVERY_AFFIRM_RE = re.compile(
    _BOUND + r"(?:bought\s+it|already\s+bought|we\s+bought|delivered|arrived|using\s+it|in\s+use)" + _END_BOUND,
    re.I,
)


def parse_checkin_answer(text: str) -> str | None:
    """Classify a whole check-in reply as `'yes'`, `'no'`, or `None` (unclear/mixed — ask again)."""
    clean = " ".join(str(text or "").split())
    if not clean:
        return None
    tok = clean.strip(rehearse._PUNCT_STRIP).lower()
    if tok and not any(ch.isspace() for ch in tok):
        if tok in rehearse._YES_1WORD:
            return "yes"
        if tok in _PLAIN_NO_1WORD:
            return "no"
        if tok in rehearse._UNCLEAR_1WORD:
            return None

    low = clean.lower()
    mm_idiom = rehearse._YES_IDIOMS_RE.match(low)
    if mm_idiom:
        tail = low[mm_idiom.end():]
        if (
            not _CI_HEDGE_RE.search(low)
            and not _CI_MIXED_NO_RE.search(tail)
            and not _CI_NEG_PHRASE_RE.search(tail)
        ):
            return "yes"
        return None

    if _CI_HEDGE_RE.search(low):
        return None

    has_yes = bool(_CI_YES_TOK_RE.search(low))
    has_explicit_no = bool(_PLAIN_NO_START_RE.match(low)) or bool(_CI_NEG_PHRASE_RE.search(low))
    has_mixed_no = has_explicit_no or bool(_CI_MIXED_NO_RE.search(low))

    if has_yes and has_mixed_no:
        return None
    if _CI_GOOD_NEWS_RE.search(low):
        return "yes" if has_yes and not has_mixed_no else None
    if has_explicit_no:
        return "no"
    if has_yes:
        return "yes"
    if not clean.endswith("?") and _CI_DELIVERY_AFFIRM_RE.search(low):
        return "yes"
    return None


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


def next_unanswered_checkin(
    con,
    pool_id: str,
    node_id: str,
    *,
    exclude_ids: set[str] | tuple[str, ...] | list[str] = (),
) -> dict | None:
    """Return the oldest open check-in in `pool_id` that verified shop `node_id` has not answered yet."""
    if core.is_unverified_child(con, node_id):
        return None
    ex = [str(x) for x in exclude_ids if x]
    ex_sql = f" AND dc.id NOT IN ({','.join('?' * len(ex))})" if ex else ""
    return db.row(
        con.execute(
            f"""SELECT dc.*, p.title AS proposal_title
               FROM delivery_checkins dc
               JOIN proposals p ON p.id = dc.proposal_id
               WHERE dc.pool_id=? AND dc.status='open'
                 AND NOT EXISTS (
                     SELECT 1 FROM checkin_replies cr
                     WHERE cr.checkin_id = dc.id AND cr.node_id = ?
                 ){ex_sql}
               ORDER BY dc.created_at ASC, dc.id ASC
               LIMIT 1""",
            (pool_id, node_id, *ex),
        ).fetchone()
    )


def create_checkin(con, pool_id: str, proposal_id: str, kind: str, actor_member_id: str) -> dict:
    """Open a post-purchase check-in (`bought` | `used` | `impact`) for a funded proposal in `pool_id` (idempotent while open)."""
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
        if hasattr(con, "_pg"):
            con.execute("SELECT id FROM proposals WHERE id=? FOR UPDATE", (proposal_id,))
        existing = db.row(
            con.execute(
                "SELECT * FROM delivery_checkins WHERE proposal_id=? AND kind=? AND status='open' LIMIT 1",
                (proposal_id, norm_kind),
            ).fetchone()
        )
        if existing:
            return existing
        con.execute(
            """INSERT INTO delivery_checkins (id, pool_id, proposal_id, kind, status, created_by, created_at)
               VALUES (?, ?, ?, ?, 'open', ?, ?)""",
            (cid, pool_id, proposal_id, norm_kind, actor_member_id, ts),
        )
    return get_checkin(con, cid)


def record_reply(con, checkin_id: str, member_id: str, answer: str, note: str | None = None) -> dict:
    """Record or update a verified active shop's yes/no reply to an open check-in.

    When `note` is `None` (e.g., tapping YES/NO button), any existing non-empty note on
    `(checkin_id, node_id)` is preserved. Pass a string (including `""`) to set/replace it.
    """
    ci = get_checkin(con, checkin_id)
    if ci["status"] != "open":
        raise core.PBError("checkin_closed")
    via = core.require_verified_actor(con, ci["pool_id"], member_id)
    norm_ans = (answer or "").strip().lower()
    if norm_ans not in ANSWERS:
        raise core.PBError("bad_checkin_answer", norm_ans)
    clean_note = "" if note is None else _clean_note(note)
    rid = db.new_id("cr_")
    ts = db.now()
    with db.tx(con):
        q = "SELECT * FROM delivery_checkins WHERE id=? FOR UPDATE" if hasattr(con, "_pg") else "SELECT * FROM delivery_checkins WHERE id=?"
        cur_ci = db.row(con.execute(q, (checkin_id,)).fetchone())
        if not cur_ci:
            raise core.PBError("checkin_not_found")
        if cur_ci["status"] != "open":
            raise core.PBError("checkin_closed")
        if note is None:
            con.execute(
                """INSERT INTO checkin_replies (id, checkin_id, node_id, member_id, answer, note, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(checkin_id, node_id) DO UPDATE SET
                     member_id=excluded.member_id,
                     answer=excluded.answer,
                     updated_at=excluded.updated_at""",
                (rid, checkin_id, via["id"], member_id, norm_ans, clean_note, ts, ts),
            )
        else:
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


def console_checkins(con, pool_id: str) -> list[dict[str, Any]]:
    """Coordinator/treasurer-only view of check-ins with private notes (no shop names, phones, or member IDs)."""
    core.get_node(con, pool_id)
    ci_rows = db.rows(
        con.execute(
            """SELECT dc.id, dc.proposal_id, dc.kind, dc.status, dc.created_at, p.title
               FROM delivery_checkins dc
               JOIN proposals p ON p.id = dc.proposal_id
               WHERE dc.pool_id=?
               ORDER BY CASE WHEN dc.status='open' THEN 0 ELSE 1 END, dc.created_at DESC, dc.id DESC""",
            (pool_id,),
        ).fetchall()
    )
    if not ci_rows:
        return []
    by_id: dict[str, dict[str, Any]] = {}
    for c in ci_rows:
        by_id[c["id"]] = {
            "id": c["id"],
            "proposal_id": c["proposal_id"],
            "title": c["title"],
            "kind": c["kind"],
            "status": c["status"],
            "created_at": c["created_at"],
            "yes": 0,
            "no": 0,
            "total": 0,
            "notes": [],
        }
    reply_rows = db.rows(
        con.execute(
            """SELECT cr.checkin_id, cr.answer, cr.note
               FROM checkin_replies cr
               JOIN delivery_checkins dc ON dc.id = cr.checkin_id
               WHERE dc.pool_id=?
               ORDER BY cr.updated_at DESC, cr.created_at DESC, cr.id DESC""",
            (pool_id,),
        ).fetchall()
    )
    for r in reply_rows:
        item = by_id.get(r["checkin_id"])
        if not item:
            continue
        ans = r["answer"]
        if ans in ("yes", "no"):
            item[ans] += 1
            item["total"] += 1
        note_txt = (r.get("note") or "").strip()
        if note_txt:
            item["notes"].append({"answer": ans, "note": note_txt})
    return list(by_id.values())


def pool_summary(con, pool_id: str) -> dict[str, Any]:
    """Aggregate per-proposal bought/used/impact yes/no counts per distinct shop (zero PII, zero raw notes)."""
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
    for c in ci_rows:
        pid = c["proposal_id"]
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
            """SELECT cr.node_id, cr.answer, dc.proposal_id, dc.kind
               FROM checkin_replies cr
               JOIN delivery_checkins dc ON dc.id = cr.checkin_id
               WHERE dc.pool_id=?
               ORDER BY cr.updated_at ASC, cr.created_at ASC, dc.created_at ASC,
                        CASE WHEN dc.status='open' THEN 1 ELSE 0 END ASC, cr.id ASC""",
            (pool_id,),
        ).fetchall()
    )
    latest_by_shop: dict[tuple[str, str, str], str] = {}
    for r in reply_rows:
        pid, kind, nid, ans = r["proposal_id"], r["kind"], r["node_id"], r["answer"]
        if pid in by_prop and kind in KINDS and ans in ANSWERS:
            latest_by_shop[(pid, kind, nid)] = ans

    for (pid, kind, _nid), ans in latest_by_shop.items():
        bucket = by_prop[pid][kind]
        bucket[ans] += 1
        bucket["total"] += 1

    return {
        "pool_id": pool_id,
        "checkin_count": len(ci_rows),
        "proposals": list(by_prop.values()),
    }
