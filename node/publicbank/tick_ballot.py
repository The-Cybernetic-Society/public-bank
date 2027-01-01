"""
Tick-vote ballots and pure supporters-only Method of Equal Shares (MES) in exact integer paise.

Among affordable ticked ideas, pick the smallest max-charge ratio rho/cost first, breaking ties by more supporting
shops first, then cheaper cost, then alphabetical title, then proposal ID.
"""
from __future__ import annotations

import json
import os
import re
from fractions import Fraction
from typing import Iterable

from . import convo, core, db

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
_NONE_WORDS = frozenset({"none", "nothing", "none of these", "none of them"})
# a bare no is not a ballot: with the vote open it may be the answer to something else we sent. Ticking nothing takes the word NONE.
_BARE_NO = frozenset({"no", "n", "nako", "nakko", "nahi", "nahin", "na", "nope", "नको", "नाही", "नहीं"})
_ALL_WORDS = frozenset({"all", "sab", "sabhi"})
_CONNECTORS = frozenset({"and", "aur", "ani", "or", "और", "आणि"})


def _prop_cost(p: dict) -> int:
    return int(p["cost_paise"] if "cost_paise" in p else p["ideal_paise"])


def tick_ballots_of(con, round_id: str) -> list[dict]:
    return db.rows(
        con.execute("SELECT * FROM tick_ballots WHERE round_id=? ORDER BY submitted_at, member_id", (round_id,)).fetchall()
    )


def submit_tick_ballot(con, round_id: str, member_id: str, proposal_ids: Iterable[str]) -> dict:
    """Record a voter's tick ballot (subset of eligible proposals) for a 'ticks' round."""
    rnd = core.get_round(con, round_id)
    if rnd["status"] != "ballots":
        raise core.PBError("ballots_closed")
    if rnd.get("ballot_kind", "points") != "ticks":
        raise core.PBError("wrong_ballot_kind")
    via = core.require_verified_actor(con, rnd["node_id"], member_id)
    node = core.get_node(con, rnd["node_id"])
    one_per_node = via["id"] != rnd["node_id"] and node.get("pool_vote") == "nodes"
    if via["id"] == rnd["node_id"] and node.get("pool_vote") == "nodes" and core.children(con, node["id"]):
        raise core.PBError("node_votes_by_coordinator", node["name"])      # the pool's own treasurer or coordinator has no ballot
    if one_per_node and not core.is_role(con, via["id"], member_id, ("coordinator",)):
        raise core.PBError("node_votes_by_coordinator", via["name"])
    valid_ids = {p["id"] for p in core.eligible_proposals(con, round_id)}
    raw = list(proposal_ids)
    for pid in raw:
        if pid not in valid_ids:
            raise core.PBError("unknown_proposal", pid)
    clean = sorted(set(raw))
    with db.tx(con):
        if one_per_node:
            con.execute(
                """DELETE FROM tick_ballots WHERE round_id=? AND member_id<>? AND member_id IN
                   (SELECT member_id FROM memberships WHERE node_id=? AND status='active')""",
                (round_id, member_id, via["id"]),
            )
        con.execute(
            """INSERT INTO tick_ballots (round_id,member_id,picks,revision,submitted_at) VALUES (?,?,?,1,?)
               ON CONFLICT(round_id,member_id) DO UPDATE SET picks=excluded.picks,
               revision=tick_ballots.revision+1, submitted_at=excluded.submitted_at""",
            (round_id, member_id, json.dumps(clean, separators=(",", ":")), db.now()),
        )
    return db.row(
        con.execute("SELECT * FROM tick_ballots WHERE round_id=? AND member_id=?", (round_id, member_id)).fetchone()
    )


