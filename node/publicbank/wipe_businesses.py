"""
Remove a pool's businesses and everything hanging off them, keeping the pool, its current round (emptied back
to the proposals stage) and the pool's treasurer. For clearing test registrations before real ones arrive.

    python -m publicbank.wipe_businesses --pool goa-business-commons --yes
    python -m publicbank.wipe_businesses --pool goa-business-commons --business goa-business-commons/test-shop --yes
"""
from __future__ import annotations

import argparse
import json

from . import core, db


def wipe(con, pool_id: str) -> dict:
    kids = [r["id"] for r in db.rows(con.execute("SELECT id FROM nodes WHERE parent_id=?", (pool_id,)).fetchall())]
    rnd = core.current_round(con, pool_id)
    rid = rnd["id"] if rnd else None
    q = ",".join("?" * len(kids)) or "''"
    tre = {r["member_id"] for r in db.rows(con.execute("SELECT member_id FROM memberships WHERE node_id=? AND role='treasurer'", (pool_id,)).fetchall())}
    owners = {r["member_id"] for r in db.rows(con.execute(f"SELECT member_id FROM memberships WHERE node_id IN ({q})", kids).fetchall())} - tre
    elsewhere = {r["member_id"] for r in db.rows(con.execute(f"SELECT member_id FROM memberships WHERE node_id NOT IN ({q}) AND node_id!=?", [*kids, pool_id]).fetchall())}
    gone = sorted(owners - elsewhere)
    mq = ",".join("?" * len(gone)) or "''"
    kids_set = set(kids)
    gone_set = set(gone)
    with db.tx(con):
        cross_sum_ids = (
            {r["id"] for r in db.rows(con.execute(f"SELECT id FROM interview_summaries WHERE node_id IN ({q})", kids).fetchall())}
            if kids else set()
        )
        con.execute("DELETE FROM idea_drafts WHERE pool_id=?", (pool_id,))
        if kids:
            ts = db.now()
            for d in db.rows(con.execute(
                "SELECT id, status, lead_node_id, lead_consented_by, lead_consent_hash, approved_by, supporting_nodes, source_summary_ids, input_summary_ids FROM idea_drafts"
            ).fetchall()):
                refs_kids = (
                    d["lead_node_id"] in kids_set
                    or bool(kids_set & set(db.j(d["supporting_nodes"], [])))
                    or bool(cross_sum_ids & (set(db.j(d["source_summary_ids"], [])) | set(db.j(d.get("input_summary_ids"), []))))
                )
                new_status = "withdrawn" if (d["status"] == "pending_approval" and refs_kids) else d["status"]
                lead_cleared = d["lead_node_id"] in kids_set or d["lead_consented_by"] in gone_set
                new_lead_node = None if d["lead_node_id"] in kids_set else d["lead_node_id"]
                new_lead_by = None if lead_cleared else d["lead_consented_by"]
                new_lead_hash = "" if lead_cleared else d.get("lead_consent_hash")
                new_approved_by = None if d["approved_by"] in gone_set else d["approved_by"]
                new_sup_nodes = json.dumps([n for n in db.j(d["supporting_nodes"], []) if n not in kids_set])
                new_src_sums = json.dumps([s for s in db.j(d["source_summary_ids"], []) if s not in cross_sum_ids])
                new_inp_sums = json.dumps([s for s in db.j(d.get("input_summary_ids"), []) if s not in cross_sum_ids])
                if (
                    new_status != d["status"]
                    or new_lead_node != d["lead_node_id"]
                    or new_lead_by != d["lead_consented_by"]
                    or new_lead_hash != d.get("lead_consent_hash")
                    or new_approved_by != d["approved_by"]
                    or new_sup_nodes != d["supporting_nodes"]
                    or new_src_sums != d["source_summary_ids"]
                    or new_inp_sums != (d.get("input_summary_ids") or "[]")
                ):
                    con.execute(
                        """UPDATE idea_drafts
                           SET status=?, lead_node_id=?, lead_consented_by=?, lead_consent_hash=?, approved_by=?,
                               supporting_nodes=?, source_summary_ids=?, input_summary_ids=?, updated_at=?
                           WHERE id=?""",
                        (new_status, new_lead_node, new_lead_by, new_lead_hash, new_approved_by,
                         new_sup_nodes, new_src_sums, new_inp_sums, ts, d["id"]),
                    )
            con.execute(f"DELETE FROM interview_summaries WHERE node_id IN ({q})", kids)
        con.execute("DELETE FROM interview_summaries WHERE pool_id=?", (pool_id,))
        ci_ids = {r["id"] for r in db.rows(con.execute("SELECT id FROM delivery_checkins WHERE pool_id=?", (pool_id,)).fetchall())}
        if rid:
            ci_ids.update(r["id"] for r in db.rows(con.execute("SELECT id FROM delivery_checkins WHERE proposal_id IN (SELECT id FROM proposals WHERE round_id=?)", (rid,)).fetchall()))
            con.execute("DELETE FROM checkin_replies WHERE checkin_id IN (SELECT id FROM delivery_checkins WHERE proposal_id IN (SELECT id FROM proposals WHERE round_id=?))", (rid,))
            con.execute("DELETE FROM delivery_checkins WHERE proposal_id IN (SELECT id FROM proposals WHERE round_id=?)", (rid,))
        con.execute("DELETE FROM checkin_replies WHERE checkin_id IN (SELECT id FROM delivery_checkins WHERE pool_id=?)", (pool_id,))
        con.execute("DELETE FROM delivery_checkins WHERE pool_id=?", (pool_id,))
        for ci_id in sorted(ci_ids):
            con.execute("DELETE FROM idempotency WHERE key LIKE ?", (f"ci_skip:{ci_id}:%",))
        for kid in kids:
            con.execute("DELETE FROM idempotency WHERE key LIKE ?", (f"ci_skip:%:{kid}:%",))
        if kids:
            con.execute(f"DELETE FROM checkin_replies WHERE node_id IN ({q})", kids)
        if rid:
            con.execute("UPDATE rounds SET status='proposals', winner_plan_id=NULL WHERE id=?", (rid,))
            for t in ("ratifications", "rankings", "payouts", "decisions", "plans", "tick_ballots", "ballots", "proposals"):   # children before parents
                con.execute(f"DELETE FROM {t} WHERE round_id=?", (rid,))
            con.execute("DELETE FROM contributions WHERE to_round_id=?", (rid,))
        con.execute("DELETE FROM applications WHERE pool_id=?", (pool_id,))
        if kids:
            con.execute(f"DELETE FROM applications WHERE node_id IN ({q})", kids)
        if kids:
            con.execute(f"DELETE FROM contributions WHERE from_node_id IN ({q}) OR to_node_id IN ({q})", kids + kids)
            for t in ("intake_answers", "broadcast_log", "twin_answers", "needs", "value_vectors", "tokens", "offers", "memberships", "rounds"):
                con.execute(f"DELETE FROM {t} WHERE node_id IN ({q})", kids)
            con.execute(f"DELETE FROM nodes WHERE id IN ({q})", kids)
        con.execute("DELETE FROM wa_state")
        if gone:
            con.execute(f"UPDATE delivery_checkins SET created_by=NULL WHERE created_by IN ({mq})", gone)
            for t in ("value_vectors", "tokens"):
                con.execute(f"DELETE FROM {t} WHERE member_id IN ({mq})", gone)
            # older rounds may still reference these people, so the rows stay but hold nothing personal
            con.execute(f"UPDATE members SET display=NULL, wa_phone=NULL, telegram_id=NULL, upi_id=NULL, edgeos_human_id=NULL, verified_by='removed' WHERE id IN ({mq})", gone)
    return {"businesses": len(kids), "members_anonymised": len(gone), "round": rid, "treasurers_kept": len(tre), "children_now": len(core.children(con, pool_id))}


