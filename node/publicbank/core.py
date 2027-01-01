"""
Core operations of a Public Bank node: membership, proposals, ballots, plans,
ratification, payouts, levy, and the five-object export.

Everything here is transport-agnostic. The web pages, the Telegram bot and the
MCP server all call these functions with a `member_id` they have already
verified. No function here trusts a caller-supplied identity.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from dataclasses import dataclass
from typing import Any

import numpy as np

from . import cns_allocate as alloc
from .db import j, new_id, now, row, rows, tx

TOKEN_TTL_JOIN = 7 * 24 * 3600
TOKEN_TTL_ACTION = 3 * 24 * 3600


class PBError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code, self.detail = code, detail


# ----------------------------------------------------------------------------
# nodes and rounds
# ----------------------------------------------------------------------------
MAX_PROPOSALS = 16   # cns_allocate's exact solvers stop here; the round must shortlist before the ballot


def create_node(con, node_id: str, name: str, kind: str = "group", parent_id: str | None = None,
                levy_pct: int = 0, ratify_pct: int = 60, pool_vote: str = "members", match_pct: int = 0, cosign_min: int = 0,
                pool_ratify: str = "every") -> dict:
    if pool_vote not in ("members", "nodes"):
        raise PBError("bad_pool_vote")
    if pool_ratify not in ("every", "majority"):
        raise PBError("bad_pool_ratify")
    with tx(con):
        con.execute("INSERT INTO nodes (id,name,kind,parent_id,levy_pct,ratify_pct,pool_vote,match_pct,cosign_min,pool_ratify,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (node_id, name, kind, parent_id, levy_pct, ratify_pct, pool_vote, match_pct, cosign_min, pool_ratify, now()))
    return get_node(con, node_id)


def children(con, node_id: str) -> list[dict]:
    return rows(con.execute("SELECT * FROM nodes WHERE parent_id=? ORDER BY id", (node_id,)).fetchall())


def affected_children(con, node_id: str) -> list[dict]:
    """The children that count in a pool's votes: those that accepted the charter (or all, while none has: a pool
    seeded by hand), minus any that registered on the form and have not been verified by the treasurer yet."""
    kids = children(con, node_id)
    signed = [k for k in kids if k.get("charter_at")] or kids
    unverified = {a["node_id"] for a in rows(con.execute("SELECT node_id, status FROM applications WHERE pool_id=?", (node_id,)).fetchall()) if a["status"] != "verified"}
    return [k for k in signed if k["id"] not in unverified]


def get_node(con, node_id: str) -> dict:
    r = row(con.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone())
    if not r:
        raise PBError("node_not_found")
    return r


def open_round(con, node_id: str, budget_paise: int, proposals_close_at: int | None = None,
               ballots_close_at: int | None = None, closes_at: int | None = None) -> dict:
    node = get_node(con, node_id)
    rid = new_id("r_")
    with tx(con):
        con.execute("""INSERT INTO rounds (id,node_id,budget_paise,status,opens_at,proposals_close_at,ballots_close_at,closes_at,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (rid, node_id, budget_paise, "proposals", now(), proposals_close_at, ballots_close_at, closes_at, now()))
        # levy: a fixed fraction of the pot is contributed upward at open (escrowed for the parent round)
        if node["parent_id"] and node["levy_pct"]:
            levy = budget_paise * node["levy_pct"] // 100
            parent_rnd = current_round(con, node["parent_id"])
            con.execute("INSERT INTO contributions (id,from_node_id,to_node_id,round_id,to_round_id,amount_paise,created_at) VALUES (?,?,?,?,?,?,?)",
                        (new_id("c_"), node_id, node["parent_id"], rid, parent_rnd["id"] if parent_rnd else None, levy, now()))
    return get_round(con, rid)


def contribute(con, from_node_id: str, amount_paise: int, member_id: str | None = None, to_round_id: str | None = None) -> dict:
    """A child puts money into its parent's current round (a business's co-contribution, say). `member_id`,
    when given, must be the child's coordinator. The money itself moves outside the system; this records it."""
    node = get_node(con, from_node_id)
    if not node["parent_id"]:
        raise PBError("no_parent")
    if member_id is not None and not is_role(con, from_node_id, member_id, ("coordinator", "treasurer")):
        raise PBError("not_coordinator")
    if amount_paise <= 0:
        raise PBError("bad_amounts")
    if to_round_id is None:
        rnd = current_round(con, node["parent_id"])
        if not rnd or rnd["status"] in ("ratified", "failed", "paid", "closed"):
            raise PBError("no_open_round")
        to_round_id = rnd["id"]
    cid = new_id("c_")
    with tx(con):
        con.execute("INSERT INTO contributions (id,from_node_id,to_node_id,round_id,to_round_id,amount_paise,created_at) VALUES (?,?,?,?,?,?,?)",
                    (cid, from_node_id, node["parent_id"], None, to_round_id, amount_paise, now()))
    return row(con.execute("SELECT * FROM contributions WHERE id=?", (cid,)).fetchone())


def contributions_in(con, round_id: str) -> int:
    return int(con.execute("SELECT COALESCE(SUM(amount_paise),0) FROM contributions WHERE to_round_id=?", (round_id,)).fetchone()[0])


def get_round(con, round_id: str) -> dict:
    r = row(con.execute("SELECT * FROM rounds WHERE id=?", (round_id,)).fetchone())
    if not r:
        raise PBError("round_not_found")
    return r


def current_round(con, node_id: str) -> dict | None:
    return row(con.execute("SELECT * FROM rounds WHERE node_id=? AND status NOT IN ('closed') ORDER BY created_at DESC LIMIT 1",
                           (node_id,)).fetchone())


