"""Tests for Release 3: tick ballots, pure supporters-only Equal Shares, tie-breaks, guards, and full round journey."""
import json
import os
import random
import sys
import tempfile
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
if not os.environ.get("DATABASE_URL"):
    os.environ["PB_DB"] = os.path.join(tempfile.mkdtemp(), "tick.sqlite")

from publicbank import convo, core, db, tick_ballot, wipe_businesses  # noqa: E402


def fresh_con():
    if os.environ.get("DATABASE_URL"):
        con = db.connect()
        # Clean tables in reverse FK order so Postgres 16 runs stay isolated.
        for tbl in (
            "idea_drafts", "interview_summaries",
            "broadcast_log", "intake_answers", "intake_questions",
            "interview_turns", "interviews", "twin_answers",
            "value_vectors", "tokens", "needs", "offers", "alarms", "no_quotes",
            "payouts", "decisions", "ratifications", "rankings", "plans",
            "tick_ballots", "ballots", "proposals", "contributions", "rounds",
            "applications", "memberships", "nodes", "members",
        ):
            con.execute(f"DELETE FROM {tbl}")
        return con
    return db.connect(os.path.join(tempfile.mkdtemp(), f"{uuid.uuid4().hex[:8]}.sqlite"))


def make_member(con, tag: str) -> dict:
    return core.upsert_member(con, verified_by="whatsapp", wa_phone=f"9198{abs(hash(tag)) % 10**8:08d}", display=tag)


# ----------------------------------------------------------------------------
# 1. Pure Equal Shares invariants: 300 random rounds
# ----------------------------------------------------------------------------
rng = random.Random(20261225)
for trial in range(300):
    con_m = None
    n_voters = rng.randint(1, 15)
    n_props = rng.randint(1, 12)
    budget = rng.randint(100, 5_000_000)
    voters = [f"m_{i}" for i in range(n_voters)]
    props = [
        {"id": f"p_{uuid.uuid4().hex[:8]}", "title": f"Idea {j}", "ideal_paise": rng.randint(50, 2_000_000)}
        for j in range(n_props)
    ]
    ballots = []
    ticks_by_voter = {}
    for v in voters:
        k = rng.randint(0, n_props)
        picks = [p["id"] for p in rng.sample(props, k)]
        ticks_by_voter[v] = set(picks)
        ballots.append({"member_id": v, "picks": picks})

    amounts, receipts, unspent, _ = tick_ballot._pure_equal_shares(props, ballots, budget)
    share = budget // n_voters
    prop_cost = {p["id"]: p["ideal_paise"] for p in props}
    supporters_of = {p["id"]: {v for v, s in ticks_by_voter.items() if p["id"] in s} for p in props}

    # Exact paisa conservation and valid project amounts
    total_funded = sum(amounts.values())
    total_receipts = sum(sum(r.values()) for r in receipts.values())
    assert total_funded == total_receipts, f"trial {trial}: funded {total_funded} != receipts {total_receipts}"
    assert total_funded + unspent == budget, f"trial {trial}: {total_funded} + {unspent} != {budget}"
    for pid, amt in amounts.items():
        assert amt in (0, prop_cost[pid]), f"trial {trial}: partial funding {amt}"
        if amt > 0:
            assert supporters_of[pid], f"trial {trial}: funded unticked idea {pid}"
            paid_for_pid = sum(rec.get(pid, 0) for rec in receipts.values())
            assert paid_for_pid == amt, f"trial {trial}: sum of charges {paid_for_pid} != {amt}"

    # Voter share cap & supporters-only invariant
    for v in voters:
        rec = receipts.get(v, {})
        # shares are exact fractions of a paisa; a receipt is in whole paise, so it may sit up to a paisa above the floored share
        assert sum(rec.values()) <= share + 1, f"trial {trial}: voter {v} charged {sum(rec.values())} > share {share}"
        for pid, ch in rec.items():
            assert ch > 0
            assert pid in ticks_by_voter[v], f"trial {trial}: non-supporter {v} charged for {pid}"