def _pure_equal_shares(
    proposals: list[dict],
    ballots: list[dict],
    budget_paise: int,
) -> tuple[dict[str, int], dict[str, dict[str, int]], int, list[str]]:
    """Allocate integer paise under pure supporters-only Equal Shares: smallest max-charge ratio rho/cost first, breaking ties by more supporting shops first, then cheaper cost, then alphabetical title, then proposal ID."""
    amounts = {p["id"]: 0 for p in proposals}
    if budget_paise <= 0 or not ballots or not proposals:
        return amounts, {}, max(0, int(budget_paise)), ["No ticked ideas funded."]

    # Balances are exact fractions of a paisa. Flooring each share to a whole paisa (5,00,000 / 15 = 33,333.33) left the
    # voters a few paise short of an idea they could exactly afford between them, and the idea was refused.
    n_voters = len(ballots)
    bal = {b["member_id"]: Fraction(budget_paise, n_voters) for b in ballots}
    receipts: dict[str, dict[str, int]] = {b["member_id"]: {} for b in ballots}
    owed = {b["member_id"]: Fraction(0) for b in ballots}

    prop_ids = {p["id"] for p in proposals}
    supporters: dict[str, list[str]] = {p["id"]: [] for p in proposals}
    for b in ballots:
        picks = db.j(b["picks"], []) if isinstance(b["picks"], str) else list(b["picks"])
        for pid in set(picks) & prop_ids:
            supporters[pid].append(b["member_id"])

    remaining = [p for p in proposals if _prop_cost(p) > 0 and supporters[p["id"]]]
    while remaining:
        best = None
        for p in remaining:
            pid = p["id"]
            cost = _prop_cost(p)
            sups = supporters[pid]
            active = sorted(((bal[m], m) for m in sups if bal[m] > 0), key=lambda x: (x[0], x[1]))
            if sum(b for b, _ in active) < cost:
                continue
            k = len(active)
            prefix = Fraction(0)
            per = None                                   # the most any one supporter pays: the poorer pay all they have, the rest this
            for t, (b_val, _) in enumerate(active):
                if cost - prefix <= b_val * (k - t):
                    per = (cost - prefix) / (k - t)
                    break
                prefix += b_val
            key = (per / cost, -len(sups), cost, p.get("title", pid).lower(), pid)
            if best is None or key < best[0]:
                best = (key, p, per, active)
        if best is None:
            break
        _, chosen, per, active = best
        pid = chosen["id"]
        cost = _prop_cost(chosen)
        exact = {m: min(b_val, per) for b_val, m in active}
        for m, ch in exact.items():
            bal[m] -= ch
        # the receipt is in whole paise and adds up to the cost exactly: round down, then hand out what is left by largest remainder
        whole = {m: int(ch) for m, ch in exact.items()}
        for m in sorted(exact, key=lambda m: (-(owed[m] + exact[m] - whole[m]), m))[: cost - sum(whole.values())]:
            whole[m] += 1
        for m in exact:
            owed[m] += exact[m] - whole[m]              # carried, so a voter's receipts stay within a paisa or two of what it truly paid
        for m, ch in whole.items():
            if ch > 0:
                receipts[m][pid] = ch
        amounts[pid] = cost
        remaining.remove(chosen)

    clean_receipts = {m: rec for m, rec in receipts.items() if rec}
    unspent = budget_paise - sum(amounts.values())
    funded_n = sum(1 for v in amounts.values() if v > 0)
    notes = [f"Pure Equal Shares funded {funded_n} of {len(proposals)} ideas; {convo.rupees(unspent)} unspent."]
    return amounts, clean_receipts, unspent, notes


COMPLETION_STEP_PAISE = 500_00      # each round of raising, every voter's share goes up by ₹500