def remove_business(con, node_id: str) -> dict:
    """Remove one business from its pool: its membership, application, needs, slider answers and tokens; its
    backing is taken off any proposal, proposals it led lose their lead, and its people are anonymised unless they
    belong elsewhere. The pool, the round and other businesses are untouched."""
    node = core.get_node(con, node_id)
    pool_id = node.get("parent_id")
    if not pool_id:
        raise core.PBError("not_a_child")
    people = {r["member_id"] for r in db.rows(con.execute("SELECT member_id FROM memberships WHERE node_id=? AND role!='treasurer'", (node_id,)).fetchall())}
    elsewhere = {r["member_id"] for r in db.rows(con.execute("SELECT member_id FROM memberships WHERE node_id!=?", (node_id,)).fetchall())}
    gone = sorted(people - elsewhere)
    mq = ",".join("?" * len(gone)) or "''"
    rnd = core.current_round(con, pool_id)
    with db.tx(con):
        shop_sum_ids = {r["id"] for r in db.rows(con.execute("SELECT id FROM interview_summaries WHERE node_id=?", (node_id,)).fetchall())}
        ts = db.now()
        for d in db.rows(con.execute(
            "SELECT id, status, lead_node_id, lead_consented_by, lead_consent_hash, approved_by, supporting_nodes, source_summary_ids, input_summary_ids FROM idea_drafts WHERE pool_id=? OR lead_node_id=?",
            (pool_id, node_id),
        ).fetchall()):
            refs_shop = (
                d["lead_node_id"] == node_id
                or node_id in db.j(d["supporting_nodes"], [])
                or bool(shop_sum_ids & (set(db.j(d["source_summary_ids"], [])) | set(db.j(d.get("input_summary_ids"), []))))
            )
            new_status = "withdrawn" if (d["status"] == "pending_approval" and refs_shop) else d["status"]
            lead_cleared = d["lead_node_id"] == node_id or d["lead_consented_by"] in people
            new_lead_node = None if d["lead_node_id"] == node_id else d["lead_node_id"]
            new_lead_by = None if lead_cleared else d["lead_consented_by"]
            new_lead_hash = "" if lead_cleared else d.get("lead_consent_hash")
            new_approved_by = None if d["approved_by"] in people else d["approved_by"]
            new_sup_nodes = json.dumps([n for n in db.j(d["supporting_nodes"], []) if n != node_id])
            new_src_sums = json.dumps([s for s in db.j(d["source_summary_ids"], []) if s not in shop_sum_ids])
            new_inp_sums = json.dumps([s for s in db.j(d.get("input_summary_ids"), []) if s not in shop_sum_ids])
            if (
                new_status != d["status"]
                or new_lead_node != d["lead_node_id"]
                or new_lead_by != d["lead_consented_by"]
                or new_lead_hash != d.get("lead_consent_hash")
                or new_approved_by != d["approved_by"]
                or new_sup_nodes != d["supporting_nodes"]
                or new_src_sums != d["source_summary_ids"]
                or new_inp_sums != (d.get("input_summary_ids") or "[]")
            ):
                con.execute(
                    """UPDATE idea_drafts
                       SET status=?, lead_node_id=?, lead_consented_by=?, lead_consent_hash=?, approved_by=?,
                           supporting_nodes=?, source_summary_ids=?, input_summary_ids=?, updated_at=?
                       WHERE id=?""",
                    (new_status, new_lead_node, new_lead_by, new_lead_hash, new_approved_by,
                     new_sup_nodes, new_src_sums, new_inp_sums, ts, d["id"]),
                )
        con.execute("DELETE FROM interview_summaries WHERE node_id=?", (node_id,))
        con.execute("DELETE FROM memberships WHERE node_id=?", (node_id,))
        if rnd:
            for p in db.rows(con.execute("SELECT id, cosign_nodes, lead_id FROM proposals WHERE round_id=?", (rnd["id"],)).fetchall()):
                signs = [x for x in db.j(p["cosign_nodes"], []) if x != node_id]
                lead = None if p["lead_id"] in people else p["lead_id"]
                if signs != db.j(p["cosign_nodes"], []) or lead != p["lead_id"]:
                    status = core._proposal_status(con, pool_id, lead, signs) if lead else "draft"
                    con.execute("UPDATE proposals SET cosign_nodes=?, lead_id=?, status=? WHERE id=? AND status IN ('draft','eligible')", (json.dumps(signs), lead, status, p["id"]))
        if people:
            for r in db.rows(con.execute("SELECT * FROM rounds WHERE node_id=?", (pool_id,)).fetchall()):
                no_ballot = [m_id for m_id in people if not core.can_ballot(con, r, m_id)]
                if no_ballot:
                    nbq = ",".join("?" * len(no_ballot))
                    for t in ("tick_ballots", "ballots"):
                        con.execute(f"DELETE FROM {t} WHERE round_id=? AND member_id IN ({nbq})", [r["id"], *no_ballot])
                inactive = [m_id for m_id in people if not core.node_in_tree(con, pool_id, m_id)]
                if inactive:
                    iq = ",".join("?" * len(inactive))
                    for t in ("rankings", "ratifications"):
                        con.execute(f"DELETE FROM {t} WHERE round_id=? AND member_id IN ({iq})", [r["id"], *inactive])
        con.execute("DELETE FROM applications WHERE node_id=?", (node_id,))
        con.execute("DELETE FROM checkin_replies WHERE node_id=?", (node_id,))
        con.execute("DELETE FROM idempotency WHERE key LIKE ?", (f"ci_skip:%:{node_id}:%",))
        con.execute("DELETE FROM contributions WHERE from_node_id=? OR to_node_id=?", (node_id, node_id))
        for t in ("intake_answers", "broadcast_log", "twin_answers", "needs", "value_vectors", "tokens", "offers", "rounds"):
            con.execute(f"DELETE FROM {t} WHERE node_id=?", (node_id,))
        con.execute("DELETE FROM nodes WHERE id=?", (node_id,))
        if gone:
            gone_phones = [r["wa_phone"] for r in db.rows(con.execute(f"SELECT wa_phone FROM members WHERE id IN ({mq}) AND wa_phone IS NOT NULL", gone).fetchall())]
            if gone_phones:
                pq = ",".join("?" * len(gone_phones))
                for t in ("wa_state", "wa_choices", "otp"):
                    con.execute(f"DELETE FROM {t} WHERE phone IN ({pq})", gone_phones)
            con.execute(f"UPDATE delivery_checkins SET created_by=NULL WHERE created_by IN ({mq})", gone)
            for t in ("value_vectors", "tokens"):
                con.execute(f"DELETE FROM {t} WHERE member_id IN ({mq})", gone)
            con.execute(f"UPDATE members SET display=NULL, wa_phone=NULL, telegram_id=NULL, upi_id=NULL, edgeos_human_id=NULL, verified_by='removed' WHERE id IN ({mq})", gone)
    return {"removed": node_id, "members_anonymised": len(gone), "children_now": len(core.children(con, pool_id))}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pool", required=True)
    ap.add_argument("--business", help="remove only this business (node id) from the pool")
    ap.add_argument("--yes", action="store_true", help="actually delete; without it, only counts are shown")
    a = ap.parse_args()
    con = db.connect()
    if a.business:
        node = core.get_node(con, a.business)
        if not a.yes:
            print(f"would remove {node['name']} ({a.business}) from {a.pool}"); return
        print(remove_business(con, a.business)); return
    kids = core.children(con, a.pool)
    if not a.yes:
        print(f"{a.pool}: {len(kids)} businesses would be removed: " + ", ".join(k["name"] for k in kids))
        return
    print(wipe(con, a.pool))


wipe_pool = wipe


if __name__ == "__main__":
    main()