# ----------------------------------------------------------------------------
# 2. Deterministic tie-break rule: 60/60 with random proposal IDs
# ----------------------------------------------------------------------------
# (a) Cheaper cost wins when ratio and supporter count tie (60 iterations)
for i in range(60):
    cheap_id = f"p_{uuid.uuid4().hex[:10]}"
    pricey_id = f"p_{uuid.uuid4().hex[:10]}"
    props = [
        {"id": pricey_id, "title": "Alpha Pricey", "ideal_paise": 140_000},
        {"id": cheap_id, "title": "Zebra Cheap", "ideal_paise": 80_000},
    ]
    rng.shuffle(props)
    # 3 voters, budget 300_000 -> share 100_000 each. Two voters back both -> ratio = 1/2 for both,
    # 2 supporters each; after funding one, remaining 200_000 - cost < pricey_id (140_000) when cheap (80_000) wins.
    ballots = [
        {"member_id": "v1", "picks": [cheap_id, pricey_id]},
        {"member_id": "v2", "picks": [cheap_id, pricey_id]},
        {"member_id": "v3", "picks": []},
    ]
    amounts, _, _, _ = tick_ballot._pure_equal_shares(props, ballots, 300_000)
    assert amounts[cheap_id] == 80_000 and amounts[pricey_id] == 0, (i, amounts)

# (b) More supporting shops wins when ratio ties (60 iterations)
for i in range(60):
    more_id = f"p_{uuid.uuid4().hex[:10]}"
    fewer_id = f"p_{uuid.uuid4().hex[:10]}"
    pre_id = f"p_{uuid.uuid4().hex[:10]}"
    props = [
        {"id": pre_id, "title": "A Preempt", "ideal_paise": 300_000},
        {"id": fewer_id, "title": "B Fewer", "ideal_paise": 150_000},
        {"id": more_id, "title": "Z More", "ideal_paise": 150_000},
    ]
    rng.shuffle(props)
    # 5 voters (100_000 share each): pre_id (cost 300_000, v1+v2+v3 -> ratio 1/3) is funded first, draining v1.
    # Then more_id (v1,v4,v5 -> active v4,v5) and fewer_id (v4,v5) both tie at ratio 1/2; v4+v5 only have 200_000 left,
    # so only one can be funded and -len(supporters) must pick more_id (3 > 2) every time.
    ballots = [
        {"member_id": "v1", "picks": [pre_id, more_id]},
        {"member_id": "v2", "picks": [pre_id]},
        {"member_id": "v3", "picks": [pre_id]},
        {"member_id": "v4", "picks": [more_id, fewer_id]},
        {"member_id": "v5", "picks": [more_id, fewer_id]},
    ]
    amounts, _, _, _ = tick_ballot._pure_equal_shares(props, ballots, 500_000)
    assert amounts[more_id] == 150_000 and amounts[fewer_id] == 0, (i, amounts)

# (b2) More supporting shops beats cheaper cost when ratio ties:
# budget 500; p2 funded first (ratio 1/4), then p0 (cost 100, 2 supporters) and
# p1 (cost 200, 3 supporters) both tie at ratio 1/2 -> p1 must win over cheaper p0.
for rev in (False, True):
    tie_props = [
        {"id": "p0", "title": "Idea 0", "ideal_paise": 100},
        {"id": "p1", "title": "Idea 1", "ideal_paise": 200},
        {"id": "p2", "title": "Idea 2", "ideal_paise": 200},
    ]
    if rev:
        tie_props.reverse()
    tie_ballots = [
        {"member_id": "v0", "picks": ["p1", "p2"]},
        {"member_id": "v1", "picks": ["p1"]},
        {"member_id": "v2", "picks": ["p0", "p2"]},
        {"member_id": "v3", "picks": ["p0", "p1", "p2"]},
        {"member_id": "v4", "picks": ["p2"]},
    ]
    tie_amts, _, _, _ = tick_ballot._pure_equal_shares(tie_props, tie_ballots, 500)
    assert tie_amts["p1"] == 200 and tie_amts["p2"] == 200 and tie_amts["p0"] == 0, tie_amts

# (c) Alphabetical title wins when ratio, supporter count, and cost all tie (60 iterations)
for i in range(60):
    alpha_id = f"p_{uuid.uuid4().hex[:10]}"
    beta_id = f"p_{uuid.uuid4().hex[:10]}"
    props = [
        {"id": beta_id, "title": "Beta Bins", "ideal_paise": 150_000},
        {"id": alpha_id, "title": "Alpha Bins", "ideal_paise": 150_000},
    ]
    rng.shuffle(props)
    ballots = [
        {"member_id": "v1", "picks": [alpha_id, beta_id]},
        {"member_id": "v2", "picks": [alpha_id, beta_id]},
        {"member_id": "v3", "picks": []},
    ]
    amounts, _, _, _ = tick_ballot._pure_equal_shares(props, ballots, 300_000)
    assert amounts[alpha_id] == 150_000 and amounts[beta_id] == 0, (i, amounts)


