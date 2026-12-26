"""
Tests for Post-Purchase Delivery Tracking & Follow-Up Check-Ins (PR A):
1. Core guards & operations: coordinator/treasurer only, funded/paid proposal only, verified shop only,
   multilingual/yes-no replies, control-char stripping, 500-char limit (`text_too_long`), idempotent upsert,
   closed check-in refusal (`checkin_closed`), and zero-PII counts-only `pool_summary`.
2. Foreign-key & wipe safety: `wipe_businesses.remove_business`, `wipe_businesses.wipe`, and `demo.wipe`
   including the multi-shop scenario where a second shop replies to a check-in on the removed shop's proposal.
3. WhatsApp command routing: coordinator `CHECKIN <proposal_id> <bought|used|impact>`, verified shop
   `CHECKIN <checkin_id> <yes|no> [note]` with `rehearse._answer`, and interview-answer safety during `iq`/`p16`/`al_text`.
4. Coordinator Console `/c/<pool>?tab=vote` quiet collapsed `check-ins (N)` disclosure.

Runs against SQLite by default, and also against Postgres 16 when `DATABASE_URL` is set.
"""
import json
import os
import re
import sys
import tempfile
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("PB_DB", os.path.join(tempfile.mkdtemp(), "checkins.sqlite"))
os.environ.setdefault("PB_SECRET", "test")
os.environ.setdefault("PB_TWIN_INLINE", "1")
os.environ.pop("TELEGRAM_BOT_TOKEN", None)

from fastapi.testclient import TestClient  # noqa: E402
from publicbank import checkins, convo, core, db, demo, intake, interview, tick_ballot, web, whatsapp, wipe_businesses  # noqa: E402


class _FakeSender:
    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []

    def text(self, to: str, body: str):
        self.sent.append((to, "text", body))

    def buttons(self, to: str, body: str, buttons):
        self.sent.append((to, "buttons", body))

    def list(self, to: str, body: str, button: str, rows):
        self.sent.append((to, "list", body))

    def template(self, to: str, name: str, params):
        self.sent.append((to, "template", name))


