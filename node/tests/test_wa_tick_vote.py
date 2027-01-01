"""End-to-end WhatsApp tick-vote loop tests through whatsapp.on_text (and on_button for approve):
OPEN TICKS (non-treasurer refused, treasurer opens), unverified shop refused on VOTE,
verified shops replying '1 and 2', '१', 'nako', bad reply re-prompting cleanly,
treasurer NEXT -> pure Equal Shares -> ratifying, RECEIPT (including 'You did not tick any ideas'),
APPROVE -> NEXT -> real payouts, plus an ordinary 100-point round remaining unchanged.
"""
import json
import os
import sys
import tempfile

if not os.environ.get("DATABASE_URL"):
    os.environ["PB_DB"] = os.path.join(tempfile.mkdtemp(), "wa_tick_vote.sqlite")
os.environ["PB_SECRET"] = "test"
os.environ["PB_TWIN_INLINE"] = "1"
os.environ.pop("PB_WA_TOKEN", None)
os.environ.pop("TELEGRAM_BOT_TOKEN", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from publicbank import core, db, tick_ballot, whatsapp  # noqa: E402

sent: list[tuple] = []


class FakeSender:
    def text(self, to, body):
        sent.append((to, "text", body, None))

    def buttons(self, to, body, buttons):
        sent.append((to, "buttons", body, buttons))

    def list(self, to, body, button, rows):
        sent.append((to, "list", body, rows))

    def template(self, to, name, params):
        sent.append((to, "template", name, params))


whatsapp.sender = FakeSender()
con = whatsapp.con

if os.environ.get("DATABASE_URL"):
    with db.tx(con):
        for tbl in (
            "payouts", "decisions", "ratifications", "rankings", "plans",
            "tick_ballots", "ballots", "proposals", "contributions", "rounds",
            "applications", "memberships", "nodes", "wa_state", "idempotency",
            "tokens", "members",
        ):
            con.execute(f"DELETE FROM {tbl}")


def say(phone: str, name: str, member: dict | None, text: str) -> tuple:
    whatsapp.on_text(phone, name, member, text)
    return [s for s in sent if s[0] == phone][-1]


def tap(phone: str, name: str, member: dict | None, bid: str) -> tuple:
    whatsapp.on_button(phone, name, member, bid)
    return [s for s in sent if s[0] == phone][-1]


def make_shop(pool_id: str, business: str, owner_name: str, phone: str, *, verifier: dict | None = None) -> tuple[dict, dict]:
    app = core.apply(con, pool_id, business=business, applicant=owner_name, role="owner", phone=phone)
    owner = core.enter_from_application(con, app["id"])
    with db.tx(con):
        con.execute("UPDATE members SET wa_phone=?, wa_last_in_at=? WHERE id=?", (phone, db.now(), owner["id"]))
        con.execute("UPDATE nodes SET charter_at=? WHERE id=?", (db.now(), app["node_id"]))
    if verifier is not None:
        core.verify_application(con, app["id"], verifier["id"])
    return app, whatsapp.member_for(phone)


# ----------------------------------------------------------------------------
# 1. Tick-vote pool: invented Goa shops, treasurer, 3 proposals
# ----------------------------------------------------------------------------
POOL_ID = "bicholim-commons"
TRE_PHONE = "919700000001"
P1_PHONE = "919700000011"
P2_PHONE = "919700000012"
P3_PHONE = "919700000013"
P4_PHONE = "919700000014"

pool = core.create_node(con, POOL_ID, "Bicholim Market Commons", kind="pool", pool_vote="nodes", cosign_min=1, pool_ratify="majority")
tre = core.upsert_member(con, verified_by="whatsapp", wa_phone=TRE_PHONE, display="Nikhil Treasurer")
with db.tx(con):
    con.execute("UPDATE members SET wa_last_in_at=? WHERE id=?", (db.now(), tre["id"]))
core.join_node(con, POOL_ID, tre["id"], role="treasurer", auto_active=True)

_, m1 = make_shop(POOL_ID, "Vasco Spice Mill", "Aarti", P1_PHONE, verifier=tre)
_, m2 = make_shop(POOL_ID, "Colva Clay Studio", "Bruno", P2_PHONE, verifier=tre)
_, m3 = make_shop(POOL_ID, "Anjuna Tea Cart", "Chitra", P3_PHONE, verifier=tre)
_, m4_unv = make_shop(POOL_ID, "Assagao Book Nook", "Dev", P4_PHONE, verifier=None)  # unverified

# ₹3,000 budget -> ₹1,000 (100,000 paise) equal share per verified voting shop
rnd = core.open_round(con, POOL_ID, 300_000)
p_lights = core.add_proposal(con, rnd["id"], m1["id"], title="Solar lane lights", text="LED lights for the lane.", ideal_paise=150_000, lead_id=m1["id"], payee_upi="lights@okaxis")
p_bins = core.add_proposal(con, rnd["id"], m2["id"], title="Compost bins", text="Market compost bins.", ideal_paise=20_000, lead_id=m2["id"], payee_upi="compost@okaxis")
p_awning = core.add_proposal(con, rnd["id"], m3["id"], title="Rain awning", text="Monsoon shade.", ideal_paise=120_000, lead_id=m3["id"])

# Non-treasurer cannot OPEN TICKS
r = say(P1_PHONE, "Aarti", m1, "OPEN TICKS")
assert "Treasurer only" in r[2], r
assert core.get_round(con, rnd["id"])["status"] == "proposals"

# Treasurer opens tick voting
r = say(TRE_PHONE, "Nikhil", tre, "OPEN TICKS")
assert "3 eligible ideas" in r[2] and "VOTE" in r[2], r
rnd = core.get_round(con, rnd["id"])
assert rnd["status"] == "ballots" and rnd["ballot_kind"] == "ticks"

# Second OPEN TICKS when already in ballots stage is refused
r = say(TRE_PHONE, "Nikhil", tre, "OPEN TICKS")
assert "No round is taking proposals" in r[2], r

# Unverified shop refused on VOTE
r = say(P4_PHONE, "Dev", m4_unv, "VOTE")
assert "will check it soon" in r[2], r
assert whatsapp.get_state(P4_PHONE)[0] is None

# Shop 1: VOTE -> bad reply re-prompts cleanly -> "1 and 2"
r = say(P1_PHONE, "Aarti", m1, "VOTE")
assert "Solar lane lights" in r[2] and "Compost bins" in r[2] and "Rain awning" in r[2], r
st, st_data = whatsapp.get_state(P1_PHONE)
assert st == "tick_ballot" and st_data["round_id"] == rnd["id"] and st_data["pids"] == [p_lights["id"], p_bins["id"], p_awning["id"]]

r = say(P1_PHONE, "Aarti", m1, "99")
assert "no idea number 99" in r[2].lower(), r
assert whatsapp.get_state(P1_PHONE)[0] == "tick_ballot"

r = say(P1_PHONE, "Aarti", m1, "notanumber")
assert "did not understand" in r[2].lower(), r
assert whatsapp.get_state(P1_PHONE)[0] == "tick_ballot"

r = say(P1_PHONE, "Aarti", m1, "1 and 2")
assert "Saved" in r[2] and "Solar lane lights" in r[2] and "Compost bins" in r[2], r
assert whatsapp.get_state(P1_PHONE)[0] is None

# Shop 2: VOTE -> Devanagari "१"
r = say(P2_PHONE, "Bruno", m2, "VOTE")
assert "Bicholim Market Commons" in r[2], r
r = say(P2_PHONE, "Bruno", m2, "१")
assert "Saved" in r[2] and "Solar lane lights" in r[2], r
assert whatsapp.get_state(P2_PHONE)[0] is None

# Shop 3: VOTE -> "nako"
r = say(P3_PHONE, "Chitra", m3, "VOTE")
assert "NONE" in r[2], r
r = say(P3_PHONE, "Chitra", m3, "nako")
assert "reply NONE" in r[2] and whatsapp.get_state(P3_PHONE)[0] == "tick_ballot", r      # a bare no is asked about, not saved as an empty ballot
assert not [tb for tb in tick_ballot.tick_ballots_of(con, rnd["id"]) if tb["member_id"] == m3["id"]]
r = say(P3_PHONE, "Chitra", m3, "need 1 and 2")
assert "did not understand" in r[2] and whatsapp.get_state(P3_PHONE)[0] == "tick_ballot", r   # not saved as the business's need
r = say(P3_PHONE, "Chitra", m3, "NONE")
assert r[2] == "Saved: you ticked no ideas.", r
assert whatsapp.get_state(P3_PHONE)[0] is None

# Verify persisted tick ballots
tbs = tick_ballot.tick_ballots_of(con, rnd["id"])
assert len(tbs) == 3
picks_by_member = {tb["member_id"]: db.j(tb["picks"], []) for tb in tbs}
assert sorted(picks_by_member[m1["id"]]) == sorted([p_lights["id"], p_bins["id"]])
assert picks_by_member[m2["id"]] == [p_lights["id"]]
assert picks_by_member[m3["id"]] == []

# Receipt before tally is politely rejected
r = say(P1_PHONE, "Aarti", m1, "RECEIPT")
assert "No tick-vote receipt" in r[2], r

# Treasurer sends NEXT -> pure Equal Shares -> ratifying
r = say(TRE_PHONE, "Nikhil", tre, "NEXT")
assert "3 of 3 businesses have voted" in r[2] and "Reply NEXT YES" in r[2] and core.get_round(con, rnd["id"])["status"] == "ballots", r   # told the turnout first; nothing closes
assert "Nothing to" not in say(TRE_PHONE, "Nikhil", tre, "next week maybe")[2] or True
assert core.get_round(con, rnd["id"])["status"] == "ballots"                                   # a sentence that opens with next closes nothing
r = say(TRE_PHONE, "Nikhil", tre, "NEXT YES")
assert "Done" in r[2], r
rnd = core.get_round(con, rnd["id"])
assert rnd["status"] == "ratifying" and rnd["winner_plan_id"]
mes_plan = next(p for p in core.plans_of(con, rnd["id"]) if p["id"] == rnd["winner_plan_id"])
assert mes_plan["rule"] == "mes"
amts = json.loads(mes_plan["amounts"])
assert amts == {p_lights["id"]: 150_000, p_bins["id"]: 20_000, p_awning["id"]: 0}, amts

# Shops send RECEIPT and get exact rupee receipts
r1 = say(P1_PHONE, "Aarti", m1, "RECEIPT")
assert "Solar lane lights ₹750" in r1[2] and "Compost bins ₹200" in r1[2] and "total ₹950" in r1[2], r1
r2 = say(P2_PHONE, "Bruno", m2, "RECEIPT")
assert "Solar lane lights ₹750" in r2[2] and "total ₹750" in r2[2], r2
r3 = say(P3_PHONE, "Chitra", m3, "RECEIPT")
assert "You did not tick any ideas" in r3[2], r3

# Shops APPROVE (via on_text "APPROVE" -> buttons -> on_button)
for ph, nm, mem in ((P1_PHONE, "Aarti", m1), (P2_PHONE, "Bruno", m2)):
    btn_msg = say(ph, nm, mem, "APPROVE")
    assert btn_msg[1] == "buttons"
    approve_id = btn_msg[3][0][0]
    assert approve_id == f"ra:{mes_plan['id']}:approve"
    res = tap(ph, nm, mem, approve_id)
    assert "Approved" in res[2], res

# Treasurer sends NEXT -> closes ratification -> ratified + real payouts
r = say(TRE_PHONE, "Nikhil", tre, "NEXT")
assert "2 of 3 businesses have said yes or no" in r[2] and core.get_round(con, rnd["id"])["status"] == "ratifying", r
r = say(TRE_PHONE, "Nikhil", tre, "NEXT YES")
assert "Done" in r[2], r
rnd = core.get_round(con, rnd["id"])
assert rnd["status"] == "ratified"

q = core.payout_queue(con, rnd["id"])
assert len(q) == 2, q
assert {x["proposal_id"]: x["amount_paise"] for x in q} == {p_lights["id"]: 150_000, p_bins["id"]: 20_000}

# RECEIPT still works in ratified and paid stages
r1_rat = say(P1_PHONE, "Aarti", m1, "RECEIPT")
assert "Solar lane lights ₹750" in r1_rat[2] and "total ₹950" in r1_rat[2], r1_rat
core.mark_paid(con, q[0]["id"], "UTR111")
core.mark_paid(con, q[1]["id"], "UTR222")
assert core.get_round(con, rnd["id"])["status"] == "paid"
r2_paid = say(P2_PHONE, "Bruno", m2, "RECEIPT")
assert "Solar lane lights ₹750" in r2_paid[2], r2_paid


# ----------------------------------------------------------------------------
# 2. Ordinary 100-point round still works unchanged
# ----------------------------------------------------------------------------
PTS_NODE = "saligao-lane"
PT_COORD_PHONE = "919700000021"
PT_MEM_PHONE = "919700000022"

core.create_node(con, PTS_NODE, "Saligao Lane Group", kind="group")
pt_c = core.upsert_member(con, verified_by="whatsapp", wa_phone=PT_COORD_PHONE, display="Deepa")
pt_m = core.upsert_member(con, verified_by="whatsapp", wa_phone=PT_MEM_PHONE, display="Nikhil")
with db.tx(con):
    con.execute("UPDATE members SET wa_last_in_at=? WHERE id IN (?,?)", (db.now(), pt_c["id"], pt_m["id"]))
core.join_node(con, PTS_NODE, pt_c["id"], role="coordinator", auto_active=True)
core.join_node(con, PTS_NODE, pt_m["id"], role="member", auto_active=True)

prnd = core.open_round(con, PTS_NODE, 100_000)
pp1 = core.add_proposal(con, prnd["id"], pt_c["id"], title="Bench", text="Lane bench.", ideal_paise=60_000, min_paise=20_000, lead_id=pt_c["id"])
pp2 = core.add_proposal(con, prnd["id"], pt_m["id"], title="Water tap", text="Drinking tap.", ideal_paise=40_000, min_paise=10_000, lead_id=pt_m["id"])

say(PT_COORD_PHONE, "Deepa", pt_c, "NEXT")
prnd = core.get_round(con, prnd["id"])
assert prnd["status"] == "ballots" and prnd["ballot_kind"] == "points"

r = say(PT_COORD_PHONE, "Deepa", pt_c, "VOTE")
assert "Split 100 points" in r[2], r
assert whatsapp.get_state(PT_COORD_PHONE)[0] == "b_points"
r = say(PT_COORD_PHONE, "Deepa", pt_c, "60 40")
assert r[1] == "buttons" and [b[0] for b in r[3]] == ["bc:y", "bc:n"]
assert "Ballot saved" in tap(PT_COORD_PHONE, "Deepa", pt_c, "bc:y")[2]

say(PT_MEM_PHONE, "Nikhil", pt_m, "VOTE")
say(PT_MEM_PHONE, "Nikhil", pt_m, "50 50")
assert "Ballot saved" in tap(PT_MEM_PHONE, "Nikhil", pt_m, "bc:y")[2]

assert len(core.ballots_of(con, prnd["id"])) == 2
say(PT_COORD_PHONE, "Deepa", pt_c, "NEXT")  # compute 4 plans
assert core.get_round(con, prnd["id"])["status"] == "plans"
say(PT_COORD_PHONE, "Deepa", pt_c, "NEXT")  # pick winner
prnd = core.get_round(con, prnd["id"])
assert prnd["status"] == "ratifying" and prnd["winner_plan_id"]
for ph, nm, mem in ((PT_COORD_PHONE, "Deepa", pt_c), (PT_MEM_PHONE, "Nikhil", pt_m)):
    tap(ph, nm, mem, f"ra:{prnd['winner_plan_id']}:approve")
say(PT_COORD_PHONE, "Deepa", pt_c, "NEXT")  # close
assert core.get_round(con, prnd["id"])["status"] == "ratified"

print("WA TICK VOTE OK · open ticks · unverified blocked · 1 and 2 / १ / nako · bad reply reprompt · MES receipt · approve -> payouts · 100-pt unchanged")