# (d) Proposal ID wins when ratio, supporter count, cost, and title all tie
for i in range(20):
    id_a = f"p_a_{uuid.uuid4().hex[:8]}"
    id_b = f"p_b_{uuid.uuid4().hex[:8]}"
    props = [
        {"id": id_b, "title": "Same Title", "ideal_paise": 150_000},
        {"id": id_a, "title": "Same Title", "ideal_paise": 150_000},
    ]
    if i % 2:
        props.reverse()
    ballots = [
        {"member_id": "v1", "picks": [id_a, id_b]},
        {"member_id": "v2", "picks": [id_a, id_b]},
        {"member_id": "v3", "picks": []},
    ]
    amounts, _, _, _ = tick_ballot._pure_equal_shares(props, ballots, 300_000)
    assert amounts[id_a] == 150_000 and amounts[id_b] == 0, (i, amounts)

# (e) Boundary cases for Pure Equal Shares:
# - budget_paise == 0 -> empty winners, 0 unspent, and short-circuit note
z_amts, z_recs, z_unspent, z_notes = tick_ballot._pure_equal_shares(
    [{"id": "p_z", "title": "Idea", "ideal_paise": 100}],
    [{"member_id": "v1", "picks": ["p_z"]}],
    0,
)
assert z_amts == {"p_z": 0} and z_recs == {} and z_unspent == 0 and z_notes == ["No ticked ideas funded."]

# - zero-cost proposal is skipped (never divides by cost=0)
zc_amts, zc_recs, zc_unspent, _ = tick_ballot._pure_equal_shares(
    [
        {"id": "p_zero", "title": "Free", "ideal_paise": 0},
        {"id": "p_paid", "title": "Paid", "ideal_paise": 100},
    ],
    [{"member_id": "v1", "picks": ["p_zero", "p_paid"]}],
    100,
)
assert zc_amts == {"p_zero": 0, "p_paid": 100} and zc_recs == {"v1": {"p_paid": 100}} and zc_unspent == 0

# - exact-budget equality: supporters' combined balance EQUALS cost (sum == cost MUST fund)
eq_amts, eq_recs, eq_unspent, _ = tick_ballot._pure_equal_shares(
    [{"id": "p_eq", "title": "Exact", "ideal_paise": 200}],
    [{"member_id": "v1", "picks": ["p_eq"]}, {"member_id": "v2", "picks": ["p_eq"]}],
    200,
)
assert eq_amts == {"p_eq": 200} and eq_recs == {"v1": {"p_eq": 100}, "v2": {"p_eq": 100}} and eq_unspent == 0

# - sub-supporter-count cost (rem_val < left_val): 0-paise remainder charges are omitted from receipts
rem_amts, rem_recs, rem_unspent, _ = tick_ballot._pure_equal_shares(
    [{"id": "p_one", "title": "One Paise", "ideal_paise": 1}],
    [{"member_id": "v1", "picks": ["p_one"]}, {"member_id": "v2", "picks": ["p_one"]}],
    200,
)
assert rem_amts == {"p_one": 1} and rem_unspent == 199
assert rem_recs == {"v1": {"p_one": 1}} and "v2" not in rem_recs


# ----------------------------------------------------------------------------
# 3. Nobody ticks -> 0 funded; 1 of 3 ticks too-costly idea -> 0 funded
# ----------------------------------------------------------------------------
con = fresh_con()
solo = core.create_node(con, "solo", "Solo Lane", kind="group")
ms = [make_member(con, f"s{i}") for i in range(3)]
for m in ms:
    core.join_node(con, solo["id"], m["id"], role="coordinator" if m == ms[0] else "member", auto_active=True)

r_none = core.open_round(con, solo["id"], 300_000)
p_costly = core.add_proposal(con, r_none["id"], ms[0]["id"], title="Big Generator", text="Costly.", ideal_paise=150_000, lead_id=ms[0]["id"])
core.freeze_proposals(con, r_none["id"], ballot_kind="ticks")
for m in ms:
    tick_ballot.submit_tick_ballot(con, r_none["id"], m["id"], [])
plan_none = tick_ballot.tally_equal_shares(con, r_none["id"])
assert json.loads(plan_none["amounts"]) == {p_costly["id"]: 0}
assert json.loads(plan_none["receipts"]) == {}
assert tick_ballot.format_rupee_receipt(con, core.get_round(con, r_none["id"]), ms[0]["id"]) == "You did not tick any ideas in this round."

