"""
The Commons asking, and the businesses answering.

Three kinds of question, all answered one to one (typed or as a voice note) and all kept the same way:

  intake    the first interview: a short fixed script (`SCRIPT`), asked of each business once
  group     one question put to every business at the same time (`ask`), e.g. "which of these two would you use?"
  proposal  a pressure test of one proposal (`pressure_test`): what would make it fail for you, and what would fix it

One answer per business per question; a later answer from the same business replaces the earlier one.

Who sees an answer (`digest`):

  named   a member of a business the treasurer has verified, or the pool's own treasurer or coordinator: every
          answer under the BUSINESS's name. Never the person's name, never a phone number.
  public  anyone: the same questions, with answers from verified businesses only, no business attached, in an order
          that says nothing about who spoke or when, with business names, people's names, phone numbers, emails and
          links cut out of the words (`redact`). A question with fewer than PUBLIC_MIN answers shows a count and no
          words, because with one or two answers "no name" hides nobody.

Redaction is by pattern, so it cannot catch everything a person might say about themselves ("my café by the church
in Assagao"). The privacy page says so, and the treasurer can withdraw any answer (`withdraw`).

Transports (whatsapp.py) do the talking; everything here takes a connection and ids, as core does.
"""
from __future__ import annotations

import hashlib
import os
import re

from . import core
from .db import new_id, now, row, rows, tx

PUBLIC_MIN = int(os.environ.get("PB_INTAKE_PUBLIC_MIN", "3"))
MAX_TEXT = 2000

# The first interview. Each question is concrete, about the business's own month, and answerable in a thirty-second
# voice note. Keys are stable: an answer is filed under its key, so a reworded question keeps its answers.
SCRIPT: list[tuple[str, str]] = [
    ("shared_cost", "What do you pay for every month that the businesses around you also pay for? Name the one that hurts most."),
    ("lost_sales", "Think of the last month. What cost you customers or sales that a bit of money could have fixed?"),
    ("one_thing", "If the Commons bought ONE thing that several businesses could share, what should it be?"),
    ("can_offer", "What could your business offer the others: a space, a skill, equipment, a contact?"),
    ("deal_breaker", "What would make you say no to a proposal, even a good one?"),
]
PRESSURE = 'About the proposal "{title}": what would make it fail, or not work for your business? And what would fix that?'
INTRO = ("A few short questions from the Commons, to find what is worth spending the fund on. Answer by typing or with a "
         "voice note, in any language. A voice note is turned into text by software and the recording is not kept. "
         "Verified Commons businesses see answers under the business's name; the public sees them with no names. "
         "Reply SKIP to pass a question, CANCEL to stop.")


# ----------------------------------------------------------------------------
# questions
# ----------------------------------------------------------------------------
def ensure_script(con, pool_id: str) -> list[dict]:
    """The interview's questions for this pool, made on first use. A changed wording updates the text in place."""
    have = {q["key"]: q for q in rows(con.execute("SELECT * FROM intake_questions WHERE pool_id=? AND kind='intake'", (pool_id,)).fetchall())}
    with tx(con):
        for i, (key, text) in enumerate(SCRIPT):
            if key not in have:
                con.execute("INSERT INTO intake_questions (id,pool_id,kind,key,text,position,created_at) VALUES (?,?,?,?,?,?,?)",
                            (new_id("iq_"), pool_id, "intake", key, text, i, now()))
            elif have[key]["text"] != text or have[key]["position"] != i:
                con.execute("UPDATE intake_questions SET text=?, position=? WHERE id=?", (text, i, have[key]["id"]))
    return questions(con, pool_id, kind="intake")


def questions(con, pool_id: str, kind: str | None = None, status: str | None = "open") -> list[dict]:
    q, args = "SELECT * FROM intake_questions WHERE pool_id=?", [pool_id]
    if kind:
        q += " AND kind=?"; args.append(kind)
    if status:
        q += " AND status=?"; args.append(status)
    return rows(con.execute(q + " ORDER BY CASE kind WHEN 'intake' THEN 0 ELSE 1 END, position, created_at, id", args).fetchall())


def get_question(con, qid: str) -> dict:
    q = row(con.execute("SELECT * FROM intake_questions WHERE id=?", (qid,)).fetchone())
    if not q:
        raise core.PBError("question_not_found")
    return q


def _may_ask(con, pool_id: str, member_id: str) -> None:
    if not core.is_role(con, pool_id, member_id, ("treasurer", "coordinator")):
        raise core.PBError("not_coordinator")


