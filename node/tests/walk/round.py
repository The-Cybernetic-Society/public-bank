"""One whole round with 15 made-up businesses, start to finish, as owners and the treasurer would live it: registration on the
web form, the first message, the conversation, the sentence each business agrees to share, ideas drafted and approved, the
vote opened and announced, the count, approval, payment, the public board, a check-in. It prints what reaches each phone.
Not one of the suites: run it by hand and read it.  python tests/walk/round.py [-v]   (PB_TICK_COMPLETION=add1u to see completion)
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *
import sys
VERBOSE = "-v" in sys.argv
rnd = setup_pool()
say(BOSS, "STATUS")
register_all()
verify([s[0] for s in SHOPS if s[5]])
days_pass(2)

# ---------- 1. the first message ----------
out = say(BOSS, "INVITE")[-1]
code = out.split("INVITE SEND ")[1].split()[0]
mark = len(delivered)
print("SEND:", say(BOSS, f"INVITE SEND {code}")[-1].split("\n")[0][:80])
got = [d for d in delivered[mark:] if d["kind"] == "template"]
print("first messages delivered:", len(got), "| refused:", len(refused), "| lost:", len(lost))

# ---------- 2. owners answer in their own ways, some the next day ----------
FIRST_REPLY = ["TALK", "talk", "ok", "Hi", "Yes", "haan", "Hello who is this?", "TALK", "👍", "Talk", "what is this", "TALK", "ok", "namaste", "yes please"]
def converse(i, show=False):
    name, ph, about, need, line, verified = SHOPS[i]
    log = []
    def s(t):
        r = say(ph, t, show=show); log.append((t, r)); return r[-1] if r else "(NO REPLY)"
    r = s(FIRST_REPLY[i])
    guard = 0
    while guard < 14:
        guard += 1
        low = r.lower()
        if "is this correct? reply ok" in low: r = s("ok")
        elif "question 1 of 2" in low: r = s(line)
        elif "question 2 of 2" in low: r = s("About 10 hours a week")
        elif "would your business use this" in low: r = s(["Yes we would use it", "no", "nahi chahiye", "haan", "maybe, depends on the cost", "YES"][ (i+guard) % 6])
        elif "is that a yes or a no" in low: r = s("yes")
        elif "is this correct? reply yes" in low: r = s("YES")
        elif "reply share if that is fine" in low: r = s(["SHARE", "share", "yes", "PRIVATE", "EDIT We need cheaper ice and cold storage", "Share."][i % 6])
        elif "i want to be sure" in low: r = s("SHARE")
        else: break
    return log, r
ends = {}
for i in range(15):
    if i in (4, 9): days_pass(0.6)      # some answer the next day, after their window from the first reply has moved
    log, last = converse(i, show=VERBOSE and i in (0, 6, 10))
    ends[SHOPS[i][0]] = (len(log), last[:110].replace("\n", " / "))
for k, v in ends.items(): print(f"  {k:20s} turns={v[0]:2d} end: {v[1]}")
print(say(BOSS, "INVITE STATUS")[-1])
print("lost so far (free text outside the 24h window):", len(lost), "| refused:", len(refused))
import pickle

# ---------- 3. ideas are drafted from the approved summaries; a person approves each ----------
days_pass(3)
import harness
harness.IDEAS[:] = [
    {"title": "Shared cold room and ice maker", "plain_description": "One cold room and an ice machine that fish, dairy and juice sellers book by the crate.", "suggested_usage_rule": "Book crate space each week.", "cost_rupees": 180000},
    {"title": "Shared delivery scooter and rider", "plain_description": "An electric scooter and a part-time rider for morning deliveries.", "suggested_usage_rule": "Morning slots, booked a day before.", "cost_rupees": 120000},
    {"title": "Shared bookkeeper for GST and licences", "plain_description": "One bookkeeper two days a week for filings and licence renewals.", "suggested_usage_rule": "Each business gets two hours a week.", "cost_rupees": 90000},
    {"title": "Shared packaging and label order", "plain_description": "One bulk order of boxes, bottles and printed labels.", "suggested_usage_rule": "Pay at cost for what you take.", "cost_rupees": 75000},
]
print("\nDRAFT IDEAS (a business):", say(SHOPS[0][1], "DRAFT IDEAS")[-1][:60])
r = say(BOSS, "DRAFT IDEAS", show=True)
a2 = [c for c in model_calls if c[1].startswith("You are Agent 2")]
print("Agent 2 was sent", len(json.loads(a2[-1][2][0]["content"])), "summaries; keys:", sorted(json.loads(a2[-1][2][0]["content"])[0].keys()))
from publicbank import agent_drafting, tick_ballot
drafts = agent_drafting.list_drafts(con, rnd["id"], status="pending_approval")
print("drafts:", [(d["id"], d["title"], d["cost_paise"]//100) for d in drafts])
# an owner wants to lead: how would they know the id? try the natural ways first
for t in ("LEAD YES", "I can lead the cold room", f"LEAD YES {drafts[0]['id']}"):
    say(SHOPS[5][1], t, show=True)
say(SHOPS[5][1], "YES", show=True)
# the treasurer signs in on the web and approves two ideas; one he edits
link = [x for x in say(BOSS, "LOGIN")[-1].split() if "/l/" in x][0]
tc = TestClient(main.app, base_url="https://commons.example")
tok = link.split("/l/")[1].split("?")[0]
r = tc.post(f"/l/{tok}", data={"next": f"/c/{POOL}"}, follow_redirects=False); assert r.status_code == 303, r.status_code
page = tc.get(f"/c/{POOL}?tab=drafts"); print("console drafts tab:", page.status_code, len(page.text), "bytes")
for d in drafts:
    r = tc.post(f"/c/{POOL}/drafts/approve", data={"draft_id": d["id"]}, follow_redirects=False)
    print("  approve", d["title"][:30], "->", r.status_code, r.text[:80] if r.status_code >= 400 else r.headers.get("location", "")[-40:])
props = db.rows(con.execute("SELECT * FROM proposals WHERE round_id=? ORDER BY created_at", (rnd["id"],)).fetchall())
print("board now:", len(props), "proposals;", sum(1 for p in props if p["source"] == "agent"), "from drafting")
for p in props:
    if p["source"] == "agent": print("   ", p["status"], p["title"], p["ideal_paise"]//100, "lead:", bool(p["lead_id"]), "cosign:", p["cosign_nodes"])

# ---------- 4. three more owners agree to lead (the treasurer had to send each the id by hand), then approval ----------
for k, d in enumerate(drafts[1:], start=1):
    ph = SHOPS[k][1]
    say(ph, f"LEAD YES {d['id']}"); say(ph, "YES")
    r = tc.post(f"/c/{POOL}/drafts/approve", data={"draft_id": d["id"]}, follow_redirects=False)
    print("  approve", d["title"][:30], "->", r.status_code, r.text[:80] if r.status_code >= 400 else "ok")
props = db.rows(con.execute("SELECT * FROM proposals WHERE round_id=? ORDER BY created_at", (rnd["id"],)).fetchall())
print("board:", len(props), "proposals;", sum(1 for p in props if p["source"] == "agent"), "from drafting")

# ---------- 5. the vote opens ----------
days_pass(2)
mark = len(delivered); lost_mark = len(lost)
r = say(BOSS, "OPEN TICKS", show=True)
rr = core.get_round(con, rnd["id"]); print("round:", rr["status"], rr.get("ballot_kind"))
print("messages that reached businesses when the vote opened:", len([d for d in delivered[mark:] if d["to"] != BOSS]), "| lost:", len(lost) - lost_mark)

# ---------- 5b. the real pool needs two businesses behind an idea before it can go to the vote: one more backs each ----------
say(SHOPS[8][1], "COSIGN", show=True)
agent_props = [p for p in db.rows(con.execute("SELECT * FROM proposals WHERE round_id=? ORDER BY created_at", (rnd["id"],)).fetchall()) if p["source"] == "agent"]
for k, p in enumerate(agent_props):
    backer = SHOPS[(k + 6) % 10]
    core.cosign_proposal(con, p["id"], node_of[backer[0]], whatsapp.member_for(backer[1])["id"])
r = say(BOSS, "OPEN TICKS", show=True)
rr = core.get_round(con, rnd["id"]); print("round:", rr["status"], rr.get("ballot_kind"))
days_pass(1.5)
m0 = len(delivered)
out = say(BOSS, "NOTICE VOTE", show=True)[-1]
say(BOSS, "NOTICE SEND " + out.split("NOTICE SEND ")[1].split()[0], show=True)
print("told the vote is open:", len([d for d in delivered[m0:] if d["to"] != BOSS and d["kind"] == "template"]), "| lost:", len(lost) - lost_mark, "| refused:", len(refused))

# ---------- 6. businesses vote, three days later, each in their own way ----------
days_pass(3)
VOTES = ["ok|1 and 2", "vote|1,3", "Vote|all", "VOTE|2", "VOTE|१ ३", "VOTE|none", "VOTE|cold room and scooter", "VOTE|1 2 3 4", "VOTE|yes", "VOTE|3"]
for i, v in enumerate(VOTES):
    a, b = v.split("|")
    r1 = say(SHOPS[i][1], a, show=(i == 0))
    r2 = say(SHOPS[i][1], b, show=(i in (0, 2, 6, 8)))
    st = whatsapp.get_state(SHOPS[i][1])[0]
    if st == "tick_ballot":
        r3 = say(SHOPS[i][1], "1", show=(i in (2, 6, 8)))
for i in (10, 11):     # unverified businesses try
    say(SHOPS[i][1], "VOTE", show=(i == 10))
tb = tick_ballot.tick_ballots_of(con, rnd["id"])
title = {p["id"]: p["title"] for p in agent_props}
print("ballots:", len(tb))
for t in tb:
    nm = next(s[0] for s in SHOPS if whatsapp.member_for(s[1]) and whatsapp.member_for(s[1])["id"] == t["member_id"])
    print(f"   {nm:20s}", [title[x][:18] for x in db.j(t["picks"], [])])

# ---------- 7. count: Equal Shares; receipts; businesses approve the plan; payouts ----------
m0, l0, r0 = len(delivered), len(lost), len(refused)
say(BOSS, "NEXT", show=True)
r = say(BOSS, "NEXT YES", show=True)
print("when the count was done: reached businesses", len([d for d in delivered[m0:] if d["to"] != BOSS]), "| lost", len(lost)-l0, "| refused", len(refused)-r0)
if len(refused) > r0: print("   refused example:", refused[-1]["why"], "|", str(refused[-1]["vars"])[:160])
for d in delivered[m0:][:2]:
    if d["to"] != BOSS: print("   reached:", d["body"][:300])
rr = core.get_round(con, rnd["id"]); print("round:", rr["status"])
plan = next(p for p in core.plans_of(con, rnd["id"]) if p["id"] == rr["winner_plan_id"])
amts = json.loads(plan["amounts"]); print("funded:", {title[k]: v // 100 for k, v in amts.items() if v}, "| total", sum(amts.values()) // 100, "of 500000")
print("not funded:", [title[k] for k, v in amts.items() if not v])
for i in (0, 5, 8): say(SHOPS[i][1], "RECEIPT", show=True)
days_pass(1)
for i in range(10):
    r = say(SHOPS[i][1], "APPROVE", show=(i == 0))
    if r and "1." in r[-1]: say(SHOPS[i][1], "1", show=(i == 0))
m0, l0, r0 = len(delivered), len(lost), len(refused)
say(BOSS, "NEXT", show=True)
r = say(BOSS, "NEXT YES", show=True)
print("when the plan was approved: reached businesses", len([d for d in delivered[m0:] if d["to"] != BOSS]), "| lost", len(lost)-l0, "| refused", len(refused)-r0)
if len(refused) > r0: print("   refused example:", refused[-1]["why"], "|", str(refused[-1]["vars"])[:160])
rr = core.get_round(con, rnd["id"]); print("round:", rr["status"])
say(BOSS, "PAYOUTS", show=True)

# ---------- 8. the treasurer pays and records it; the public board; check-ins weeks later ----------
r = say(BOSS, "1", show=True)
r = say(BOSS, "UPI 4321 0987 6543", show=True)
b = client.get(f"/b/{POOL}"); print("public board:", b.status_code, "| paid shown:", "1,20,000" in b.text or "120,000" in b.text, "| names of people:", "Owner of" in b.text, "| phones:", "9190000000" in b.text)
sm = client.get(f"/commons/{POOL}/summary.json").json(); print("summary.json:", {k: v for k, v in sm.items() if k not in ("board", "proposals")})
days_pass(21)
funded = [p for p in agent_props if json.loads(plan["amounts"]).get(p["id"])]
m0, l0, r0 = len(delivered), len(lost), len(refused)
paid_ids = {p["proposal_id"] for p in db.rows(con.execute("SELECT * FROM payouts WHERE status='paid'").fetchall())}; paidp = [p for p in agent_props if p["id"] in paid_ids][0]; say(BOSS, f"CHECKIN {paidp['id']} bought", show=True)
print("when the check-in opened: reached businesses", len([d for d in delivered[m0:] if d["to"] != BOSS]), "| lost", len(lost)-l0, "| refused", len(refused)-r0)
for i, t in ((0, "CHECKIN"), (0, "yes it came last week"), (1, "checkin"), (1, "No"), (10, "CHECKIN"), (5, "CHECKIN")):
    say(SHOPS[i][1], t, show=True)
print("payouts:", [(p["proposal_id"][-4:], p["status"], p["amount_paise"]//100) for p in db.rows(con.execute("SELECT * FROM payouts").fetchall())])
print("proposal statuses:", [(p["title"][:20], core.get_proposal(con, p["id"])["status"]) for p in agent_props])
print("paidp:", paidp["title"])