# 1 of 3 ticks too-costly idea (150_000 > 100_000 equal share) -> 0 funded
r_one = core.open_round(con, solo["id"], 300_000)
p_big = core.add_proposal(con, r_one["id"], ms[0]["id"], title="Too Costly", text="Big.", ideal_paise=150_000, lead_id=ms[0]["id"])
core.freeze_proposals(con, r_one["id"], ballot_kind="ticks")
tick_ballot.submit_tick_ballot(con, r_one["id"], ms[0]["id"], [p_big["id"]])
tick_ballot.submit_tick_ballot(con, r_one["id"], ms[1]["id"], [])
tick_ballot.submit_tick_ballot(con, r_one["id"], ms[2]["id"], [])
plan_one = tick_ballot.tally_equal_shares(con, r_one["id"])
assert json.loads(plan_one["amounts"]) == {p_big["id"]: 0}
assert tick_ballot.format_rupee_receipt(con, core.get_round(con, r_one["id"]), ms[0]["id"]) == "None of the ideas you ticked were funded in this round."
assert tick_ballot.format_rupee_receipt(con, core.get_round(con, r_one["id"]), ms[1]["id"]) == "You did not tick any ideas in this round."


# ----------------------------------------------------------------------------
# 4. ballot_kind fixed at freeze_proposals + convo.err_text + unverified/role guards
# ----------------------------------------------------------------------------
# Invalid ballot_kind refused
r_bad = core.open_round(con, solo["id"], 100_000)
core.add_proposal(con, r_bad["id"], ms[0]["id"], title="Tea", text="Tea.", ideal_paise=50_000, lead_id=ms[0]["id"])
try:
    core.freeze_proposals(con, r_bad["id"], ballot_kind="stars")
    raise AssertionError("accepted bogus ballot_kind")
except core.PBError as e:
    assert e.code == "bad_ballot_kind"

# Points round refuses tick ballot
core.freeze_proposals(con, r_bad["id"], ballot_kind="points")
assert core.get_round(con, r_bad["id"])["ballot_kind"] == "points"
p_tea = core.eligible_proposals(con, r_bad["id"])[0]
try:
    tick_ballot.submit_tick_ballot(con, r_bad["id"], ms[0]["id"], [p_tea["id"]])
    raise AssertionError("tick ballot allowed on points round")
except core.PBError as e:
    assert e.code == "wrong_ballot_kind"
    assert convo.err_text(e) == "This round uses a different kind of vote."

# Ticks round refuses points ballot AND cannot be re-frozen
r_t = core.open_round(con, solo["id"], 100_000)
p_t = core.add_proposal(con, r_t["id"], ms[0]["id"], title="Bins", text="Bins.", ideal_paise=50_000, lead_id=ms[0]["id"])
core.freeze_proposals(con, r_t["id"], ballot_kind="ticks")
assert core.get_round(con, r_t["id"])["ballot_kind"] == "ticks"
try:
    core.freeze_proposals(con, r_t["id"], ballot_kind="points")
    raise AssertionError("re-froze round")
except core.PBError as e:
    assert e.code == "wrong_stage"
try:
    core.submit_ballot(con, r_t["id"], ms[0]["id"], {p_t["id"]: 100})
    raise AssertionError("points ballot allowed on ticks round")
except core.PBError as e:
    assert e.code == "wrong_ballot_kind"
    assert convo.err_text(e) == "This round uses a different kind of vote."

# Unknown proposal ID refused
try:
    tick_ballot.submit_tick_ballot(con, r_t["id"], ms[0]["id"], ["p_does_not_exist"])
    raise AssertionError("unknown proposal allowed")
except core.PBError as e:
    assert e.code == "unknown_proposal"


# ----------------------------------------------------------------------------
# 5. WhatsApp prompt, parser, and rupee receipt helpers
# ----------------------------------------------------------------------------
prompt_txt, p_ids, p_titles = tick_ballot.format_tick_prompt(con, solo, r_t, cur=[p_t["id"]])
assert "Solo Lane" in prompt_txt and "Bins" in prompt_txt and "ticked" in prompt_txt
assert p_ids == [p_t["id"]] and p_titles == ["Bins"]

