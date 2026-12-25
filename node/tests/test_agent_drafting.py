"""Tests for Release 4: 2-Agent 'Shop-as-Privacy-Filter' drafting and coordinator approval gate.

Covers:
1. Agent 1 (`propose_public_summary`): confirmed non-rehearsal interview only, `ai_unavailable` when offline
   (never copies raw transcript), `ask_fn` + `interview._ask` seam, idempotency on `interview_id`.
2. Shop Consent (`confirm_public_summary`, `decline_public_summary`): active verified shop member only
   (refuses other shops, pool coordinator, pending members, unverified shops), edit & confirm, decline.
3. Agent 2 (`synthesize_drafts`): structural privacy filter (unapproved, declined, and rehearsal interviews
   NEVER reach Agent 2 or `idea_drafts`), zero `[redacted]` mangling on ordinary titles
   ("Pay monthly for a shared van", "WhatsApp ordering for all shops"), deduplication on repeat runs.
4. Coordinator Approval Gate (`record_lead_consent`, `approve_draft`, `reject_draft`):
   verified leader check, `bad_amounts` when `min_paise > cost_paise`, empty/placeholder field checks,
   atomic approve into `proposals`, crash mid-approve rollback, reject-after-approve refusal,
   and concurrent double-approve creating exactly 1 proposal.
5. Postgres 16 execution when `DATABASE_URL` is set.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from publicbank import agent_drafting, core, db, interview  # noqa: E402


def _assert_pb_error(code: str, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
        raise AssertionError(f"expected PBError({code!r}), succeeded instead")
    except core.PBError as e:
        assert e.code == code, f"expected {code!r}, got {e.code!r} ({e.detail})"
        return e


def _make_shop(con, pool_id: str, name: str, phone: str, *, verified_by: str | None = None) -> tuple[dict, dict]:
    app = core.apply(con, pool_id, business=name, applicant="Owner " + name, role="owner", phone=phone)
    owner = core.enter_from_application(con, app["id"])
    if verified_by:
        core.verify_application(con, app["id"], verified_by)
    with db.tx(con):
        con.execute("UPDATE nodes SET charter_at=? WHERE id=?", (db.now(), app["node_id"]))
    return core.get_node(con, app["node_id"]), owner


def _make_interview(
    con,
    pool_id: str,
    node_id: str | None,
    member_id: str,
    *,
    transcript: str,
    confirmed: dict | None = None,
    status: str = "confirmed",
    rehearsal: int = 0,
) -> str:
    iv_id = db.new_id("iv_")
    ts = db.now()
    with db.tx(con):
        con.execute(
            """INSERT INTO interviews
               (id, pool_id, node_id, member_id, status, rehearsal, model, read_model,
                sliders_before, reading_first, reading, confirmed, salience, revisions, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                iv_id,
                pool_id,
                node_id,
                member_id,
                status,
                rehearsal,
                "fake-model",
                "fake-model",
                None,
                None,
                None,
                json.dumps(confirmed or {"kind": "three_moves", "open": [transcript]}),
                None,
                0,
                ts,
                ts,
            ),
        )
        con.execute(
            "INSERT INTO interview_turns (id, interview_id, n, role, text, via, created_at) VALUES (?,?,?,?,?,?,?)",
            (db.new_id("it_"), iv_id, 0, "owner", transcript, "text", ts),
        )
    return iv_id


