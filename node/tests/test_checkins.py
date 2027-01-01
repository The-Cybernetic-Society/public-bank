"""
Tests for Post-Purchase Delivery Tracking & Follow-Up Check-Ins:
1. Core guards & operations: coordinator/treasurer only, funded/paid proposal only, verified shop only,
   one open check-in per (proposal_id, kind) enforced by partial unique index, per-shop deduplicated counts
   using latest reply on re-open, control-char stripping, 500-char limit (`text_too_long`), idempotent upsert,
   closed check-in refusal (`checkin_closed`), and zero-PII counts-only `pool_summary`.
2. Whole-reply yes/no parsing (`parse_checkin_answer`) + 23-reply matrix (mixed/unclear, negative phrases,
   clear yes/no with notes) + sibling safety on `summary_consent_reply` and `lead_confirm_reply`.
3. Complete shop WhatsApp journey without typing codes (`CHECKIN`, idle greeting, `ci:<id>:yes/no` buttons,
   free-text `checkin` state with re-prompt on unclear mixed replies, privacy notice) + `CHECKIN CLOSE <id>` +
   case-insensitive & punctuation-tolerant `ci_...` codes + interview-answer safety during `iq`/`p16`/`al_text`.
4. Coordinator Console `/c/<pool>?tab=vote` collapsed `check-ins (N)` disclosure: private treasurer-only notes
   (escaped with `esc()`, shown ONLY on `/c/<pool>`, NEVER in `pool_summary`, `work.json`, or `/b/<pool>`)
   and `POST /c/{pool}/checkins/close` button + auth guards.
5. Foreign-key & wipe safety: `wipe_businesses.remove_business`, `wipe_businesses.wipe`, and `demo.wipe`.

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
from publicbank import (  # noqa: E402
    agent_drafting,
    checkins,
    convo,
    core,
    db,
    demo,
    intake,
    interview,
    stt,
    tick_ballot,
    web,
    whatsapp,
    wipe_businesses,
)


class _FakeSender:
    def __init__(self):
        self.sent: list[tuple[str, str, str, object]] = []

    def text(self, to: str, body: str):
        self.sent.append((to, "text", body, None))

    def buttons(self, to: str, body: str, buttons):
        self.sent.append((to, "buttons", body, buttons))

    def list(self, to: str, body: str, button: str, rows):
        self.sent.append((to, "list", body, rows))

    def template(self, to: str, name: str, params):
        self.sent.append((to, "template", name, params))

    def media(self, msg: dict):
        a = msg.get("audio") or {}
        if a.get("id"):
            return b"fake-audio-bytes", a.get("mime_type") or "audio/ogg"
        return None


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


REPLY_MATRIX_27: list[tuple[str, str | None]] = [
    # All 27 replies: ONLY bare single YES/NO words parse; every multi-word sentence returns None
    ("yes, not yet installed", None),
    ("haan nahi", None),
    ("yes and no", None),
    ("yes but not yet", None),
    ("yes, never used", None),
    ("ok, abhi nahi", None),
    ("maybe next week", None),
    ("not sure yet", None),
    ("still checking with partner", None),
    ("not yet", None),
    ("not used", None),
    ("never", None),
    ("abhi nahi", None),
    ("kabhi nahi", None),
    ("no, still waiting", None),
    ("nahi, supplier delayed", None),
    ("नको", "no"),
    ("yes", "yes"),
    ("yes it saved 4 hours", None),
    ("haan, saved fuel", None),
    ("होय", "yes"),
    ("ok, using every day", None),
    ("bought it", None),
    ("did not help at first, now it does", None),
    ("nahi yaar, bahut accha hai", None),
    ("not used to such good results", None),
    ("not bad, sales are up", None),
]
assert len(REPLY_MATRIX_27) == 27

BARE_YES_TOKENS = ("yes", "y", "ok", "okay", "ha", "haan", "han", "hoi", "ho", "yeah", "yep", "हां", "हाँ", "होय", "हो", "✅", "👍")
BARE_NO_TOKENS = ("no", "n", "nahi", "nahin", "na", "nako", "nope", "nah", "नहीं", "नको", "नाही", "❌", "👎")
SENTENCE_NEVER_AUTO: tuple[str, ...] = (
    "did not help at first, now it does",
    "nahi yaar, bahut accha hai",
    "not used to such good results",
    "not bad, sales are up",
    "yes, not yet installed",
    "problem with the motor, it broke",
    "no complaints, it is great",
    "nothing but good",
    "can't live without it",
    "better than nothing",
    "yeah, not yet",
    "nah, still waiting",
    "ho, pan ajun nahi",
    "nako, problem aahe",
)


def _scan_db_for_substring(con, needle: str) -> list[tuple[str, str, str]]:
    """Scan every table and column in SQLite or Postgres for `needle`, returning any (table, col, val) hits."""
    if hasattr(con, "_pg"):
        tbl_rows = db.rows(
            con.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'"
            ).fetchall()
        )
        tables = [r["table_name"] for r in tbl_rows]
    else:
        tbl_rows = db.rows(
            con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        )
        tables = [r["name"] for r in tbl_rows]
    hits: list[tuple[str, str, str]] = []
    for tbl in tables:
        assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tbl), tbl
        for r in db.rows(con.execute(f"SELECT * FROM {tbl}").fetchall()):
            for col, val in r.items():
                if val is not None and needle in str(val):
                    hits.append((tbl, col, str(val)))
    return hits


def run_checkins_suite(con, prefix: str = "ci") -> None:
    tag = f"{prefix}-{uuid.uuid4().hex[:6]}"
    base_num = 919700000000 + (abs(hash(tag)) % 90000) * 100

    # Unit matrix: 27-reply matrix + all bare YES/NO tokens + multi-word sentences
    for reply_txt, expected in REPLY_MATRIX_27:
        got = checkins.parse_checkin_answer(reply_txt)
        assert got == expected, f"parse_checkin_answer({reply_txt!r}) -> {got!r}, expected {expected!r}"
    for tok in BARE_YES_TOKENS:
        assert checkins.parse_checkin_answer(tok) == "yes", tok
        assert checkins.parse_checkin_answer(f"  {tok.upper()}! ") == "yes", tok
    for tok in BARE_NO_TOKENS:
        assert checkins.parse_checkin_answer(tok) == "no", tok
        assert checkins.parse_checkin_answer(f"({tok}).") == "no", tok
    for sent in SENTENCE_NEVER_AUTO:
        assert checkins.parse_checkin_answer(sent) is None, sent

    # Idempotent migrations check + partial unique index check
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

    # Unfunded loser proposal in same paid round is refused — even with a 0-paise 'paid' payout row!
    _assert_pb_error("proposal_not_funded", checkins.create_checkin, con, pool_id, p_loser["id"], "bought", coord["id"])
    zero_pay_id = db.new_id("pay_")
    with db.tx(con):
        con.execute(
            "INSERT INTO payouts (id, round_id, proposal_id, payee_member_id, payee_upi, amount_paise, kind, status, created_at, paid_at) "
            "VALUES (?, ?, ?, ?, ?, 0, 'vendor', 'paid', ?, ?)",
            (zero_pay_id, rnd["id"], p_loser["id"], s2["id"], "zero@okaxis", db.now(), db.now()),
        )
    _assert_pb_error("proposal_not_funded", checkins.create_checkin, con, pool_id, p_loser["id"], "bought", coord["id"])
    with db.tx(con):
        con.execute("DELETE FROM payouts WHERE id=?", (zero_pay_id,))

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

        # Coordinator & treasurer can create check-ins; re-creating while open is idempotent
        ci_bought = checkins.create_checkin(con, pool_id, p_paid["id"], "bought", coord["id"])
        ci_bought_dup = checkins.create_checkin(con, pool_id, p_paid["id"], "bought", tre["id"])
        assert ci_bought_dup["id"] == ci_bought["id"]
        assert con.execute(
            "SELECT COUNT(*) FROM delivery_checkins WHERE proposal_id=? AND kind='bought' AND status='open'",
            (p_paid["id"],),
        ).fetchone()[0] == 1

        # Partial unique index rejects raw duplicate open (proposal_id, kind) insert
        try:
            with db.tx(con):
                con.execute(
                    "INSERT INTO delivery_checkins (id, pool_id, proposal_id, kind, status, created_by, created_at) "
                    "VALUES (?, ?, ?, 'bought', 'open', ?, ?)",
                    (db.new_id("ci_"), pool_id, p_paid["id"], coord["id"], db.now()),
                )
            raise AssertionError("expected unique index violation for duplicate open check-in")
        except Exception:
            pass

        ci_used = checkins.create_checkin(con, pool_id, p_paid["id"], "used", tre["id"])
        assert ci_bought["status"] == "open" and ci_bought["kind"] == "bought"
        assert re.fullmatch(r"ci_[0-9a-f]+", ci_bought["id"])

        # list_checkins returns check-ins oldest-first (created_at, id), optionally filtered by status
        with db.tx(con):
            con.execute("UPDATE delivery_checkins SET created_at = created_at - 10 WHERE id=?", (ci_bought["id"],))
        listed_all = checkins.list_checkins(con, pool_id)
        expected_ids = [ci_bought["id"], ci_used["id"]]
        assert [r["id"] for r in listed_all] == expected_ids
        assert [r["id"] for r in checkins.list_checkins(con, pool_id, status="open")] == expected_ids
        assert checkins.list_checkins(con, pool_id, status="closed") == []

        # Reply guards: unknown check-in, unverified shop, outsider, bad answer, oversized note
        _assert_pb_error("checkin_not_found", checkins.record_reply, con, "ci_000000000000", s1["id"], "yes")
        _assert_pb_error("not_verified", checkins.record_reply, con, ci_bought["id"], s3_unv["id"], "yes")
        _assert_pb_error("not_a_member", checkins.record_reply, con, ci_bought["id"], outsider["id"], "yes")
        _assert_pb_error("bad_checkin_answer", checkins.record_reply, con, ci_bought["id"], s1["id"], "maybe")
        _assert_pb_error("text_too_long", checkins.record_reply, con, ci_bought["id"], s1["id"], "yes", "x" * 501)

        # Control chars stripped; 500-char boundary passes
        rep1 = checkins.record_reply(con, ci_bought["id"], s1["id"], "no", "delay\x00\x07\x1b\u200b\twith <script>alert(1)</script>")
        assert "\x00" not in rep1["note"] and "\x1b" not in rep1["note"] and "\u200b" not in rep1["note"]
        assert rep1["answer"] == "no"

        rep_500 = checkins.record_reply(con, ci_used["id"], s1["id"], "yes", "a" * 500)
        assert len(rep_500["note"]) == 500

        # Idempotent upsert on (checkin_id, node_id): s1_staff updates shop 1's reply
        rep1_upd = checkins.record_reply(con, ci_bought["id"], s1_staff["id"], "yes", "Arrived today <script>alert(9)</script>")
        assert rep1_upd["id"] == rep1["id"]
        assert rep1_upd["answer"] == "yes"
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_bought["id"], s1_app["node_id"])).fetchone()[0] == 1

        # Second shop replies
        rep2 = checkins.record_reply(con, ci_bought["id"], s2["id"], "no", "Still waiting on courier")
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
            "Arrived today", "Still waiting on courier", "Vikram", "Asha", "note",
        ):
            assert forbidden not in summ_blob, f"leaked {forbidden!r} in pool_summary"

        # work.json & public /b/<pool> MUST NOT contain private check-in notes
        r_work = client.get(f"/c/{pool_id}/work.json")
        assert r_work.status_code == 200
        assert "Arrived today" not in r_work.text and "Still waiting on courier" not in r_work.text
        r_board = client.get(f"/b/{pool_id}")
        assert r_board.status_code == 200
        assert "Arrived today" not in r_board.text and "Still waiting on courier" not in r_board.text

        # Vote tab renders quiet collapsed check-ins (2) disclosure with escaped treasurer notes, CLOSE CHECK-IN button, zero shop/phone PII
        r_vote = client.get(f"/c/{pool_id}?tab=vote")
        assert r_vote.status_code == 200
        html_v = r_vote.text
        assert '<details class="disclosure">' in html_v
        assert '<details class="disclosure" open' not in html_v
        assert "check-ins (2)" in html_v
        assert "Shared solar dryer" in html_v
        assert "bought · open · 1 yes · 1 no" in html_v
        assert "used · open · 1 yes · 0 no" in html_v
        assert "Arrived today &lt;script&gt;alert(9)&lt;/script&gt;" in html_v
        assert "<script>alert(9)</script>" not in html_v
        assert "Still waiting on courier" in html_v
        assert f'/c/{pool_id}/checkins/close' in html_v
        assert "Close check-in</button>" in html_v
        assert str(base_num + 11) not in html_v
        ci_disclosure_html = html_v[html_v.index('<details class="disclosure">'):]
        assert "Coastal Bakery" not in ci_disclosure_html
        assert "Mapusa Spice Mill" not in ci_disclosure_html
        assert str(base_num + 11) not in ci_disclosure_html
        assert str(base_num + 12) not in ci_disclosure_html

        # Close check-in via web POST: non-coordinator refused (403), other-pool check-in refused (404), coordinator succeeds (303)
        shop_client = TestClient(web.app, base_url="http://pb.test", follow_redirects=False)
        shop_client.cookies.set("pb", web.signer.dumps({"m": s1["id"]}))
        assert shop_client.post(f"/c/{pool_id}/checkins/close", data={"checkin_id": ci_used["id"]}).status_code == 403
        assert client.post(f"/c/{other_pool_id}/checkins/close", data={"checkin_id": ci_used["id"]}).status_code == 403

        ci_other = checkins.create_checkin(con, other_pool_id, p_other["id"], "bought", other_coord["id"])
        assert client.post(f"/c/{pool_id}/checkins/close", data={"checkin_id": ci_other["id"]}).status_code == 404

        r_cls_web = client.post(f"/c/{pool_id}/checkins/close", data={"checkin_id": ci_used["id"]})
        assert r_cls_web.status_code == 303 and r_cls_web.headers["location"] == f"/c/{pool_id}?tab=vote"
        assert checkins.get_checkin(con, ci_used["id"])["status"] == "closed"

        # Non-coordinator refused in core close_checkin; closed refuses replies
        _assert_pb_error("not_coordinator", checkins.close_checkin, con, ci_bought["id"], s1["id"])
        e_closed = _assert_pb_error("checkin_closed", checkins.record_reply, con, ci_used["id"], s2["id"], "yes")
        assert convo.err_text(e_closed) == convo.ERRORS["checkin_closed"]
        _assert_pb_error("checkin_closed", checkins.record_reply, con, ci_used["id"], s1["id"], "no")

        # Re-opening a closed (proposal, kind) is allowed and per-shop counts stay deduplicated using latest reply!
        ci_used_reopened = checkins.create_checkin(con, pool_id, p_paid["id"], "used", coord["id"])
        assert ci_used_reopened["id"] != ci_used["id"]
        # Shop 1 previously answered 'yes' on ci_used; now answers 'no' on ci_used_reopened -> pool_summary counts Shop 1 ONCE as 'no'
        checkins.record_reply(con, ci_used_reopened["id"], s1["id"], "no", "Stopped using after week 1")
        summ_after_reopen = checkins.pool_summary(con, pool_id)
        ps2 = summ_after_reopen["proposals"][0]
        assert ps2["used"] == {"yes": 0, "no": 1, "total": 1}, ps2

        # ------------------------------------------------------------------
        # WhatsApp journeys:
        # 1) Complete shop journey without typing codes (CHECKIN, idle greeting, buttons, free text)
        # 2) Case-insensitive & punctuation-tolerant CHECKIN <code.> + CHECKIN CLOSE <code.>
        # 3) 23-reply matrix through real WhatsApp message path
        # 4) Sibling check: summary_consent_reply & lead_confirm_reply refuse mixed replies
        # 5) Interview safety during iq / p16 / al_text
        # ------------------------------------------------------------------
        def wa_say_msg(phone: str, member: dict | None, text: str) -> tuple[str, str, str, object]:
            before = len(fake.sent)
            whatsapp.on_text(phone, member["display"] if member else "User", member, text)
            msgs = [m for m in fake.sent[before:] if m[0] == phone]
            assert msgs, f"no reply sent to {phone} for {text!r}"
            return msgs[-1]

        def wa_say(phone: str, member: dict | None, text: str) -> str:
            return wa_say_msg(phone, member, text)[2]

        def wa_tap(phone: str, member: dict | None, bid: str) -> str:
            before = len(fake.sent)
            whatsapp.on_button(phone, member["display"] if member else "User", member, bid)
            msgs = [m for m in fake.sent[before:] if m[0] == phone]
            assert msgs, f"no reply sent to {phone} for button {bid!r}"
            return msgs[-1][2]

        # Non-coordinator cannot open check-in
        r_wa = wa_say(str(base_num + 11), s1, f"CHECKIN {p_paid['id']} impact")
        assert "Only a pool coordinator or treasurer" in r_wa, r_wa

        # Shop 2 sends bare CHECKIN (no code!) -> receives plain-English 'used' question, privacy note, YES/NO buttons, state='checkin'
        msg_s2 = wa_say_msg(str(base_num + 12), s2, "CHECKIN")
        assert msg_s2[1] == "buttons"
        assert "Is your business using Shared solar dryer?" in msg_s2[2], msg_s2[2]
        assert "Your reply and any note are read only by the pool's coordinators and treasurer (only counts are shared publicly)." in msg_s2[2], msg_s2[2]
        btn_ids = [b[0] for b in msg_s2[3]]
        assert btn_ids == [f"ci:{ci_used_reopened['id']}:yes", f"ci:{ci_used_reopened['id']}:no"]
        assert whatsapp.get_state(str(base_num + 12)) == ("checkin", {"checkin_id": ci_used_reopened["id"], "unclear": 0})

        # 1st non-yes/no sentence: validates <=500 chars, saves pending note, sets unclear=1, sends buttons
        r_over = wa_say(str(base_num + 12), s2, "x" * 501)
        assert "longer than the allowed limit" in r_over, r_over
        assert whatsapp.get_state(str(base_num + 12)) == ("checkin", {"checkin_id": ci_used_reopened["id"], "unclear": 0})

        msg_mix = wa_say_msg(str(base_num + 12), s2, "yes, not yet installed")
        assert msg_mix[1] == "buttons"
        assert msg_mix[2] == "Thanks, noted. So is that a yes or a no?", msg_mix[2]
        assert [b[0] for b in msg_mix[3]] == [f"ci:{ci_used_reopened['id']}:yes", f"ci:{ci_used_reopened['id']}:no"]
        assert whatsapp.get_state(str(base_num + 12)) == (
            "checkin",
            {"checkin_id": ci_used_reopened["id"], "unclear": 1, "note": "yes, not yet installed"},
        )
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_used_reopened["id"], s2_app["node_id"])).fetchone()[0] == 0

        # 2nd consecutive non-yes/no sentence appends to the pending note (never drops to menu) and re-sends buttons
        msg_unclear2 = wa_say_msg(str(base_num + 12), s2, "maybe next week")
        assert msg_unclear2[1] == "buttons" and msg_unclear2[2] == "Thanks, noted. So is that a yes or a no?", msg_unclear2
        assert [b[0] for b in msg_unclear2[3]] == [f"ci:{ci_used_reopened['id']}:yes", f"ci:{ci_used_reopened['id']}:no"]
        assert whatsapp.get_state(str(base_num + 12)) == (
            "checkin",
            {"checkin_id": ci_used_reopened["id"], "unclear": 1, "note": "yes, not yet installed maybe next week"},
        )
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_used_reopened["id"], s2_app["node_id"])).fetchone()[0] == 0

        # Exceeding 500 chars on an append replies cleanly WITHOUT wiping the existing pending note!
        r_append_over = wa_say(str(base_num + 12), s2, "z" * 470)
        assert "longer than the allowed limit" in r_append_over, r_append_over
        assert whatsapp.get_state(str(base_num + 12)) == (
            "checkin",
            {"checkin_id": ci_used_reopened["id"], "unclear": 1, "note": "yes, not yet installed maybe next week"},
        )

        # Two messages in a row ("the motor broke twice", "but we fixed it"), then tap YES -> answer="yes" and note has BOTH!
        whatsapp.clear_state(str(base_num + 12))
        wa_say_msg(str(base_num + 12), s2, "CHECKIN")
        m_seq1 = wa_say_msg(str(base_num + 12), s2, "the motor broke twice")
        assert m_seq1[1] == "buttons" and m_seq1[2] == "Thanks, noted. So is that a yes or a no?"
        m_seq2 = wa_say_msg(str(base_num + 12), s2, "but we fixed it")
        assert m_seq2[1] == "buttons" and m_seq2[2] == "Thanks, noted. So is that a yes or a no?"
        assert whatsapp.get_state(str(base_num + 12)) == (
            "checkin",
            {"checkin_id": ci_used_reopened["id"], "unclear": 1, "note": "the motor broke twice but we fixed it"},
        )
        r_seq_tap = wa_tap(str(base_num + 12), s2, f"ci:{ci_used_reopened['id']}:yes")
        assert "Recorded YES" in r_seq_tap and "Note saved" in r_seq_tap
        assert whatsapp.get_state(str(base_num + 12)) == (None, {})
        row_seq = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_used_reopened["id"], s2_app["node_id"])).fetchone())
        assert row_seq["answer"] == "yes" and row_seq["note"] == "the motor broke twice but we fixed it"

        # Tap for ANOTHER check-in (ci_bought) while a note is waiting for ci_used_reopened -> ci_bought MUST NOT get ci_used_reopened's note!
        with db.tx(con):
            con.execute("DELETE FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_used_reopened["id"], s2_app["node_id"]))
        wa_say_msg(str(base_num + 12), s2, "CHECKIN")
        wa_say_msg(str(base_num + 12), s2, "waiting on spare belt")
        # First with ci_bought having an existing note: keeps its own note, NOT "waiting on spare belt"
        r_other_tap = wa_tap(str(base_num + 12), s2, f"ci:{ci_bought['id']}:yes")
        assert f"Recorded YES for check-in {ci_bought['id']}" in r_other_tap and "Existing note kept" in r_other_tap
        row_other_ci = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_bought["id"], s2_app["node_id"])).fetchone())
        assert row_other_ci["answer"] == "yes" and row_other_ci["note"] == "Still waiting on courier"
        # Next with ci_bought having NO reply yet: records note="" (NOT "waiting on spare belt"), while ci_used_reopened's pending note stays intact
        with db.tx(con):
            con.execute("DELETE FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_bought["id"], s2_app["node_id"]))
        r_other_tap2 = wa_tap(str(base_num + 12), s2, f"ci:{ci_bought['id']}:yes")
        assert f"Recorded YES for check-in {ci_bought['id']}" in r_other_tap2 and "Note saved" not in r_other_tap2
        row_other_ci2 = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_bought["id"], s2_app["node_id"])).fetchone())
        assert row_other_ci2["answer"] == "yes" and row_other_ci2["note"] == ""
        assert whatsapp.get_state(str(base_num + 12)) == (
            "checkin",
            {"checkin_id": ci_used_reopened["id"], "unclear": 1, "note": "waiting on spare belt"},
        )
        # Clean up state & restore ci_bought reply for s2
        whatsapp.clear_state(str(base_num + 12))
        checkins.record_reply(con, ci_bought["id"], s2["id"], "no", "Still waiting on courier")

        # SKIP / SKIP CHECKIN twice: exits checkin cleanly, stores ci_skip:<ci_id>:<node_id>:<day> with ZERO phone number
        msg_s2_again = wa_say_msg(str(base_num + 12), s2, "CHECKIN")
        assert msg_s2_again[1] == "buttons" and whatsapp.get_state(str(base_num + 12))[0] == "checkin"
        r_skip_ci = wa_say(str(base_num + 12), s2, "SKIP")
        assert "skipped" in r_skip_ci.lower(), r_skip_ci
        assert whatsapp.get_state(str(base_num + 12)) == (None, {})
        skip_rows = db.rows(
            con.execute("SELECT key, response FROM idempotency WHERE key LIKE ?", (f"ci_skip:{ci_used_reopened['id']}:%",)).fetchall()
        )
        assert len(skip_rows) == 1
        assert skip_rows[0]["key"].startswith(f"ci_skip:{ci_used_reopened['id']}:{s2_app['node_id']}:")
        assert str(base_num + 12) not in skip_rows[0]["key"] and str(base_num + 12) not in skip_rows[0]["response"]
        # SKIP a second time
        wa_say_msg(str(base_num + 12), s2, "CHECKIN")
        r_skip_ci_2 = wa_say(str(base_num + 12), s2, "SKIP")
        assert "skipped" in r_skip_ci_2.lower() and whatsapp.get_state(str(base_num + 12)) == (None, {})
        assert con.execute("SELECT COUNT(*) FROM idempotency WHERE key LIKE ?", (f"ci_skip:{ci_used_reopened['id']}:%",)).fetchone()[0] == 1
        msg_hi_after_skip = wa_say_msg(str(base_num + 12), s2, "hi")
        assert msg_hi_after_skip[1] == "list" and "What would you like to do?" in msg_hi_after_skip[2], msg_hi_after_skip

        # Re-prompt explicitly via CHECKIN, then test SKIP CHECKIN and known commands while in checkin state
        wa_say_msg(str(base_num + 12), s2, "CHECKIN")
        assert whatsapp.get_state(str(base_num + 12))[0] == "checkin"
        r_need_exit = wa_say(str(base_num + 12), s2, "NEED a freezer for fish")
        assert "Thank you, saved." in r_need_exit, r_need_exit
        assert whatsapp.get_state(str(base_num + 12)) == (None, {})
        assert con.execute("SELECT text FROM needs WHERE node_id=? ORDER BY created_at DESC LIMIT 1", (s2_app["node_id"],)).fetchone()["text"] == "a freezer for fish"

        for cmd_txt, expect_substr in (
            ("STATUS", "Coastal Bakery"),
            ("HELP", "What would you like to do?"),
            ("MENU", "What would you like to do?"),
            ("VOTE", "Nothing to vote"),
            ("PROPOSE", "Nothing to propose"),
            ("RECEIPT", "received"),
            ("NO QUOTES", "will not quote"),
        ):
            wa_say_msg(str(base_num + 12), s2, "CHECKIN")
            wa_say_msg(str(base_num + 12), s2, "halfway done")  # even with a pending note, commands exit cleanly!
            assert whatsapp.get_state(str(base_num + 12))[0] == "checkin"
            msg_cmd = wa_say_msg(str(base_num + 12), s2, cmd_txt)
            assert whatsapp.get_state(str(base_num + 12)) == (None, {}), (cmd_txt, whatsapp.get_state(str(base_num + 12)))
            if cmd_txt == "RECEIPT":
                assert "No tick-vote receipt" in msg_cmd[2] or "Shared solar dryer" in msg_cmd[2], msg_cmd
            elif cmd_txt == "NO QUOTES":
                assert "We will not quote anything Coastal Bakery says" in msg_cmd[2], msg_cmd
            else:
                assert expect_substr in msg_cmd[2], (cmd_txt, msg_cmd)

        # FLAG <words>, TALK, CANCEL, STOP, and SKIP CHECKIN from checkin state
        wa_say_msg(str(base_num + 12), s2, "CHECKIN")
        r_flag_exit = wa_say(str(base_num + 12), s2, "FLAG supplier did not deliver yet")
        assert "Recorded" in r_flag_exit and whatsapp.get_state(str(base_num + 12)) == (None, {})

        wa_say_msg(str(base_num + 12), s2, "CHECKIN")
        r_cancel_exit = wa_say(str(base_num + 12), s2, "CANCEL")
        assert "Nothing was saved" in r_cancel_exit and whatsapp.get_state(str(base_num + 12)) == (None, {})

        wa_say_msg(str(base_num + 12), s2, "CHECKIN")
        r_skip2 = wa_say(str(base_num + 12), s2, "SKIP CHECKIN")
        assert "skipped" in r_skip2.lower() and whatsapp.get_state(str(base_num + 12)) == (None, {})

        # Explicit CHECKIN still allows answering, and tapping YES button records YES and clears state
        wa_say_msg(str(base_num + 12), s2, "CHECKIN")
        r_btn = wa_tap(str(base_num + 12), s2, f"ci:{ci_used_reopened['id']}:yes")
        assert "Recorded YES" in r_btn
        assert whatsapp.get_state(str(base_num + 12))[0] is None
        row_s2_u = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_used_reopened["id"], s2_app["node_id"])).fetchone())
        assert row_s2_u["answer"] == "yes"

        # Item 4: typing "YES delivered on Tuesday" then tapping NO button flips answer to "no" AND preserves the note!
        r_typed_note = wa_say(str(base_num + 12), s2, f"CHECKIN {ci_used_reopened['id']} YES delivered on Tuesday")
        assert "Recorded YES" in r_typed_note
        r_btn_flip = wa_tap(str(base_num + 12), s2, f"ci:{ci_used_reopened['id']}:no")
        assert "Recorded NO" in r_btn_flip and "Existing note kept" in r_btn_flip
        row_s2_flip = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_used_reopened["id"], s2_app["node_id"])).fetchone())
        assert row_s2_flip["answer"] == "no"
        assert "delivered on Tuesday" in row_s2_flip["note"]
        # Direct record_reply(..., note=None) preserves note; note="" clears it
        rep_keep = checkins.record_reply(con, ci_used_reopened["id"], s2["id"], "yes", note=None)
        assert rep_keep["answer"] == "yes" and "delivered on Tuesday" in rep_keep["note"]
        rep_clr = checkins.record_reply(con, ci_used_reopened["id"], s2["id"], "yes", "")
        assert rep_clr["note"] == ""

        # Coordinator opens impact check-in via WhatsApp (with zero unsolicited pushes to shops)
        before_open = len(fake.sent)
        r_wa = wa_say(str(base_num + 1), coord, f"CHECKIN {p_paid['id']} impact")
        assert len(fake.sent) == before_open + 1  # ONLY coordinator got a reply; ZERO unsolicited pushes!
        assert "Check-in ci_" in r_wa and "impact" in r_wa, r_wa
        assert "Your reply and any note are read only by the pool's coordinators and treasurer (only counts are shared publicly)." in r_wa, r_wa
        m_ci = re.search(r"(ci_[0-9a-f]+)", r_wa)
        assert m_ci, r_wa
        ci_impact_id = m_ci.group(1)

        # Shop 2 writes an idle greeting ("hi") with no active wa_state -> prompted with unanswered ci_impact_id!
        msg_idle = wa_say_msg(str(base_num + 12), s2, "hi")
        assert msg_idle[1] == "buttons"
        assert "Did Shared solar dryer help your sales or save time?" in msg_idle[2], msg_idle[2]
        assert "Your reply and any note are read only by the pool's coordinators and treasurer (only counts are shared publicly)." in msg_idle[2]
        assert [b[0] for b in msg_idle[3]] == [f"ci:{ci_impact_id}:yes", f"ci:{ci_impact_id}:no"]
        # Voice note as a check-in answer!
        # (a) 1st unclear voice note saves note + asks with buttons -> bare YES/NO voice note records answer & keeps note
        # (b) 2 consecutive unclear voice notes exit cleanly to menu without counting
        orig_transcribe = stt.transcribe
        try:
            voice_transcripts = iter([
                "not bad, sales are up",
                "no",
                "not bad, sales are up",
                "didn't help, still waiting",
            ])
            stt.transcribe = lambda _b, _m: next(voice_transcripts)
            before_v = len(fake.sent)
            whatsapp.on_audio(str(base_num + 12), s2["display"], s2, {"audio": {"id": "aud_1", "mime_type": "audio/ogg"}})
            v_msg1 = fake.sent[before_v:][-1]
            assert v_msg1[1] == "buttons" and v_msg1[2] == "Thanks, noted. So is that a yes or a no?"
            assert whatsapp.get_state(str(base_num + 12)) == (
                "checkin",
                {"checkin_id": ci_impact_id, "unclear": 1, "note": "not bad, sales are up"},
            )
            assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s2_app["node_id"])).fetchone()[0] == 0

            before_v2 = len(fake.sent)
            whatsapp.on_audio(str(base_num + 12), s2["display"], s2, {"audio": {"id": "aud_2", "mime_type": "audio/ogg"}})
            v_msg2 = fake.sent[before_v2:][-1][2]
            assert "Recorded NO" in v_msg2 and "Note saved" in v_msg2
            assert whatsapp.get_state(str(base_num + 12)) == (None, {})
            row_s2_v = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s2_app["node_id"])).fetchone())
            assert row_s2_v["answer"] == "no" and row_s2_v["note"] == "not bad, sales are up"

            # Voice note after a typed note -> appends cleanly and saves both on tap!
            with db.tx(con):
                con.execute("DELETE FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s2_app["node_id"]))
            wa_say_msg(str(base_num + 12), s2, "hi")
            wa_say_msg(str(base_num + 12), s2, "the motor broke twice")
            before_v3 = len(fake.sent)
            whatsapp.on_audio(str(base_num + 12), s2["display"], s2, {"audio": {"id": "aud_3", "mime_type": "audio/ogg"}})
            assert fake.sent[before_v3:][-1][1] == "buttons"
            assert fake.sent[before_v3:][-1][2] == "Thanks, noted. So is that a yes or a no?"
            assert whatsapp.get_state(str(base_num + 12)) == (
                "checkin",
                {"checkin_id": ci_impact_id, "unclear": 1, "note": "the motor broke twice not bad, sales are up"},
            )
            before_v4 = len(fake.sent)
            whatsapp.on_audio(str(base_num + 12), s2["display"], s2, {"audio": {"id": "aud_4", "mime_type": "audio/ogg"}})
            assert fake.sent[before_v4:][-1][2] == "Thanks, noted. So is that a yes or a no?"
            assert whatsapp.get_state(str(base_num + 12)) == (
                "checkin",
                {"checkin_id": ci_impact_id, "unclear": 1, "note": "the motor broke twice not bad, sales are up didn't help, still waiting"},
            )
            r_v_tap = wa_tap(str(base_num + 12), s2, f"ci:{ci_impact_id}:yes")
            assert "Recorded YES" in r_v_tap and "Note saved" in r_v_tap
            row_s2_va = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s2_app["node_id"])).fetchone())
            assert row_s2_va["answer"] == "yes"
            assert row_s2_va["note"] == "the motor broke twice not bad, sales are up didn't help, still waiting"
        finally:
            stt.transcribe = orig_transcribe

        # Free-text sentence ("not yet") in checkin state -> asks with buttons, saves note, tap NO records NO + keeps note
        with db.tx(con):
            con.execute("DELETE FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s2_app["node_id"]))
        wa_say_msg(str(base_num + 12), s2, "hi")
        msg_free = wa_say_msg(str(base_num + 12), s2, "not yet")
        assert msg_free[1] == "buttons" and msg_free[2] == "Thanks, noted. So is that a yes or a no?"
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s2_app["node_id"])).fetchone()[0] == 0
        r_tap_free = wa_tap(str(base_num + 12), s2, f"ci:{ci_impact_id}:no")
        assert "Recorded NO" in r_tap_free and "Note saved" in r_tap_free
        assert whatsapp.get_state(str(base_num + 12)) == (None, {})
        row_s2_imp = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s2_app["node_id"])).fetchone())
        assert row_s2_imp["answer"] == "no" and row_s2_imp["note"] == "not yet"

        # Item 3: "problem ..." during a check-in is a note, NOT a flag/alarm!
        alarms_before = con.execute("SELECT COUNT(*) FROM alarms WHERE pool_id=?", (pool_id,)).fetchone()[0]
        with db.tx(con):
            con.execute("DELETE FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s2_app["node_id"]))
        wa_say_msg(str(base_num + 12), s2, "hi")
        msg_prob = wa_say_msg(str(base_num + 12), s2, "problem with the motor, it broke")
        assert msg_prob[1] == "buttons" and msg_prob[2] == "Thanks, noted. So is that a yes or a no?", msg_prob
        assert [b[0] for b in msg_prob[3]] == [f"ci:{ci_impact_id}:yes", f"ci:{ci_impact_id}:no"]
        assert con.execute("SELECT COUNT(*) FROM alarms WHERE pool_id=?", (pool_id,)).fetchone()[0] == alarms_before
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s2_app["node_id"])).fetchone()[0] == 0
        r_prob_no = wa_tap(str(base_num + 12), s2, f"ci:{ci_impact_id}:no")
        assert "Recorded NO" in r_prob_no and "Note saved" in r_prob_no
        assert con.execute("SELECT COUNT(*) FROM alarms WHERE pool_id=?", (pool_id,)).fetchone()[0] == alarms_before
        row_s2_prob = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s2_app["node_id"])).fetchone())
        assert row_s2_prob["answer"] == "no" and row_s2_prob["note"] == "problem with the motor, it broke"
        # Explicit ALARM during check-in STILL creates an alarm and exits checkin state
        wa_say_msg(str(base_num + 12), s2, "CHECKIN")
        r_al_exit = wa_say(str(base_num + 12), s2, "ALARM vendor delivered wrong part")
        assert "Recorded" in r_al_exit and whatsapp.get_state(str(base_num + 12)) == (None, {})
        assert con.execute("SELECT COUNT(*) FROM alarms WHERE pool_id=?", (pool_id,)).fetchone()[0] == alarms_before + 1

        # Also verify 'bought' plain-English question wording
        assert whatsapp._checkin_question(ci_bought, "Shared solar dryer") == "Did the group buy Shared solar dryer?"

        # Coordinator bad kind & unfunded proposal messages
        assert "bought, used, or impact" in wa_say(str(base_num + 1), coord, f"CHECKIN {p_paid['id']} nope")
        assert "hasn't been funded" in wa_say(str(base_num + 1), coord, f"CHECKIN {p_loser['id']} impact")

        # Drive ALL 27 replies + "problem with the motor, it broke" through the real WhatsApp checkin state path!
        # Every multi-word sentence is asked "Thanks, noted. So is that a yes or a no?" and NEVER counted until tapped or bare YES/NO!
        for reply_txt, expected in REPLY_MATRIX_27 + [("problem with the motor, it broke", None)]:
            with db.tx(con):
                con.execute("DELETE FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s1_app["node_id"]))
            wa_say_msg(str(base_num + 11), s1, "CHECKIN")
            msg_mat = wa_say_msg(str(base_num + 11), s1, reply_txt)
            cur_row = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s1_app["node_id"])).fetchone())
            if expected is None:
                assert msg_mat[1] == "buttons" and msg_mat[2] == "Thanks, noted. So is that a yes or a no?", (reply_txt, msg_mat)
                assert [b[0] for b in msg_mat[3]] == [f"ci:{ci_impact_id}:yes", f"ci:{ci_impact_id}:no"]
                assert cur_row is None, f"sentence {reply_txt!r} was prematurely counted as {cur_row}"
                # Now bare YES or tap completes it and keeps the sentence as note
                r_fin = wa_say(str(base_num + 11), s1, "yes")
                assert "Recorded YES" in r_fin and "Note saved" in r_fin
                fin_row = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s1_app["node_id"])).fetchone())
                assert fin_row["answer"] == "yes" and fin_row["note"] == " ".join(reply_txt.split())
            else:
                assert f"Recorded {expected.upper()}" in msg_mat[2], (reply_txt, msg_mat)
                assert cur_row is not None and cur_row["answer"] == expected
                assert cur_row["note"] == ""

        # All bare YES/NO tokens in listed languages work directly in checkin state (including Marathi/English bare words)
        for tok in BARE_YES_TOKENS + BARE_NO_TOKENS:
            with db.tx(con):
                con.execute("DELETE FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s1_app["node_id"]))
            wa_say_msg(str(base_num + 11), s1, "CHECKIN")
            want = "yes" if tok in BARE_YES_TOKENS else "no"
            r_tok = wa_say(str(base_num + 11), s1, tok)
            assert f"Recorded {want.upper()}" in r_tok, (tok, r_tok)
            saved_tok = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s1_app["node_id"])).fetchone())
            assert saved_tok and saved_tok["answer"] == want, (tok, saved_tok)

        # Case-insensitive + punctuation-stripped code works cleanly (`Checkin Ci_xxx, haan saved fuel`)
        r_case = wa_say(str(base_num + 11), s1, f"Checkin {ci_impact_id.capitalize()}, haan, saved fuel")
        assert "Recorded YES" in r_case and "Note saved" in r_case
        row_s1 = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s1_app["node_id"])).fetchone())
        assert row_s1["answer"] == "yes" and row_s1["note"] == "saved fuel"

        # Unclear answer leaves DB untouched
        r_unclear = wa_say(str(base_num + 12), s2, f"CHECKIN {ci_impact_id} maybe")
        assert "Reply CHECKIN" in r_unclear or "reply CHECKIN" in r_unclear, r_unclear
        row_s2 = db.row(con.execute("SELECT * FROM checkin_replies WHERE checkin_id=? AND node_id=?", (ci_impact_id, s2_app["node_id"])).fetchone())
        assert row_s2["answer"] == "no"

        # Oversized note & unverified shop & closed check-in via WhatsApp
        r_long = wa_say(str(base_num + 12), s2, f"CHECKIN {ci_impact_id} yes " + ("z" * 501))
        assert "longer than the allowed limit" in r_long, r_long
        r_unv = wa_say(str(base_num + 13), s3_unv, f"CHECKIN {ci_impact_id} yes")
        assert "verified" in r_unv.lower(), r_unv
        r_cls = wa_say(str(base_num + 12), s2, f"CHECKIN {ci_used['id']} yes")
        assert "closed" in r_cls.lower(), r_cls

        # CHECKIN CLOSE <code.> (non-coordinator refused, coordinator succeeds case-insensitively with punctuation)
        r_cls_bad = wa_say(str(base_num + 11), s1, f"CHECKIN CLOSE {ci_used_reopened['id']}")
        assert "Only a pool coordinator or treasurer" in r_cls_bad, r_cls_bad
        r_cls_ok = wa_say(str(base_num + 1), coord, f"CHECKIN CLOSE {ci_used_reopened['id'].upper()}.")
        assert f"Closed check-in {ci_used_reopened['id']}" in r_cls_ok, r_cls_ok
        assert checkins.get_checkin(con, ci_used_reopened["id"])["status"] == "closed"

        # Sibling check: summary_consent_reply & lead_confirm_reply refuse mixed replies AND behave cleanly on SKIP & NEED
        iv_sib = db.new_id("iv_")
        ts_sib = db.now()
        with db.tx(con):
            con.execute(
                """INSERT INTO interviews
                   (id, pool_id, node_id, member_id, status, rehearsal, model, read_model,
                    sliders_before, reading_first, reading, confirmed, salience, revisions, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    iv_sib, pool_id, s1_app["node_id"], s1["id"], "confirmed", 0, "fake-model", "fake-model",
                    None, None, None, json.dumps({"kind": "three_moves", "open": ["Shared spice packaging room."]}),
                    None, 0, ts_sib, ts_sib,
                ),
            )
            con.execute(
                "INSERT INTO interview_turns (id, interview_id, n, role, text, via, created_at) VALUES (?,?,?,?,?,?,?)",
                (db.new_id("it_"), iv_sib, 0, "owner", "Shared spice packaging room.", "text", ts_sib),
            )
        sm_sib = whatsapp.offer_summary_consent(
            str(base_num + 11), s1, iv_sib, ask_fn=lambda _: {"public_summary": "Shared spice packaging room."}
        )
        needs_before_sc = con.execute("SELECT COUNT(*) FROM needs WHERE node_id=?", (s1_app["node_id"],)).fetchone()[0]
        for mixed in ("yes, not yet", "haan nahi", "NEED shared awning"):
            r_sc = wa_say(str(base_num + 11), s1, mixed)
            assert "reply SHARE" in r_sc, r_sc
            assert whatsapp.get_state(str(base_num + 11))[0] == "summary_consent"
            assert agent_drafting.get_summary(con, sm_sib["id"])["status"] == "pending_consent"
        assert con.execute("SELECT COUNT(*) FROM needs WHERE node_id=?", (s1_app["node_id"],)).fetchone()[0] == needs_before_sc
        # SKIP declines summary cleanly; approve a fresh summary for lead_confirm check
        assert "keep it private" in wa_say(str(base_num + 11), s1, "SKIP")
        assert agent_drafting.get_summary(con, sm_sib["id"])["status"] == "declined"
        assert whatsapp.get_state(str(base_num + 11)) == (None, {})
        iv_sib2 = db.new_id("iv_")
        with db.tx(con):
            con.execute(
                """INSERT INTO interviews
                   (id, pool_id, node_id, member_id, status, rehearsal, model, read_model,
                    sliders_before, reading_first, reading, confirmed, salience, revisions, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    iv_sib2, pool_id, s1_app["node_id"], s1["id"], "confirmed", 0, "fake-model", "fake-model",
                    None, None, None, json.dumps({"kind": "three_moves", "open": ["Shared spice packaging room."]}),
                    None, 0, ts_sib + 1, ts_sib + 1,
                ),
            )
            con.execute(
                "INSERT INTO interview_turns (id, interview_id, n, role, text, via, created_at) VALUES (?,?,?,?,?,?,?)",
                (db.new_id("it_"), iv_sib2, 0, "owner", "Shared spice packaging room.", "text", ts_sib + 1),
            )
        sm_sib2 = whatsapp.offer_summary_consent(
            str(base_num + 11), s1, iv_sib2, ask_fn=lambda _: {"public_summary": "Shared spice packaging room."}
        )
        assert "We will use the sentence" in wa_say(str(base_num + 11), s1, "share")

        rnd_sib = core.open_round(con, pool_id, 100_000)
        made_sib = agent_drafting.synthesize_drafts(
            con, pool_id, rnd_sib["id"],
            ask_fn=lambda _: [{"title": "Packaging room", "text": "Shared packaging space.", "cost_paise": 40_000, "usage_rule": "Equal access", "source_summary_ids": [sm_sib2["id"]]}],
        )
        dr_sib = made_sib[0]
        wa_say(str(base_num + 11), s1, f"LEAD YES {dr_sib['id']}")
        assert whatsapp.get_state(str(base_num + 11))[0] == "lead_confirm"
        for mixed in ("yes, not yet", "haan nahi", "NEED shared awning", "SKIP"):
            r_lc = wa_say(str(base_num + 11), s1, mixed)
            assert "Reply YES to lead" in r_lc, r_lc
            assert whatsapp.get_state(str(base_num + 11))[0] == "lead_confirm"
            assert agent_drafting.get_draft(con, dr_sib["id"])["lead_consented_by"] is None
        assert con.execute("SELECT COUNT(*) FROM needs WHERE node_id=?", (s1_app["node_id"],)).fetchone()[0] == needs_before_sc
        whatsapp.clear_state(str(base_num + 11))

        # Item 3 additional: SKIP SUMMARY, LEAD YES, TALK, and STOP exit checkin state cleanly
        ci_extra = checkins.create_checkin(con, pool_id, p_paid["id"], "used", coord["id"])
        wa_say_msg(str(base_num + 11), s1, "CHECKIN")
        assert whatsapp.get_state(str(base_num + 11))[0] == "checkin"
        assert f"Draft: {dr_sib['title']}" in wa_say(str(base_num + 11), s1, f"LEAD YES {dr_sib['id']}")
        assert whatsapp.get_state(str(base_num + 11))[0] == "lead_confirm"
        whatsapp.clear_state(str(base_num + 11))
        wa_say_msg(str(base_num + 11), s1, "CHECKIN")
        assert whatsapp.get_state(str(base_num + 11))[0] == "checkin"
        assert "will not use your sentence" in wa_say(str(base_num + 11), s1, f"SKIP SUMMARY {sm_sib2['id']}").lower()
        assert whatsapp.get_state(str(base_num + 11)) == (None, {})
        # TALK exits checkin state cleanly
        orig_talk_model = interview.model
        try:
            interview.model = lambda *a, **kw: json.dumps({"say": "Tell me more."})
            wa_say_msg(str(base_num + 11), s1, "CHECKIN")
            assert whatsapp.get_state(str(base_num + 11))[0] == "checkin"
            r_talk_exit = wa_say(str(base_num + 11), s1, "TALK")
            assert "Commons" in r_talk_exit or "to go" in r_talk_exit, r_talk_exit
            assert whatsapp.get_state(str(base_num + 11))[0] in ("p16", "iq")
            whatsapp.clear_state(str(base_num + 11))
        finally:
            interview.model = orig_talk_model
        # STOP exits checkin state cleanly and opts out; restore wa_opt_in_at after
        wa_say_msg(str(base_num + 11), s1, "CHECKIN")
        assert whatsapp.get_state(str(base_num + 11))[0] == "checkin"
        wa_say(str(base_num + 11), s1, "STOP")
        assert whatsapp.get_state(str(base_num + 11)) == (None, {})
        with db.tx(con):
            con.execute("UPDATE members SET wa_opt_in_at=? WHERE id=?", (db.now(), s1["id"]))
        # Multi-checkin skip: skipping ci_extra today lets idle "hi" offer the other open check-in (or menu if none), and tomorrow re-offers ci_extra
        wa_say_msg(str(base_num + 11), s1, "CHECKIN")
        wa_say(str(base_num + 11), s1, "SKIP")
        assert wa_say_msg(str(base_num + 11), s1, "hi")[1] == "list"
        orig_db_now = db.now
        try:
            db.now = lambda: orig_db_now() + 86400
            msg_next_day = wa_say_msg(str(base_num + 11), s1, "hi")
            assert msg_next_day[1] == "buttons" and ci_extra["id"] in msg_next_day[3][0][0]
            whatsapp.clear_state(str(base_num + 11))
        finally:
            db.now = orig_db_now
        checkins.close_checkin(con, ci_extra["id"], coord["id"])

        # Item 5 regression: voted denominator on /c/<pool>?tab=vote uses verified shops (never 3/0 voted when WA opted-out)
        p_vote_pool = f"{tag}-vdenom"
        core.create_node(con, p_vote_pool, "Voted Denom Commons", kind="pool", pool_vote="nodes", pool_ratify="majority")
        vc = core.upsert_member(con, verified_by="whatsapp", wa_phone=str(base_num + 40), display="V Coord")
        core.join_node(con, p_vote_pool, vc["id"], role="coordinator", auto_active=True)
        _, vs1 = _register_shop(con, p_vote_pool, "Shop Alpha", "Al", str(base_num + 41), verifier=vc)
        _, vs2 = _register_shop(con, p_vote_pool, "Shop Beta", "Be", str(base_num + 42), verifier=vc)
        v_rnd = core.open_round(con, p_vote_pool, 100_000)
        vp1 = core.add_proposal(con, v_rnd["id"], vs1["id"], title="Dryer V", text="Dryer.", ideal_paise=40_000, lead_id=vs1["id"])
        core.freeze_proposals(con, v_rnd["id"], ballot_kind="ticks")
        tick_ballot.submit_tick_ballot(con, v_rnd["id"], vs1["id"], [vp1["id"]])
        tick_ballot.submit_tick_ballot(con, v_rnd["id"], vs2["id"], [vp1["id"]])
        vc_client = TestClient(web.app, base_url="http://pb.test", follow_redirects=False)
        vc_client.cookies.set("pb", web.signer.dumps({"m": vc["id"]}))
        r_vd = vc_client.get(f"/c/{p_vote_pool}?tab=vote")
        assert r_vd.status_code == 200
        assert "2/2 verified" in r_vd.text and "2/2 voted" in r_vd.text and "2/0 voted" not in r_vd.text, r_vd.text
        assert '<div class="row__muted-num">2/2</div>' in r_vd.text

        # Interview-answer safety: "Checkin with my supplier" MUST NOT be swallowed in iq / p16 / al_text
        q_open = intake.ask(con, pool_id, "What is delaying deliveries?", coord["id"])
        whatsapp.set_state(str(base_num + 11), "iq", {"pool": pool_id, "node": s1_app["node_id"], "q": q_open["id"], "skip": []})
        wa_say(str(base_num + 11), s1, "Checkin with my supplier takes two hours")
        ans_iq = db.row(con.execute("SELECT * FROM intake_answers WHERE question_id=? AND node_id=?", (q_open["id"], s1_app["node_id"])).fetchone())
        assert ans_iq and ans_iq["text"] == "Checkin with my supplier takes two hours", ans_iq
        q_open2 = intake.ask(con, pool_id, "Any other barrier?", coord["id"])
        whatsapp.set_state(str(base_num + 11), "iq", {"pool": pool_id, "node": s1_app["node_id"], "q": q_open2["id"], "skip": []})
        wa_say(str(base_num + 11), s1, f"CHECKIN {p_paid['id']} bought")
        ans_iq2 = db.row(con.execute("SELECT * FROM intake_answers WHERE question_id=? AND node_id=?", (q_open2["id"], s1_app["node_id"])).fetchone())
        assert ans_iq2 and ans_iq2["text"] == f"CHECKIN {p_paid['id']} bought", ans_iq2
        q_open3 = intake.ask(con, pool_id, "Third question?", coord["id"])
        whatsapp.set_state(str(base_num + 11), "iq", {"pool": pool_id, "node": s1_app["node_id"], "q": q_open3["id"], "skip": []})
        r_mid = wa_say(str(base_num + 11), s1, f"CHECKIN {ci_impact_id} yes arrived")
        assert "Recorded YES" in r_mid and whatsapp.get_state(str(base_num + 11))[0] == "iq"
        whatsapp.clear_state(str(base_num + 11))

        whatsapp.set_state(str(base_num + 12), "al_text", {})
        wa_say(str(base_num + 12), s2, "Checkin with my supplier was delayed")
        al_texts = {r["text"] for r in db.rows(con.execute("SELECT text FROM alarms WHERE pool_id=? AND node_id=?", (pool_id, s2_app["node_id"])).fetchall())}
        assert "Checkin with my supplier was delayed" in al_texts, al_texts
        whatsapp.clear_state(str(base_num + 12))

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
        # Two shops sharing one phone + FK & wipe safety (zero phone leak!)
        # ------------------------------------------------------------------
        shared_phone = str(base_num + 50)
        sh_pool = f"{tag}-shared"
        core.create_node(con, sh_pool, "Shared Phone Commons", kind="pool", pool_vote="nodes")
        sh_coord = core.upsert_member(con, verified_by="whatsapp", wa_phone=str(base_num + 51), display="Shared Coord")
        core.join_node(con, sh_pool, sh_coord["id"], role="coordinator", auto_active=True)
        sh_a = f"{sh_pool}/shop-alpha"
        sh_b = f"{sh_pool}/shop-beta"
        core.create_node(con, sh_a, "Shop Alpha Shared", kind="group", parent_id=sh_pool, ratify_pct=51)
        core.create_node(con, sh_b, "Shop Beta Shared", kind="group", parent_id=sh_pool, ratify_pct=51)
        shared_m = core.upsert_member(con, verified_by="whatsapp", wa_phone=shared_phone, display="Dual Owner")
        core.join_node(con, sh_a, shared_m["id"], role="coordinator", auto_active=True)
        core.join_node(con, sh_b, shared_m["id"], role="coordinator", auto_active=True)
        sh_rnd = core.open_round(con, sh_pool, 50_000)
        sh_prop = core.add_proposal(con, sh_rnd["id"], shared_m["id"], title="Shared Grinder", text="Grinder.", ideal_paise=20_000, lead_id=shared_m["id"])
        with db.tx(con):
            con.execute("UPDATE proposals SET status='paid' WHERE id=?", (sh_prop["id"],))
        sh_ci = checkins.create_checkin(con, sh_pool, sh_prop["id"], "bought", sh_coord["id"])
        # Shared phone skips once (recorded under sh_a, zero phone number), then answers once (counts 1, not 2!)
        wa_say_msg(shared_phone, shared_m, "CHECKIN")
        wa_say(shared_phone, shared_m, "SKIP")
        sh_skip_rows = db.rows(con.execute("SELECT key, response FROM idempotency WHERE key LIKE ?", (f"ci_skip:{sh_ci['id']}:%",)).fetchall())
        assert len(sh_skip_rows) == 1 and f":{sh_a}:" in sh_skip_rows[0]["key"]
        assert shared_phone not in sh_skip_rows[0]["key"]
        assert wa_say_msg(shared_phone, shared_m, "hi")[1] == "list"
        wa_say_msg(shared_phone, shared_m, "CHECKIN")
        assert "Recorded YES" in wa_say(shared_phone, shared_m, "yes")
        assert checkins.pool_summary(con, sh_pool)["proposals"][0]["bought"] == {"yes": 1, "no": 0, "total": 1}
        # Removing sh_a deletes sh_a's ci_skip & reply while keeping shared_m's phone (still in sh_b), then sh_b can answer!
        wipe_businesses.remove_business(con, sh_a)
        assert con.execute("SELECT COUNT(*) FROM idempotency WHERE key LIKE ?", (f"ci_skip:%:{sh_a}:%",)).fetchone()[0] == 0
        assert checkins.pool_summary(con, sh_pool)["proposals"][0]["bought"] == {"yes": 0, "no": 0, "total": 0}
        assert db.row(con.execute("SELECT wa_phone FROM members WHERE id=?", (shared_m["id"],)).fetchone())["wa_phone"] == shared_phone
        wa_say_msg(shared_phone, shared_m, "CHECKIN")
        assert "Recorded NO" in wa_say(shared_phone, shared_m, "no")
        assert checkins.pool_summary(con, sh_pool)["proposals"][0]["bought"] == {"yes": 0, "no": 1, "total": 1}

        # FK & wipe safety: remove_business, wipe, and demo.wipe — plus full DB scan for removed shop's phone!
        checkins.close_checkin(con, ci_impact_id, coord["id"])
        core.join_node(con, pool_id, s1["id"], role="coordinator", auto_active=True)
        ci_by_s1 = checkins.create_checkin(con, pool_id, p_paid["id"], "impact", s1["id"])
        checkins.record_reply(con, ci_by_s1["id"], s1["id"], "yes", "s1 reply")
        checkins.record_reply(con, ci_by_s1["id"], s2["id"], "yes", "s2 reply on s1 proposal")
        with db.tx(con):
            con.execute("DELETE FROM memberships WHERE node_id=? AND member_id=?", (pool_id, s1["id"]))

        # Have s1 skip an open check-in (and leave wa_state set) before removal, then remove s1_app and s1_staff's shop link
        ci_skip_rm = checkins.create_checkin(con, pool_id, p_paid["id"], "impact", coord["id"])
        wa_say_msg(str(base_num + 11), s1, "CHECKIN")
        wa_say(str(base_num + 11), s1, "SKIP")
        assert con.execute("SELECT COUNT(*) FROM idempotency WHERE key LIKE ?", (f"ci_skip:{ci_skip_rm['id']}:{s1_app['node_id']}:%",)).fetchone()[0] == 1
        wa_say_msg(str(base_num + 11), s1, "CHECKIN")  # also put s1 in wa_state before remove_business

        rm_res = wipe_businesses.remove_business(con, s1_app["node_id"])
        assert rm_res["removed"] == s1_app["node_id"]
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE node_id=?", (s1_app["node_id"],)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM idempotency WHERE key LIKE ?", (f"ci_skip:%:{s1_app['node_id']}:%",)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE node_id=?", (s2_app["node_id"],)).fetchone()[0] >= 1
        assert db.row(con.execute("SELECT created_by FROM delivery_checkins WHERE id=?", (ci_by_s1["id"],)).fetchone())["created_by"] is None
        # Full DB scan: removed shop's phone number MUST appear nowhere (0 hits across EVERY table!)
        s1_phone = str(base_num + 11)
        phone_hits = _scan_db_for_substring(con, s1_phone)
        assert phone_hits == [], f"removed shop phone {s1_phone} leaked in DB: {phone_hits}"

        wipe_res = wipe_businesses.wipe(con, pool_id)
        assert wipe_res["businesses"] >= 1
        assert con.execute("SELECT COUNT(*) FROM delivery_checkins WHERE pool_id=?", (pool_id,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE checkin_id IN (?, ?, ?)", (ci_bought["id"], ci_used["id"], ci_impact_id)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM idempotency WHERE key LIKE ?", (f"ci_skip:{ci_used_reopened['id']}:%",)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM idempotency WHERE key LIKE ?", (f"ci_skip:{ci_skip_rm['id']}:%",)).fetchone()[0] == 0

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
        whatsapp._mark_checkin_skipped(d_ci["id"], d_shop_id)
        demo.wipe(con, demo_pool)
        assert con.execute("SELECT COUNT(*) FROM delivery_checkins WHERE pool_id=?", (demo_pool,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM checkin_replies WHERE checkin_id=?", (d_ci["id"],)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM idempotency WHERE key LIKE ?", (f"ci_skip:{d_ci['id']}:%",)).fetchone()[0] == 0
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
    print("SQLITE CHECKINS OK · 27-reply bare parser · unique open index · per-shop dedup · no-code WA journey · zero-phone skip · problem-as-note · wipe FK")

    pg_url = os.environ.get("DATABASE_URL")
    if pg_url:
        pg_con = db.connect(pg_url)
        try:
            run_checkins_suite(pg_con, prefix="pg")
        finally:
            pg_con.close()
        print("PG CHECKINS OK · 27-reply bare parser · unique open index · per-shop dedup · no-code WA journey · zero-phone skip · problem-as-note · wipe FK")
    else:
        print("PG SKIPPED · DATABASE_URL unset (Postgres 16 checkins test skipped)")