ids3 = ["id_1", "id_2", "id_3"]
assert tick_ballot.parse_tick_reply("1 and 3", ids3) == ["id_1", "id_3"]
assert tick_ballot.parse_tick_reply("1 aur 3", ids3) == ["id_1", "id_3"]
assert tick_ballot.parse_tick_reply("1) 3)", ids3) == ["id_1", "id_3"]
assert tick_ballot.parse_tick_reply("1.", ids3) == ["id_1"]
assert tick_ballot.parse_tick_reply("१ ३", ids3) == ["id_1", "id_3"]
assert tick_ballot.parse_tick_reply("all", ids3) == ids3
assert tick_ballot.parse_tick_reply("none", ids3) == []
assert tick_ballot.parse_tick_reply("NONE", ids3) == [] and tick_ballot.parse_tick_reply("none of these", ids3) == []
for _bare in ("nako", "no", "No.", "nahi", "नको"):      # a bare no may answer something else we sent: it is not an empty ballot
    assert isinstance(tick_ballot.parse_tick_reply(_bare, ids3), str) and "reply NONE" in tick_ballot.parse_tick_reply(_bare, ids3)
assert tick_ballot.parse_tick_reply("1, 3, 1", ids3) == ["id_1", "id_3"]
assert isinstance(tick_ballot.parse_tick_reply("9", ids3), str)
assert isinstance(tick_ballot.parse_tick_reply("hello", ids3), str)


# ----------------------------------------------------------------------------
# 6. Full pool journey: unverified guard -> verify -> freeze(ticks) -> tick ->
#    advance -> ratify -> close_ratification -> payouts -> ballot_hash preserved
# ----------------------------------------------------------------------------
pool = core.create_node(con, "goa-pool", "Goa Business Commons", kind="pool", pool_vote="nodes", cosign_min=1, pool_ratify="majority")
tre = make_member(con, "treasurer")
core.join_node(con, pool["id"], tre["id"], role="treasurer", auto_active=True)

a1 = core.apply(con, pool["id"], business="Mandrem Tailors", applicant="Rekha", role="owner", phone="919811111111")
a2 = core.apply(con, pool["id"], business="Lane Cafe", applicant="Joao", role="owner", phone="919822222222")
a3 = core.apply(con, pool["id"], business="Siolim Spice", applicant="Meera", role="owner", phone="919833333333")
m1 = core.enter_from_application(con, a1["id"])
m2 = core.enter_from_application(con, a2["id"])
m3 = core.enter_from_application(con, a3["id"])
staff1 = make_member(con, "tailor_staff")
core.join_node(con, a1["node_id"], staff1["id"], role="member", auto_active=True)

# Verify only 2 of 3 first; unverified a3 must be blocked from ticking
core.verify_application(con, a1["id"], tre["id"])
core.verify_application(con, a2["id"], tre["id"])
for aid_node in (a1["node_id"], a2["node_id"], a3["node_id"]):
    with db.tx(con):
        con.execute("UPDATE nodes SET charter_at=? WHERE id=?", (db.now(), aid_node))

rnd = core.open_round(con, pool["id"], 300_000)  # ₹3,000
p_scoot = core.add_proposal(con, rnd["id"], m1["id"], title="Delivery scooter", text="Shared scooter.", ideal_paise=150_000, lead_id=m1["id"], payee_upi="scooter@okaxis")
p_bins = core.add_proposal(con, rnd["id"], m2["id"], title="Street bins", text="Clean lane.", ideal_paise=100_000, lead_id=m2["id"])
p_neon = core.add_proposal(con, rnd["id"], m1["id"], title="Neon sign", text="Unticked.", ideal_paise=80_000, lead_id=m1["id"])

frozen = core.freeze_proposals(con, rnd["id"], ballot_kind="ticks")
assert len(frozen) == 3

# Unverified business refused
try:
    tick_ballot.submit_tick_ballot(con, rnd["id"], m3["id"], [p_scoot["id"]])
    raise AssertionError("unverified child voted")
except core.PBError as e:
    assert e.code == "not_verified"

# Staff member in nodes pool refused
try:
    tick_ballot.submit_tick_ballot(con, rnd["id"], staff1["id"], [p_scoot["id"]])
    raise AssertionError("staff voted in nodes pool")
except core.PBError as e:
    assert e.code == "node_votes_by_coordinator"

# Verify a3, then all 3 shops vote
core.verify_application(con, a3["id"], tre["id"])
tick_ballot.submit_tick_ballot(con, rnd["id"], m1["id"], [p_scoot["id"], p_bins["id"]])
tick_ballot.submit_tick_ballot(con, rnd["id"], m2["id"], [p_scoot["id"], p_bins["id"]])
tb3 = tick_ballot.submit_tick_ballot(con, rnd["id"], m3["id"], [p_bins["id"]])
assert tb3["revision"] == 1
tb3 = tick_ballot.submit_tick_ballot(con, rnd["id"], m3["id"], [p_bins["id"]])
assert tb3["revision"] == 2

expected_hash = core.ballot_hash(con, rnd["id"])
assert len(expected_hash) == 64