def run_suite(con, *, prefix: str) -> None:
    pool_id = f"{prefix}-pool"
    core.create_node(con, pool_id, "Goa Commons", kind="pool", pool_vote="nodes", cosign_min=0)
    coord = core.upsert_member(con, verified_by="coordinator", wa_phone=f"9198{abs(hash(prefix + 'c')) % 10**8:08d}", display="Coord")
    core.join_node(con, pool_id, coord["id"], role="coordinator", auto_active=True)
    rnd = core.open_round(con, pool_id, 500000_00)

    shop_a, owner_a = _make_shop(con, pool_id, "Mapusa Fish & Ice", f"9197{abs(hash(prefix + 'a')) % 10**8:08d}", verified_by=coord["id"])
    shop_b, owner_b = _make_shop(con, pool_id, "Morjim Artisan Bakery", f"9196{abs(hash(prefix + 'b')) % 10**8:08d}", verified_by=coord["id"])
    shop_c, owner_c = _make_shop(con, pool_id, "Siolim Spice & Pickle", f"9195{abs(hash(prefix + 'c')) % 10**8:08d}", verified_by=coord["id"])
    shop_u, owner_u = _make_shop(con, pool_id, "Unverified Shop", f"9194{abs(hash(prefix + 'u')) % 10**8:08d}", verified_by=None)
    outsider = core.upsert_member(con, verified_by="whatsapp", wa_phone=f"9193{abs(hash(prefix + 'o')) % 10**8:08d}", display="Outsider")

    pending_staff = core.upsert_member(con, verified_by="whatsapp", wa_phone=f"9192{abs(hash(prefix + 'p')) % 10**8:08d}", display="Pending")
    core.join_node(con, shop_a["id"], pending_staff["id"], role="member", auto_active=False)

    # --- 1. Agent 1: offline failure + interview guards + ask_fn + idempotency ---
    secret_a = "Every afternoon ice melts and we lose 40,000. Call Ramesh Naik on 98221 55555. Shared cold storage near Mapusa market."
    secret_b = "Pay monthly for a shared van would save everyone. Also my UPI is morjim.bakery@upi."
    secret_c = "WhatsApp ordering for all shops would cut cost 30%. Contact cousin Suresh at 98221.44444."
    secret_rehearsal = "Rehearsal secret 77777 should never reach drafting."

    iv_open = _make_interview(con, pool_id, shop_a["id"], owner_a["id"], transcript="still talking", status="open")
    iv_rehearsal = _make_interview(con, pool_id, None, coord["id"], transcript=secret_rehearsal, status="confirmed", rehearsal=1)
    iv_a = _make_interview(con, pool_id, shop_a["id"], owner_a["id"], transcript=secret_a)
    iv_b = _make_interview(con, pool_id, shop_b["id"], owner_b["id"], transcript=secret_b)
    iv_c = _make_interview(con, pool_id, shop_c["id"], owner_c["id"], transcript=secret_c)

    _assert_pb_error("interview_not_found", agent_drafting.propose_public_summary, con, "iv_missing")
    _assert_pb_error("interview_not_confirmed", agent_drafting.propose_public_summary, con, iv_open)
    _assert_pb_error("rehearsal_interview", agent_drafting.propose_public_summary, con, iv_rehearsal)

    orig_model = interview.model
    orig_key = os.environ.pop("ANTHROPIC_API_KEY", None)
    try:
        interview.model = interview._call
        assert not interview.available()
        _assert_pb_error("ai_unavailable", agent_drafting.propose_public_summary, con, iv_a)
        assert agent_drafting.list_summaries(con, pool_id) == []
    finally:
        interview.model = orig_model
        if orig_key is not None:
            os.environ["ANTHROPIC_API_KEY"] = orig_key

    a1_calls: list[str] = []

    def fake_agent1(payload: dict) -> dict:
        a1_calls.append(payload["interview_id"])
        txt = payload["turns"][0]["text"]
        if "ice melts" in txt:
            return {
                "public_summary": "Shared cold storage near Mapusa market.",
                "consent_question": "May we share: 'Shared cold storage near Mapusa market.'? Reply YES or edit.",
            }
        if "Pay monthly" in txt:
            return {
                "public_summary": "Pay monthly for a shared van",
                "consent_question": "May we share: 'Pay monthly for a shared van'? Reply YES or edit.",
            }
        return {
            "public_summary": "WhatsApp ordering for all shops",
            "consent_question": "May we share: 'WhatsApp ordering for all shops'? Reply YES or edit.",
        }

    sum_a = agent_drafting.propose_public_summary(con, iv_a, ask_fn=fake_agent1)
    assert sum_a["status"] == "pending_consent"
    assert sum_a["public_summary"] == "Shared cold storage near Mapusa market."
    # Idempotency on interview_id: second call returns same row without calling ask_fn again
    sum_a_again = agent_drafting.propose_public_summary(con, iv_a, ask_fn=fake_agent1)
    assert sum_a_again["id"] == sum_a["id"]
    assert a1_calls == [iv_a]

    # Exercise real interview._ask seam for iv_b
    def fake_llm(model_name, system, messages, max_tokens):
        if "Agent 1" in system:
            return json.dumps({
                "public_summary": "Pay monthly for a shared van",
                "consent_question": "Share 'Pay monthly for a shared van' with the group?",
            })
        raise AssertionError(f"unexpected system prompt: {system[:80]}")

    try:
        interview.model = fake_llm
        sum_b = agent_drafting.propose_public_summary(con, iv_b)
        assert sum_b["public_summary"] == "Pay monthly for a shared van"
        assert sum_b["status"] == "pending_consent"
        ai_row = db.row(con.execute("SELECT purpose, ref, ok FROM ai_calls WHERE purpose='summary_propose' AND ref=?", (iv_b,)).fetchone())
        assert ai_row and ai_row["ok"] == 1
    finally:
        interview.model = orig_model

    sum_c = agent_drafting.propose_public_summary(con, iv_c, ask_fn=fake_agent1)

    # --- 2. Shop Consent: auth checks + edit + decline ---
    # Another shop cannot confirm
    _assert_pb_error("not_a_member", agent_drafting.confirm_public_summary, con, sum_a["id"], owner_b["id"])
    # Pool coordinator (not member of shop A) cannot confirm
    _assert_pb_error("not_a_member", agent_drafting.confirm_public_summary, con, sum_a["id"], coord["id"])
    # Pending (non-active) member cannot confirm
    _assert_pb_error("not_a_member", agent_drafting.confirm_public_summary, con, sum_a["id"], pending_staff["id"])
    # Unverified shop cannot confirm or decline
    iv_u = _make_interview(con, pool_id, shop_u["id"], owner_u["id"], transcript="Shared billing software.")
    sum_u = agent_drafting.propose_public_summary(con, iv_u, ask_fn=lambda p: {"public_summary": "Shared billing software."})
    _assert_pb_error("not_verified", agent_drafting.confirm_public_summary, con, sum_u["id"], owner_u["id"])
    _assert_pb_error("not_verified", agent_drafting.decline_public_summary, con, sum_u["id"], owner_u["id"])

    # Empty edit refused
    _assert_pb_error("bad_text", agent_drafting.confirm_public_summary, con, sum_a["id"], owner_a["id"], edited_text="   ")

    # Owner A declines -> status='declined'
    sum_a_dec = agent_drafting.decline_public_summary(con, sum_a["id"], owner_a["id"])
    assert sum_a_dec["status"] == "declined"
    _assert_pb_error("summary_declined", agent_drafting.confirm_public_summary, con, sum_a["id"], owner_a["id"])

    # Owner B confirms as-is; Owner C edits their 1-sentence summary
    sum_b_ok = agent_drafting.confirm_public_summary(con, sum_b["id"], owner_b["id"])
    assert sum_b_ok["status"] == "approved" and sum_b_ok["approved_by"] == owner_b["id"]
    assert sum_b_ok["public_summary"] == "Pay monthly for a shared van"

    sum_c_ok = agent_drafting.confirm_public_summary(
        con, sum_c["id"], owner_c["id"], edited_text="WhatsApp ordering for all shops"
    )
    assert sum_c_ok["status"] == "approved" and sum_c_ok["public_summary"] == "WhatsApp ordering for all shops"

    # --- 3. Agent 2: structural privacy filter + no [redacted] + deduplication ---
    # Notice sum_a is declined, sum_u is pending_consent, iv_rehearsal is rehearsal, iv_open is open.
    # NONE of them may ever appear in Agent 2 input or idea_drafts!
    seen_agent2_inputs: list[list[dict]] = []

    def fake_agent2(approved_summaries: list[dict]) -> dict:
        seen_agent2_inputs.append(approved_summaries)
        return {
            "ideas": [
                {
                    "title": "Pay monthly for a shared van",
                    "plain_description": "Pay monthly for a shared van across nearby shops on morning delivery routes.",
                    "supporting_ids": [shop_b["id"]],
                    "suggested_usage_rule": "Each shop gets a fixed morning slot and splits fuel equally.",
                    "cost_rupees": 45000,
                },
                {
                    "title": "WhatsApp ordering for all shops",
                    "plain_description": "WhatsApp ordering for all shops using one shared catalog.",
                    "supporting_ids": [sum_c_ok["id"]],
                    "suggested_usage_rule": "Open to every verified shop on the lane.",
                    "cost_rupees": 18000,
                },
            ]
        }

    drafts = agent_drafting.synthesize_drafts(con, pool_id, rnd["id"], ask_fn=fake_agent2)
    assert len(drafts) == 2
    assert len(seen_agent2_inputs) == 1
    passed_ids = {item["summary_id"] for item in seen_agent2_inputs[0]}
    assert passed_ids == {sum_b_ok["id"], sum_c_ok["id"]}, passed_ids
    assert sum_a["id"] not in passed_ids
    assert sum_u["id"] not in passed_ids

    # Ensure zero raw transcript secrets ever reached Agent 2 or idea_drafts
    blob = json.dumps(seen_agent2_inputs + drafts, ensure_ascii=False).lower()
    for leaked in ("ramesh", "98221", "40,000", "morjim.bakery@upi", "suresh", "77777", "shared billing software", "[redacted]"):
        assert leaked not in blob, f"unexpected leak/artifact {leaked!r} in {blob}"

    # Verify ordinary titles pass through completely unmangled
    titles = [d["title"] for d in drafts]
    assert titles == ["Pay monthly for a shared van", "WhatsApp ordering for all shops"], titles

    # Repeat run adds 0 duplicates (even with whitespace/case variation)
    def fake_agent2_repeat(_):
        return {
            "ideas": [
                {"title": "  pay MONTHLY for a   shared van. ", "plain_description": "dup", "supporting_ids": [shop_b["id"]]},
                {"title": "WHATSAPP ordering for all shops", "plain_description": "dup", "supporting_ids": [shop_c["id"]]},
            ]
        }

    dup_run = agent_drafting.synthesize_drafts(con, pool_id, rnd["id"], ask_fn=fake_agent2_repeat)
    assert dup_run == []
    assert len(agent_drafting.list_drafts(con, rnd["id"])) == 2

    # Deterministic fallback (no ask_fn, no AI key) also reads ONLY approved summaries and keeps ordinary titles unmangled
    pool2 = f"{prefix}-pool2"
    core.create_node(con, pool2, "Offline Pool", kind="pool")
    coord2 = core.upsert_member(con, verified_by="coordinator", wa_phone=f"9191{abs(hash(prefix + 'd')) % 10**8:08d}", display="Coord2")
    core.join_node(con, pool2, coord2["id"], role="coordinator", auto_active=True)
    rnd2 = core.open_round(con, pool2, 200000_00)
    s2_a, o2_a = _make_shop(con, pool2, "Shop One", f"9190{abs(hash(prefix + '1')) % 10**8:08d}", verified_by=coord2["id"])
    s2_b, o2_b = _make_shop(con, pool2, "Shop Two", f"9189{abs(hash(prefix + '2')) % 10**8:08d}", verified_by=coord2["id"])
    iv2_a = _make_interview(con, pool2, s2_a["id"], o2_a["id"], transcript="secret 11111")
    iv2_b = _make_interview(con, pool2, s2_b["id"], o2_b["id"], transcript="secret 22222")
    sm2_a = agent_drafting.propose_public_summary(con, iv2_a, ask_fn=lambda _: {"public_summary": "Pay monthly for a shared van"})
    _sm2_b_unapproved = agent_drafting.propose_public_summary(con, iv2_b, ask_fn=lambda _: {"public_summary": "Unapproved private summary"})
    agent_drafting.confirm_public_summary(con, sm2_a["id"], o2_a["id"])
    try:
        interview.model = interview._call
        if "ANTHROPIC_API_KEY" in os.environ:
            os.environ.pop("ANTHROPIC_API_KEY")
        det_drafts = agent_drafting.synthesize_drafts(con, pool2, rnd2["id"])
        assert len(det_drafts) == 1
        assert det_drafts[0]["title"] == "Pay monthly for a shared van"
        assert "[redacted]" not in json.dumps(det_drafts).lower()
        assert "Unapproved private summary" not in json.dumps(det_drafts)
    finally:
        interview.model = orig_model
        if orig_key is not None:
            os.environ["ANTHROPIC_API_KEY"] = orig_key

    # --- 4. Coordinator Approval Gate ---
    d_van, d_wa = drafts[0], drafts[1]

    # Lead consent guards: outsider and unverified shop refused
    _assert_pb_error("not_a_member", agent_drafting.record_lead_consent, con, d_van["id"], outsider["id"])
    _assert_pb_error("not_verified", agent_drafting.record_lead_consent, con, d_van["id"], owner_u["id"])

    # Approve before lead consent refused
    _assert_pb_error(
        "lead_not_consented",
        agent_drafting.approve_draft,
        con,
        d_van["id"],
        coord["id"],
        title="Pay monthly for a shared van",
        text="Shared van for morning deliveries.",
        lead_member_id=owner_b["id"],
        cost_paise=45000_00,
        usage_rule="Book slots by 8pm.",
    )

    # Record valid lead consent for owner_b
    d_van = agent_drafting.record_lead_consent(con, d_van["id"], owner_b["id"])
    assert d_van["lead_node_id"] == shop_b["id"] and d_van["lead_consented_by"] == owner_b["id"]

    # Non-coordinator cannot approve or reject
    _assert_pb_error(
        "not_coordinator",
        agent_drafting.approve_draft,
        con,
        d_van["id"],
        owner_b["id"],
        title="Pay monthly for a shared van",
        text="Shared van for morning deliveries.",
        lead_member_id=owner_b["id"],
        cost_paise=45000_00,
        usage_rule="Book slots by 8pm.",
    )
    _assert_pb_error("not_coordinator", agent_drafting.reject_draft, con, d_van["id"], owner_b["id"])

    # Wrong/unconsented leader refused
    _assert_pb_error(
        "lead_not_consented",
        agent_drafting.approve_draft,
        con,
        d_van["id"],
        coord["id"],
        title="Pay monthly for a shared van",
        text="Shared van for morning deliveries.",
        lead_member_id=owner_c["id"],
        cost_paise=45000_00,
        usage_rule="Book slots by 8pm.",
    )
    _assert_pb_error(
        "lead_not_consented",
        agent_drafting.approve_draft,
        con,
        d_van["id"],
        coord["id"],
        title="Pay monthly for a shared van",
        text="Shared van for morning deliveries.",
        lead_member_id=outsider["id"],
        cost_paise=45000_00,
        usage_rule="Book slots by 8pm.",
    )
    _assert_pb_error(
        "lead_not_consented",
        agent_drafting.approve_draft,
        con,
        d_van["id"],
        coord["id"],
        title="Pay monthly for a shared van",
        text="Shared van for morning deliveries.",
        lead_member_id=owner_u["id"],
        cost_paise=45000_00,
        usage_rule="Book slots by 8pm.",
    )

    # Empty / placeholder title, text, usage_rule refused
    for bad_kw in (
        {"title": "   ", "text": "Valid description.", "usage_rule": "Fair slots."},
        {"title": "Valid title", "text": "", "usage_rule": "Fair slots."},
        {"title": "Valid title", "text": "TODO", "usage_rule": "Fair slots."},
        {"title": "Valid title", "text": "Valid description.", "usage_rule": "   "},
    ):
        _assert_pb_error(
            "bad_text",
            agent_drafting.approve_draft,
            con,
            d_van["id"],
            coord["id"],
            lead_member_id=owner_b["id"],
            cost_paise=45000_00,
            **bad_kw,
        )

    # Bad amounts: cost_paise <= 0, min_paise < 0, min_paise > cost_paise -> bad_amounts
    for bad_cost, bad_min in ((0, None), (-100, None), (10000, -1), (10000, 10001)):
        _assert_pb_error(
            "bad_amounts",
            agent_drafting.approve_draft,
            con,
            d_van["id"],
            coord["id"],
            title="Pay monthly for a shared van",
            text="Shared van for morning deliveries.",
            lead_member_id=owner_b["id"],
            cost_paise=bad_cost,
            usage_rule="Book slots by 8pm.",
            min_paise=bad_min,
        )

    # Crash mid-approve rolls back cleanly (simulated fault on INSERT INTO proposals)
    proposals_before = con.execute("SELECT COUNT(*) FROM proposals WHERE round_id=?", (rnd["id"],)).fetchone()[0]

    class CrashConn:
        def __init__(self, inner):
            self._inner = inner
            self.lock = getattr(inner, "lock", None)

        def execute(self, sql, params=()):
            if "INSERT INTO proposals" in sql:
                raise RuntimeError("simulated crash mid-approve")
            return self._inner.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    try:
        agent_drafting.approve_draft(
            CrashConn(con),
            d_van["id"],
            coord["id"],
            title="Pay monthly for a shared van",
            text="Shared van for morning deliveries.",
            lead_member_id=owner_b["id"],
            cost_paise=45000_00,
            usage_rule="Book slots by 8pm.",
            min_paise=20000_00,
        )
        raise AssertionError("expected simulated crash")
    except RuntimeError:
        pass

    d_van_after_crash = agent_drafting.get_draft(con, d_van["id"])
    assert d_van_after_crash["status"] == "pending_approval"
    assert d_van_after_crash["proposal_id"] is None
    assert con.execute("SELECT COUNT(*) FROM proposals WHERE round_id=?", (rnd["id"],)).fetchone()[0] == proposals_before

    # Concurrent double-approve creates exactly 1 proposal
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, object]] = []

    def try_approve(tag: str):
        try:
            barrier.wait(timeout=10)
            res = agent_drafting.approve_draft(
                con,
                d_van["id"],
                coord["id"],
                title="Pay monthly for a shared van",
                text="Shared van for morning deliveries.",
                lead_member_id=owner_b["id"],
                cost_paise=45000_00,
                usage_rule="Book slots by 8pm.",
                min_paise=20000_00,
            )
            outcomes.append(("ok", res))
        except core.PBError as exc:
            outcomes.append(("err", exc.code))
        except BaseException as exc:
            outcomes.append(("boom", repr(exc)))

    t1 = threading.Thread(target=try_approve, args=("t1",))
    t2 = threading.Thread(target=try_approve, args=("t2",))
    t1.start(); t2.start()
    t1.join(); t2.join()

    assert len(outcomes) == 2, outcomes
    oks = [val for kind, val in outcomes if kind == "ok"]
    errs = [val for kind, val in outcomes if kind == "err"]
    assert len(oks) == 1 and errs == ["already_decided"], outcomes

    approved_van = oks[0]
    assert approved_van["status"] == "approved"
    assert approved_van["title"] == "Pay monthly for a shared van"
    assert approved_van["proposal_id"] is not None
    assert "[redacted]" not in approved_van["title"].lower()

    prop = core.get_proposal(con, approved_van["proposal_id"])
    assert prop["title"] == "Pay monthly for a shared van"
    assert prop["ideal_paise"] == 45000_00 and prop["min_paise"] == 20000_00
    assert prop["lead_id"] == owner_b["id"] and prop["source"] == "agent"
    assert con.execute("SELECT COUNT(*) FROM proposals WHERE round_id=?", (rnd["id"],)).fetchone()[0] == proposals_before + 1

    # Reject after approve refused
    _assert_pb_error("already_decided", agent_drafting.reject_draft, con, d_van["id"], coord["id"])
    assert agent_drafting.get_draft(con, d_van["id"])["status"] == "approved"

    # Reject pending draft works, and cannot subsequently approve or re-reject
    rej_wa = agent_drafting.reject_draft(con, d_wa["id"], coord["id"])
    assert rej_wa["status"] == "rejected"
    _assert_pb_error("already_decided", agent_drafting.reject_draft, con, d_wa["id"], coord["id"])
    _assert_pb_error("already_decided", agent_drafting.record_lead_consent, con, d_wa["id"], owner_c["id"])

    # Round closed to proposals refuses synthesize_drafts and approve_draft
    closed_draft = agent_drafting.synthesize_drafts(
        con,
        pool2,
        rnd2["id"],
        ask_fn=lambda _: {"ideas": [{"title": "Closed round check", "plain_description": "desc", "supporting_ids": [s2_a["id"]]}]},
    )[0]
    agent_drafting.record_lead_consent(con, closed_draft["id"], o2_a["id"])
    core.set_round_status(con, rnd2["id"], "ballots")
    _assert_pb_error("proposals_closed", agent_drafting.synthesize_drafts, con, pool2, rnd2["id"])
    _assert_pb_error(
        "proposals_closed",
        agent_drafting.approve_draft,
        con,
        closed_draft["id"],
        coord2["id"],
        title="Closed round check",
        text="desc",
        lead_member_id=o2_a["id"],
        cost_paise=10000_00,
        usage_rule="Share fairly.",
    )

    # Also test real interview._ask seam for synthesize_drafts ('draft_synthesize')
    pool3 = f"{prefix}-pool3"
    core.create_node(con, pool3, "LLM Synth Pool", kind="pool")
    coord3 = core.upsert_member(con, verified_by="coordinator", wa_phone=f"9188{abs(hash(prefix + '3')) % 10**8:08d}", display="Coord3")
    core.join_node(con, pool3, coord3["id"], role="coordinator", auto_active=True)
    rnd3 = core.open_round(con, pool3, 200000_00)
    s3_a, o3_a = _make_shop(con, pool3, "Shop Three", f"9187{abs(hash(prefix + 's3')) % 10**8:08d}", verified_by=coord3["id"])
    iv3_a = _make_interview(con, pool3, s3_a["id"], o3_a["id"], transcript="secret 33333")
    sm3_a = agent_drafting.propose_public_summary(con, iv3_a, ask_fn=lambda _: {"public_summary": "Shared packaging order"})
    agent_drafting.confirm_public_summary(con, sm3_a["id"], o3_a["id"])

    def fake_llm_synth(model_name, system, messages, max_tokens):
        assert "Agent 2" in system
        return json.dumps({
            "ideas": [{
                "title": "Shared packaging order",
                "plain_description": "Bulk eco packaging for nearby shops.",
                "supporting_ids": [s3_a["id"]],
                "suggested_usage_rule": "Split by carton count.",
                "cost_rupees": 25000,
            }]
        })

    try:
        interview.model = fake_llm_synth
        llm_drafts = agent_drafting.synthesize_drafts(con, pool3, rnd3["id"])
        assert len(llm_drafts) == 1 and llm_drafts[0]["cost_paise"] == 25000_00
        ai_synth = db.row(con.execute("SELECT purpose, ref, ok FROM ai_calls WHERE purpose='draft_synthesize' AND ref=?", (pool3,)).fetchone())
        assert ai_synth and ai_synth["ok"] == 1
    finally:
        interview.model = orig_model


def run_pg_real_test() -> None:
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("PG SKIPPED · DATABASE_URL unset (Postgres 16 agent_drafting test skipped)")
        return
    pg = db.connect()
    tag = uuid.uuid4().hex[:8]
    try:
        run_suite(pg, prefix=f"pg{tag}")
        print("PG AGENT DRAFTING OK · shop privacy filter · atomic approve · concurrent double-approve")
    finally:
        pg.close()


if __name__ == "__main__":
    sq_con = db.connect(os.path.join(tempfile.mkdtemp(), "agent_drafting.sqlite"))
    try:
        run_suite(sq_con, prefix="sq")
    finally:
        sq_con.close()
    print("SQLITE AGENT DRAFTING OK · 2-agent privacy filter · unmangled titles · atomic gate · 0 flakes")
    run_pg_real_test()