def _equal_shares_add1u(proposals: list[dict], ballots: list[dict], budget_paise: int) -> tuple[dict[str, int], dict[str, dict[str, int]], int, list[str]]:
    """Equal Shares with the completion used where it runs for real (Add1U). Plain Equal Shares stops when no idea's
    own supporters can pay for it from their shares, and in groups this small that leaves about half the fund unspent.
    Add1U runs it again with every voter's share raised a step at a time, keeps the last result that fits the real
    fund, and then adds the most-ticked ideas that what is left can still pay for. Off unless PB_TICK_COMPLETION=add1u.
    The same steps as sim/smallgroup/rules.py (mes_add1u), so the study and the service count alike."""
    amounts, receipts, unspent, _ = _pure_equal_shares(proposals, ballots, budget_paise)
    plain = sum(amounts.values())
    n = len(ballots)
    ticked = {p["id"] for p in proposals for b in ballots if p["id"] in (db.j(b["picks"], []) if isinstance(b["picks"], str) else b["picks"])}
    reachable = sum(_prop_cost(p) for p in proposals if p["id"] in ticked)
    virtual, raised = budget_paise, 0
    while n and sum(amounts.values()) < min(budget_paise, reachable) and virtual <= 50 * budget_paise:
        virtual += COMPLETION_STEP_PAISE * n
        nxt = _pure_equal_shares(proposals, ballots, virtual)
        if sum(nxt[0].values()) > budget_paise:
            break
        if nxt[0] != amounts:
            raised = (virtual - budget_paise) // n
        amounts, receipts = nxt[0], nxt[1]
    count = {p["id"]: sum(1 for b in ballots if p["id"] in (db.j(b["picks"], []) if isinstance(b["picks"], str) else b["picks"])) for p in proposals}
    left, filled = budget_paise - sum(amounts.values()), []
    for p in sorted(proposals, key=lambda p: (-count[p["id"]], _prop_cost(p), p.get("title", p["id"]).lower(), p["id"])):
        if not amounts[p["id"]] and count[p["id"]] and 0 < _prop_cost(p) <= left:
            amounts[p["id"]] = _prop_cost(p); left -= _prop_cost(p); filled.append(p.get("title", p["id"]))
    funded_n = sum(1 for v in amounts.values() if v > 0)
    notes = [f"Equal Shares with completion (Add1U) funded {funded_n} of {len(proposals)} ideas; {convo.rupees(left)} unspent. "
             f"Plain Equal Shares alone would have spent {convo.rupees(plain)}."
             + (f" Shares were raised by {convo.rupees(raised)} each to reach this." if raised else "")
             + (f" Added from what was left, most ticked first: {', '.join(filled)}." if filled else "")]
    return amounts, receipts, left, notes


def _is_valid_tick_voter(con, rnd: dict, member_id: str) -> bool:
    """Defense-in-depth: ignore ballots from removed or unverified shops (or non-coordinators in nodes pools)."""
    try:
        via = core.require_verified_actor(con, rnd["node_id"], member_id)
    except core.PBError:
        return False
    node = core.get_node(con, rnd["node_id"])
    if via["id"] != rnd["node_id"] and node.get("pool_vote") == "nodes":
        return core.is_role(con, via["id"], member_id, ("coordinator",))
    if node.get("pool_vote") == "nodes" and core.children(con, node["id"]):
        return False
    return True


def tally_equal_shares(con, round_id: str) -> dict:
    """Compute the pure Equal Shares plan from tick ballots and move the round to ratifying."""
    rnd = core.get_round(con, round_id)
    if rnd["status"] != "ballots":
        raise core.PBError("wrong_stage")
    if rnd.get("ballot_kind", "points") != "ticks":
        raise core.PBError("wrong_ballot_kind")
    props = core.eligible_proposals(con, round_id)
    ballots = [b for b in tick_ballots_of(con, round_id) if _is_valid_tick_voter(con, rnd, b["member_id"])]
    budget = core.spendable_budget(con, rnd)
    rule = _equal_shares_add1u if os.environ.get("PB_TICK_COMPLETION", "").strip().lower() == "add1u" else _pure_equal_shares
    amounts, receipts, _, notes = rule(props, ballots, budget)
    with db.tx(con):
        con.execute("DELETE FROM plans WHERE round_id=?", (round_id,))
        plid = db.new_id("pl_")
        con.execute(
            "INSERT INTO plans (id,round_id,rule,amounts,receipts,valid,notes,computed_at) VALUES (?,?,?,?,?,?,?,?)",
            (plid, round_id, "mes", json.dumps(amounts), json.dumps(receipts), 1, json.dumps(notes), db.now()),
        )
        con.execute("UPDATE rounds SET status='ratifying', winner_plan_id=? WHERE id=?", (plid, round_id))
    return db.row(con.execute("SELECT * FROM plans WHERE id=?", (plid,)).fetchone())