# advance(): ballots -> tally_equal_shares -> ratifying ("compute")
step = core.advance(con, rnd["id"])
assert step == "compute"
rnd = core.get_round(con, rnd["id"])
assert rnd["status"] == "ratifying" and rnd["winner_plan_id"]

plan = next(p for p in core.plans_of(con, rnd["id"]) if p["id"] == rnd["winner_plan_id"])
assert plan["rule"] == "mes"
amts = json.loads(plan["amounts"])
# Share = 100_000 each.
# p_bins (3 supporters, cost 100_000): ratio = (100k/3)/100k = 1/3 -> funded first! Each pays ~33_333..
# p_scoot (2 supporters m1,m2, cost 150_000): m1+m2 have ~66_666 each = 133_333 < 150_000 -> NOT funded!
# p_neon (0 supporters): NOT funded!
assert amts[p_bins["id"]] == 100_000 and amts[p_scoot["id"]] == 0 and amts[p_neon["id"]] == 0, amts
rec_msg = tick_ballot.format_rupee_receipt(con, rnd, m3["id"])
assert "Street bins" in rec_msg and "₹" in rec_msg

# Ratify (m1, staff1, m2 approve -> 2 of 3 businesses pass; m3 silent -> majority passes)
core.submit_ratification(con, rnd["id"], m1["id"], rnd["winner_plan_id"], "approve")
core.submit_ratification(con, rnd["id"], staff1["id"], rnd["winner_plan_id"], "approve")
core.submit_ratification(con, rnd["id"], m2["id"], rnd["winner_plan_id"], "approve")

step2 = core.advance(con, rnd["id"])
assert step2 == "close"
rnd = core.get_round(con, rnd["id"])
assert rnd["status"] == "ratified"

dec = db.row(con.execute("SELECT * FROM decisions WHERE round_id=?", (rnd["id"],)).fetchone())
assert dec["verdict"] == "ratified" and dec["ballot_hash"] == expected_hash
ex = core.export_node(con, pool["id"])
assert ex["tallies"][0]["ballot_hash"] == expected_hash
assert ex["decisions"][0]["plan_rule"] == "mes"

q = core.payout_queue(con, rnd["id"])
assert len(q) == 1 and q[0]["proposal_id"] == p_bins["id"] and q[0]["amount_paise"] == 100_000
core.mark_paid(con, q[0]["id"], "UPI9988776655")
assert core.get_round(con, rnd["id"])["status"] == "paid"

# Verify rowcount on real cursor (SQLite Cursor and Postgres _PgCursor) and _PgCursor wrapper
assert con.execute("UPDATE rounds SET status=status WHERE id=?", (rnd["id"],)).rowcount == 1
class _DummyRawCur:
    description = None
    rowcount = 3
pgc = db._PgCursor(_DummyRawCur())
assert pgc.rowcount == 3

# ----------------------------------------------------------------------------
# 7. remove_business and wipe delete tick_ballots; tally ignores removed/unverified shops
# ----------------------------------------------------------------------------
pool_rm = core.create_node(con, "rm-pool", "Remove Tick Pool", kind="pool", pool_vote="nodes", cosign_min=0)
tre_rm = make_member(con, "tre_rm")
core.join_node(con, pool_rm["id"], tre_rm["id"], role="treasurer", auto_active=True)

ar1 = core.apply(con, pool_rm["id"], business="Keep Shop", applicant="Keep", role="owner", phone="919844444441")
ar2 = core.apply(con, pool_rm["id"], business="Gone Shop", applicant="Gone", role="owner", phone="919844444442")
ar3 = core.apply(con, pool_rm["id"], business="Unver Shop", applicant="Unver", role="owner", phone="919844444443")
mr1 = core.enter_from_application(con, ar1["id"])
mr2 = core.enter_from_application(con, ar2["id"])
mr3 = core.enter_from_application(con, ar3["id"])
for a_item in (ar1, ar2, ar3):
    core.verify_application(con, a_item["id"], tre_rm["id"])
    with db.tx(con):
        con.execute("UPDATE nodes SET charter_at=? WHERE id=?", (db.now(), a_item["node_id"]))

rnd_rm = core.open_round(con, pool_rm["id"], 200_000)
p_keep = core.add_proposal(con, rnd_rm["id"], mr1["id"], title="Keep Idea", text="Keep.", ideal_paise=100_000, lead_id=mr1["id"])
p_gone = core.add_proposal(con, rnd_rm["id"], mr1["id"], title="Gone Idea", text="Gone.", ideal_paise=100_000, lead_id=mr1["id"])
core.freeze_proposals(con, rnd_rm["id"], ballot_kind="ticks")

