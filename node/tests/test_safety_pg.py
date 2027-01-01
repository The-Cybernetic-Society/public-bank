"""Release 1 safety guards and Postgres concurrency tests:
1. All 6 doors (add_proposal, cosign_proposal, lead_proposal, submit_ballot, submit_ranking, submit_ratification)
   refuse unverified registered businesses (`not_verified`) and allow verified ones.
2. `cosign_min=2`: unverified businesses cannot push a proposal to eligible.
3. `lead_proposal`: requires `status == 'proposals'` and refuses hijacking an existing lead (`already_led`).
4. `set_proposal_payee`: allowed in active stages, refused (`wrong_stage`) after `paid` / `failed` / `closed`.
5. `_PgConn` lock + `_PgCursor.rowcount` unit tests (using a fake psycopg connection).
6. Real Postgres 16 3-writer concurrency test (`a=50 b=50 roll=0`) when `DATABASE_URL` is set (skipped when unset).
"""
import os
import sys
import tempfile
import threading
import time
import types
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from publicbank import convo, core, db  # noqa: E402


def _assert_pb_error(code: str, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
        raise AssertionError(f"expected PBError({code!r}), succeeded instead")
    except core.PBError as e:
        assert e.code == code, f"expected {code!r}, got {e.code!r} ({e.detail})"
        return e


def _register_biz(con, pool_id: str, name: str, phone: str, *, verify_by: str | None = None, join_mode: str = "enter"):
    a = core.apply(con, pool_id, business=name, applicant="Owner " + name, role="owner", phone=phone)
    if join_mode == "enter":
        owner = core.enter_from_application(con, a["id"])
    else:
        owner = core.upsert_member(con, verified_by="whatsapp", wa_phone=phone, display="Owner " + name)
        core.join_node(con, a["node_id"], owner["id"], role="coordinator", auto_active=True)
    if verify_by:
        core.verify_application(con, a["id"], verify_by)
    with db.tx(con):
        con.execute("UPDATE nodes SET charter_at=? WHERE id=?", (db.now(), a["node_id"]))
    return a, owner


def run_safety_suite(con, prefix: str = "s"):
    tre = core.upsert_member(con, verified_by="coordinator", telegram_id=910000 + abs(hash(prefix)) % 10000, display="Treasurer")
    pool_id = f"{prefix}-pool"
    core.create_node(con, pool_id, "Safety Pool", kind="pool", pool_vote="nodes", cosign_min=0)
    core.join_node(con, pool_id, tre["id"], role="treasurer", auto_active=True)

    # two verified businesses, one unverified ('joined'), one unverified ('new'), one hand-seeded child
    v1_app, v1 = _register_biz(con, pool_id, "Verified One", "919111100001", verify_by=tre["id"])
    v2_app, v2 = _register_biz(con, pool_id, "Verified Two", "919111100002", verify_by=tre["id"])
    u_app, u = _register_biz(con, pool_id, "Unverified Joined", "919111100003", verify_by=None, join_mode="enter")
    u_new_app, u_new = _register_biz(con, pool_id, "Unverified New", "919111100004", verify_by=None, join_mode="raw")

    seed_id = f"{pool_id}/seeded"
    core.create_node(con, seed_id, "Hand Seeded", kind="group", parent_id=pool_id)
    seed_owner = core.upsert_member(con, verified_by="whatsapp", wa_phone="919111100005", display="Seeded")
    core.join_node(con, seed_id, seed_owner["id"], role="coordinator", auto_active=True)

    assert not core.is_unverified_child(con, v1_app["node_id"])
    assert not core.is_unverified_child(con, seed_id)
    assert core.is_unverified_child(con, u_app["node_id"])
    assert core.is_unverified_child(con, u_new_app["node_id"])

    rnd = core.open_round(con, pool_id, 50_000 * 100)

    # --- Door 1: add_proposal --------------------------------------------------------------------------------
    e = _assert_pb_error("not_verified", core.add_proposal, con, rnd["id"], u["id"],
                         title="Unverified idea", text="x", ideal_paise=1000 * 100, lead_id=u["id"])
    assert convo.err_text(e) == convo.ERRORS["not_verified"] and "will check it soon" in convo.err_text(e)
    _assert_pb_error("not_verified", core.add_proposal, con, rnd["id"], u_new["id"],
                     title="Unverified new idea", text="x", ideal_paise=1000 * 100, lead_id=u_new["id"])

    p1 = core.add_proposal(con, rnd["id"], v1["id"], title="Verified filter", text="Water filter.",
                           ideal_paise=20_000 * 100, lead_id=v1["id"])
    assert p1["status"] == "eligible"
    p_seed = core.add_proposal(con, rnd["id"], seed_owner["id"], title="Seeded bench", text="Bench.",
                               ideal_paise=5_000 * 100, lead_id=seed_owner["id"])
    assert p_seed["status"] == "eligible"

    # --- Door 2: cosign_proposal -----------------------------------------------------------------------------
    _assert_pb_error("not_verified", core.cosign_proposal, con, p1["id"], u_app["node_id"], u["id"])
    _assert_pb_error("not_verified", core.cosign_proposal, con, p1["id"], u_new_app["node_id"], u_new["id"])
    assert u_app["node_id"] not in db.j(core.get_proposal(con, p1["id"])["cosign_nodes"], [])

    # non-child and non-coordinator still fail cleanly
    other_id = f"{prefix}-other"
    core.create_node(con, other_id, "Other Node", kind="group")
    _assert_pb_error("not_a_child", core.cosign_proposal, con, p1["id"], other_id, v2["id"])
    v2_staff = core.upsert_member(con, verified_by="whatsapp", wa_phone="919111100006", display="V2 Staff")
    core.join_node(con, v2_app["node_id"], v2_staff["id"], role="member", auto_active=True)
    _assert_pb_error("not_coordinator", core.cosign_proposal, con, p1["id"], v2_app["node_id"], v2_staff["id"])

    p1 = core.cosign_proposal(con, p1["id"], v2_app["node_id"], v2["id"])
    assert v2_app["node_id"] in db.j(p1["cosign_nodes"], [])

    # --- Door 3: lead_proposal (verified + stage == 'proposals' + no hijack `already_led`) -------------------
    draft1 = core.add_twin_draft(con, rnd["id"], title="Twin solar lamp", text="Shared lamp.", ideal_paise=10_000 * 100)
    draft2 = core.add_twin_draft(con, rnd["id"], title="Twin spare draft", text="Spare.", ideal_paise=5_000 * 100)
    _assert_pb_error("not_verified", core.lead_proposal, con, draft1["id"], u["id"])
    assert core.get_proposal(con, draft1["id"])["lead_id"] is None

    draft1 = core.lead_proposal(con, draft1["id"], v1["id"])
    assert draft1["lead_id"] == v1["id"] and draft1["status"] == "eligible"
    assert v1_app["node_id"] in db.j(draft1["cosign_nodes"], [])

    e = _assert_pb_error("already_led", core.lead_proposal, con, draft1["id"], v2["id"])
    assert convo.err_text(e) == convo.ERRORS["already_led"] and "leading" in convo.err_text(e).lower()
    _assert_pb_error("already_led", core.lead_proposal, con, draft1["id"], v1["id"])
    assert core.get_proposal(con, draft1["id"])["lead_id"] == v1["id"]

    # --- set_proposal_payee in proposals stage ---------------------------------------------------------------
    core.set_proposal_payee(con, p1["id"], v1["id"], upi="vendor1@okaxis", name="Vendor 1")
    assert core.get_proposal(con, p1["id"])["payee_upi"] == "vendor1@okaxis"
    _assert_pb_error("not_yours", core.set_proposal_payee, con, p1["id"], v2["id"], upi="hijack@okaxis")

    # --- freeze -> ballots stage -----------------------------------------------------------------------------
    core.freeze_proposals(con, rnd["id"])
    _assert_pb_error("proposals_closed", core.lead_proposal, con, draft2["id"], v2["id"])
    _assert_pb_error("proposals_closed", core.cosign_proposal, con, p1["id"], v2_app["node_id"], v2["id"])
    core.set_proposal_payee(con, p1["id"], v1["id"], upi="vendor2@okaxis", name="Vendor 2")

    # --- Door 4: submit_ballot -------------------------------------------------------------------------------
    _assert_pb_error("not_verified", core.submit_ballot, con, rnd["id"], u["id"], {p1["id"]: 100})
    _assert_pb_error("not_verified", core.submit_ballot, con, rnd["id"], u_new["id"], {p1["id"]: 100})
    core.submit_ballot(con, rnd["id"], v1["id"], {p1["id"]: 60, draft1["id"]: 40})
    core.submit_ballot(con, rnd["id"], v2["id"], {p1["id"]: 50, draft1["id"]: 50})
    core.submit_ballot(con, rnd["id"], seed_owner["id"], {p_seed["id"]: 100})

    # --- compute plans -> plans stage ------------------------------------------------------------------------
    plans = core.compute_plans(con, rnd["id"])
    core.set_proposal_payee(con, p1["id"], v1["id"], upi="vendor3@okaxis")

    # --- Door 5: submit_ranking ------------------------------------------------------------------------------
    order = [pl["id"] for pl in plans]
    _assert_pb_error("not_verified", core.submit_ranking, con, rnd["id"], u["id"], order)
    core.submit_ranking(con, rnd["id"], v1["id"], order)

    # --- pick_winner -> ratifying stage ----------------------------------------------------------------------
    winner = core.pick_winner(con, rnd["id"])
    core.set_proposal_payee(con, p1["id"], v1["id"], upi="vendor4@okaxis")

    # --- Door 6: submit_ratification -------------------------------------------------------------------------
    _assert_pb_error("not_verified", core.submit_ratification, con, rnd["id"], u["id"], winner["id"], "approve")
    core.submit_ratification(con, rnd["id"], v1["id"], winner["id"], "approve")
    core.submit_ratification(con, rnd["id"], v2["id"], winner["id"], "approve")
    core.submit_ratification(con, rnd["id"], v2_staff["id"], winner["id"], "approve")
    core.submit_ratification(con, rnd["id"], seed_owner["id"], winner["id"], "approve")

    dec = core.close_ratification(con, rnd["id"], winner["id"])
    assert dec["verdict"] == "ratified"

    # ratified stage is still active for payee updates
    core.set_proposal_payee(con, p1["id"], v1["id"], upi="vendor5@okaxis")
    assert core.get_proposal(con, p1["id"])["payee_upi"] == "vendor5@okaxis"

    # paid stage refuses set_proposal_payee
    for pay in core.payout_queue(con, rnd["id"]):
        core.mark_paid(con, pay["id"], "UTR123456")
    assert core.get_round(con, rnd["id"])["status"] == "paid"
    _assert_pb_error("wrong_stage", core.set_proposal_payee, con, p1["id"], v1["id"], upi="late@okaxis")
    assert core.get_proposal(con, p1["id"])["payee_upi"] == "vendor5@okaxis"

    # --- verifying the previously unverified business unlocks all 6 doors on a fresh round --------------------
    core.verify_application(con, u_app["id"], tre["id"])
    assert not core.is_unverified_child(con, u_app["node_id"])
    rnd_u = core.open_round(con, pool_id, 20_000 * 100)
    pu = core.add_proposal(con, rnd_u["id"], u["id"], title="Verified now", text="Ok.", ideal_paise=5_000 * 100, lead_id=u["id"])
    du = core.add_twin_draft(con, rnd_u["id"], title="Draft for U", text="Ok.", ideal_paise=5_000 * 100)
    core.lead_proposal(con, du["id"], u["id"])
    core.cosign_proposal(con, pu["id"], v1_app["node_id"], v1["id"])
    core.cosign_proposal(con, du["id"], u_app["node_id"], u["id"])
    core.freeze_proposals(con, rnd_u["id"])
    core.submit_ballot(con, rnd_u["id"], u["id"], {pu["id"]: 100})
    pl_u = core.compute_plans(con, rnd_u["id"])
    core.submit_ranking(con, rnd_u["id"], u["id"], [x["id"] for x in pl_u])
    w_u = core.pick_winner(con, rnd_u["id"])
    core.submit_ratification(con, rnd_u["id"], u["id"], w_u["id"], "approve")
    core.set_round_status(con, rnd_u["id"], "failed")
    _assert_pb_error("wrong_stage", core.set_proposal_payee, con, pu["id"], u["id"], upi="fail@okaxis")
    core.set_round_status(con, rnd_u["id"], "closed")
    _assert_pb_error("wrong_stage", core.set_proposal_payee, con, pu["id"], u["id"], upi="closed@okaxis")

    # --- pool_vote='members' still enforces verification on submit_ballot ------------------------------------
    mpool = f"{prefix}-mpool"
    core.create_node(con, mpool, "Members Pool", kind="pool", pool_vote="members", cosign_min=0)
    core.join_node(con, mpool, tre["id"], role="treasurer", auto_active=True)
    _, mv = _register_biz(con, mpool, "M Verified", "919111100011", verify_by=tre["id"])
    _, mu = _register_biz(con, mpool, "M Unverified", "919111100012", verify_by=None)
    rm = core.open_round(con, mpool, 10_000 * 100)
    pm = core.add_proposal(con, rm["id"], mv["id"], title="M Idea", text="x", ideal_paise=5_000 * 100, lead_id=mv["id"])
    core.freeze_proposals(con, rm["id"])
    _assert_pb_error("not_verified", core.submit_ballot, con, rm["id"], mu["id"], {pm["id"]: 100})
    core.submit_ballot(con, rm["id"], mv["id"], {pm["id"]: 100})

    # --- cosign_min=2: unverified cannot make a proposal eligible --------------------------------------------
    c2pool = f"{prefix}-c2"
    core.create_node(con, c2pool, "Cosign 2 Pool", kind="pool", pool_vote="nodes", cosign_min=2)
    core.join_node(con, c2pool, tre["id"], role="treasurer", auto_active=True)
    c_v1_app, c_v1 = _register_biz(con, c2pool, "C2 Verified 1", "919111100021", verify_by=tre["id"])
    c_v2_app, c_v2 = _register_biz(con, c2pool, "C2 Verified 2", "919111100022", verify_by=tre["id"])
    c_u_app, c_u = _register_biz(con, c2pool, "C2 Unverified", "919111100023", verify_by=None)
    rc2 = core.open_round(con, c2pool, 20_000 * 100)

    pc2 = core.add_proposal(con, rc2["id"], c_v1["id"], title="Needs two", text="Two.", ideal_paise=10_000 * 100, lead_id=c_v1["id"])
    assert pc2["status"] == "draft" and db.j(pc2["cosign_nodes"], []) == [c_v1_app["node_id"]]
    _assert_pb_error("not_verified", core.cosign_proposal, con, pc2["id"], c_u_app["node_id"], c_u["id"])
    assert core.get_proposal(con, pc2["id"])["status"] == "draft"

    dc2 = core.add_twin_draft(con, rc2["id"], title="Twin needs lead+cosign", text="x", ideal_paise=8_000 * 100)
    core.cosign_proposal(con, dc2["id"], c_v1_app["node_id"], c_v1["id"])
    _assert_pb_error("not_verified", core.lead_proposal, con, dc2["id"], c_u["id"])
    assert core.get_proposal(con, dc2["id"])["status"] == "draft" and core.get_proposal(con, dc2["id"])["lead_id"] is None

    pc2 = core.cosign_proposal(con, pc2["id"], c_v2_app["node_id"], c_v2["id"])
    assert pc2["status"] == "eligible" and db.j(pc2["cosign_nodes"], []) == [c_v1_app["node_id"], c_v2_app["node_id"]]

    # --- plain standalone node (no parent, no applications row) works through lead_proposal -------------------
    solo_id = f"{prefix}-solo"
    core.create_node(con, solo_id, "Solo Group", kind="group")
    sm = core.upsert_member(con, verified_by="whatsapp", wa_phone="919111100031", display="Solo")
    core.join_node(con, solo_id, sm["id"], role="coordinator", auto_active=True)
    rsolo = core.open_round(con, solo_id, 5_000 * 100)
    dsolo = core.add_twin_draft(con, rsolo["id"], title="Solo draft", text="x", ideal_paise=2_000 * 100)
    dsolo = core.lead_proposal(con, dsolo["id"], sm["id"])
    assert dsolo["status"] == "eligible" and dsolo["lead_id"] == sm["id"]


def run_pgconn_lock_unit_test():
    """Verify _PgConn has RLock matching _LockedConn, serializes execute/executescript/tx, and _PgCursor exposes rowcount."""
    state_lock = threading.Lock()
    state = {"active": 0, "max_active": 0, "scripts": []}

    class FakeCur:
        def __init__(self, rowcount=2):
            self.description = None
            self.rowcount = rowcount

        def execute(self, q, params=()):
            with state_lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            try:
                time.sleep(0.002)
            finally:
                with state_lock:
                    state["active"] -= 1

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    class FakePg:
        def cursor(self):
            return FakeCur(rowcount=3)

        def execute(self, stmt):
            state["scripts"].append(stmt)
            with state_lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            try:
                time.sleep(0.002)
            finally:
                with state_lock:
                    state["active"] -= 1

        def close(self):
            pass

    real_psycopg = sys.modules.get("psycopg")
    if real_psycopg is not None:
        orig_connect = real_psycopg.connect
        real_psycopg.connect = lambda *a, **kw: FakePg()
    else:
        fake = types.ModuleType("psycopg")
        fake.OperationalError = type("OperationalError", (Exception,), {})
        fake.InterfaceError = type("InterfaceError", (Exception,), {})
        fake.connect = lambda *a, **kw: FakePg()
        sys.modules["psycopg"] = fake

    try:
        pg = db._PgConn("postgresql://fake")
        assert hasattr(pg, "lock") and isinstance(pg.lock, type(threading.RLock()))

        # execute and executescript block while another thread holds pg.lock
        entered = []
        with pg.lock:
            t1 = threading.Thread(target=lambda: (pg.execute("SELECT 1"), entered.append("exec")))
            t2 = threading.Thread(target=lambda: (pg.executescript("SELECT 1; SELECT 2"), entered.append("script")))
            t1.start(); t2.start()
            time.sleep(0.02)
            assert entered == [], f"executed without waiting for lock: {entered}"
        t1.join(); t2.join()
        assert set(entered) == {"exec", "script"} and len(state["scripts"]) == 2

        # concurrent tx() across threads never overlaps
        errors = []
        barrier = threading.Barrier(3)

        def worker():
            try:
                barrier.wait()
                for _ in range(10):
                    with db.tx(pg):
                        pg.execute("INSERT INTO x VALUES (1)")
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, errors
        assert state["max_active"] == 1, f"expected serialized execution, saw max_active={state['max_active']}"

        # _PgCursor.rowcount
        cur = pg.execute("UPDATE x SET a=1")
        assert cur.rowcount == 3
        no_rc_cur = db._PgCursor(types.SimpleNamespace(description=None, fetchone=lambda: None, fetchall=lambda: []))
        assert no_rc_cur.rowcount == -1
    finally:
        if real_psycopg is not None:
            real_psycopg.connect = orig_connect
        else:
            sys.modules.pop("psycopg", None)


def run_pg_real_test():
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("PG SKIPPED · DATABASE_URL unset (3-writer Postgres 16 concurrency test skipped)")
        return

    pg = db.connect()
    tag = uuid.uuid4().hex[:8]
    try:
        # 1. Run full safety suite on real Postgres 16
        run_safety_suite(pg, prefix=f"pg{tag}")

        # 2. Verify _PgCursor.rowcount on real Postgres 16 via confirm_offer
        nid = f"pgnode-{tag}"
        core.create_node(pg, nid, "PG Rowcount Node", kind="group")
        m1 = core.upsert_member(pg, verified_by="whatsapp", wa_phone=f"9199{tag[:8]}1", display="M1")
        m2 = core.upsert_member(pg, verified_by="whatsapp", wa_phone=f"9199{tag[:8]}2", display="M2")
        core.join_node(pg, nid, m1["id"], auto_active=True)
        core.join_node(pg, nid, m2["id"], auto_active=True)
        off = core.add_offer(pg, nid, m1["id"], what="Chairs", quantity=10)
        _assert_pb_error("not_yours", core.confirm_offer, pg, off["id"], m2["id"])
        core.confirm_offer(pg, off["id"], m1["id"])

        # 3. 3-writer concurrency test sharing one _PgConn (a=50, b=50, roll=0)
        barrier = threading.Barrier(3)
        errors = []

        def writer_commit(kind: str, member_id: str, count: int):
            try:
                barrier.wait(timeout=10)
                for i in range(count):
                    with db.tx(pg):
                        pg.execute(
                            "INSERT INTO needs (id,node_id,member_id,text,status,created_at) VALUES (?,?,?,?,?,?)",
                            (f"n_{tag}_{kind}_{i}", nid, member_id, f"{kind} {i}", "open", db.now()),
                        )
            except BaseException as exc:
                errors.append((kind, exc))

        def writer_rollback(member_id: str, count: int):
            try:
                barrier.wait(timeout=10)
                for i in range(count):
                    try:
                        with db.tx(pg):
                            pg.execute(
                                "INSERT INTO needs (id,node_id,member_id,text,status,created_at) VALUES (?,?,?,?,?,?)",
                                (f"n_{tag}_roll_{i}", nid, member_id, f"roll {i}", "open", db.now()),
                            )
                            raise RuntimeError("intentional rollback")
                    except RuntimeError:
                        pass
            except BaseException as exc:
                errors.append(("roll", exc))

        ta = threading.Thread(target=writer_commit, args=("a", m1["id"], 50))
        tb = threading.Thread(target=writer_commit, args=("b", m2["id"], 50))
        tc = threading.Thread(target=writer_rollback, args=(m1["id"], 50))
        ta.start(); tb.start(); tc.start()
        ta.join(); tb.join(); tc.join()

        assert not errors, f"concurrent Postgres writer errors: {errors}"
        assert not pg._in_tx

        a_cnt = pg.execute("SELECT COUNT(*) FROM needs WHERE id LIKE ?", (f"n_{tag}_a_%",)).fetchone()[0]
        b_cnt = pg.execute("SELECT COUNT(*) FROM needs WHERE id LIKE ?", (f"n_{tag}_b_%",)).fetchone()[0]
        roll_cnt = pg.execute("SELECT COUNT(*) FROM needs WHERE id LIKE ?", (f"n_{tag}_roll_%",)).fetchone()[0]
        assert a_cnt == 50 and b_cnt == 50 and roll_cnt == 0, (a_cnt, b_cnt, roll_cnt)
        print(f"PG OK · 3-writer concurrency a={a_cnt} b={b_cnt} roll={roll_cnt} · rowcount · safety guards")
    finally:
        pg.close()


if __name__ == "__main__":
    sqlite_con = db.connect(os.path.join(tempfile.mkdtemp(), "safety.sqlite"))
    try:
        run_safety_suite(sqlite_con, prefix="sq")
    finally:
        sqlite_con.close()
    print("SQLITE SAFETY OK · 6 doors verified-only · cosign_min=2 · lead_proposal stage+already_led · payee active-stage")

    run_pgconn_lock_unit_test()
    print("PGCONN UNIT OK · RLock on execute/executescript/tx · _PgCursor.rowcount")

    run_pg_real_test()
