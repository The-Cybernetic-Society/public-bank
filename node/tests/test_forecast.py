"""Forecasts: the arithmetic of scoring, the two baseline questions (off unless switched on), what the model is and is not
told, the rules that need no model, sealing and what breaks a seal, the public feed before and after the reveal, ticks
resolved from ballots, and the score. Every business here is made up."""
import copy
import json
import os
import sys
import tempfile

os.environ["PB_DB"] = os.path.join(tempfile.mkdtemp(), "t.sqlite")
os.environ["PB_SECRET"] = "test"
os.environ["PB_TWIN_INLINE"] = "1"
os.environ["PB_TWIN_WARM"] = "0"
os.environ["PB_BASE_URL"] = "https://commons.example"
for k in ("TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "PB_WA_TOKEN", "PB_TALK_BASELINE", "PB_FORECAST_MODEL"):
    os.environ.pop(k, None)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from publicbank import core, db, forecast, interview, rehearse, scoring, web  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

con = web.con
client = TestClient(web.app)
near = lambda a, b, t=1e-9: abs(a - b) < t      # noqa: E731

# --- scoring, by hand -------------------------------------------------------------------------------------------
assert near(scoring.brier(0.8, 1), 0.04) and near(scoring.brier(0.8, 0), 0.64) and near(scoring.logscore(0.5, 1), 0.6931471805599453)
assert near(scoring.aggregate([0.2, 0.8]), 0.5) and near(scoring.aggregate([0.5, 0.9], "mean"), 0.7) and near(scoring.aggregate([0.1, 0.5, 0.9], "median"), 0.5)
assert scoring.aggregate([0.9, 0.9, 0.5]) > scoring.aggregate([0.9, 0.9, 0.5], "mean") and scoring.aggregate([1.0, 1.0]) == scoring.HI      # log-odds keeps confidence; nothing leaves the clip
F = lambda s, q, p, n, x: {"source": s, "question": q, "proposal": p, "node": n, "p": x}      # noqa: E731
fs = [F("twin", "using_3m", "A", "b1", 0.9), F("twin", "using_3m", "A", "b2", 0.8), F("twin", "using_3m", "B", "b1", 0.2), F("twin", "using_3m", "B", "b3", 0.3),
      F("rule_fixed", "using_3m", "A", "b1", 0.5), F("rule_fixed", "using_3m", "A", "b2", 0.5), F("rule_fixed", "using_3m", "B", "b1", 0.5), F("rule_fixed", "using_3m", "B", "b3", 0.5),
      F("owner", "using_3m", "A", "b1", 0.9), F("owner", "using_3m", "B", "b3", 0.9), F("twin", "using_3m", "C", "b9", 0.5)]
ys = {("using_3m", "A", "b1"): 1, ("using_3m", "A", "b2"): 1, ("using_3m", "B", "b1"): 0, ("using_3m", "B", "b3"): 0}
t = {r["source"]: r for r in scoring.table(fs, ys)}
assert t["twin"]["n"] == 4 and near(t["twin"]["brier"], (0.01 + 0.04 + 0.04 + 0.09) / 4) and near(t["rule_fixed"]["brier"], 0.25) and t["owner"]["n"] == 2      # no outcome, no score
pr = scoring.paired(fs, ys, "twin", "rule_fixed")
assert pr["n"] == 4 and pr["clusters"] == 2 and near(pr["diff"], 0.045 - 0.25) and pr["a_better_in"] == 2 and near(pr["p"], 0.5) and near(pr["min_p"], 0.5)      # two proposals can never give p < 0.5
assert scoring.paired(fs, ys, "twin", "owner")["n"] == 2 and scoring.paired(fs, ys, "twin", "nobody") is None      # only the pairs both forecast
assert scoring.paired(fs, ys, "twin", "rule_fixed", cluster="node")["clusters"] == 3 and near(scoring.min_sign_p(3), 0.25) and near(scoring.min_sign_p(6), 2 / 64)
mix = scoring.combine(fs, "twin", "owner", "twin_owner_mean")
assert len(mix) == 2 and near(sorted(m["p"] for m in mix)[0], 0.6)
rep = scoring.report(fs, ys)
assert {r["source"] for r in rep["table"]} == {"twin", "rule_fixed", "owner", "twin_owner_mean"} and rep["misses"][0]["brier"] == max(m["brier"] for m in rep["misses"])
assert "cannot be below 0.500" in scoring.text(rep)
cal = scoring.calibration(fs, ys, "twin")
assert [c["n"] for c in cal] == [2, 2] and cal[-1]["yes_rate"] == 1.0
bad = [F("twin", "bought_1m", "A", "b1", 0.5), F("twin", "used_1m", "A", "b1", 0.7), F("twin", "using_3m", "A", "b1", 0.95), F("twin", "helped_3m", "A", "b1", 0.9)]
c = scoring.coherence(bad, "twin")
assert len(c["hard"]) == 1 and c["hard"][0]["higher"] == "used_1m" and len(c["soft"]) == 1 and c["checked"] == 3      # used more likely than bought: impossible
a, b = scoring.fit_platt([0.6] * 20 + [0.4] * 20, [1] * 18 + [0] * 2 + [0] * 18 + [1] * 2)
assert a > 1.5 and abs(b) < 0.2 and scoring.apply_platt(0.6, (a, b)) > 0.65      # hedged forecasts are stretched outward, and not wildly

# --- a pool, four verified businesses, three proposals -------------------------------------------------------------
POOL = "goa-biz"
core.create_node(con, POOL, "Goa Business Commons", kind="pool", pool_vote="nodes", cosign_min=2, pool_ratify="majority")
rnd = core.open_round(con, POOL, 100000_00)
biz = {}
for name, ph in (("Cafe Bodega", "919000000001"), ("Mapusa Print", "919000000002"), ("Anjuna Bakes", "919000000003"), ("Siolim Tailors", "919000000004")):
    ap = core.apply(con, POOL, business=name, applicant="Owner Asha Naik", role="owner", phone=ph, about="a small place by the market", need="a quieter generator")
    biz[name] = (ap["node_id"], core.sign_in_by_phone(con, ph)["id"])
CAFE, PRINT, BAKES, TAILOR = (biz[n][0] for n in biz)
with db.tx(con):
    con.execute("UPDATE applications SET status='verified' WHERE pool_id=?", (POOL,))
    con.execute("UPDATE proposals SET status='withdrawn' WHERE round_id=?", (rnd["id"],))
    for k, (title, cost, backers) in enumerate([("Shared generator", 60000, [CAFE, PRINT]), ("Delivery scooter", 40000, []), ("Billing system", 30000, [BAKES])]):
        con.execute("INSERT INTO proposals (id,round_id,title,text,min_paise,ideal_paise,source,cosign_nodes,status,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (f"pf_{k}", rnd["id"], title, f"{title} for businesses to share.", 0, cost * 100, "twin", json.dumps(backers), "eligible", biz["Cafe Bodega"][1], db.now() + k))
assert len(core.verified_businesses(con, POOL)) == 4 and [p["id"] for p in forecast.proposals_of(con, rnd)] == ["pf_0", "pf_1", "pf_2"]

# --- the baseline questions: off by default, fixed words when on, kept in the record --------------------------------
interview.model = lambda m, system, messages, mx: json.dumps({"say": "How many evenings a week?"})
state = lambda: {"pos": "last", "step": "open1", "pool": POOL, "node": TAILOR, "profile": {"name": "Siolim Tailors"}, "open": [], "probes": [], "i": 0}      # noqa: E731
d, say = rehearse._step(con, "t", state(), "The power trips")
assert say == "Question 2 of 2\n\nHow many evenings a week?" and d["step"] == "open2"
os.environ["PB_TALK_BASELINE"] = "1"
d, say = rehearse._step(con, "t", state(), "The power trips")
assert say.startswith("Question 2 of 3") and d["step"] == "open2"
d, say = rehearse._step(con, "t", d, "Three evenings")
assert say == "Question 3 of 3\n\n" + rehearse.LAST_BUY and d["step"] == "last_buy"
os.environ["PB_TALK_BASELINE"] = "2"
d, say = rehearse._step(con, "t", state(), "The power trips")
assert say == "Question 2 of 4\n\n" + rehearse.COST_SIZE and d["step"] == "size"
d, say = rehearse._step(con, "t", d, "About 2000 rupees")
assert say == "Question 3 of 4\n\nHow many evenings a week?"
d, say = rehearse._step(con, "t", d, "Three evenings")
assert say == "Question 4 of 4\n\n" + rehearse.LAST_BUY
interview.model = lambda m, system, messages, mx: json.dumps({"probes": [{"id": "pf_1", "why": "delivers"}]})
d, say = rehearse._step(con, "t", d, "An inverter two years ago, still running")
assert d["step"] == "probe" and "Delivery scooter" in say and d["last_buy"].startswith("An inverter") and d["cost_size"] == "About 2000 rupees" and d["open"] == ["The power trips", "Three evenings"]
d, say = rehearse._step(con, "t", d, "No, we deliver on foot")
assert d["step"] == "recap" and "- An inverter two years ago, still running" in say and "- About 2000 rupees" in say
rec = rehearse.record(d)
assert rec["last_buy"].startswith("An inverter") and rec["cost_size"] == "About 2000 rupees" and rec["probes"][0]["answer"] == "no"
os.environ["PB_TALK_BASELINE"] = "3"      # and the sales question, last, which an owner may skip
interview.model = lambda m, system, messages, mx: json.dumps({"say": "How many evenings a week?"})
d3, say = rehearse._step(con, "t", state(), "The power trips")
assert say.startswith("Question 2 of 5")
d3, say = rehearse._step(con, "t", d3, "About 2000 rupees")
d3, say = rehearse._step(con, "t", d3, "Three evenings")
d3, say = rehearse._step(con, "t", d3, "An inverter")
assert say == "Question 5 of 5\n\n" + rehearse.SALES and d3["step"] == "sales"
interview.model = lambda m, system, messages, mx: json.dumps({"probes": []})
d4, say = rehearse._step(con, "t", json.loads(json.dumps(d3)), "Skip")
assert d4["step"] == "probe" and d4["sales"] is None and rehearse.record(d4)["sales"] is None
d4, say = rehearse._step(con, "t", d3, "Around 40000 in the season")
assert rehearse.record(d4)["sales"] == "Around 40000 in the season" and "- Around 40000 in the season" in rehearse._recap(d4, rehearse.board(con, POOL, "last", TAILOR))
os.environ.pop("PB_TALK_BASELINE")
with db.tx(con):      # the tailor's finished conversation, as the service would have kept it
    con.execute("INSERT INTO interviews (id,pool_id,node_id,member_id,status,rehearsal,model,confirmed,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("iv_t", POOL, TAILOR, biz["Siolim Tailors"][1], "confirmed", 0, "m", json.dumps(rec), db.now(), db.now()))

# --- what the model is told, and what it is not -----------------------------------------------------------------------
ev = forecast.evidence(con, POOL, core.get_node(con, TAILOR), forecast.proposals_of(con, rnd))
assert ev["business"]["last_thing_it_paid_for_and_whether_it_still_uses_it"].startswith("An inverter") and ev["business"]["had_its_conversation"]
scooter = [p for p in ev["proposals"] if p["id"] == "pf_1"][0]
assert scooter["asked_would_you_use_it"] == "no" and "on foot" in scooter["it_said"] and forecast._said(scooter) == "no"
ev_cafe = forecast.evidence(con, POOL, core.get_node(con, CAFE), forecast.proposals_of(con, rnd))
assert not ev_cafe["business"]["had_its_conversation"] and [p["this_business_backs_it"] for p in ev_cafe["proposals"]] == [True, False, False]
core.set_values(con, CAFE, biz["Cafe Bodega"][1], {"earn": 2, "horizon": 8, "scope": 5, "means": 4, "risk": 3})

calls: list[tuple] = []
MODE = {"fail_every": 0, "drop": None, "n": 0}


def fake(model_name, system, messages, max_tokens):
    calls.append((model_name, system, messages))
    MODE["n"] += 1
    if MODE["fail_every"] and MODE["n"] % MODE["fail_every"] == 0:
        raise RuntimeError("network down")
    sent = json.loads(messages[0]["content"])
    if "bought and is working" in system and "business" not in sent:
        return json.dumps({"proposals": {p["id"]: {"bought_1m": 0.9 if p["cost_rupees"] < 50000 else 0.6, "facts": ["cost"], "assumes": ["a vendor exists"]} for p in sent["proposals"]}})
    out = {}
    for p in sent["proposals"]:
        if p["id"] == MODE["drop"]:
            continue
        yes = p["this_business_backs_it"] or p["asked_would_you_use_it"] == "yes"
        no = p["asked_would_you_use_it"] == "no"
        base = 0.8 if yes else 0.1 if no else 0.4
        out[p["id"]] = {"tick": base, "used_1m": base, "using_3m": base - 0.05, "helped_3m": base - 0.05, "again_3m": base, "facts": ["what it said"], "assumes": []}
    return "Here: " + json.dumps({"general_rate": {"using_3m": 0.5}, "proposals": out})


interview.model = fake
res = forecast.make(con, POOL, samples=3)
assert res["made"] == 3 + 4 * 3 * 5 and res["missing"] == 0 and len(calls) == 3 + 4 * 3 and res["rules"] == 3 + 4 * 3 * 6
blob = json.dumps([c[1:] for c in calls], ensure_ascii=False)
assert "Siolim Tailors" in blob and "An inverter two years ago" in blob and "Owner Asha Naik" not in blob and "9190000000" not in blob      # the business, never the person or the number
assert '"earn"' not in blob and "horizon" not in blob and "ballot" not in blob.lower().replace("the ballots", "")      # no sliders, no ballots
assert len({c[1] for c in calls[3:6]}) == 3      # each run through a different lens
got = {(f["source"], f["question"], f["proposal_id"], f["node_id"]): f for f in db.rows(con.execute("SELECT * FROM forecasts").fetchall())}
assert got[("twin", "tick", "pf_1", TAILOR)]["p_e4"] == 1000 and got[("twin", "tick", "pf_0", CAFE)]["p_e4"] == 8000 and got[("twin", "bought_1m", "pf_0", "")]["p_e4"] == 6000
assert got[("rule_said", "tick", "pf_1", TAILOR)]["p_e4"] == 1000 and got[("rule_said", "tick", "pf_0", CAFE)]["p_e4"] == 8000 and got[("rule_said", "tick", "pf_2", CAFE)]["p_e4"] == 2500
assert got[("rule_fixed", "using_3m", "pf_2", PRINT)]["p_e4"] == 5000 and json.loads(got[("twin", "tick", "pf_1", TAILOR)]["detail"])["runs"] == [0.1, 0.1, 0.1]

# --- making again replaces what is unsealed; a failed or partial run costs a forecast, never invents one -----------------
n_rows = len(got)
MODE.update(fail_every=2, n=0)
res = forecast.make(con, POOL, samples=3, only={CAFE})      # runs 2 of 3 fail in turn: 1 usable of 3 for the purchase, 2 or 1 for the cafe
assert res["missing"] > 0 and db.row(con.execute("SELECT COUNT(*) AS c FROM forecasts").fetchone())["c"] == n_rows      # the earlier forecasts stand where a new one could not be made
MODE.update(fail_every=0, drop="pf_2")
res = forecast.make(con, POOL, samples=3, only={PRINT})
assert res["missing"] == 5 and db.row(con.execute("SELECT COUNT(*) AS c FROM forecasts").fetchone())["c"] == n_rows
MODE["drop"] = None

# --- an owner's own forecast, at percentages fixed beforehand --------------------------------------------------------------
assert forecast.record_owner(con, rnd["id"], "pf_0", CAFE, "sure") == 0.9 and forecast.record_owner(con, rnd["id"], "pf_0", PRINT, "not_sure") == 0.5
try:
    forecast.record_owner(con, rnd["id"], "pf_0", CAFE, "certain"); raise AssertionError
except core.PBError as e:
    assert e.code == "bad_owner_forecast"

# --- sealing: one line fixes everything; nothing is visible; any change shows --------------------------------------------
s1 = forecast.seal(con, POOL, "before_vote")
assert s1["n"] == n_rows + 2 and s1["prev"] == "" and len(s1["seal_hash"]) == 64 and s1["plan_hash"] == forecast.plan_hash() and forecast.verify(con, s1["id"])["ok"]
try:
    forecast.seal(con, POOL, "again"); raise AssertionError
except core.PBError as e:
    assert e.code == "nothing_to_seal"
r = client.get(f"/commons/{POOL}/seals.json")
pub = r.json()
assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*" and len(pub["seals"]) == 1 and "forecasts" not in pub["seals"][0] and pub["seals"][0]["seal_hash"] == s1["seal_hash"]
assert "p_e4" not in r.text and "salt" not in r.text and "Siolim" not in r.text      # before the reveal the feed says nothing about any forecast
assert client.get("/commons/no-such-pool/seals.json").status_code == 404
res = forecast.make(con, POOL, samples=3)      # the twin runs again after the seal: new rows wait unsealed, the sealed ones are untouched
assert forecast.verify(con, s1["id"])["ok"] and len(forecast.sealed(con, rnd["id"])) == s1["n"]
with db.tx(con):
    con.execute("DELETE FROM forecasts WHERE seal_id IS NULL")
victim = got[("twin", "tick", "pf_1", TAILOR)]["id"]
with db.tx(con):
    con.execute("UPDATE forecasts SET p_e4=9000 WHERE id=?", (victim,))      # someone improves a forecast after the fact
v = forecast.verify(con, s1["id"])
assert not v["ok"] and v["changed"] == [victim]
try:
    forecast.score(con, rnd["id"]); raise AssertionError
except core.PBError as e:
    assert e.code == "seal_broken"      # a broken seal is never scored
with db.tx(con):
    con.execute("UPDATE forecasts SET p_e4=1000 WHERE id=?", (victim,))
    con.execute("UPDATE forecasts SET detail=? WHERE id=?", ('{"runs": [0.9]}', victim))      # or rewrites its reasons
assert forecast.verify(con, s1["id"])["changed"] == [victim]
with db.tx(con):
    con.execute("UPDATE forecasts SET detail=? WHERE id=?", (got[("twin", "tick", "pf_1", TAILOR)]["detail"], victim))
assert forecast.verify(con, s1["id"])["ok"]
with db.tx(con):
    con.execute("UPDATE forecasts SET seal_id=NULL WHERE id=?", (victim,))      # or quietly drops one
assert not forecast.verify(con, s1["id"])["root_matches"]
with db.tx(con):
    con.execute("UPDATE forecasts SET seal_id=? WHERE id=?", (s1["id"], victim))
assert forecast.merkle([]) != forecast.merkle(["00" * 32]) and forecast.merkle(["aa" * 32, "bb" * 32]) == forecast.merkle(["bb" * 32, "aa" * 32])
assert forecast.leaf("r", "p", "n", "tick", "twin", 5000, "s1", "d") != forecast.leaf("r", "p", "n", "tick", "twin", 5000, "s2", "d")      # the salt hides the number

# --- a second seal chains to the first -----------------------------------------------------------------------------------
forecast.record_owner(con, rnd["id"], "pf_2", BAKES, "probably")
s2 = forecast.seal(con, POOL, "ballot_close")
assert s2["n"] == 1 and s2["prev"] == s1["seal_hash"] and [s["label"] for s in forecast.seals(con, rnd["id"])] == ["before_vote", "ballot_close"]

# --- no reveal while the vote is open; ticks come from the ballots ------------------------------------------------------------
with db.tx(con):
    con.execute("UPDATE rounds SET status='ballots' WHERE id=?", (rnd["id"],))
for fn in (lambda: forecast.reveal(con, s1["id"]), lambda: forecast.resolve_ticks(con, rnd["id"])):
    try:
        fn(); raise AssertionError
    except core.PBError as e:
        assert e.code == "vote_still_open"
with db.tx(con):
    for who, pts in ((biz["Cafe Bodega"][1], {"pf_0": 100}), (biz["Mapusa Print"][1], {"pf_0": 60, "pf_2": 40}), (biz["Siolim Tailors"][1], {"pf_2": 100})):
        con.execute("INSERT INTO ballots (round_id,member_id,points,revision,submitted_at) VALUES (?,?,?,?,?)", (rnd["id"], who, json.dumps(pts), 1, db.now()))
    con.execute("UPDATE rounds SET status='plans' WHERE id=?", (rnd["id"],))
assert forecast.resolve_ticks(con, rnd["id"]) == 9      # three businesses voted on three proposals; the bakery did not vote and has no answer
ys = forecast.outcomes(con, rnd["id"])
assert ys[("tick", "pf_0", CAFE)] == 1 and ys[("tick", "pf_1", TAILOR)] == 0 and ys[("tick", "pf_2", TAILOR)] == 1 and not any(k[2] == BAKES for k in ys)

# --- outcomes recorded by audit: the latest stands, a void removes ------------------------------------------------------------
forecast.record_outcome(con, rnd["id"], "pf_0", "", "bought_1m", 1, "receipt")
forecast.record_outcome(con, rnd["id"], "pf_0", CAFE, "using_3m", 0, "owner")
forecast.record_outcome(con, rnd["id"], "pf_0", CAFE, "using_3m", 1, "owner", "corrected by the owner")
forecast.record_outcome(con, rnd["id"], "pf_0", PRINT, "using_3m", 1, "owner")
forecast.record_outcome(con, rnd["id"], "pf_0", PRINT, "using_3m", None, "treasurer", "left the fund")
ys = forecast.outcomes(con, rnd["id"])
assert ys[("using_3m", "pf_0", CAFE)] == 1 and ("using_3m", "pf_0", PRINT) not in ys and ys[("bought_1m", "pf_0", "")] == 1
try:
    forecast.record_outcome(con, rnd["id"], "pf_0", CAFE, "happy", 1, "owner"); raise AssertionError
except core.PBError as e:
    assert e.code == "bad_question"

# --- the score: sealed forecasts only, the twin against each rule and the owner ------------------------------------------------
rep = forecast.score(con, rnd["id"])
t = {r["source"]: r for r in rep["table"]}
assert t["twin"]["n"] == 9 + 1 + 1 and t["rule_said"]["n"] == 9 and t["owner"]["n"] == 1 and t["twin_owner_mean"]["n"] == 1
tick = forecast.score(con, rnd["id"], questions={"tick"})
tt = {r["source"]: r for r in tick["table"]}
assert tt["twin"]["n"] == 9 and tt["twin"]["brier"] < tt["rule_fixed"]["brier"] and near(tt["rule_fixed"]["brier"], (4 * 0.75 ** 2 + 5 * 0.25 ** 2) / 9)
pr = [p for p in tick["pairs"] if p["b"] == "rule_fixed" and p["cluster"] == "proposal"][0]
assert pr["clusters"] == 3 and pr["diff"] < 0 and near(pr["min_p"], 0.25) and pr["p"] >= 0.25      # three proposals: p can never be below 0.25
assert "twin minus rule_fixed" in scoring.text(tick)

# --- the reveal: the file anyone can check, with no reasons and no names in it ---------------------------------------------------
forecast.reveal(con, s1["id"]); forecast.reveal(con, s2["id"])
r = client.get(f"/commons/{POOL}/seals.json")
pub = r.json()
assert len(pub["seals"][0]["forecasts"]) == s1["n"] and "Siolim" not in r.text and "inverter" not in r.text and "what it said" not in r.text
chk = forecast.verify_revealed(pub)
assert [c["ok"] for c in chk] == [True, True] and chk[1]["chain_ok"] and chk[0]["seal_hash"] == s1["seal_hash"]      # and the hash matches the line published before the vote
tampered = copy.deepcopy(pub)
tampered["seals"][0]["forecasts"][0]["p_e4"] += 1
assert not forecast.verify_revealed(tampered)[0]["ok"]
tampered = copy.deepcopy(pub)
tampered["seals"][0]["forecasts"].pop()
assert not forecast.verify_revealed(tampered)[0]["ok"]
tampered = copy.deepcopy(pub)
tampered["seals"][0]["plan_hash"] = "0" * 64      # the plan swapped for another after the fact
assert not forecast.verify_revealed(tampered)[0]["seal_hash_ok"]
tampered = copy.deepcopy(pub)
del tampered["seals"][0]      # the first seal dropped: the second no longer follows from nothing
assert not forecast.verify_revealed(tampered)[0]["chain_ok"]

print("FORECAST OK · Brier, log score, paired differences resampled by proposal, the floor on p with few proposals · coherence with no outcomes · "
      "baseline questions off by default and fixed when on · the model is told the business, never the person, the number, the sliders or a ballot · "
      "a failed run never invents a forecast · rules and owner forecasts beside the twin · a seal shows nothing and fixes everything · a changed number, "
      "changed reasons, a dropped row, a swapped plan or a dropped seal all show · no reveal while the vote is open · ticks from ballots · only sealed forecasts scored")