tick_ballot.submit_tick_ballot(con, rnd_rm["id"], mr1["id"], [p_keep["id"]])
tick_ballot.submit_tick_ballot(con, rnd_rm["id"], mr2["id"], [p_gone["id"]])
tick_ballot.submit_tick_ballot(con, rnd_rm["id"], mr3["id"], [p_gone["id"]])

# Remove ar2 ("Gone Shop"): its tick ballot is deleted from DB
wipe_businesses.remove_business(con, ar2["node_id"])
assert con.execute("SELECT COUNT(*) FROM tick_ballots WHERE round_id=? AND member_id=?", (rnd_rm["id"], mr2["id"])).fetchone()[0] == 0

# Unverify ar3 ("Unver Shop") without deleting its row: tally_equal_shares ignores it (defense-in-depth)!
with db.tx(con):
    con.execute("UPDATE applications SET status='rejected' WHERE id=?", (ar3["id"],))
plan_rm = tick_ballot.tally_equal_shares(con, rnd_rm["id"])
amts_rm = json.loads(plan_rm["amounts"])
recs_rm = json.loads(plan_rm["receipts"])
# Only mr1 remains valid (1 voter with full 200_000 share) -> p_keep funded for 100_000, p_gone gets 0, mr2/mr3 not in receipts!
assert amts_rm[p_keep["id"]] == 100_000 and amts_rm[p_gone["id"]] == 0, amts_rm
assert set(recs_rm.keys()) == {mr1["id"]}, recs_rm

# wipe_pool also clears tick_ballots cleanly
wipe_businesses.wipe_pool(con, pool_rm["id"])
assert con.execute("SELECT COUNT(*) FROM tick_ballots WHERE round_id=?", (rnd_rm["id"],)).fetchone()[0] == 0

# Finding #5 (R5): Multi-pool member in p1 + p2/shop-c -> remove_business("p2/shop-c") still deletes tick_ballots & updates ballot_hash
p1 = core.create_node(con, "p1", "Pool One", kind="pool", pool_vote="nodes", cosign_min=0)
p2 = core.create_node(con, "p2", "Pool Two", kind="pool", pool_vote="nodes", cosign_min=0)
tre_mp = make_member(con, "tre_mp")
core.join_node(con, p1["id"], tre_mp["id"], role="treasurer", auto_active=True)
core.join_node(con, p2["id"], tre_mp["id"], role="treasurer", auto_active=True)

app_c = core.apply(con, p2["id"], business="Shop C", applicant="Owner C", role="owner", phone="919855555551")
app_d = core.apply(con, p2["id"], business="Shop D", applicant="Owner D", role="owner", phone="919855555552")
oc = core.enter_from_application(con, app_c["id"])
od = core.enter_from_application(con, app_d["id"])
for a_item in (app_c, app_d):
    core.verify_application(con, a_item["id"], tre_mp["id"])
    with db.tx(con):
        con.execute("UPDATE nodes SET charter_at=? WHERE id=?", (db.now(), a_item["node_id"]))
# Give Shop C's owner a membership in p1 as well
core.join_node(con, p1["id"], oc["id"], role="member", auto_active=True)

rnd_mp = core.open_round(con, p2["id"], 200_000)
p_mp1 = core.add_proposal(con, rnd_mp["id"], od["id"], title="MP Idea 1", text="One.", ideal_paise=100_000, lead_id=od["id"])
p_mp2 = core.add_proposal(con, rnd_mp["id"], od["id"], title="MP Idea 2", text="Two.", ideal_paise=100_000, lead_id=od["id"])
core.freeze_proposals(con, rnd_mp["id"], ballot_kind="ticks")

tick_ballot.submit_tick_ballot(con, rnd_mp["id"], oc["id"], [p_mp1["id"]])
tick_ballot.submit_tick_ballot(con, rnd_mp["id"], od["id"], [p_mp2["id"]])
hash_before_rm = core.ballot_hash(con, rnd_mp["id"])

rm_c = wipe_businesses.remove_business(con, app_c["node_id"])
assert rm_c["removed"] == "p2/shop-c"
assert rm_c["members_anonymised"] == 0  # still active in p1
assert con.execute("SELECT COUNT(*) FROM tick_ballots WHERE round_id=? AND member_id=?", (rnd_mp["id"], oc["id"])).fetchone()[0] == 0
assert core.ballot_hash(con, rnd_mp["id"]) != hash_before_rm
# Member oc remains intact in p1
assert core.node_in_tree(con, p1["id"], oc["id"])["id"] == p1["id"]


