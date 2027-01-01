"""The first message: one approved line to every business in a pool, asking it to start the conversation.

A business that has not written to the number in the last 24 hours can only be reached with a template WhatsApp has
approved. The one this service has is the notice template (`PB_WA_TEMPLATE`, one variable), so the first message is ONE
LINE inside it. The line is `FIRST_MESSAGE` below and nowhere else: what the person who runs the Commons reads in the
preview is exactly what goes out.

Rules this module keeps:
  - Nothing goes out from a preview. A send needs the code the preview gave, and the code changes if the wording or
    the list of businesses changes in between.
  - A business is claimed in `invite_log` BEFORE its message is handed to the provider, so two sends at once, or the
    same command twice, cannot message a business twice.
  - `sent` means the provider accepted the message, not that a phone showed it. A refusal (4xx, no template) is
    `failed` and may be sent again. Anything unclear (a timeout, a 5xx) is `unknown` and is NOT sent again by itself:
    a person looks at the provider's log and says which it was (`resolve`).
  - A business that said STOP, has no number, or has already had its conversation is left out, and the preview says so.
"""
from __future__ import annotations

import hashlib

import httpx

from . import core, interview
from .db import now, row, rows, tx

CAMPAIGN = "first-message"

# The one line. {business} is the business's name as registered. Plain words, short sentences (see HOW WE SPEAK TO
# BUSINESSES in CLAUDE.md). No line breaks: it travels as a template variable.
FIRST_MESSAGE = ("Hello from the Goa Business Commons. We are ready to hear what {business} needs from the ₹5,00,000 fund. "
                 "It is a short chat here on WhatsApp. It takes about 5 minutes. Reply TALK to start. "
                 "You can type or send a voice note, in any language.")

# What the approved notice template puts around the line. Only used to SHOW the whole message in the preview; the
# provider holds the real template. Keep it in step with the template registered as PB_WA_TEMPLATE.
WRAP = "An update for your business: {line} Reply STOP if you no longer want these messages."

SCOPES = ("all", "verified", "only")

# Later notices, sent the same way (WhatsApp NOTICE <kind>): one fixed line each, inside the same approved template. Nothing
# else tells a business that the vote has opened, that the result waits for its yes, or that there is a question about
# something the fund bought: outside its 24 hours a business hears nothing unless one of these is sent.
NOTICES = {
    "vote": "The vote is open at the {pool}. {business} can now choose the ideas it would use. Reply VOTE to start. It takes about 2 minutes.",
    "result": "The votes are counted at the {pool}. Please look at the result and tell us if {business} agrees. Reply APPROVE to see it.",
    "checkin": "The {pool} has 1 short question for {business} about something the fund paid for. Reply CHECKIN to answer.",
}


def one_line(s: str) -> str:
    """A template variable may not hold a line break, a tab or a run of spaces."""
    return " ".join(str(s).split())[:1000]


def line_for(business: str, text: str = FIRST_MESSAGE, pool: str = "") -> str:
    return one_line(text.replace("{business}", one_line(business)[:80]).replace("{pool}", one_line(pool)[:80]))


def plan(con, pool_id: str, scope: str = "all", names: list[str] | None = None, campaign: str = CAMPAIGN,
         text: str = FIRST_MESSAGE, leave_out=None) -> dict:
    """Who would get the message and who would not, with the reason. Reads only. `leave_out(node)` gives the reason a
    business has nothing to do for this notice (it has voted already, say), or None; without it, the first message's
    own rule applies: a business that has had its conversation is left out."""
    pool_name = core.get_node(con, pool_id)["name"]
    kids = sorted(core.children(con, pool_id), key=lambda k: k["name"].lower())
    wanted = [n.strip().lower() for n in (names or []) if n.strip()]
    unmatched = [w for w in wanted if not any(w in k["name"].lower() for k in kids)]
    log = {r["node_id"]: r for r in rows(con.execute("SELECT * FROM invite_log WHERE campaign=?", (campaign,)).fetchall())}
    to, skipped = [], []
    for k in kids:
        if scope == "only" and not any(w in k["name"].lower() for w in wanted):
            continue
        app = core.application_of_node(con, k["id"])
        verified = bool(app is None or app["status"] == "verified")
        if scope == "verified" and not verified:
            skipped.append({"node_id": k["id"], "name": k["name"], "why": "not verified"}); continue
        coords = rows(con.execute(
            """SELECT m.* FROM members m JOIN memberships ms ON ms.member_id=m.id
               WHERE ms.node_id=? AND ms.role='coordinator' AND ms.status='active' ORDER BY ms.joined_at, m.id""", (k["id"],)).fetchall())
        phone = next((c["wa_phone"] for c in coords if c.get("wa_phone")), None) or (core.normalize_phone(app["phone"]) if app and app.get("phone") else "")
        if not phone:
            skipped.append({"node_id": k["id"], "name": k["name"], "why": "no WhatsApp number"}); continue
        if con.execute("SELECT 1 FROM members WHERE wa_phone=? AND wa_opt_in_at IS NULL AND wa_last_in_at IS NOT NULL", (phone,)).fetchone():
            skipped.append({"node_id": k["id"], "name": k["name"], "why": "said STOP"}); continue
        why = leave_out(k) if leave_out else ("already had the conversation" if interview.done(con, k["id"]) else None)
        if why:
            skipped.append({"node_id": k["id"], "name": k["name"], "why": why}); continue
        st = (log.get(k["id"]) or {}).get("status")
        if st in ("sent", "sending", "unknown"):
            skipped.append({"node_id": k["id"], "name": k["name"], "why": {"sent": "already sent", "sending": "being sent now", "unknown": "sent, not confirmed"}[st]}); continue
        to.append({"node_id": k["id"], "name": k["name"], "phone": phone, "verified": verified, "line": line_for(k["name"], text, pool_name)})
    raw = "\n".join([text, WRAP, campaign] + [f"{t['node_id']}|{t['phone']}|{t['line']}" for t in sorted(to, key=lambda t: t["node_id"])])
    return {"to": to, "skipped": skipped, "unmatched": unmatched, "code": hashlib.sha256(raw.encode()).hexdigest()[:6].upper()}