def _assert_pb_error(code: str, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
        raise AssertionError(f"expected PBError({code!r}), succeeded instead")
    except core.PBError as e:
        assert e.code == code, f"expected {code!r}, got {e.code!r} ({e.detail})"
        return e


def _register_shop(con, pool_id: str, business: str, owner_name: str, phone: str, *, verifier: dict | None = None):
    app = core.apply(con, pool_id, business=business, applicant=owner_name, role="owner", phone=phone)
    owner = core.enter_from_application(con, app["id"])
    with db.tx(con):
        con.execute("UPDATE members SET wa_phone=?, wa_last_in_at=? WHERE id=?", (phone, db.now(), owner["id"]))
        con.execute("UPDATE nodes SET charter_at=? WHERE id=?", (db.now(), app["node_id"]))
    if verifier is not None:
        core.verify_application(con, app["id"], verifier["id"])
    return app, db.row(con.execute("SELECT * FROM members WHERE id=?", (owner["id"],)).fetchone())


def run_checkins_suite(con, prefix: str = "ci") -> None:
    tag = f"{prefix}-{uuid.uuid4().hex[:6]}"
    base_num = 919700000000 + (abs(hash(tag)) % 90000) * 100

    # Idempotent migrations check
    db.migrate(con)
    db.migrate(con)

    pool_id = f"{tag}-pool"
    other_pool_id = f"{tag}-other"
    core.create_node(con, pool_id, "Goa Commons Test", kind="pool", pool_vote="nodes", pool_ratify="majority")
    core.create_node(con, other_pool_id, "Other Commons", kind="pool", pool_vote="nodes", pool_ratify="majority")

    coord = core.upsert_member(
        con, verified_by="whatsapp", wa_phone=str(base_num + 1), display="Pool Coordinator"
    )
    tre = core.upsert_member(
        con, verified_by="whatsapp", wa_phone=str(base_num + 2), display="Pool Treasurer"
    )
    core.join_node(con, pool_id, coord["id"], role="coordinator", auto_active=True)
    core.join_node(con, pool_id, tre["id"], role="treasurer", auto_active=True)

    other_coord = core.upsert_member(
        con, verified_by="whatsapp", wa_phone=str(base_num + 3), display="Other Coord"
    )
    core.join_node(con, other_pool_id, other_coord["id"], role="coordinator", auto_active=True)

    outsider = core.upsert_member(
        con, verified_by="whatsapp", wa_phone=str(base_num + 4), display="Outsider"
    )

    s1_app, s1 = _register_shop(con, pool_id, "Mapusa Spice Mill", "Asha", str(base_num + 11), verifier=tre)
    s2_app, s2 = _register_shop(con, pool_id, "Coastal Bakery", "Vikram", str(base_num + 12), verifier=tre)
    s3_app, s3_unv = _register_shop(con, pool_id, "Unverified Pottery", "Meera", str(base_num + 13), verifier=None)
    _, o_s1 = _register_shop(con, other_pool_id, "Other Shop", "Kavita", str(base_num + 14), verifier=other_coord)

    # Extra staff member at shop 1 to verify per-shop (node_id) uniqueness
    s1_staff = core.upsert_member(con, verified_by="whatsapp", wa_phone=str(base_num + 15), display="Staff One")
    core.join_node(con, s1_app["node_id"], s1_staff["id"], role="member", auto_active=True)

    # Run a tick-vote round to completion: p_paid wins & is paid; p_loser is NOT funded
    rnd = core.open_round(con, pool_id, 200_000)
    p_paid = core.add_proposal(
        con, rnd["id"], s1["id"], title="Shared solar dryer", text="Dryer for spices.",
        ideal_paise=100_000, lead_id=s1["id"], payee_upi="dryer@okaxis",
    )
    p_loser = core.add_proposal(
        con, rnd["id"], s2["id"], title="Neon sign", text="Display sign.",
        ideal_paise=150_000, lead_id=s2["id"], payee_upi="sign@okaxis",
    )

    # Unfunded proposal refused in proposals stage
    _assert_pb_error("proposal_not_funded", checkins.create_checkin, con, pool_id, p_paid["id"], "bought", coord["id"])

    core.freeze_proposals(con, rnd["id"], ballot_kind="ticks")
    tick_ballot.submit_tick_ballot(con, rnd["id"], s1["id"], [p_paid["id"]])
    tick_ballot.submit_tick_ballot(con, rnd["id"], s2["id"], [p_paid["id"]])
    tick_ballot.tally_equal_shares(con, rnd["id"])  # -> ratifying
    winner_id = core.get_round(con, rnd["id"])["winner_plan_id"]
    core.submit_ratification(con, rnd["id"], s1["id"], winner_id, "approve")
    core.submit_ratification(con, rnd["id"], s1_staff["id"], winner_id, "approve")
    core.submit_ratification(con, rnd["id"], s2["id"], winner_id, "approve")
    core.advance(con, rnd["id"])  # -> ratified, payouts queued
    assert core.get_round(con, rnd["id"])["status"] == "ratified"

    # Payout is only 'queued' so far -> still refused until paid/funded
    _assert_pb_error("proposal_not_funded", checkins.create_checkin, con, pool_id, p_paid["id"], "bought", coord["id"])

    for pay in core.payout_queue(con, rnd["id"]):
        core.mark_paid(con, pay["id"], "UTRCHECKIN01")
    assert core.get_round(con, rnd["id"])["status"] == "paid"

    # Proposal from other pool (even if paid) is refused
    other_rnd = core.open_round(con, other_pool_id, 100_000)
    p_other = core.add_proposal(con, other_rnd["id"], o_s1["id"], title="Other pump", text="Pump.", ideal_paise=50_000, lead_id=o_s1["id"])
    with db.tx(con):
        con.execute("UPDATE proposals SET status='paid' WHERE id=?", (p_other["id"],))
    _assert_pb_error("proposal_not_funded", checkins.create_checkin, con, pool_id, p_other["id"], "bought", coord["id"])

    # Unfunded loser proposal in same paid round is refused
    _assert_pb_error("proposal_not_funded", checkins.create_checkin, con, pool_id, p_loser["id"], "bought", coord["id"])

    # Non-coordinator / shop / outsider refused on create_checkin
    for bad_actor in (s1["id"], s2["id"], s3_unv["id"], other_coord["id"], outsider["id"]):
        _assert_pb_error("not_coordinator", checkins.create_checkin, con, pool_id, p_paid["id"], "bought", bad_actor)

    # Bad kind refused
    e = _assert_pb_error("bad_checkin_kind", checkins.create_checkin, con, pool_id, p_paid["id"], "broken", coord["id"])
    assert convo.err_text(e) == convo.ERRORS["bad_checkin_kind"]

    # Vote tab BEFORE any check-ins -> no check-ins disclosure
    orig_web_con = web.con
    orig_wa_con = whatsapp.con
    orig_sender = whatsapp.sender
    orig_tok = whatsapp.TOKEN
    web.con = con
    whatsapp.con = con
    fake = _FakeSender()
    whatsapp.sender = fake
    whatsapp.TOKEN = "test-wa-token"
    try:
        client = TestClient(web.app, base_url="http://pb.test", follow_redirects=False)
        client.cookies.set("pb", web.signer.dumps({"m": coord["id"]}))
        r_empty_vote = client.get(f"/c/{pool_id}?tab=vote")
        assert r_empty_vote.status_code == 200
        assert "check-ins (" not in r_empty_vote.text

        # Coordinator & treasurer can create check-ins
        ci_bought = checkins.create_checkin(con, pool_id, p_paid["id"], "bought", coord["id"])
        ci_used = checkins.create_checkin(con, pool_id, p_paid["id"], "used", tre["id"])
        assert ci_bought["status"] == "open" and ci_bought["kind"] == "bought"
        assert re.fullmatch(r"ci_[0-9a-f]+", ci_bought["id"])

        # Reply guards: unknown check-in, unverified shop, outsider, bad answer, oversized note
        _assert_pb_error("checkin_not_found", checkins.record_reply, con, "ci_000000000000", s1["id"], "yes")
        _assert_pb_error("not_verified", checkins.record_reply, con, ci_bought["id"], s3_unv["id"], "yes")
        _assert_pb_error("not_a_member", checkins.record_reply, con, ci_bought["id"], outsider["id"], "yes")
        _assert_pb_error("bad_checkin_answer", checkins.record_reply, con, ci_bought["id"], s1["id"], "maybe")
        _assert_pb_error("text_too_long", checkins.record_reply, con, ci_bought["id"], s1["id"], "yes", "x" * 501)

        # Control chars stripped; 500-char boundary passes
        rep1 = checkins.record_reply(con, ci_bought["id"], s1["id"], "no", "delay\x00\x07\x1b\u200b\twith Asha " + str(base_num + 11))
        assert "\x00" not in rep1["note"] and "\x1b" not in rep1["note"] and "\u200b" not in rep1["note"]
        assert rep1["answer"] == "no"

        rep_500 = checkins.record_reply(con, ci_used["id"], s1["id"], "yes", "a" * 500)
        assert len(rep_500["note"]) == 500

        # Idempotent upsert on (checkin_id, node_id): s1_staff updates shop 1's reply
        rep1_upd = checkins.record_reply(con, ci_bought["id"], s1_staff["id"], "yes", "Arrived today; Asha " + str(base_num + 11))
        assert rep1_upd["id"] == rep1["id"]
        assert rep1_upd["answer"] == "yes"
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_bought["id"], s1_app["node_id"])).fetchone()[0] == 1

        # Second shop replies
        rep2 = checkins.record_reply(con, ci_bought["id"], s2["id"], "no", "Vikram at Coastal Bakery waiting")
        assert rep2["node_id"] == s2_app["node_id"]

        # pool_summary: counts only, ZERO PII & ZERO raw notes
        summ = checkins.pool_summary(con, pool_id)
        assert summ["checkin_count"] == 2
        assert len(summ["proposals"]) == 1
        ps = summ["proposals"][0]
        assert ps["proposal_id"] == p_paid["id"]
        assert ps["bought"] == {"yes": 1, "no": 1, "total": 2}
        assert ps["used"] == {"yes": 1, "no": 0, "total": 1}
        assert ps["impact"] == {"yes": 0, "no": 0, "total": 0}
        summ_blob = json.dumps(summ)
        for forbidden in (
            s1["id"], s2["id"], s1_staff["id"], coord["id"], tre["id"],
            str(base_num + 11), str(base_num + 12),
            "Mapusa Spice Mill", "Coastal Bakery",
            s1_app["node_id"], s2_app["node_id"],
            "Arrived today", "waiting", "Vikram", "Asha", "note",
        ):
            assert forbidden not in summ_blob, f"leaked {forbidden!r} in pool_summary"

        # Vote tab renders quiet collapsed check-ins (2) disclosure with zero PII
        r_vote = client.get(f"/c/{pool_id}?tab=vote")
        assert r_vote.status_code == 200
        html_v = r_vote.text
        assert '<details class="disclosure">' in html_v
        assert '<details class="disclosure" open' not in html_v
        assert "check-ins (2)" in html_v
        assert "Shared solar dryer" in html_v
        assert "bought 1 yes · 1 no" in html_v
        assert "used 1 yes · 0 no" in html_v
        assert "impact 0 yes · 0 no" in html_v
        assert "Arrived today" not in html_v
        assert str(base_num + 11) not in html_v
        assert "Coastal Bakery" not in html_v

        # Close check-in: non-coordinator refused, coordinator/treasurer succeeds, closed refuses replies
        _assert_pb_error("not_coordinator", checkins.close_checkin, con, ci_used["id"], s1["id"])
        closed = checkins.close_checkin(con, ci_used["id"], coord["id"])
        assert closed["status"] == "closed"
        e_closed = _assert_pb_error("checkin_closed", checkins.record_reply, con, ci_used["id"], s2["id"], "yes")
        assert convo.err_text(e_closed) == convo.ERRORS["checkin_closed"]
        _assert_pb_error("checkin_closed", checkins.record_reply, con, ci_used["id"], s1["id"], "no")

        # ------------------------------------------------------------------
        # WhatsApp command routing + multilingual YES/NO + interview safety
        # ------------------------------------------------------------------
        def wa_say(phone: str, member: dict | None, text: str) -> str:
            before = len(fake.sent)
            whatsapp.on_text(phone, member["display"] if member else "User", member, text)
            msgs = [m for m in fake.sent[before:] if m[0] == phone]
            assert msgs, f"no reply sent to {phone} for {text!r}"
            return msgs[-1][2]

        # Non-coordinator cannot open check-in
        r_wa = wa_say(str(base_num + 11), s1, f"CHECKIN {p_paid['id']} impact")
        assert "Only a pool coordinator or treasurer" in r_wa, r_wa

        # Coordinator opens impact check-in via WhatsApp
        r_wa = wa_say(str(base_num + 1), coord, f"CHECKIN {p_paid['id']} impact")
        assert "Check-in ci_" in r_wa and "impact" in r_wa, r_wa
        m_ci = re.search(r"(ci_[0-9a-f]+)", r_wa)
        assert m_ci, r_wa
        ci_impact_id = m_ci.group(1)

        # Coordinator bad kind & unfunded proposal messages
        assert "bought, used, or impact" in wa_say(str(base_num + 1), coord, f"CHECKIN {p_paid['id']} nope")
        assert "hasn't been funded" in wa_say(str(base_num + 1), coord, f"CHECKIN {p_loser['id']} impact")

        # Multilingual YES/NO + note + validation via WhatsApp
        r_s1 = wa_say(str(base_num + 11), s1, f"CHECKIN {ci_impact_id} haan, saved fuel")
        assert "Recorded YES" in r_s1 and "Note saved" in r_s1, r_s1
        row_s1 = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s1_app["node_id"])).fetchone())
        assert row_s1["answer"] == "yes" and row_s1["note"] == "saved fuel"

        r_s1_hi = wa_say(str(base_num + 11), s1, f"CHECKIN {ci_impact_id} नाही, still testing")
        assert "Recorded NO" in r_s1_hi, r_s1_hi
        row_s1 = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s1_app["node_id"])).fetchone())
        assert row_s1["answer"] == "no" and row_s1["note"] == "still testing"

        r_s2_kn = wa_say(str(base_num + 12), s2, f"CHECKIN {ci_impact_id} hoi")
        assert "Recorded YES" in r_s2_kn, r_s2_kn

        r_s2_mr = wa_say(str(base_num + 12), s2, f"CHECKIN {ci_impact_id} nako")
        assert "Recorded NO" in r_s2_mr, r_s2_mr

        r_s2_dev_yes = wa_say(str(base_num + 12), s2, f"CHECKIN {ci_impact_id} होय")
        assert "Recorded YES" in r_s2_dev_yes, r_s2_dev_yes

        # Unclear answer leaves DB untouched
        r_unclear = wa_say(str(base_num + 12), s2, f"CHECKIN {ci_impact_id} maybe")
        assert "Reply CHECKIN" in r_unclear or "reply CHECKIN" in r_unclear, r_unclear
        row_s2 = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s2_app["node_id"])).fetchone())
        assert row_s2["answer"] == "yes"

        # Oversized note & unverified shop & closed check-in via WhatsApp
        r_long = wa_say(str(base_num + 12), s2, f"CHECKIN {ci_impact_id} yes " + ("z" * 501))
        assert "longer than the allowed limit" in r_long, r_long
        r_unv = wa_say(str(base_num + 13), s3_unv, f"CHECKIN {ci_impact_id} yes")
        assert "verified" in r_unv.lower(), r_unv
        r_cls = wa_say(str(base_num + 12), s2, f"CHECKIN {ci_used['id']} yes")
        assert "closed" in r_cls.lower(), r_cls

        # Interview-answer safety: "Checkin with my supplier" MUST NOT be swallowed in iq / p16 / al_text
        # 1) iq
        q_open = intake.ask(con, pool_id, "What is delaying deliveries?", coord["id"])
        whatsapp.set_state(str(base_num + 11), "iq", {"pool": pool_id, "node": s1_app["node_id"], "q": q_open["id"], "skip": []})
        wa_say(str(base_num + 11), s1, "Checkin with my supplier takes two hours")
        ans_iq = db.row(con.execute("SELECT * FROM intake_answers WHERE question_id=? AND node_id=?", (q_open["id"], s1_app["node_id"])).fetchone())
        assert ans_iq and ans_iq["text"] == "Checkin with my supplier takes two hours", ans_iq
        # Also coordinator-like text inside iq is NOT swallowed
        q_open2 = intake.ask(con, pool_id, "Any other barrier?", coord["id"])
        whatsapp.set_state(str(base_num + 11), "iq", {"pool": pool_id, "node": s1_app["node_id"], "q": q_open2["id"], "skip": []})
        wa_say(str(base_num + 11), s1, f"CHECKIN {p_paid['id']} bought")
        ans_iq2 = db.row(con.execute("SELECT * FROM intake_answers WHERE question_id=? AND node_id=?", (q_open2["id"], s1_app["node_id"])).fetchone())
        assert ans_iq2 and ans_iq2["text"] == f"CHECKIN {p_paid['id']} bought", ans_iq2
        # Exact ci_<hex> ID still works inside iq without clobbering iq state
        q_open3 = intake.ask(con, pool_id, "Third question?", coord["id"])
        whatsapp.set_state(str(base_num + 11), "iq", {"pool": pool_id, "node": s1_app["node_id"], "q": q_open3["id"], "skip": []})
        r_mid = wa_say(str(base_num + 11), s1, f"CHECKIN {ci_impact_id} yes arrived")
        assert "Recorded YES" in r_mid and whatsapp.get_state(str(base_num + 11))[0] == "iq"
        whatsapp.clear_state(str(base_num + 11))

        # 2) al_text
        whatsapp.set_state(str(base_num + 12), "al_text", {})
        wa_say(str(base_num + 12), s2, "Checkin with my supplier was delayed")
        al_row = db.row(con.execute("SELECT * FROM alarms WHERE pool_id=? AND node_id=?", (pool_id, s2_app["node_id"])).fetchone())
        assert al_row and al_row["text"] == "Checkin with my supplier was delayed", al_row
        whatsapp.clear_state(str(base_num + 12))

        # 3) p16 (with stubbed interview.model)
        orig_model = interview.model
        try:
            interview.model = lambda *a, **kw: json.dumps({"say": "How many days did it take?"})
            whatsapp.set_state(
                str(base_num + 12),
                "p16",
                {"pos": "last", "step": "open1", "pool": pool_id, "node": s2_app["node_id"], "profile": {}, "open": [], "probes": [], "i": 0},
            )
            r_p16 = wa_say(str(base_num + 12), s2, "Checkin with my supplier takes all morning")
            assert "How many days did it take?" in r_p16, r_p16
            st_p16, d_p16 = whatsapp.get_state(str(base_num + 12))
            assert st_p16 == "p16" and d_p16["open"] == ["Checkin with my supplier takes all morning"]
        finally:
            interview.model = orig_model
            whatsapp.clear_state(str(base_num + 12))

        # ------------------------------------------------------------------
        # FK & wipe safety: remove_business, wipe, and demo.wipe
        # ------------------------------------------------------------------
        # Scenario: Shop 1 led p_paid; Shop 1 AND Shop 2 both replied on ci_bought (and ci_impact).
        # Also create a check-in whose created_by is a shop-only member so remove_business nulls created_by!
        core.join_node(con, pool_id, s1["id"], role="coordinator", auto_active=True)
        ci_by_s1 = checkins.create_checkin(con, pool_id, p_paid["id"], "impact", s1["id"])
        checkins.record_reply(con, ci_by_s1["id"], s1["id"], "yes", "s1 reply")
        checkins.record_reply(con, ci_by_s1["id"], s2["id"], "yes", "s2 reply on s1 proposal")
        with db.tx(con):
            con.execute("DELETE FROM memberships WHERE node_id=? AND member_id=?", (pool_id, s1["id"]))

        # remove_business on Shop 1: deletes Shop 1's replies, keeps Shop 2's reply intact, nulls created_by for gone s1
        rm_res = wipe_businesses.remove_business(con, s1_app["node_id"])
        assert rm_res["removed"] == s1_app["node_id"]
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE node_id=?", (s1_app["node_id"],)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE node_id=?", (s2_app["node_id"],)).fetchone()[0] >= 1
        assert db.row(con.execute("SELECT created_by FROM delivery_checkins WHERE id=?", (ci_by_s1["id"],)).fetchone())["created_by"] is None

        # wipe_businesses.wipe on pool_id: deletes Shop 2's reply on Shop 1's proposal, all pool check-ins, zero FK crash!
        wipe_res = wipe_businesses.wipe(con, pool_id)
        assert wipe_res["businesses"] >= 1
        assert con.execute("SELECT COUNT(*) FROM delivery_checkins WHERE pool_id=?", (pool_id,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE checkin_id IN (?, ?, ?)", (ci_bought["id"], ci_used["id"], ci_impact_id)).fetchone()[0] == 0

        # demo.wipe safety when check-ins and replies exist (matching demo.py node setup)
        demo_pool = f"{tag}-demo"
        core.create_node(con, demo_pool, "Demo Commons", kind="pool", pool_vote="nodes")
        demo_tre = core.upsert_member(con, verified_by="whatsapp", wa_phone=str(base_num + 30), display="Demo Tre")
        core.join_node(con, demo_pool, demo_tre["id"], role="treasurer", auto_active=True)
        d_shop_id = f"{demo_pool}/demo-shop"
        core.create_node(con, d_shop_id, "Demo Shop", kind="group", parent_id=demo_pool, ratify_pct=51)
        d_owner = core.upsert_member(con, verified_by="whatsapp", wa_phone=str(base_num + 31), display="Sunita")
        core.join_node(con, d_shop_id, d_owner["id"], role="coordinator", auto_active=True)
        d_rnd = core.open_round(con, demo_pool, 50_000)
        d_prop = core.add_proposal(con, d_rnd["id"], d_owner["id"], title="Demo Paid", text="Paid.", ideal_paise=20_000, lead_id=d_owner["id"])
        with db.tx(con):
            con.execute("UPDATE proposals SET status='paid' WHERE id=?", (d_prop["id"],))
        d_ci = checkins.create_checkin(con, demo_pool, d_prop["id"], "bought", demo_tre["id"])
        checkins.record_reply(con, d_ci["id"], d_owner["id"], "yes", "done")
        demo.wipe(con, demo_pool)
        assert con.execute("SELECT COUNT(*) FROM delivery_checkins WHERE pool_id=?", (demo_pool,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE checkin_id=?", (d_ci["id"],)).fetchone()[0] == 0
    finally:
        web.con = orig_web_con
        whatsapp.con = orig_wa_con
        whatsapp.sender = orig_sender
        whatsapp.TOKEN = orig_tok


if __name__ == "__main__":
    sq_con = db.connect(os.path.join(tempfile.mkdtemp(), "checkins_suite.sqlite"))
    try:
        run_checkins_suite(sq_con, prefix="sq")
    finally:
        sq_con.close()
    print("SQLITE CHECKINS OK · guards · multilingual WA · interview safety · wipe FK · vote disclosure")

    pg_url = os.environ.get("DATABASE_URL")
    if pg_url:
        pg_con = db.connect(pg_url)
        try:
            run_checkins_suite(pg_con, prefix="pg")
        finally:
            pg_con.close()
        print("PG CHECKINS OK · guards · multilingual WA · interview safety · wipe FK · vote disclosure")
    else:
        print("PG SKIPPED · DATABASE_URL unset (Postgres 16 checkins test skipped)")