# --- exact shares: 15 voters and ₹5,00,000 is 33,333.33 each; flooring that to whole paise refused ideas the voters could pay for ---
_v15 = [f"m_{i:02d}" for i in range(15)]
_one = [{"id": "p_all", "title": "Everything", "ideal_paise": 500000_00}]
_amt, _rec, _un, _ = tick_ballot._pure_equal_shares(_one, [{"member_id": v, "picks": ["p_all"]} for v in _v15], 500000_00)
assert _amt == {"p_all": 500000_00} and _un == 0 and sum(r["p_all"] for r in _rec.values()) == 500000_00, (_amt, _un)
_two = [{"id": "p_a", "title": "A", "ideal_paise": 100000_00}]
_amt, _rec, _un, _ = tick_ballot._pure_equal_shares(_two, [{"member_id": v, "picks": ["p_a"] if i < 3 else []} for i, v in enumerate(_v15)], 500000_00)
assert _amt == {"p_a": 100000_00}, _amt                      # 3 of 15 hold exactly ₹1,00,000 between them
_three = [{"id": "p_big", "title": "Big", "ideal_paise": 200000_00}, {"id": "p_small", "title": "Small", "ideal_paise": 150000_00}]
_b = [{"member_id": v, "picks": ["p_big"] if i < 6 else (["p_small"] if i < 11 else [])} for i, v in enumerate(_v15)]
_amt, _, _, _ = tick_ballot._pure_equal_shares(_three, _b, 500000_00)
assert _amt == {"p_big": 200000_00, "p_small": 150000_00}, _amt   # 6 hold ₹2,00,000 and 5 hold ₹1,66,666: both are paid for


# --- completion (Add1U), off unless switched on: the same votes, more of the fund used, never more than the fund ---------
_ideas = [{"id": "p_scoot", "title": "Scooter", "ideal_paise": 120000_00}, {"id": "p_book", "title": "Bookkeeper", "ideal_paise": 90000_00},
          {"id": "p_cold", "title": "Cold room", "ideal_paise": 180000_00}, {"id": "p_pack", "title": "Packaging", "ideal_paise": 75000_00}]
_t = [["p_scoot", "p_book"], ["p_book"], ["p_scoot", "p_book", "p_cold", "p_pack"], ["p_scoot", "p_cold"], ["p_cold"],
      ["p_scoot", "p_book", "p_cold", "p_pack"], [], ["p_scoot", "p_cold"], ["p_scoot"], ["p_scoot"]]
_b = [{"member_id": f"m_{i}", "picks": t} for i, t in enumerate(_t)]
_plain = tick_ballot._pure_equal_shares(_ideas, _b, 500000_00)
assert _plain[0] == {"p_scoot": 120000_00, "p_book": 90000_00, "p_cold": 0, "p_pack": 0} and _plain[2] == 290000_00      # ₹2,90,000 left, the cold room (5 of 10) unpaid
_full = tick_ballot._equal_shares_add1u(_ideas, _b, 500000_00)
assert _full[0]["p_cold"] == 180000_00 and _full[0]["p_scoot"] and _full[0]["p_book"], _full[0]
assert sum(_full[0].values()) <= 500000_00 and _full[2] == 500000_00 - sum(_full[0].values()) and "Add1U" in _full[3][0]
for _trial in range(60):
    _r = random.Random(9000 + _trial)
    _ps = [{"id": f"p{j}", "title": f"Idea {j}", "ideal_paise": _r.randrange(1, 21) * 10000_00} for j in range(_r.randrange(5, 13))]
    _bs = [{"member_id": f"m{i:02d}", "picks": [p["id"] for p in _ps if _r.random() < 0.35]} for i in range(_r.randrange(8, 16))]
    _a0, _a1 = tick_ballot._pure_equal_shares(_ps, _bs, 500000_00), tick_ballot._equal_shares_add1u(_ps, _bs, 500000_00)
    assert sum(_a1[0].values()) <= 500000_00 and sum(_a1[0].values()) >= sum(_a0[0].values()), _trial
    assert all(v in (0, p["ideal_paise"]) for p in _ps for v in [_a1[0][p["id"]]])
    assert all(not _a1[0][p["id"]] or any(p["id"] in b["picks"] for b in _bs) for p in _ps)          # nothing nobody ticked

print("TICK BALLOT OK · 300 random rounds · 3x60 tie-breaks · guards · parser · full journey · hash preserved")