def spendable_budget(con, rnd: dict) -> int:
    """What this round can allocate. A plain node: its budget minus the levy it sent up. A pool with no match:
    its budget plus what children contributed. A matching pool (`match_pct` > 0): the children's contributions
    plus the match, where the pool's budget is the ceiling on the match, not money of its own."""
    out = int(con.execute("SELECT COALESCE(SUM(amount_paise),0) FROM contributions WHERE round_id=?", (rnd["id"],)).fetchone()[0])
    inn = contributions_in(con, rnd["id"])
    node = get_node(con, rnd["node_id"])
    if node.get("match_pct"):
        return inn + min(rnd["budget_paise"], inn * node["match_pct"] // 100)
    return rnd["budget_paise"] + inn - out


def set_round_status(con, round_id: str, status: str) -> None:
    with tx(con):
        con.execute("UPDATE rounds SET status=? WHERE id=?", (status, round_id))


# ----------------------------------------------------------------------------
# members and tokens
# ----------------------------------------------------------------------------
def upsert_member(con, *, verified_by: str, telegram_id: int | None = None, edgeos_human_id: str | None = None,
                  village_subject: str | None = None, wa_phone: str | None = None, display: str | None = None) -> dict:
    """Find a member by any linked identity, else create. Links a new identity to an existing member when
    the caller has already established both belong to the same person (e.g. signed in, then tapped the bot)."""
    q, args = [], []
    if telegram_id is not None: q.append("telegram_id=?"); args.append(telegram_id)
    if edgeos_human_id: q.append("edgeos_human_id=?"); args.append(edgeos_human_id)
    if village_subject: q.append("village_subject=?"); args.append(village_subject)
    if wa_phone: q.append("wa_phone=?"); args.append(wa_phone)
    if not q:
        raise PBError("no_identity")
    r = row(con.execute(f"SELECT * FROM members WHERE {' OR '.join(q)}", args).fetchone())
    with tx(con):
        if r:
            con.execute("""UPDATE members SET telegram_id=COALESCE(?,telegram_id), edgeos_human_id=COALESCE(?,edgeos_human_id),
                           village_subject=COALESCE(?,village_subject), wa_phone=COALESCE(?,wa_phone), display=COALESCE(?,display) WHERE id=?""",
                        (telegram_id, edgeos_human_id, village_subject, wa_phone, display, r["id"]))
            mid = r["id"]
        else:
            mid = new_id("m_")
            con.execute("INSERT INTO members (id,display,telegram_id,edgeos_human_id,village_subject,wa_phone,verified_by,created_at) VALUES (?,?,?,?,?,?,?,?)",
                        (mid, display, telegram_id, edgeos_human_id, village_subject, wa_phone, verified_by, now()))
    return row(con.execute("SELECT * FROM members WHERE id=?", (mid,)).fetchone())


def join_node(con, node_id: str, member_id: str, role: str = "member", auto_active: bool = False) -> dict:
    get_node(con, node_id)
    with tx(con):
        con.execute("""INSERT INTO memberships (node_id,member_id,role,status,joined_at) VALUES (?,?,?,?,?)
                       ON CONFLICT(node_id,member_id) DO UPDATE SET role=excluded.role""",
                    (node_id, member_id, role, "active" if auto_active else "pending", now()))
    return row(con.execute("SELECT * FROM memberships WHERE node_id=? AND member_id=?", (node_id, member_id)).fetchone())


def approve_member(con, node_id: str, member_id: str, by_member_id: str) -> None:
    if not is_role(con, node_id, by_member_id, ("coordinator", "treasurer")):
        raise PBError("not_coordinator")
    with tx(con):
        con.execute("UPDATE memberships SET status='active', approved_by=? WHERE node_id=? AND member_id=?",
                    (by_member_id, node_id, member_id))


def is_role(con, node_id: str, member_id: str, roles: tuple[str, ...]) -> bool:
    r = con.execute("SELECT role,status FROM memberships WHERE node_id=? AND member_id=?", (node_id, member_id)).fetchone()
    return bool(r and r["status"] == "active" and r["role"] in roles)


def require_active(con, node_id: str, member_id: str) -> None:
    r = con.execute("SELECT status FROM memberships WHERE node_id=? AND member_id=?", (node_id, member_id)).fetchone()
    if not r or r["status"] != "active":
        raise PBError("not_a_member")


def node_in_tree(con, node_id: str, member_id: str) -> dict | None:
    """The node through which a member takes part in `node_id`'s rounds: the node itself, if they are an active
    member there, else the child they are active in. None if neither."""
    r = con.execute("SELECT status FROM memberships WHERE node_id=? AND member_id=?", (node_id, member_id)).fetchone()
    if r and r["status"] == "active":
        return get_node(con, node_id)
    k = row(con.execute("SELECT n.* FROM nodes n JOIN memberships ms ON ms.node_id=n.id WHERE n.parent_id=? AND ms.member_id=? AND ms.status='active' ORDER BY n.id LIMIT 1",
                        (node_id, member_id)).fetchone())
    return k


def require_in_tree(con, node_id: str, member_id: str) -> dict:
    k = node_in_tree(con, node_id, member_id)
    if not k:
        raise PBError("not_a_member")
    return k


def is_unverified_child(con, node_id: str) -> bool:
    """True when `node_id` registered via an application that the treasurer has not verified yet."""
    a = row(con.execute("SELECT status FROM applications WHERE node_id=? ORDER BY created_at DESC LIMIT 1", (node_id,)).fetchone())
    return bool(a and a["status"] != "verified")


def require_verified_actor(con, node_id: str, member_id: str) -> dict:
    """Require `member_id` to belong to `node_id`'s tree and, when acting through a registered child
    business, require that business to be verified by the treasurer."""
    via = require_in_tree(con, node_id, member_id)
    if is_unverified_child(con, via["id"]):
        raise PBError("not_verified")
    return via


def tree_members(con, node_id: str) -> list[dict]:
    """Active members of a node and of its children, each person once."""
    seen: dict[str, dict] = {}
    for m in active_members(con, node_id):
        seen[m["id"]] = m
    for k in children(con, node_id):
        for m in active_members(con, k["id"]):
            seen.setdefault(m["id"], m)
    return list(seen.values())


def active_members(con, node_id: str) -> list[dict]:
    return rows(con.execute("SELECT m.* FROM members m JOIN memberships ms ON ms.member_id=m.id WHERE ms.node_id=? AND ms.status='active'",
                            (node_id,)).fetchall())


def eligible_members(con, node_id: str) -> list[dict]:
    """Who counts when a node approves a plan: its active members, not a treasurer who merely holds the pot."""
    return rows(con.execute("SELECT m.* FROM members m JOIN memberships ms ON ms.member_id=m.id WHERE ms.node_id=? AND ms.status='active' AND ms.role!='treasurer'",
                            (node_id,)).fetchall())


def mint_token(con, kind: str, *, node_id: str | None = None, round_id: str | None = None, member_id: str | None = None,
               ttl: int = TOKEN_TTL_ACTION) -> str:
    t = secrets.token_urlsafe(24)
    with tx(con):
        con.execute("INSERT INTO tokens (token,kind,node_id,round_id,member_id,expires_at) VALUES (?,?,?,?,?,?)",
                    (t, kind, node_id, round_id, member_id, now() + ttl))
    return t


def read_token(con, token: str, kind: str, consume: bool = False) -> dict:
    r = row(con.execute("SELECT * FROM tokens WHERE token=? AND kind=?", (token, kind)).fetchone())
    if not r or r["expires_at"] < now() or (consume and r["used_at"]):
        raise PBError("bad_token")
    if consume:
        with tx(con):
            con.execute("UPDATE tokens SET used_at=? WHERE token=?", (now(), token))
    return r


# ----------------------------------------------------------------------------
# proposals and offers
# ----------------------------------------------------------------------------
def add_proposal(con, round_id: str, member_id: str, *, title: str, text: str, ideal_paise: int, min_paise: int = 0,
                 lead_id: str | None = None, source: str = "human", cosign_nodes: list[str] | None = None,
                 payee_upi: str = "", payee_name: str = "") -> dict:
    rnd = get_round(con, round_id)
    if rnd["status"] != "proposals":
        raise PBError("proposals_closed")
    via = require_verified_actor(con, rnd["node_id"], member_id)
    if ideal_paise <= 0 or min_paise < 0 or min_paise > ideal_paise:
        raise PBError("bad_amounts", "ideal must be > 0 and minimum ≤ ideal")
    signs = list(cosign_nodes or [])
    # In a pool round a coordinator's own proposal counts as their node's co-signature.
    if via["id"] != rnd["node_id"] and is_role(con, via["id"], member_id, ("coordinator",)) and via["id"] not in signs:
        signs.append(via["id"])
    pid = new_id("p_")
    with tx(con):
        con.execute("""INSERT INTO proposals (id,round_id,title,text,min_paise,ideal_paise,lead_id,source,cosign_nodes,status,created_by,created_at,payee_upi,payee_name,scheme_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (pid, round_id, title.strip()[:120], text.strip()[:2000], min_paise, ideal_paise, lead_id, source,
                     json.dumps(signs), _proposal_status(con, rnd["node_id"], lead_id, signs), member_id, now(), payee_upi.strip()[:80] or None, payee_name.strip()[:80] or None,
                     _co_funding_json(title, text)))
    return get_proposal(con, pid)


def _co_funding_json(title: str, text: str) -> str | None:
    """A government scheme that could carry part of a proposal, from the catalogue's hand-kept table; None when none fits."""
    try:
        from . import schemes
        s = schemes.co_funding(title, text)
    except Exception:   # no catalogue on disk, or a parse problem: a proposal never fails for this
        return None
    return json.dumps(s, ensure_ascii=False) if s else None


def _proposal_status(con, node_id: str, lead_id: str | None, cosign: list[str]) -> str:
    """Eligible needs a lead, and in a pool with `cosign_min`, that many child nodes behind it."""
    need = get_node(con, node_id).get("cosign_min") or 0
    return "eligible" if lead_id and len(cosign) >= need else "draft"


def cosign_proposal(con, pid: str, node_id: str, member_id: str) -> dict:
    """A child node's coordinator puts their node behind a proposal in the parent's round."""
    p = get_proposal(con, pid)
    rnd = get_round(con, p["round_id"])
    if rnd["status"] != "proposals":
        raise PBError("proposals_closed")
    node = get_node(con, node_id)
    if node["parent_id"] != rnd["node_id"]:
        raise PBError("not_a_child")
    if not is_role(con, node_id, member_id, ("coordinator",)):
        raise PBError("not_coordinator")
    require_verified_actor(con, node_id, member_id)
    signs = j(p["cosign_nodes"], [])
    if node_id not in signs:
        signs.append(node_id)
    with tx(con):
        con.execute("UPDATE proposals SET cosign_nodes=?, status=? WHERE id=? AND status IN ('draft','eligible')",
                    (json.dumps(signs), _proposal_status(con, rnd["node_id"], p["lead_id"], signs), pid))
    return get_proposal(con, pid)


def get_proposal(con, pid: str) -> dict:
    r = row(con.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone())
    if not r:
        raise PBError("proposal_not_found")
    return r


def lead_proposal(con, pid: str, member_id: str) -> dict:
    """A member agrees to lead; this is what makes an agent- or twin-suggested proposal eligible."""
    p = get_proposal(con, pid)
    rnd = get_round(con, p["round_id"])
    if rnd["status"] != "proposals":
        raise PBError("proposals_closed")
    via = require_verified_actor(con, rnd["node_id"], member_id)
    if p["lead_id"]:
        raise PBError("already_led")
    signs = j(p["cosign_nodes"], [])
    if via["id"] != rnd["node_id"] and is_role(con, via["id"], member_id, ("coordinator",)) and via["id"] not in signs:
        signs.append(via["id"])
    with tx(con):
        con.execute("UPDATE proposals SET lead_id=?, cosign_nodes=?, status=? WHERE id=? AND status IN ('draft','eligible') AND lead_id IS NULL",
                    (member_id, json.dumps(signs), _proposal_status(con, rnd["node_id"], member_id, signs), pid))
    return get_proposal(con, pid)


def withdraw_proposal(con, pid: str, member_id: str) -> None:
    p = get_proposal(con, pid)
    if member_id not in (p["created_by"], p["lead_id"]):
        raise PBError("not_yours")
    with tx(con):
        con.execute("UPDATE proposals SET status='withdrawn' WHERE id=?", (pid,))


def eligible_proposals(con, round_id: str) -> list[dict]:
    return rows(con.execute("SELECT * FROM proposals WHERE round_id=? AND status='eligible' ORDER BY created_at", (round_id,)).fetchall())


def freeze_proposals(con, round_id: str, *, ballot_kind: str = "points") -> list[dict]:
    """Close the proposal stage and lock the round's ballot kind ('points' or 'ticks'). Drafts without a lead are left behind."""
    if ballot_kind not in ("points", "ticks"):
        raise PBError("bad_ballot_kind", ballot_kind)
    rnd = get_round(con, round_id)
    if rnd["status"] != "proposals":
        raise PBError("wrong_stage")
    props = eligible_proposals(con, round_id)
    if not props:
        raise PBError("no_proposals")
    if len(props) > MAX_PROPOSALS:
        raise PBError("too_many_proposals", f"{len(props)} eligible; at most {MAX_PROPOSALS} can go to the ballot. Withdraw or merge some first.")
    with tx(con):
        con.execute("UPDATE rounds SET status='ballots', ballot_kind=? WHERE id=?", (ballot_kind, round_id))
    return props


def add_offer(con, node_id: str, member_id: str, *, what: str, quantity: int = 1, unit: str = "items", scope: str = "node") -> dict:
    require_active(con, node_id, member_id)
    oid = new_id("o_")
    with tx(con):
        con.execute("INSERT INTO offers (id,node_id,member_id,what,quantity,unit,scope,created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (oid, node_id, member_id, what.strip()[:200], max(1, int(quantity)), unit.strip()[:32], scope, now()))
    return row(con.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone())


def confirm_offer(con, offer_id: str, member_id: str) -> None:
    with tx(con):
        n = con.execute("UPDATE offers SET status='confirmed' WHERE id=? AND member_id=?", (offer_id, member_id)).rowcount
    if not n:
        raise PBError("not_yours")


# ----------------------------------------------------------------------------
# ballots
# ----------------------------------------------------------------------------
def submit_ballot(con, round_id: str, member_id: str, points: dict[str, int]) -> dict:
    rnd = get_round(con, round_id)
    if rnd["status"] != "ballots":
        raise PBError("ballots_closed")
    if rnd.get("ballot_kind") == "ticks":
        raise PBError("wrong_ballot_kind")
    via = require_verified_actor(con, rnd["node_id"], member_id)
    node = get_node(con, rnd["node_id"])
    one_per_node = via["id"] != rnd["node_id"] and node.get("pool_vote") == "nodes"
    if one_per_node and not is_role(con, via["id"], member_id, ("coordinator",)):
        raise PBError("node_votes_by_coordinator", via["name"])
    valid_ids = {p["id"] for p in eligible_proposals(con, round_id)} | {"_unspent"}
    clean: dict[str, int] = {}
    for k, v in points.items():
        if k not in valid_ids:
            raise PBError("unknown_proposal", k)
        iv = int(v)
        if iv < 0:
            raise PBError("negative_points")
        if iv:
            clean[k] = iv
    if sum(clean.values()) != 100:
        raise PBError("points_must_sum_100", str(sum(clean.values())))
    with tx(con):
        if one_per_node:   # the node's ballot: whichever of its coordinators voted last speaks for it
            con.execute("""DELETE FROM ballots WHERE round_id=? AND member_id<>? AND member_id IN
                           (SELECT member_id FROM memberships WHERE node_id=? AND status='active')""", (round_id, member_id, via["id"]))
        con.execute("""INSERT INTO ballots (round_id,member_id,points,revision,submitted_at) VALUES (?,?,?,1,?)
                       ON CONFLICT(round_id,member_id) DO UPDATE SET points=excluded.points, revision=ballots.revision+1, submitted_at=excluded.submitted_at""",
                    (round_id, member_id, json.dumps(clean, sort_keys=True), now()))
    return row(con.execute("SELECT * FROM ballots WHERE round_id=? AND member_id=?", (round_id, member_id)).fetchone())


def can_ballot(con, rnd: dict, member_id: str) -> bool:
    """Whether this member may cast a ballot in this round (in a `nodes` pool, only a child's coordinator)."""
    via = node_in_tree(con, rnd["node_id"], member_id)
    if not via:
        return False
    if via["id"] != rnd["node_id"] and get_node(con, rnd["node_id"]).get("pool_vote") == "nodes":
        return is_role(con, via["id"], member_id, ("coordinator",)) and via["id"] in {k["id"] for k in affected_children(con, rnd["node_id"])}
    if via["id"] == rnd["node_id"] and get_node(con, rnd["node_id"]).get("pool_vote") == "nodes" and children(con, rnd["node_id"]):
        return False      # one vote per business: whoever runs the pool (its treasurer, its coordinator) holds no ballot of their own
    return True


def voters(con, rnd: dict) -> list[dict]:
    """Who may cast a ballot in this round: the tree's members, or in a `nodes` pool each child's coordinators."""
    node = get_node(con, rnd["node_id"])
    if not children(con, node["id"]):
        return active_members(con, node["id"])
    if node.get("pool_vote") == "nodes":
        ok = {k["id"] for k in affected_children(con, node["id"])}
        return [v for v in rows(con.execute("""SELECT DISTINCT m.*, ms.node_id AS via FROM members m JOIN memberships ms ON ms.member_id=m.id JOIN nodes n ON n.id=ms.node_id
                                   WHERE n.parent_id=? AND ms.role='coordinator' AND ms.status='active'""", (node["id"],)).fetchall()) if v.pop("via") in ok]
    return tree_members(con, node["id"])


def ballots_of(con, round_id: str) -> list[dict]:
    return rows(con.execute("SELECT * FROM ballots WHERE round_id=?", (round_id,)).fetchall())


def ballot_hash(con, round_id: str) -> str:
    """sha256 over the canonical ballot set: sorted (member, points/picks-json) pairs. Lets a third party verify a
    published tally without seeing who voted what: we publish the hash, a node can reveal on request."""
    rnd = row(con.execute("SELECT ballot_kind FROM rounds WHERE id=?", (round_id,)).fetchone())
    ticks = rows(con.execute("SELECT member_id, picks FROM tick_ballots WHERE round_id=?", (round_id,)).fetchall())
    if (rnd and rnd.get("ballot_kind") == "ticks") or ticks:
        items = sorted((t["member_id"], t["picks"]) for t in ticks)
        if rnd and rnd.get("ballot_kind") != "ticks":
            items = sorted((b["member_id"], b["points"]) for b in ballots_of(con, round_id)) + [("tick:" + m, p) for m, p in items]
    else:
        items = sorted((b["member_id"], b["points"]) for b in ballots_of(con, round_id))
    return hashlib.sha256(json.dumps(items, separators=(",", ":")).encode()).hexdigest()


# ----------------------------------------------------------------------------
# plans
# ----------------------------------------------------------------------------
def compute_plans(con, round_id: str, rules: tuple[str, ...] = ("mes", "nash", "utilitarian", "maximin")) -> list[dict]:
    """Turn 100-point ballots into the support matrix the allocator expects and compute one plan per rule."""
    rnd = get_round(con, round_id)
    if rnd["status"] != "ballots":
        raise PBError("wrong_stage")
    props = eligible_proposals(con, round_id)
    ballots = ballots_of(con, round_id)
    if not ballots:
        raise PBError("no_ballots")
    budget = spendable_budget(con, rnd)
    # Allocator works in whole units; use rupees for conditioning, convert back to paise.
    P = [alloc.Proposal(p["id"], p["title"], p["min_paise"] / 100, p["ideal_paise"] / 100) for p in props]
    people = [b["member_id"] for b in ballots]
    S = np.zeros((len(ballots), len(P)))
    idx = {p.id: k for k, p in enumerate(P)}
    for i, b in enumerate(ballots):
        for pid, pts in j(b["points"], {}).items():
            if pid in idx:
                S[i, idx[pid]] = pts
    cap = bool(rnd["cap_at_ideal"])
    # With ideals capped, a pot can never spend more than the sum of ideals. Anything above that is
    # not a failure, it is money that stays in the pot (rollover). Allocate against the spendable part.
    rollover = 0
    if cap:
        max_spend = sum(p["ideal_paise"] for p in props)
        if max_spend < budget:
            rollover, budget = budget - max_spend, max_spend
    out = []
    with tx(con):
        con.execute("DELETE FROM plans WHERE round_id=?", (round_id,))
        for rule in rules:
            plan = alloc.mes(P, people, S, budget / 100, cap) if rule == "mes" else alloc.optimise(rule, P, people, S, budget / 100, cap)
            amounts = {k: int(round(v * 100)) for k, v in plan.amounts.items()}
            receipts = {m: {k: int(round(v * 100)) for k, v in rec.items()} for m, rec in plan.receipts.items()}
            errs = alloc.check_plan(plan.amounts, P, budget / 100, cap)
            if rollover:
                plan.notes.append(f"₹{rollover // 100:,} stays in the pot: proposals' ideals add up to less than the budget.")
            plid = new_id("pl_")
            con.execute("INSERT INTO plans (id,round_id,rule,amounts,receipts,valid,notes,computed_at) VALUES (?,?,?,?,?,?,?,?)",
                        (plid, round_id, rule, json.dumps(amounts), json.dumps(receipts), 0 if errs else 1, json.dumps(plan.notes + errs), now()))
            out.append(plid)
        con.execute("UPDATE rounds SET status='plans' WHERE id=?", (round_id,))
    return rows(con.execute("SELECT * FROM plans WHERE round_id=? ORDER BY computed_at", (round_id,)).fetchall())


def plans_of(con, round_id: str) -> list[dict]:
    return rows(con.execute("SELECT * FROM plans WHERE round_id=?", (round_id,)).fetchall())


def receipt_for(con, round_id: str, member_id: str, plan_id: str | None = None) -> dict[str, int]:
    """Where this member's equal share went, in paise, under the MES plan (or a named plan)."""
    q = "SELECT receipts FROM plans WHERE round_id=? AND " + ("id=?" if plan_id else "rule='mes'")
    r = con.execute(q, (round_id, plan_id) if plan_id else (round_id,)).fetchone()
    return j(r["receipts"], {}).get(member_id, {}) if r else {}


# ----------------------------------------------------------------------------
# ranking (Schulze over members' real rankings) and ratification
# ----------------------------------------------------------------------------
def submit_ranking(con, round_id: str, member_id: str, ranking: list[str]) -> None:
    rnd = get_round(con, round_id)
    if rnd["status"] != "plans":
        raise PBError("ranking_closed")
    require_verified_actor(con, rnd["node_id"], member_id)
    valid = [p["id"] for p in plans_of(con, round_id)]
    if sorted(ranking) != sorted(valid):
        raise PBError("ranking_must_list_every_plan")
    with tx(con):
        con.execute("""INSERT INTO rankings (round_id,member_id,ranking,submitted_at) VALUES (?,?,?,?)
                       ON CONFLICT(round_id,member_id) DO UPDATE SET ranking=excluded.ranking, submitted_at=excluded.submitted_at""",
                    (round_id, member_id, json.dumps(ranking), now()))


def schulze(rankings: list[list[str]], candidates: list[str]) -> list[str]:
    n = len(candidates); ix = {c: i for i, c in enumerate(candidates)}
    d = [[0] * n for _ in range(n)]
    for r in rankings:
        pos = {c: k for k, c in enumerate(r)}
        for a in candidates:
            for b in candidates:
                if a != b and pos.get(a, n) < pos.get(b, n):
                    d[ix[a]][ix[b]] += 1
    p = [[d[i][k] if d[i][k] > d[k][i] else 0 for k in range(n)] for i in range(n)]
    for i in range(n):
        for jj in range(n):
            if i == jj: continue
            for k in range(n):
                if i != k and jj != k:
                    p[jj][k] = max(p[jj][k], min(p[jj][i], p[i][k]))
    wins = [sum(1 for k in range(n) if k != i and p[i][k] >= p[k][i]) for i in range(n)]
    return [c for _, c in sorted(zip(wins, candidates), key=lambda t: (-t[0], t[1]))]


def pick_winner(con, round_id: str) -> dict:
    """Schulze over real rankings; falls back to the MES plan when nobody ranked."""
    plans = plans_of(con, round_id)
    valid = [p for p in plans if p["valid"]]
    if not valid:
        raise PBError("no_valid_plan")
    rk = [j(r["ranking"], []) for r in rows(con.execute("SELECT ranking FROM rankings WHERE round_id=?", (round_id,)).fetchall())]
    if rk:
        order = schulze(rk, [p["id"] for p in valid])
        winner = next(p for p in valid if p["id"] == order[0])
    else:
        winner = next((p for p in valid if p["rule"] == "mes"), valid[0])
    with tx(con):
        con.execute("UPDATE rounds SET status='ratifying', winner_plan_id=? WHERE id=?", (winner["id"], round_id))
    return winner


def submit_ratification(con, round_id: str, member_id: str, plan_id: str, verdict: str) -> None:
    rnd = get_round(con, round_id)
    if rnd["status"] != "ratifying":
        raise PBError("ratification_closed")
    require_verified_actor(con, rnd["node_id"], member_id)
    if verdict not in ("approve", "reject"):
        raise PBError("bad_verdict")
    with tx(con):
        con.execute("""INSERT INTO ratifications (round_id,plan_id,member_id,verdict,submitted_at) VALUES (?,?,?,?,?)
                       ON CONFLICT(round_id,member_id) DO UPDATE SET plan_id=excluded.plan_id, verdict=excluded.verdict, submitted_at=excluded.submitted_at""",
                    (round_id, plan_id, member_id, verdict, now()))


def ratification_tally(con, round_id: str, plan_id: str) -> dict:
    """The approval count against ELIGIBLE members. A plain node: its members at its threshold. A pool: every
    affected child at its own threshold among its own members; the pool passes only if each child does."""
    rnd = get_round(con, round_id)
    node = get_node(con, rnd["node_id"])
    kids = affected_children(con, node["id"])
    votes = {v["member_id"]: v["verdict"] for v in rows(con.execute("SELECT member_id, verdict FROM ratifications WHERE round_id=? AND plan_id=?", (round_id, plan_id)).fetchall())}

    def tally(members: list[dict], pct: int) -> dict:
        ids = [m["id"] for m in members]
        a = sum(1 for i in ids if votes.get(i) == "approve")
        r = sum(1 for i in ids if votes.get(i) == "reject")
        return {"eligible": len(ids), "approvals": a, "rejections": r, "pct": pct, "ok": len(ids) > 0 and a * 100 >= pct * len(ids)}

    if not kids:
        t = tally(eligible_members(con, node["id"]), node["ratify_pct"])
        return {**t, "rule": f"approval_{node['ratify_pct']}", "detail": None}
    detail = {k["id"]: {"name": k["name"], **tally(eligible_members(con, k["id"]), k["ratify_pct"])} for k in kids}
    for d in detail.values():
        d["voted"] = (d["approvals"] + d["rejections"]) > 0
    base = {"eligible": sum(d["eligible"] for d in detail.values()), "approvals": sum(d["approvals"] for d in detail.values()),
            "rejections": sum(d["rejections"] for d in detail.values()), "pct": node["ratify_pct"], "detail": detail}
    if node.get("pool_ratify") == "majority":
        # more than half of the businesses that voted pass their own threshold; silence is neither a yes nor a no
        voted = [d for d in detail.values() if d["voted"]]
        passed = sum(1 for d in voted if d["ok"])
        return {**base, "ok": bool(voted) and passed * 2 > len(voted), "rule": "majority_of_voting_businesses",
                "businesses_voted": len(voted), "businesses_passed": passed, "businesses": len(detail)}
    return {**base, "ok": bool(detail) and all(d["ok"] for d in detail.values()), "rule": "every_child_ratifies"}


def close_ratification(con, round_id: str, plan_id: str, *, expected_verdict: str | None = None) -> dict:
    """Explicit approval by eligible members, never abstention: 60% (the node's `ratify_pct`) of a plain node's
    members; in a pool, every affected child at its own threshold."""
    if expected_verdict is not None and expected_verdict not in ("ratified", "failed"):
        raise PBError("bad_expected_verdict", expected_verdict)
    did = new_id("d_")
    with tx(con):
        rnd_q = "SELECT * FROM rounds WHERE id=? FOR UPDATE" if hasattr(con, "_pg") else "SELECT * FROM rounds WHERE id=?"
        rnd = row(con.execute(rnd_q, (round_id,)).fetchone())
        if not rnd:
            raise PBError("no_round", round_id)
        if rnd["status"] != "ratifying":
            raise PBError("wrong_stage", rnd["status"])
        t = ratification_tally(con, round_id, plan_id)
        ok, approvals, rejections, eligible = t["ok"], t["approvals"], t["rejections"], t["eligible"]
        verdict = "ratified" if ok else "failed"
        if expected_verdict is not None and verdict != expected_verdict:
            raise PBError("verdict_changed", verdict)
        con.execute("""INSERT INTO decisions (id,round_id,plan_id,verdict,rule,approvals,rejections,eligible,ballot_hash,detail,decided_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (did, round_id, plan_id, verdict, t["rule"], approvals, rejections,
                     eligible, ballot_hash(con, round_id), json.dumps(t["detail"]) if t["detail"] else None, now()))
        con.execute("UPDATE rounds SET status=? WHERE id=?", (verdict, round_id))
        if ok:
            plan = row(con.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone())
            for pid, amt in j(plan["amounts"], {}).items():
                if amt <= 0: continue
                p = get_proposal(con, pid)
                vendor = (p.get("payee_upi") or "").strip()
                con.execute("""INSERT INTO payouts (id,round_id,proposal_id,payee_member_id,payee_upi,amount_paise,kind,status,created_at)
                               VALUES (?,?,?,?,?,?,?,?,?)""",
                            (new_id("pay_"), round_id, pid, p["lead_id"], vendor or None, amt, "vendor" if vendor else "reimbursement", "queued", now()))
    return row(con.execute("SELECT * FROM decisions WHERE id=?", (did,)).fetchone())


def advance(con, round_id: str, *, expected_verdict: str | None = None) -> str:
    """The coordinator's one button: move the round to its next stage. Returns the step taken
    (freeze | compute | winner | close) so the caller can announce it."""
    rnd = get_round(con, round_id)
    if rnd["status"] == "proposals":
        freeze_proposals(con, round_id); return "freeze"
    if rnd["status"] == "ballots":
        if rnd.get("ballot_kind") == "ticks":
            from . import tick_ballot
            tick_ballot.tally_equal_shares(con, round_id)
            return "compute"
        compute_plans(con, round_id); return "compute"
    if rnd["status"] == "plans":
        pick_winner(con, round_id); return "winner"
    if rnd["status"] == "ratifying":
        close_ratification(con, round_id, rnd["winner_plan_id"], expected_verdict=expected_verdict); return "close"
    raise PBError("wrong_stage", rnd["status"])


# ----------------------------------------------------------------------------
# needs (what the twin drafts from)
# ----------------------------------------------------------------------------
def add_need(con, node_id: str, member_id: str, text: str) -> dict:
    require_active(con, node_id, member_id)
    text = " ".join(text.split())[:300]
    if len(text) < 3:
        raise PBError("bad_text")
    nid = new_id("n_")
    with tx(con):
        con.execute("INSERT INTO needs (id,node_id,member_id,text,status,created_at) VALUES (?,?,?,?,?,?)", (nid, node_id, member_id, text, "open", now()))
    return row(con.execute("SELECT * FROM needs WHERE id=?", (nid,)).fetchone())


def add_twin_draft(con, round_id: str, *, title: str, text: str, ideal_paise: int, min_paise: int = 0, need_ids: list[str] = ()) -> dict:
    """A draft the twin assembled from recorded needs. Nobody leads it yet and no node has signed it, so it is
    never on a ballot until a member leads it (and, in a pool, enough nodes co-sign). The needs it used are
    marked `drafted`."""
    rnd = get_round(con, round_id)
    if rnd["status"] != "proposals":
        raise PBError("proposals_closed")
    if ideal_paise <= 0 or min_paise < 0 or min_paise > ideal_paise:
        raise PBError("bad_amounts")
    pid = new_id("p_")
    with tx(con):
        con.execute("""INSERT INTO proposals (id,round_id,title,text,min_paise,ideal_paise,lead_id,source,cosign_nodes,status,created_by,created_at,scheme_json)
                       VALUES (?,?,?,?,?,?,NULL,'twin','[]','draft',NULL,?,?)""",
                    (pid, round_id, title.strip()[:120], text.strip()[:2000], min_paise, ideal_paise, now(), _co_funding_json(title, text)))
        for nid in need_ids:
            con.execute("UPDATE needs SET status='drafted' WHERE id=?", (nid,))
    return get_proposal(con, pid)


def attach_need_to_draft(con, pid: str, need_id: str) -> dict:
    """A later business's need joins a draft the twin already wrote: the need is quoted under the draft's text and
    marked drafted. The draft keeps its lead and signatures."""
    p = get_proposal(con, pid)
    n = row(con.execute("SELECT nd.*, no.name AS node_name FROM needs nd JOIN nodes no ON no.id=nd.node_id WHERE nd.id=?", (need_id,)).fetchone())
    if not n or p["source"] != "twin" or p["status"] not in ("draft", "eligible"):
        raise PBError("not_a_draft")
    line = f"- {n['node_name']}: {n['text']}"
    text = p["text"] if line in p["text"] else (p["text"].rstrip() + "\n" + line)[:2000]
    with tx(con):
        con.execute("UPDATE proposals SET text=? WHERE id=?", (text, pid))
        con.execute("UPDATE needs SET status='drafted' WHERE id=?", (need_id,))
    return get_proposal(con, pid)


def needs_of(con, node_id: str, include_children: bool = True, status: str | None = "open") -> list[dict]:
    """Needs recorded in a node and, for a pool, in its children, each with the node's name."""
    ids = [node_id] + ([k["id"] for k in children(con, node_id)] if include_children else [])
    q = f"SELECT nd.*, n.name AS node_name FROM needs nd JOIN nodes n ON n.id=nd.node_id WHERE nd.node_id IN ({','.join('?' * len(ids))})"
    args: list = list(ids)
    if status:
        q += " AND nd.status=?"; args.append(status)
    return rows(con.execute(q + " ORDER BY nd.created_at", args).fetchall())


# ----------------------------------------------------------------------------
# payouts
# ----------------------------------------------------------------------------
def payout_queue(con, round_id: str | None = None) -> list[dict]:
    q = "SELECT p.*, pr.title, m.upi_id AS lead_upi, m.display AS lead_display FROM payouts p JOIN proposals pr ON pr.id=p.proposal_id LEFT JOIN members m ON m.id=p.payee_member_id WHERE p.status IN ('queued','sent')"
    args: tuple = ()
    if round_id:
        q += " AND p.round_id=?"; args = (round_id,)
    return rows(con.execute(q + " ORDER BY p.created_at", args).fetchall())


def treasury_nodes(con, member_id: str) -> set[str]:
    """The nodes whose payouts this member may see and mark paid: those they are treasurer of, and everything under them."""
    out = {r["node_id"] for r in rows(con.execute("SELECT node_id FROM memberships WHERE member_id=? AND role='treasurer' AND status='active'", (member_id,)).fetchall())}
    todo = list(out)
    while todo:
        for k in children(con, todo.pop()):
            if k["id"] not in out:
                out.add(k["id"]); todo.append(k["id"])
    return out


def payout_queue_for(con, member_id: str) -> list[dict]:
    """The payout queue as one treasurer sees it. A treasurer of one pool is not the treasurer of another."""
    mine = treasury_nodes(con, member_id)
    return [x for x in payout_queue(con) if get_round(con, x["round_id"])["node_id"] in mine]


def require_payer(con, payout_id: str, member_id: str) -> dict:
    """The payout, if this member is treasurer over the round it belongs to. `payout_not_found` otherwise, either way."""
    x = row(con.execute("SELECT * FROM payouts WHERE id=?", (payout_id,)).fetchone())
    if not x or get_round(con, x["round_id"])["node_id"] not in treasury_nodes(con, member_id):
        raise PBError("payout_not_found")
    return x


def upi_link(pa: str, amount_paise: int, note: str, pn: str = "") -> str:
    from urllib.parse import quote
    am = f"{amount_paise // 100}.{amount_paise % 100:02d}"
    return f"upi://pay?pa={quote(pa)}&pn={quote(pn or 'Public Bank')}&am={am}&cu=INR&tn={quote(note[:50])}"


def set_proposal_payee(con, pid: str, member_id: str, *, upi: str, name: str = "") -> dict:
    """The lead names the vendor the treasurer will pay directly."""
    p = get_proposal(con, pid)
    rnd = get_round(con, p["round_id"])
    if rnd["status"] not in ("proposals", "ballots", "plans", "ratifying", "ratified"):
        raise PBError("wrong_stage")
    if p["lead_id"] != member_id:
        raise PBError("not_yours")
    with tx(con):
        con.execute("UPDATE proposals SET payee_upi=?, payee_name=? WHERE id=?", (upi.strip()[:80] or None, name.strip()[:80] or None, pid))
    return get_proposal(con, pid)


def set_payee(con, payout_id: str, *, upi: str | None = None, kind: str | None = None) -> None:
    with tx(con):
        if upi: con.execute("UPDATE payouts SET payee_upi=? WHERE id=?", (upi.strip(), payout_id))
        if kind: con.execute("UPDATE payouts SET kind=? WHERE id=?", (kind, payout_id))


def mark_paid(con, payout_id: str, reference: str, note: str = "") -> None:
    with tx(con):
        con.execute("UPDATE payouts SET status='paid', reference=?, receipt_note=?, paid_at=? WHERE id=?",
                    (reference.strip()[:64], note.strip()[:200], now(), payout_id))
        rid = con.execute("SELECT round_id FROM payouts WHERE id=?", (payout_id,)).fetchone()[0]
        left = con.execute("SELECT COUNT(*) FROM payouts WHERE round_id=? AND status IN ('queued','sent')", (rid,)).fetchone()[0]
        if left == 0:
            con.execute("UPDATE rounds SET status='paid' WHERE id=?", (rid,))


# ----------------------------------------------------------------------------
# the five protocol objects
# ----------------------------------------------------------------------------
def _ist(ts: int | None) -> str | None:
    """An epoch second as a readable Indian Standard Time stamp, for the public record."""
    if not ts:
        return None
    import datetime
    return datetime.datetime.fromtimestamp(ts, datetime.timezone(datetime.timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M IST")


def export_node(con, node_id: str) -> dict[str, Any]:
    """Everything another node (or an auditor) may see. No member identities, no UPI ids."""
    node = get_node(con, node_id)
    members_n = len(active_members(con, node_id))
    out: dict[str, Any] = {
        "protocol": "public-bank/0.1",
        "node": {"id": node["id"], "name": node["name"], "kind": node["kind"], "parent": node["parent_id"],
                 "members": members_n, "ratification": {"rule": node["ratify_rule"], "threshold_pct": node["ratify_pct"]},
                 "allocation_rule": node["allocation_rule"], "levy_pct": node["levy_pct"],
                 "pool_vote": node.get("pool_vote", "members"), "match_pct": node.get("match_pct", 0), "cosign_min": node.get("cosign_min", 0),
                 "children": [{"id": k["id"], "name": k["name"], "members": len(active_members(con, k["id"])), "charter_accepted": bool(k.get("charter_at")),
                               "registered_at": k["created_at"], "registered_at_ist": _ist(k["created_at"])}
                              for k in children(con, node_id)]},
        "offers": [], "proposals": [], "decisions": [], "tallies": [], "contributions": [],
    }
    for o in rows(con.execute("SELECT * FROM offers WHERE node_id=? AND scope IN ('network','public') AND status IN ('offered','confirmed')", (node_id,)).fetchall()):
        out["offers"].append({"id": o["id"], "what": o["what"], "quantity": o["quantity"], "unit": o["unit"], "status": o["status"], "scope": o["scope"]})
    for r in rows(con.execute("SELECT * FROM rounds WHERE node_id=?", (node_id,)).fetchall()):
        for p in eligible_proposals(con, r["id"]):
            out["proposals"].append({"id": p["id"], "round": r["id"], "title": p["title"], "min": p["min_paise"], "ideal": p["ideal_paise"],
                                     "has_lead": bool(p["lead_id"]), "source": p["source"], "cosign_nodes": j(p["cosign_nodes"], [])})
        for d in rows(con.execute("SELECT * FROM decisions WHERE round_id=?", (r["id"],)).fetchall()):
            plan = row(con.execute("SELECT rule,amounts FROM plans WHERE id=?", (d["plan_id"],)).fetchone()) or {}
            out["decisions"].append({"id": d["id"], "round": r["id"], "verdict": d["verdict"], "rule": d["rule"],
                                     "plan_rule": plan.get("rule"), "amounts": j(plan.get("amounts"), {}), "decided_at": d["decided_at"]})
            out["tallies"].append({"decision": d["id"], "approvals": d["approvals"], "rejections": d["rejections"],
                                   "eligible": d["eligible"], "ballot_hash": d["ballot_hash"],
                                   "children": {k: {kk: vv for kk, vv in v.items() if kk != "name"} for k, v in (j(d.get("detail"), {}) or {}).items()} or None})
    for c in rows(con.execute("SELECT * FROM contributions WHERE from_node_id=? OR to_node_id=?", (node_id, node_id)).fetchall()):
        out["contributions"].append({"id": c["id"], "from": c["from_node_id"], "to": c["to_node_id"], "round": c["round_id"],
                                     "to_round": c.get("to_round_id"), "amount": c["amount_paise"]})
    return out


# ----------------------------------------------------------------------------
# applications: a business registers itself from the public form, before anyone is verified
# ----------------------------------------------------------------------------
def normalize_phone(s: str, dial: str = "") -> str:
    """Digits only, international form. With `dial` (the chosen country's code) the number is national: trunk
    zeros come off and the code goes on, unless it was typed with the code already. Without one, a bare ten-digit
    Indian mobile gets 91. '' when it can't be a phone number."""
    raw = str(s).strip()
    d = "".join(ch for ch in raw if ch.isdigit())
    dial = "".join(ch for ch in str(dial) if ch.isdigit())
    if dial:
        if raw.startswith("+") or (raw.startswith("00") and len(d) > 11):
            d = d[2:] if raw.startswith("00") else d
        elif d.startswith(dial) and len(d) >= 11 + (len(dial) - 1) and not (dial == "91" and len(d) == 10):
            pass   # typed with the code
        else:
            d = dial + d.lstrip("0")
    else:
        if len(d) == 10 and d[0] in "6789":
            d = "91" + d
        if d.startswith("0") and len(d) == 11:
            d = "91" + d[1:]
    return d if 10 <= len(d) <= 15 else ""


def unique_node_id(con, base: str) -> str:
    nid, n = base, 2
    while con.execute("SELECT 1 FROM nodes WHERE id=?", (nid,)).fetchone():
        nid = f"{base}-{n}"; n += 1
    return nid


def slugify(s: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "business"


def apply(con, pool_id: str, *, business: str, applicant: str, role: str, phone: str, dial: str = "", about: str = "", challenge: str = "",
          team_size: int | None = None, need: str = "", share: str = "", contribute: str = "", consent: bool = False, address: str = "", place_id: str | None = None,
          registrations: str = "", owner_tags: str = "", age_band: str = "", pin: str = "", token_ttl: int = 30 * 86400) -> dict:
    """Register a business under a pool from the public form. Makes the business node and an owner's card
    (a `join_coord` token). The same phone applying again updates its application instead of making a second
    node. Nobody is a member yet: the applicant becomes the coordinator when they open the card. `address` is
    the shop's address as typed (kept with the application); `place_id` the local body it sits in, which the node
    carries too so the map can show the business once it is verified."""
    pool = get_node(con, pool_id)
    business = " ".join(business.split())[:80]
    applicant = " ".join(applicant.split())[:80]
    ph = normalize_phone(phone, dial)
    if len(business) < 2 or len(applicant) < 2 or not ph:
        raise PBError("bad_application")
    if role not in ("owner", "manager", "staff"):
        role = "staff"
    ts = max(1, min(int(team_size or 1), 500))
    address = " ".join(address.split())[:200]
    place_id = (place_id or "").strip()[:80] or None
    registrations = ",".join(x for x in (r.strip() for r in registrations.split(",")) if x in ("udyam", "startup", "gst", "none"))
    owner_tags = ""   # the form asks nothing about who the owner is; the column stays for a later, consented source
    age_band = age_band if age_band in ("new", "young", "established") else ""
    pin = "".join(ch for ch in pin if ch.isdigit())
    pin = pin if len(pin) == 6 else ""   # a pin code or nothing; Goa's all start 403, but a shop may bank elsewhere
    fields = (about.strip()[:200], challenge.strip()[:500], ts, need.strip()[:500], share.strip()[:300], contribute if contribute in ("yes", "maybe", "no") else "",
              1 if consent else 0)
    cur = row(con.execute("SELECT * FROM applications WHERE pool_id=? AND phone=?", (pool_id, ph)).fetchone())
    if cur and cur["status"] == "new":
        with tx(con):
            con.execute("UPDATE applications SET business=?,applicant=?,role=?,about=?,challenge=?,team_size=?,need=?,share=?,contribute=?,consent=?,address=?,place_id=?,registrations=?,owner_tags=?,age_band=?,pin=?,updated_at=? WHERE id=?",
                        (business, applicant, role, *fields, address, place_id, registrations, owner_tags, age_band, pin or None, now(), cur["id"]))
            con.execute("UPDATE nodes SET name=?, place_id=? WHERE id=?", (business, place_id, cur["node_id"]))
        return row(con.execute("SELECT * FROM applications WHERE id=?", (cur["id"],)).fetchone())
    if cur:   # already joined: the form changes nothing. Whoever sends it has not shown the number is theirs, and a need
        return cur   # written this way went onto the public board under the business's name. The owner adds a need signed in.
    nid = unique_node_id(con, f"{pool['id']}/{slugify(business)}")
    create_node(con, nid, business, kind="group", parent_id=pool["id"], ratify_pct=51)
    tok = mint_token(con, "join_coord", node_id=nid, ttl=token_ttl)
    aid = new_id("a_")
    with tx(con):
        con.execute("INSERT INTO applications (id,pool_id,node_id,business,applicant,role,phone,about,challenge,team_size,need,share,contribute,consent,address,place_id,registrations,owner_tags,age_band,pin,token,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (aid, pool["id"], nid, business, applicant, role, ph, *fields, address, place_id, registrations, owner_tags, age_band, pin or None, tok, "new", now(), now()))
        if place_id:
            con.execute("UPDATE nodes SET place_id=? WHERE id=?", (place_id, nid))
    return row(con.execute("SELECT * FROM applications WHERE id=?", (aid,)).fetchone())


def application_of_node(con, node_id: str) -> dict | None:
    return row(con.execute("SELECT * FROM applications WHERE node_id=? ORDER BY created_at DESC LIMIT 1", (node_id,)).fetchone())


def verified_businesses(con, pool_id: str) -> list[dict]:
    """The businesses the treasurer has verified, with the local body each sits in: what the map may show.
    Names and places only; nothing else from the application leaves the coordinator's page."""
    return rows(con.execute("""SELECT a.node_id, n.name, COALESCE(n.place_id, a.place_id) AS place_id FROM applications a JOIN nodes n ON n.id=a.node_id
                               WHERE a.pool_id=? AND a.status='verified' ORDER BY n.name""", (pool_id,)).fetchall())


def applications_of(con, pool_id: str, status: str | None = None) -> list[dict]:
    q, args = "SELECT * FROM applications WHERE pool_id=?", [pool_id]
    if status:
        q += " AND status=?"; args.append(status)
    return rows(con.execute(q + " ORDER BY created_at DESC", args).fetchall())


def claim_application(con, node_id: str, member_id: str) -> dict | None:
    """The owner opened their card: name the member after the applicant if they have no name yet, record the
    application's need as the node's first need, and mark the application joined. Idempotent."""
    a = row(con.execute("SELECT * FROM applications WHERE node_id=?", (node_id,)).fetchone())
    if not a:
        return None
    if a["status"] == "new":
        with tx(con):
            con.execute("UPDATE applications SET status='joined', updated_at=? WHERE id=?", (now(), a["id"]))
            con.execute("UPDATE members SET display=COALESCE(display,?) WHERE id=?", (a["applicant"], member_id))
        if a["need"]:
            try:
                add_need(con, node_id, member_id, a["need"])
            except PBError:       # a need of one or two letters on the form ("AC", "no"): not worth losing the owner's first message over
                pass
    return row(con.execute("SELECT * FROM applications WHERE id=?", (a["id"],)).fetchone())


def member_for_phone(con, phone: str) -> dict | None:
    """Who a WhatsApp number belongs to, if anyone: a member who joined on WhatsApp, or the person who registered a
    business with that number on the form (the coordinator of that business). None when the number is not ours to
    sign in: the canonical list is the members and applications tables, nothing else."""
    m = row(con.execute("SELECT * FROM members WHERE wa_phone=?", (phone,)).fetchone())
    if m:
        return m
    a = row(con.execute("SELECT * FROM applications WHERE phone=? AND node_id IS NOT NULL ORDER BY created_at DESC LIMIT 1", (phone,)).fetchone())
    if not a:
        return None
    return row(con.execute("""SELECT m.* FROM members m JOIN memberships ms ON ms.member_id=m.id
                              WHERE ms.node_id=? AND ms.role='coordinator' AND ms.status='active' ORDER BY ms.joined_at LIMIT 1""", (a["node_id"],)).fetchone())


def phone_registered(con, phone: str) -> bool:
    """Whether a sign-in code may go to this number at all."""
    if member_for_phone(con, phone):
        return True
    return bool(con.execute("SELECT 1 FROM applications WHERE phone=? AND node_id IS NOT NULL", (phone,)).fetchone())


def sign_in_by_phone(con, phone: str) -> dict:
    """The number has just been proven (a code sent to it on WhatsApp came back). Return its member, linking the
    number to the web member who registered the business when they are the same person, or making the member and
    seating them as the business's coordinator when nobody has opened its card yet."""
    m = member_for_phone(con, phone)
    if m:
        if not m.get("wa_phone"):
            # The form signed in whoever filled it, without proof that the number was theirs. Now the number is proven, by
            # whoever holds the phone. Any browser session made before this moment stops counting: if a stranger registered
            # with this number, their session ends here; the owner opens a fresh one from a link sent to the proven phone.
            with tx(con):
                con.execute("UPDATE members SET wa_phone=?, sessions_from=? WHERE id=? AND wa_phone IS NULL", (phone, now(), m["id"]))
        return row(con.execute("SELECT * FROM members WHERE id=?", (m["id"],)).fetchone())
    a = row(con.execute("SELECT * FROM applications WHERE phone=? AND node_id IS NOT NULL ORDER BY created_at DESC LIMIT 1", (phone,)).fetchone())
    if not a:
        raise PBError("unknown_phone")
    m = upsert_member(con, verified_by="whatsapp", wa_phone=phone, display=a["applicant"])
    join_node(con, a["node_id"], m["id"], role="coordinator", auto_active=True)
    claim_application(con, a["node_id"], m["id"])
    return m


def record_twin_answer(con, member_id: str, node_id: str | None, kind: str, key: str, answer: str) -> dict:
    """One answer to a question the twin asked; a second answer to the same question replaces the first."""
    aid = new_id("ta_")
    with tx(con):
        con.execute("DELETE FROM twin_answers WHERE member_id=? AND kind=? AND key=?", (member_id, kind, key))
        con.execute("INSERT INTO twin_answers (id,member_id,node_id,kind,key,answer,created_at) VALUES (?,?,?,?,?,?,?)",
                    (aid, member_id, node_id, kind, key, " ".join(str(answer).split())[:500], now()))
    return row(con.execute("SELECT * FROM twin_answers WHERE id=?", (aid,)).fetchone())


def twin_answers_of(con, member_id: str) -> dict[str, str]:
    """{kind:key: answer} for a member."""
    return {f"{r['kind']}:{r['key']}": r["answer"] for r in rows(con.execute("SELECT kind, key, answer FROM twin_answers WHERE member_id=?", (member_id,)).fetchall())}


def has_need(con, node_id: str) -> bool:
    return bool(con.execute("SELECT 1 FROM needs WHERE node_id=? LIMIT 1", (node_id,)).fetchone())


# ----------------------------------------------------------------------------
# onboarding: the applicant enters at once; verification is a later, human step
# ----------------------------------------------------------------------------
VALUE_DIMENSIONS = [   # (key, left pole, right pole, hint); a value of 0 is the left pole, 10 the right, 5 is "either"
    ("earn", "Earn more", "Spend less", "New customers and revenue, or lower costs and time saved."),
    ("horizon", "This season", "The long run", "Pays off within months, or an asset that pays off over years."),
    ("scope", "My business", "The whole lane", "Helps me directly, like a licence for my shop. Or helps all of us, like refuse bins and a clean beach road that bring people to every shop."),
    ("means", "Things", "People", "Equipment and software, or skills, training and hands."),
    ("risk", "Proven", "New", "What already works for shops like mine, or trying something new."),
]


def enter_from_application(con, application_id: str) -> dict:
    """The person who just registered runs their business here from this moment: a web member, coordinator of the
    node, the form's need recorded. Nobody has checked them yet; `verify_application` is the treasurer's later call."""
    a = row(con.execute("SELECT * FROM applications WHERE id=?", (application_id,)).fetchone())
    if not a:
        raise PBError("application_not_found")
    mid = new_id("m_")
    with tx(con):
        con.execute("INSERT INTO members (id,verified_by,display,created_at) VALUES (?,?,?,?)", (mid, "web", a["applicant"], now()))
    join_node(con, a["node_id"], mid, role="coordinator", auto_active=True)
    claim_application(con, a["node_id"], mid)
    return row(con.execute("SELECT * FROM members WHERE id=?", (mid,)).fetchone())


def verify_application(con, application_id: str, by_member_id: str) -> dict:
    a = row(con.execute("SELECT * FROM applications WHERE id=?", (application_id,)).fetchone())
    if not a:
        raise PBError("application_not_found")
    if not is_role(con, a["pool_id"], by_member_id, ("coordinator", "treasurer")):
        raise PBError("not_coordinator")
    with tx(con):
        con.execute("UPDATE applications SET status='verified', updated_at=? WHERE id=?", (now(), a["id"]))
    return row(con.execute("SELECT * FROM applications WHERE id=?", (a["id"],)).fetchone())


def set_values(con, node_id: str, member_id: str, vector: dict, phase: str = "before") -> dict:
    """One answer per member per phase; a second submit replaces the first."""
    keys = {k for k, *_ in VALUE_DIMENSIONS}
    v = {k: max(0, min(10, int(vector.get(k, 5) if vector.get(k) not in (None, "") else 5))) for k in keys}
    with tx(con):
        con.execute("DELETE FROM value_vectors WHERE node_id=? AND member_id=? AND phase=?", (node_id, member_id, phase))
        con.execute("INSERT INTO value_vectors (id,node_id,member_id,phase,vector,created_at) VALUES (?,?,?,?,?,?)",
                    (new_id("v_"), node_id, member_id, phase, json.dumps(v), now()))
    return v


def values_now(con, node_id: str) -> dict | None:
    """Where the business stands today: whichever its owner did last, set the sliders themselves (`before`) or say yes
    to a reading of a conversation (`talk`, interview.py). None when they have done neither."""
    r = row(con.execute("""SELECT vector FROM value_vectors WHERE node_id=? AND phase IN ('before','talk')
                           ORDER BY created_at DESC, CASE phase WHEN 'talk' THEN 0 ELSE 1 END LIMIT 1""", (node_id,)).fetchone())
    return j(r["vector"], {}) if r else None


def values_of(con, node_id: str, phase: str = "before", include_children: bool = True) -> list[dict]:
    ids = [node_id] + ([k["id"] for k in children(con, node_id)] if include_children else [])
    q = f"SELECT vv.*, n.name AS node_name FROM value_vectors vv JOIN nodes n ON n.id=vv.node_id WHERE vv.node_id IN ({','.join('?' * len(ids))}) AND vv.phase=? ORDER BY vv.created_at"
    out = rows(con.execute(q, [*ids, phase]).fetchall())
    for r in out:
        r["vector"] = j(r["vector"], {})
    return out