def _claim(con, campaign: str, node_id: str, phone: str, by: str) -> bool:
    """Take this business for sending. True only for a business never tried, or one whose last try was refused."""
    with tx(con):
        c = con.execute("INSERT OR IGNORE INTO invite_log (campaign,node_id,phone,status,detail,by_member,at) VALUES (?,?,?,'sending',NULL,?,?)",
                        (campaign, node_id, phone, by, now()))
        if c.rowcount == 1:
            return True
        c = con.execute("UPDATE invite_log SET status='sending', phone=?, detail=NULL, by_member=?, at=? WHERE campaign=? AND node_id=? AND status='failed'",
                        (phone, by, now(), campaign, node_id))
        return c.rowcount == 1


def _mark(con, campaign: str, node_id: str, status: str, detail: str | None = None) -> None:
    with tx(con):
        con.execute("UPDATE invite_log SET status=?, detail=?, at=? WHERE campaign=? AND node_id=?", (status, detail, now(), campaign, node_id))


def send(con, pool_id: str, by_member: str, code: str, scope: str, names: list[str] | None, deliver, campaign: str = CAMPAIGN,
         text: str = FIRST_MESSAGE, leave_out=None) -> dict:
    """Send to everyone in the plan, if `code` is the code of the plan as it stands now. `deliver(phone, line)` hands
    one message to the provider and raises when it could not."""
    if not core.is_role(con, pool_id, by_member, ("coordinator", "treasurer")):
        raise core.PBError("not_coordinator")
    p = plan(con, pool_id, scope, names, campaign, text, leave_out)
    if not code or code.strip().upper() != p["code"]:
        raise core.PBError("invite_changed")
    out = {"sent": [], "failed": [], "unknown": [], "skipped": []}
    for t in p["to"]:
        if not _claim(con, campaign, t["node_id"], t["phone"], by_member):
            out["skipped"].append(t["name"]); continue
        try:
            deliver(t["phone"], t["line"])
        except httpx.HTTPStatusError as e:
            sc = e.response.status_code if e.response is not None else 0
            if 400 <= sc < 500:      # the provider said no: nothing went
                _mark(con, campaign, t["node_id"], "failed", f"refused {sc}"); out["failed"].append(t["name"])
            else:
                _mark(con, campaign, t["node_id"], "unknown", f"http {sc}"); out["unknown"].append(t["name"])
        except LookupError:          # no template set for the provider: nothing went
            _mark(con, campaign, t["node_id"], "failed", "no template"); out["failed"].append(t["name"])
        except Exception as e:       # a timeout, a dropped line: it may have gone
            _mark(con, campaign, t["node_id"], "unknown", type(e).__name__); out["unknown"].append(t["name"])
        else:
            _mark(con, campaign, t["node_id"], "sent"); out["sent"].append(t["name"])
    return out


def resolve(con, pool_id: str, by_member: str, name: str, outcome: str, campaign: str = CAMPAIGN) -> dict:
    """A person has looked at the provider's log for a business whose send was unclear: `sent` closes it, `retry`
    lets the next send try again."""
    if not core.is_role(con, pool_id, by_member, ("coordinator", "treasurer")):
        raise core.PBError("not_coordinator")
    if outcome not in ("sent", "retry"):
        raise core.PBError("bad_outcome")
    want = name.strip().lower()
    hits = [r for r in status(con, pool_id, campaign)["rows"] if r["status"] in ("unknown", "sending") and want and want in r["name"].lower()]
    if len(hits) != 1:
        raise core.PBError("invite_not_found")
    if hits[0]["status"] == "sending" and now() - int(hits[0]["at"] or 0) < 120:
        raise core.PBError("send_in_flight")
    _mark(con, campaign, hits[0]["node_id"], "sent" if outcome == "sent" else "failed", f"resolved {outcome}")
    return hits[0]


def status(con, pool_id: str, campaign: str = CAMPAIGN) -> dict:
    """Where the first message stands for every business in the pool: its send, whether the business has written
    since, and whether it has had its conversation. Names of businesses only."""
    out = []
    for k in sorted(core.children(con, pool_id), key=lambda k: k["name"].lower()):
        r = row(con.execute("SELECT * FROM invite_log WHERE campaign=? AND node_id=?", (campaign, k["id"])).fetchone())
        replied = bool(r and r["status"] == "sent" and con.execute(
            "SELECT 1 FROM members WHERE wa_phone=? AND wa_last_in_at IS NOT NULL AND wa_last_in_at>=?", (r["phone"], r["at"])).fetchone())
        iv = interview.of_node(con, k["id"])
        out.append({"node_id": k["id"], "name": k["name"], "status": r["status"] if r else "not sent", "detail": r["detail"] if r else None,
                    "at": r["at"] if r else None, "replied": replied, "talk": (iv or {}).get("status")})
    return {"rows": out}


def waiting(con, node_id: str, campaign: str = CAMPAIGN) -> bool:
    """Was this business sent the first message, with its conversation still to have?"""
    r = con.execute("SELECT 1 FROM invite_log WHERE campaign=? AND node_id=? AND status IN ('sent','unknown')", (campaign, node_id)).fetchone()
    return bool(r) and not interview.done(con, node_id)
