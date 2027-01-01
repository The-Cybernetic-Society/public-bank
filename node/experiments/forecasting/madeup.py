"""
The forecasting pipeline run end to end on made-up businesses.

Every business, owner's answer and outcome here is invented by this script from a seed. Nothing is drawn from a real
business. The point is to run the real code (publicbank.forecast: evidence, the prompt, the runs, the rules, the seal,
the score) on something shaped like the pilot, with a model answering, and to see what it does. It cannot say how good
the twin will be in Goa: the "truth" below is a formula we wrote, and a model that agrees with our formula has only
shown that it reads the evidence the way we wrote it.

Two towns of fifteen businesses and eight proposals each. Each business has three hidden traits (how bad its problem
is, how well each proposal fits it, whether it keeps using what it buys) and its conversation is written from them. Two
conditions: `full` (the conversation with both baseline questions) and `nobase` (the same conversation without them),
to see what the baseline questions change.

    python experiments/forecasting/madeup.py prompts OUT    # writes OUT/prompts/<town>-<condition>-<run>.json
    ... a model answers each file into OUT/answers/<same name> as {"<key>": {the JSON object asked for}} ...
    python experiments/forecasting/madeup.py score OUT      # replays the answers through forecast.make, seals, scores
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
RUNS = 3
TOWNS = ("north", "south")
CONDITIONS = ("full", "nobase")

PROPOSALS = [  # id, title, text, rupees, topic, how hard it is to get bought and working
    ("solar", "Shared solar and battery backup", "A solar panel and battery unit at the lane's corner that member businesses can run their essentials from when the power trips.", 90000, "power", "site"),
    ("scooter", "Delivery scooter with a rider roster", "One electric scooter kept at the market, booked by the hour by any member business for deliveries, with a shared rider three days a week.", 85000, "delivery", "simple"),
    ("cold", "Shared cold room space for a year", "A year's rent on a section of the cold store near the bus stand, with shelves marked for each member business.", 120000, "cold", "site"),
    ("billing", "Billing and stock software for every business", "One year of the same billing and stock app for each member business, with a morning of setup and training.", 45000, "billing", "simple"),
    ("photos", "Shared photographer and social media help", "A photographer and a person to post for member businesses, two days a month each, for three months.", 60000, "marketing", "service"),
    ("licence", "Licence and paperwork liaison", "A person who knows the panchayat and municipal offices, hired for six months to renew licences and file paperwork for member businesses.", 48000, "licence", "service"),
    ("water", "Water filter and storage tank for the lane", "A filter and a 2000 litre tank at the lane's common tap, so member businesses have clean water through the day.", 40000, "water", "site"),
    ("books", "Shared bookkeeper two days a week", "A bookkeeper for six months who does the accounts and GST filing for member businesses in turn.", 54000, "accounts", "service"),
]
BOUGHT = {"simple": (0.88, 0.97), "service": (0.70, 0.90), "site": (0.45, 0.80)}      # the chance it is bought and working at one month, at three

TYPES = [  # what it does, primary need, secondary need
    ("bakes bread and pao for the neighbourhood", "power", "delivery"), ("a small cafe serving breakfast and thalis", "power", "marketing"),
    ("prints menus, labels and wedding cards", "power", "billing"), ("stitches blouses, uniforms and alterations", "marketing", "billing"),
    ("sells fresh fish at the market", "cold", "water"), ("a six-room family guesthouse", "marketing", "licence"),
    ("sells spices, kokum and cashew to locals and tourists", "billing", "delivery"), ("a juice and sugarcane stall", "cold", "water"),
    ("a pottery studio that sells and teaches", "marketing", "delivery"), ("a hardware and paint store", "billing", "accounts"),
    ("a neighbourhood pharmacy", "cold", "billing"), ("caters weddings and feast days", "cold", "delivery"),
    ("repairs cycles and scooters", "licence", "accounts"), ("a second-hand bookshop", "marketing", "accounts"), ("a milk and curd booth", "cold", "power"),
]
NAMES = {"north": ["Pao Ghar", "Kokum Table", "Tulsi Press", "Needle and Chalk", "Rampon Fish", "Casa Mogra", "Masala Vaddo", "Usacho Ras", "Mati Studio", "Loha Stores",
                   "Arogya Medico", "Feast Day Kitchen", "Chain and Spoke", "Old Pages", "Dudh Kendra"],
         "south": ["Undo Bakery", "Sol Cafe", "Chapo Printers", "Reshim Tailors", "Nustem Corner", "Zuari Rooms", "Tefla Spices", "Limbu Soda", "Chikol Pottery", "Khilo Hardware",
                   "Okhad Pharmacy", "Sorpotel Caterers", "Paddle Works", "Pustok Bookshop", "Dhai Booth"]}
PLACES = {"north": ["Mapusa", "Aldona", "Siolim", "Assagao", "Saligao"], "south": ["Margao", "Quepem", "Curchorem", "Canacona", "Ponda"]}

PAIN = {  # topic -> (mild, middling, bad): what the owner says costs the most, then the answer to "how often / how much"
    "power": [("The power goes sometimes, it's a nuisance more than anything.", "Maybe once or twice a month."),
              ("Power cuts. When the current goes the oven and the fridge stop and we wait.", "Most weeks, two or three evenings."),
              ("The power trips nearly every day in the season and we throw away what was half done. We run a small generator and the diesel is killing us.", "Every day from April to June, and diesel is more than our rent some months.")],
    "delivery": [("Sometimes a customer asks us to deliver and we can't.", "A few times a month."),
                 ("Getting orders to people. I send my nephew on his bike when he is free.", "Five or six orders a week go late or not at all."),
                 ("Delivery. We lose orders every day because nobody can carry them, and the app riders take a third of the price.", "Ten to fifteen orders a day, and we turn away maybe four.")],
    "cold": [("In the hot months some stock spoils.", "A little, in May mostly."),
             ("Keeping things cold. Our one fridge is full by ten in the morning.", "Something is thrown away two or three days a week."),
             ("Spoilage. Without a cold place we sell cheap by evening or throw it away, every single day.", "A fifth of what we buy is lost. We pay a neighbour to keep a crate in his freezer.")],
    "billing": [("Writing bills by hand is slow but we manage.", "It is fine except on market day."),
                ("Bills and stock. I don't know what I have until I look on the shelf.", "I run out of something every week and find old stock every month."),
                ("I lose money because I don't know my stock and the handwritten bills don't add up. The GST man asks for things I can't find.", "Every month end is two days of counting, and last year I paid a penalty.")],
    "marketing": [("We could do with a few more customers.", "It is steady, just quiet on weekdays."),
                  ("People don't know we are here. Tourists walk past to the place on the main road.", "Weekdays we see five or six customers."),
                  ("No new customers. Everyone finds things on the phone now and we are not there. My daughter made a page but nobody posts.", "Sales are half of what they were three years ago.")],
    "licence": [("The licence renewal is a bother once a year.", "One or two visits."),
                ("Paperwork. Every renewal means closing the shop to stand in a line.", "Five or six days a year lost, and the agent takes his cut."),
                ("Licences. We have been running on an expired trade licence since last year because the file keeps coming back, and I am afraid of a fine.", "I have gone to the office nine times. Each time I shut for the day.")],
    "water": [("The tap water is not always clean.", "We buy cans in the summer."),
              ("Water. The tap runs for an hour in the morning and we fill buckets.", "We buy three or four cans a week."),
              ("Clean water. The tap is dry by eight and we buy every drop we use from the tanker.", "The tanker is twice a week and it is our biggest bill after rent.")],
    "accounts": [("The accounts are done by my cousin once a year.", "It is fine."),
                 ("Accounts. I keep the papers in a bag and the accountant complains.", "Each quarter I spend a few evenings sorting it."),
                 ("The books. I have not filed properly in two years and the notices have started coming.", "The accountant charges for every visit and I still don't know if I made money.")],
}
COST = [("Hard to say. A few hundred rupees, maybe.", "Not much, an hour here and there."), ("Around 1500 to 2000 rupees a week, I think.", "Four or five hours a week of someone's time."),
        ("Easily 6000 rupees a week in the season.", "More than a full day every week, and money on top.")]
LAST_BUY = [  # by whether it keeps using what it buys: no, partly, yes
    ["We bought a card machine two years ago. It is in the drawer, nobody asked for it after the first month.", "A second-hand display fridge. It broke in the monsoon and I never got it repaired.",
     "I paid for a website. I don't know if it is still up, honestly.", "A weighing scale with a printer. The paper roll finished and we went back to the old one."],
    ["An inverter, last year. It works, but the battery is weak now so we use it only for the lights.", "We took a billing app on the phone. My son uses it, I still write in the book.",
     "A new mixer-grinder. We use it on busy days.", "A signboard with lights. The lights stopped, the board is still there."],
    ["A second oven three years ago. We use it every single day, I serviced it last month.", "A UPI sound box. It is on the counter all day, I would not run the shop without it.",
     "A chest freezer, bought with a loan. Still running, and the loan is paid off.", "I paid a boy to set up our Google listing. I still answer the reviews every week."],
]
WHY_YES = ["Yes, this is exactly our problem.", "Yes. If it is near enough we would use it every week.", "Yes, we would. I have been asking for this.", "Yes, I think so, if the booking is fair."]
WHY_NO = ["No, we already manage that ourselves.", "No. It does not help a business like ours.", "No, it is too far from us to be useful.", "No, I would rather the money went elsewhere."]
RELATED = {("power", "cold"), ("cold", "power"), ("billing", "accounts"), ("accounts", "billing"), ("delivery", "marketing"), ("marketing", "delivery"), ("water", "cold"), ("licence", "accounts")}


def expit(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def world(town: str, seed: int = 20270101) -> dict:
    """One town: its businesses with their hidden traits, their conversations, and the true chance of yes for every
    question, proposal and business."""
    rng = random.Random(f"{seed}-{town}")
    biz = []
    for k, (about, need1, need2) in enumerate(TYPES):
        sev, keep = rng.choice((0, 1, 1, 2)), rng.choice((0, 1, 1, 2))
        fit = {}
        for pid, _, _, _, topic, _ in PROPOSALS:
            base = 1.0 if topic == need1 else 0.55 if topic == need2 else 0.3 if (need1, topic) in RELATED else 0.0
            fit[pid] = max(0.0, min(1.0, base + rng.gauss(0, 0.12))) if base else max(0.0, rng.gauss(0.03, 0.05))
        truth = {}
        for pid, *_, kind in PROPOSALS:
            f = fit[pid]
            b1, b3 = BOUGHT[kind]
            tick = expit(-2.6 + 3.4 * f + (0.5 * sev if f > 0.4 else 0))
            use1 = expit(-1.4 + 3.0 * f + 0.6 * keep + 0.3 * sev)
            use3 = expit(-2.0 + 3.0 * f + 1.1 * keep + 0.3 * sev)
            helped = expit(-0.2 + 0.7 * sev + 0.8 * f)
            # as the questions are asked: use is conditional on the thing having been bought and working
            truth[pid] = {"tick": tick, "used_1m": use1, "using_3m": use3, "helped_3m": use3 * helped,
                          "again_3m": use3 * helped * 0.92 + (1 - use3 * helped) * 0.12, "bought_1m": b1}
            del b3
        asked = sorted(fit, key=lambda p: -fit[p] + rng.gauss(0, 0.25))[:3]      # the conversation asks about up to three proposals, mostly the plausible ones
        probes = []
        for pid in asked:
            yes = rng.random() < truth[pid]["tick"] * 0.6 + 0.4 * (fit[pid] > 0.5)      # what an owner says is close to, not the same as, what they will do
            probes.append({"proposal": pid, "title": [p[1] for p in PROPOSALS if p[0] == pid][0], "answer": "yes" if yes else "no",
                           "said": rng.choice(WHY_YES if yes else WHY_NO), "share_rupees": 0, "backers_then": 0})
        said, how = PAIN[need1][sev]
        biz.append({"name": NAMES[town][k], "place": PLACES[town][k % 5], "about": about, "team": str(rng.choice((1, 2, 2, 3, 4, 6))), "need1": need1, "sev": sev, "keep": keep, "fit": fit,
                    "truth": truth, "record": {"kind": "three_moves", "profile": None, "open": [said, how], "follow_up": "How often does that happen?", "cost_size": rng.choice(COST[sev]),
                                               "last_buy": rng.choice(LAST_BUY[keep]), "idea": None, "changes": [], "probes": probes}})
    return {"town": town, "businesses": biz}


def build(town: str, condition: str):
    """The town as the service would hold it: a pool, a round, verified businesses, proposals, finished conversations."""
    path = os.path.join(tempfile.mkdtemp(), f"{town}-{condition}.sqlite")
    os.environ["PB_SECRET"] = "made-up"
    os.environ["PB_FORECAST_MODEL"] = os.environ.get("PB_FORECAST_MODEL") or "claude-fable-5-2"      # who answered the stored runs (results/served-models.json); api_run.py sets its own
    for k in ("DATABASE_URL", "ANTHROPIC_API_KEY"):
        os.environ.pop(k, None)
    from publicbank import core, db
    con = db.connect(path)
    pool = f"madeup-{town}"
    core.create_node(con, pool, f"Made-up Commons ({town})", kind="pool", pool_vote="nodes", cosign_min=2, pool_ratify="majority")
    rnd = core.open_round(con, pool, 250000_00)
    w = world(town)
    for k, b in enumerate(w["businesses"]):
        ap = core.apply(con, pool, business=b["name"], applicant="Made Up", role="owner", phone=f"9190000{TOWNS.index(town) + 10}{k:03d}", about=b["about"], team_size=int(b["team"]),
                        need=b["record"]["open"][0])
        b["node"] = ap["node_id"]
        mid = core.sign_in_by_phone(con, f"9190000{TOWNS.index(town) + 10}{k:03d}")["id"]
        rec = dict(b["record"], profile={"name": b["name"], "place": b["place"], "about": b["about"], "team": b["team"], "need": b["record"]["open"][0], "offer": None})
        if condition == "nobase":
            rec["cost_size"] = rec["last_buy"] = None
        with db.tx(con):
            con.execute("INSERT INTO interviews (id,pool_id,node_id,member_id,status,rehearsal,model,confirmed,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (f"iv_{k}", pool, b["node"], mid, "confirmed", 0, "made-up", json.dumps(rec), db.now(), db.now()))
    with db.tx(con):
        con.execute("UPDATE applications SET status='verified' WHERE pool_id=?", (pool,))
        con.execute("UPDATE proposals SET status='withdrawn' WHERE round_id=?", (rnd["id"],))
        for k, (pid, title, text, rupees, _, _) in enumerate(PROPOSALS):
            con.execute("INSERT INTO proposals (id,round_id,title,text,min_paise,ideal_paise,source,cosign_nodes,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (pid, rnd["id"], title, text, 0, rupees * 100, "human", "[]", "eligible", db.now() + k))
    return con, pool, rnd, w


def key(system: str, messages: list) -> str:
    return hashlib.sha256((system + "\x00" + messages[0]["content"]).encode()).hexdigest()[:16]


def prompts(out: str) -> None:
    from publicbank import forecast, interview
    os.makedirs(os.path.join(out, "prompts"), exist_ok=True)
    for town in TOWNS:
        for cond in CONDITIONS:
            con, pool, rnd, w = build(town, cond)
            seen: list[dict] = []

            def record(model_name, system, messages, max_tokens):
                seen.append({"key": key(system, messages), "system": system, "user": messages[0]["content"]})
                raise RuntimeError("recording")
            interview.model = record
            import logging; logging.disable(logging.WARNING)
            forecast.make(con, pool, samples=RUNS)
            per = len(seen) // RUNS      # make() asks run 0, 1, 2 for the purchase, then run 0, 1, 2 for each business
            for r in range(RUNS):
                mine = [s for i, s in enumerate(seen) if i % RUNS == r]
                assert len(mine) == per
                json.dump(mine, open(os.path.join(out, "prompts", f"{town}-{cond}-{r}.json"), "w"), ensure_ascii=False, indent=1)
            print(town, cond, len(seen), "prompts")


def score(out: str) -> None:
    from publicbank import forecast, interview, scoring
    import logging; logging.disable(logging.WARNING)
    results = {}
    for town in TOWNS:
        for cond in CONDITIONS:
            answers = {}
            for r in range(RUNS):
                p = os.path.join(out, "answers", f"{town}-{cond}-{r}.json")
                if os.path.exists(p):
                    answers |= json.load(open(p))
            if not answers:
                continue
            con, pool, rnd, w = build(town, cond)

            def replay(model_name, system, messages, max_tokens):
                k = key(system, messages)
                if k not in answers:
                    raise RuntimeError("no answer")
                return json.dumps(answers[k])
            interview.model = replay
            made = forecast.make(con, pool, samples=RUNS)
            s = forecast.seal(con, pool, "before_vote")
            assert forecast.verify(con, s["id"])["ok"]
            fs = forecast.sealed(con, rnd["id"])
            truth = {(q, pid, b["node"]): v for b in w["businesses"] for pid, t in b["truth"].items() for q, v in t.items() if q != "bought_1m"}
            truth |= {("bought_1m", pid, ""): BOUGHT[kind][0] for pid, *_, kind in PROPOSALS}
            trait = {b["node"]: b for b in w["businesses"]}
            # the expected Brier score against the true chance q: (p - q)^2 + q(1 - q); the second part no forecaster can remove
            exp = {}
            for f in fs:
                q = truth[(f["question"], f["proposal"], f["node"])]
                e = exp.setdefault((f["source"], f["question"]), [0.0, 0.0, 0])
                e[0] += (f["p"] - q) ** 2 + q * (1 - q); e[1] += q * (1 - q); e[2] += 1
            twin = [f for f in fs if f["source"] == "twin"]
            runs = [json.loads(r["detail"])["runs"] for r in __import__("publicbank.db", fromlist=["rows"]).rows(con.execute("SELECT detail FROM forecasts WHERE source='twin'").fetchall())]
            spread = sum(max(r) - min(r) for r in runs) / len(runs)

            def corr(xs, ys):
                n = len(xs); mx, my = sum(xs) / n, sum(ys) / n
                sx, sy = math.sqrt(sum((x - mx) ** 2 for x in xs)), math.sqrt(sum((y - my) ** 2 for y in ys))
                return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy) if sx and sy else 0.0
            use = [f for f in twin if f["question"] == "using_3m"]
            # one drawn world, scored exactly as the pilot's would be, through the sealed forecasts
            rng = random.Random(f"outcomes-{town}")
            ticked = {(pid, node) for (q, pid, node), v in sorted(truth.items()) if q == "tick" and rng.random() < v}
            for (q, pid, node), v in sorted(truth.items()):
                if q in ("tick", "bought_1m") or (pid, node) in ticked:      # as in the plan: use is asked only of a business that ticked the proposal
                    y = (pid, node) in ticked if q == "tick" else rng.random() < (v / max(1e-9, truth[("tick", pid, node)]) if False else v)
                    forecast.record_outcome(con, rnd["id"], pid, node, q, 1 if y else 0, "made-up")
            # a made-up owner's own forecast for each proposal they ticked: they know their business better than the twin
            # does (they see the true chance through a little noise) and lean hopeful; three answers, as on the ballot
            for pid, node in sorted(ticked):
                x = math.log(truth[("using_3m", pid, node)] / (1 - truth[("using_3m", pid, node)])) + 0.6 + rng.gauss(0, 0.7)
                forecast.record_owner(con, rnd["id"], pid, node, "sure" if expit(x) > 0.8 else "probably" if expit(x) > 0.6 else "not_sure")
            s2 = forecast.seal(con, pool, "ballot_close")
            assert s2["prev"] == s["seal_hash"] and all(v["ok"] for v in (forecast.verify(con, s["id"]), forecast.verify(con, s2["id"])))
            rep = forecast.score(con, rnd["id"])
            per_q = {q: forecast.score(con, rnd["id"], questions={q}) for q in forecast.QUESTIONS}
            users = {(pid, b["node"]) for b in w["businesses"] for pid in b["fit"] if b["fit"][pid] > 0.4}
            exp_users = {}
            for f in fs:
                if (f["proposal"], f["node"]) in users and f["question"] != "tick":
                    q = truth[(f["question"], f["proposal"], f["node"])]
                    e = exp_users.setdefault((f["source"], f["question"]), [0.0, 0.0, 0])
                    e[0] += (f["p"] - q) ** 2 + q * (1 - q); e[1] += q * (1 - q); e[2] += 1
            results[f"{town}-{cond}"] = {
                "made": made, "seal": s["seal_hash"],
                "expected_brier": {f"{src}/{q}": {"brier": e[0] / e[2], "floor": e[1] / e[2], "n": e[2]} for (src, q), e in sorted(exp.items())},
                "expected_brier_likely_users": {f"{src}/{q}": {"brier": e[0] / e[2], "floor": e[1] / e[2], "n": e[2]} for (src, q), e in sorted(exp_users.items())},
                "one_world_by_question": {q: {"table": r["table"], "pairs": [{k: p[k] for k in ("a", "b", "n", "clusters", "diff", "ci95", "p", "min_p")} for p in r["pairs"] if p["cluster"] == "proposal"]} for q, r in per_q.items()},
                "ticked_pairs": len(ticked),
                "run_spread": spread, "coherence": {k: len(v) if isinstance(v, list) else v for k, v in scoring.coherence(fs, "twin").items()},
                "twin_using3m_vs_truth": corr([f["p"] for f in use], [truth[("using_3m", f["proposal"], f["node"])] for f in use]),
                "twin_using3m_vs_keeps_using": corr([f["p"] for f in use], [trait[f["node"]]["keep"] for f in use]),
                "twin_tick_vs_truth": corr([f["p"] for f in twin if f["question"] == "tick"], [truth[("tick", f["proposal"], f["node"])] for f in twin if f["question"] == "tick"]),
                "mean_twin": {q: sum(f["p"] for f in twin if f["question"] == q) / max(1, sum(1 for f in twin if f["question"] == q)) for q in forecast.QUESTIONS},
                "mean_truth": {q: sum(v for (qq, _, _), v in truth.items() if qq == q) / sum(1 for (qq, _, _) in truth if qq == q) for q in forecast.QUESTIONS},
                "one_world": {"table": rep["table"], "pairs": [{k: p[k] for k in ("a", "b", "n", "clusters", "cluster", "diff", "ci95", "p", "min_p")} for p in rep["pairs"]]},
            }
            print(f"\n== {town} / {cond}: {made['made']} twin forecasts, {made['missing']} missing\n" + scoring.text(rep))
    json.dump(results, open(os.path.join(out, "madeup-results.json"), "w"), indent=1)
    print("\nwritten", os.path.join(out, "madeup-results.json"))


if __name__ == "__main__":
    {"prompts": prompts, "score": score}[sys.argv[1]](sys.argv[2])