def ask(con, pool_id: str, text: str, by_member_id: str) -> dict:
    """One question for every business in the pool. Only the pool's treasurer or coordinator asks."""
    _may_ask(con, pool_id, by_member_id)
    text = " ".join(str(text).split())[:600]
    if len(text) < 8:
        raise core.PBError("question_too_short")
    qid = new_id("iq_")
    with tx(con):
        con.execute("INSERT INTO intake_questions (id,pool_id,kind,key,text,asked_by,created_at) VALUES (?,?,?,?,?,?,?)",
                    (qid, pool_id, "group", qid, text, by_member_id, now()))
    return get_question(con, qid)


def pressure_test(con, pool_id: str, proposal_id: str, by_member_id: str) -> dict:
    """Put one proposal of the pool's round in front of every business. Asked once per proposal: a second call
    answers the question already open."""
    _may_ask(con, pool_id, by_member_id)
    p = core.get_proposal(con, proposal_id)
    if core.get_round(con, p["round_id"])["node_id"] != pool_id:
        raise core.PBError("proposal_not_found")
    q = row(con.execute("SELECT * FROM intake_questions WHERE pool_id=? AND kind='proposal' AND proposal_id=? AND status='open'", (pool_id, proposal_id)).fetchone())
    if q:
        return q
    qid = new_id("iq_")
    with tx(con):
        con.execute("INSERT INTO intake_questions (id,pool_id,kind,key,text,proposal_id,asked_by,created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (qid, pool_id, "proposal", qid, PRESSURE.format(title=p["title"]), proposal_id, by_member_id, now()))
    return get_question(con, qid)


def close(con, qid: str, by_member_id: str) -> None:
    q = get_question(con, qid)
    _may_ask(con, q["pool_id"], by_member_id)
    with tx(con):
        con.execute("UPDATE intake_questions SET status='closed' WHERE id=?", (qid,))


# ----------------------------------------------------------------------------
# answers
# ----------------------------------------------------------------------------
def business_of(con, member_id: str, pool_id: str | None = None) -> tuple[dict, dict] | None:
    """(business, pool) for a member: the child node they are active in, the one they coordinate first."""
    q = """SELECT n.* FROM nodes n JOIN memberships ms ON ms.node_id=n.id
           WHERE ms.member_id=? AND ms.status='active' AND n.parent_id IS NOT NULL"""
    args: list = [member_id]
    if pool_id:
        q += " AND n.parent_id=?"; args.append(pool_id)
    n = row(con.execute(q + " ORDER BY CASE ms.role WHEN 'coordinator' THEN 0 ELSE 1 END, n.id LIMIT 1", args).fetchone())
    return (n, core.get_node(con, n["parent_id"])) if n else None


def record(con, qid: str, node_id: str, member_id: str, text: str, via: str = "text") -> dict:
    """A business's answer to one question. The member must be active in that business, and the business in the
    question's pool."""
    q = get_question(con, qid)
    if q["status"] != "open":
        raise core.PBError("question_closed")
    core.require_active(con, node_id, member_id)
    if core.get_node(con, node_id).get("parent_id") != q["pool_id"]:
        raise core.PBError("not_a_member")
    text = " ".join(str(text).split())[:MAX_TEXT]
    if not text:
        raise core.PBError("empty_answer")
    aid = new_id("ia_")
    with tx(con):
        con.execute("DELETE FROM intake_answers WHERE question_id=? AND node_id=?", (qid, node_id))
        con.execute("INSERT INTO intake_answers (id,question_id,node_id,member_id,text,via,created_at) VALUES (?,?,?,?,?,?,?)",
                    (aid, qid, node_id, member_id, text, "voice" if via == "voice" else "text", now()))
    return row(con.execute("SELECT * FROM intake_answers WHERE id=?", (aid,)).fetchone())


def withdraw(con, answer_id: str, by_member_id: str) -> None:
    """Take an answer out of every view: the business itself, or the pool's treasurer when asked to."""
    a = row(con.execute("SELECT a.*, q.pool_id FROM intake_answers a JOIN intake_questions q ON q.id=a.question_id WHERE a.id=?", (answer_id,)).fetchone())
    if not a:
        raise core.PBError("answer_not_found")
    own = row(con.execute("SELECT 1 FROM memberships WHERE node_id=? AND member_id=? AND status='active'", (a["node_id"], by_member_id)).fetchone())
    if not own and not core.is_role(con, a["pool_id"], by_member_id, ("treasurer",)):
        raise core.PBError("not_yours")
    with tx(con):
        con.execute("DELETE FROM intake_answers WHERE id=?", (answer_id,))


def pending(con, pool_id: str, node_id: str, skip: tuple[str, ...] | list[str] = ()) -> list[dict]:
    """Open questions this business has not answered, the interview first and in its order."""
    done = {r["question_id"] for r in rows(con.execute("SELECT question_id FROM intake_answers WHERE node_id=?", (node_id,)).fetchall())}
    return [q for q in questions(con, pool_id) if q["id"] not in done and q["id"] not in skip]


def answers_of(con, node_id: str) -> list[dict]:
    """A business's own answers, with the question each one answers."""
    return rows(con.execute("""SELECT a.id, a.text, a.via, a.created_at, q.id AS question_id, q.kind, q.text AS question
                               FROM intake_answers a JOIN intake_questions q ON q.id=a.question_id
                               WHERE a.node_id=? ORDER BY a.created_at""", (node_id,)).fetchall())


# ----------------------------------------------------------------------------
# who sees what
# ----------------------------------------------------------------------------
def is_verified(con, node_id: str) -> bool:
    """A business the treasurer has verified. One seeded by hand has no application and counts as known."""
    a = core.application_of_node(con, node_id)
    return a is None or a["status"] == "verified"


def can_see_names(con, pool_id: str, member_id: str) -> bool:
    if core.is_role(con, pool_id, member_id, ("treasurer", "coordinator")):
        return True
    b = business_of(con, member_id, pool_id)
    return bool(b and is_verified(con, b[0]["id"]))


_PHONE = re.compile(r"\+?\d[\d\s().\-]{6,}\d")
_ADDRESS = re.compile(r"\S+@\S+|\b(?:https?://|www\.)\S+", re.I)


def _names(con, pool_id: str) -> list[str]:
    """Everything in the pool that names a business or a person, longest first so a full name goes before its parts."""
    out: set[str] = set()
    for k in core.children(con, pool_id):
        out.add(k["name"])
    for m in core.tree_members(con, pool_id):
        if m.get("display"):
            out.add(m["display"])
    for a in core.applications_of(con, pool_id):
        out.update(x for x in (a.get("business"), a.get("applicant")) if x)
    words: set[str] = set()
    for n in out:
        n = " ".join(str(n).split())
        if len(n) >= 3:
            words.add(n)
    return sorted(words, key=len, reverse=True)


def redact(text: str, names: list[str]) -> str:
    """The words with names, numbers, addresses and links cut out. By pattern: see the module note on its limits."""
    out = _ADDRESS.sub("[removed]", text)
    out = _PHONE.sub("[number removed]", out)
    for n in names:
        out = re.sub(r"(?<!\w)" + re.escape(n) + r"(?!\w)", "[name removed]", out, flags=re.I)
    return out


def digest(con, pool_id: str, named: bool = False) -> list[dict]:
    """Every question of the pool with its answers, in the form the audience may see (the module note has the rules)."""
    names = [] if named else _names(con, pool_id)
    biz = {k["id"]: k for k in core.children(con, pool_id)}
    verified = {k for k in biz if is_verified(con, k)}
    out = []
    for q in questions(con, pool_id, status=None):
        ans = [a for a in rows(con.execute("SELECT * FROM intake_answers WHERE question_id=? ORDER BY created_at, id", (q["id"],)).fetchall()) if a["node_id"] in biz]
        item = {"id": q["id"], "kind": q["kind"], "text": q["text"], "open": q["status"] == "open"}
        if q["kind"] == "proposal" and q.get("proposal_id"):
            try:
                item["proposal"] = core.get_proposal(con, q["proposal_id"])["title"]
            except core.PBError:
                pass
        if named:
            item["count"] = len(ans)
            item["answers"] = [{"id": a["id"], "business": biz[a["node_id"]]["name"], "verified": a["node_id"] in verified, "text": a["text"], "via": a["via"]} for a in ans]
        else:
            ans = [a for a in ans if a["node_id"] in verified]
            item["count"] = len(ans)
            item["held"] = 0 < len(ans) < PUBLIC_MIN     # too few to show without pointing at someone
            shown = [] if item["held"] else sorted(ans, key=lambda a: hashlib.sha256((q["id"] + a["id"]).encode()).hexdigest())
            item["answers"] = [{"text": redact(a["text"], names)} for a in shown]
        out.append(item)
    return out