def format_tick_prompt(con, node: dict, rnd: dict, cur: Iterable[str] | None = None) -> tuple[str, list[str], list[str]]:
    """Format the tick-ballot prompt for a round: returns (text, proposal_ids, titles)."""
    cur_set = set(cur or ())
    props = core.eligible_proposals(con, rnd["id"])
    lines = [f"{node['name']} · budget {convo.rupees(core.spendable_budget(con, rnd))}. Tick the ideas your business would use:"]
    for i, p in enumerate(props, 1):
        mark = " · ticked" if p["id"] in cur_set else ""
        lines.append(f"{i}. {p['title']} ({convo.rupees(p['ideal_paise'])}){mark}")
    lines.append("\nReply with the numbers (e.g. 1 3), ALL, or NONE.")
    return "\n".join(lines), [p["id"] for p in props], [p["title"] for p in props]


def parse_tick_reply(text: str, ids: list[str]) -> list[str] | str:
    """Parse a tick ballot reply ('1 and 3', '1 aur 3', '1) 3)', '1.', '१ ३', 'all', 'none', 'nako') into proposal IDs or an error string."""
    norm = text.translate(_DEVANAGARI_DIGITS).strip()
    if not norm:
        return "Send the numbers of the ideas you want to back (e.g. 1 3), or NONE."
    norm = re.sub(r"[()]+", " ", norm)
    rough = re.split(r"[\s,;&+/]+", norm)
    cleaned = [t.lstrip("#").rstrip(".:!?") for t in rough]
    tokens = [t for t in cleaned if t]
    whole = " ".join(t.lower() for t in tokens)
    if whole in _NONE_WORDS:
        return []
    if whole in _BARE_NO:
        return "If your business would use none of these ideas, reply NONE. To choose some, send their numbers, like 1 3."
    if len(tokens) == 1:
        low = tokens[0].lower()
        if low in _ALL_WORDS:
            return list(ids)
    nums = [t for t in tokens if t.lower() not in _CONNECTORS]
    if not nums:
        return "Send the numbers of the ideas you want to back (e.g. 1 3), or NONE."
    picked: list[str] = []
    seen: set[str] = set()
    for t in nums:
        if not (t.isascii() and t.isdigit()):
            return "Sorry, I did not understand that. Please send the numbers of the ideas, like 1 3. Or reply ALL, or NONE."
        idx = int(t)
        if idx < 1 or idx > len(ids):
            return f"There is no idea number {idx}. Please send numbers from 1 to {len(ids)}."
        pid = ids[idx - 1]
        if pid not in seen:
            seen.add(pid)
            picked.append(pid)
    return picked


def _fmt_paise(p: int) -> str:
    rem = abs(p) % 100
    return convo.rupees(p) if rem == 0 else f"{convo.rupees(p)}.{rem:02d}"


def format_rupee_receipt(con, rnd: dict, member_id: str, plan_id: str | None = None) -> str:
    """Return a plain-English rupee receipt for a voter's Equal Shares spend in a tick round."""
    tb = db.row(
        con.execute("SELECT picks FROM tick_ballots WHERE round_id=? AND member_id=?", (rnd["id"], member_id)).fetchone()
    )
    picks = db.j(tb["picks"], []) if tb else []
    if not picks:
        return "You did not tick any ideas in this round."
    rec = core.receipt_for(con, rnd["id"], member_id, plan_id)
    if not rec or sum(rec.values()) == 0:
        return "None of the ideas you ticked were funded in this round."
    titles = {p["id"]: p["title"] for p in core.eligible_proposals(con, rnd["id"])}
    parts = [
        f"{titles.get(pid, pid)} {_fmt_paise(amt)}"
        for pid, amt in sorted(rec.items(), key=lambda kv: (-kv[1], kv[0]))
        if amt > 0
    ]
    return f"Your share went to: {', '.join(parts)} (total {_fmt_paise(sum(rec.values()))})."
