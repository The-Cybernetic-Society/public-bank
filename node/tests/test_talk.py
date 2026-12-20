"""The conversation: an AI interviews a business over WhatsApp, reads the owner back to themselves, and only a reading
the owner confirms becomes the business's vector. What the model is and is not told, quotes that were never said,
correction, set-aside, failure and pick-up, the treasurer's rehearsal, and the record kept for the study."""
import json
import os
import sys
import tempfile

os.environ["PB_DB"] = os.path.join(tempfile.mkdtemp(), "t.sqlite")
os.environ["PB_SECRET"] = "test"
os.environ["PB_TWIN_INLINE"] = "1"
os.environ["PB_TALK_STYLE"] = "tradeoffs"      # the older conversation, kept to compare with; the three moves are tested at the end
os.environ["PB_TWIN_WARM"] = "0"
os.environ["PB_BASE_URL"] = "https://commons.example"
os.environ["PB_WA_PROVIDER"] = "twilio"
os.environ["PB_WA_NUMBER"] = "911234567890"
os.environ["PB_WA_POOL"] = "goa-biz"
os.environ["PB_WA_TREASURERS"] = "919000000200"
os.environ["PB_TW_ACCOUNT_SID"] = "ACtest"
os.environ["PB_TW_API_KEY_SID"] = "SKtest"
os.environ["PB_TW_API_KEY_SECRET"] = "key-secret"
os.environ["PB_TW_WEBHOOK_SECRET"] = "hook-secret"
os.environ["PB_TW_FROM"] = "911234567890"
for k in ("TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "PB_WA_TOKEN", "PB_STT_URL", "PB_TW_AUTH_TOKEN"):
    os.environ.pop(k, None)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from publicbank import core, db, intake, interview, main, stt, twin, whatsapp  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

con = whatsapp.con
posts: list[dict] = []


class FakeResp:
    def __init__(self, status=200, content=b"", headers=None): self.status_code, self.content, self.headers = status, content, headers or {}
    def raise_for_status(self): assert self.status_code < 400
    def json(self): return {"sid": "SM1"}


class FakeHttp:
    def post(self, url, auth=None, data=None, **kw): posts.append(dict(data)); return FakeResp()
    def get(self, url, auth=None, **kw): return FakeResp(403) if auth else FakeResp(content=b"OggS", headers={"content-type": "audio/ogg"})
    def delete(self, url, auth=None, **kw): return FakeResp(204)


whatsapp.sender.client = FakeHttp()
client = TestClient(main.app)
N = 0


def say(phone, body="", media=None):
    global N
    N += 1
    form = {"WaId": phone, "From": f"whatsapp:+{phone}", "Body": body, "MessageSid": f"SM{N:05d}", "NumMedia": "1" if media else "0"}
    if media:
        form |= {"MediaUrl0": media, "MediaContentType0": "audio/ogg"}
    r = client.post("/wa/twilio", data=form, auth=("twilio", "hook-secret")); assert r.status_code == 200, r.status_code
    return [p["Body"] for p in posts if p["To"] == f"whatsapp:+{phone}"][-1]


# --- the model, scripted: what it is sent is kept so the test can read it ------------------------------------
calls: list[tuple] = []
QUESTIONS = ["What did you spend the most on last month, apart from stock?", "What did you try to bring it down?", "Who else on your lane has the same trouble?",
             "If that were fixed, what would you do next?", "What would you not want the fund spent on?", "Anything else?"]
END_AFTER = {"n": 3}
FAIL = {"on": False}
READING = {"dimensions": {
    "earn": {"lean": 9, "confidence": "high", "evidence": "electricity bill, 9000 a month", "plain": "You would rather cut a cost you already pay than chase new customers."},
    "horizon": {"lean": None, "confidence": "low", "evidence": None, "plain": ""},
    "scope": {"lean": 8, "confidence": "medium", "evidence": "we always share everything with the whole street", "plain": "You want things the whole lane can use."},
    "means": {"lean": None, "confidence": "low", "evidence": None, "plain": "I could not tell from what you said."},
    "risk": {"lean": 2, "confidence": "medium", "evidence": "the tailor has the same meter problem", "plain": "You prefer what has already worked nearby."}},
    "wants": ["A cheaper power connection for the lane"],
    "needs": [{"text": "A power connection that does not trip", "evidence": "the tailor has the same meter problem"}, "Somewhere to store stock"],
    "baseline": [{"what": "Electricity", "amount": "9000 a month", "evidence": "electricity bill, 9000 a month"},
                 {"what": "Lost evening sales", "amount": "about 20000 a month", "evidence": "we lose twenty thousand every month"}]}


def fake(model_name, system, messages, max_tokens):
    calls.append((model_name, system, messages))
    if FAIL["on"]:
        raise RuntimeError("network down")
    if system.startswith("You are interviewing"):
        answered = sum(1 for m in messages if m["role"] == "user") - 1
        if answered >= END_AFTER["n"]:
            return json.dumps({"say": "Thank you, that is clear.", "done": True})
        return "Here you go: " + json.dumps({"say": QUESTIONS[answered], "done": False})
    if system.startswith("You read an interview"):
        return json.dumps(READING)
    if system.startswith("An owner of a small business was shown"):
        r = json.loads(messages[0]["content"])["reading"]
        r["dimensions"]["horizon"] = {"lean": 9, "confidence": "stated", "evidence": "we think long term", "plain": "You are building for the long run."}
        return json.dumps(r)
    raise AssertionError("unexpected prompt")


# --- a pool, three verified businesses, one of them with its own sliders set ----------------------------------
POOL = "goa-biz"
core.create_node(con, POOL, "Goa Business Commons", kind="pool", pool_vote="nodes", cosign_min=2, pool_ratify="majority")
core.open_round(con, POOL, 500000_00)
biz = {}
for name, ph in (("Cafe Bodega", "919000000001"), ("Mapusa Print", "919000000002"), ("Anjuna Bakes", "919000000003")):
    a = core.apply(con, POOL, business=name, applicant="Owner Asha Naik", role="owner", phone=ph, about="a small place on the market lane", need="a quieter generator")
    biz[name] = (a["node_id"], core.sign_in_by_phone(con, ph))
MINE = {"earn": 2, "horizon": 8, "scope": 5, "means": 4, "risk": 3}
core.set_values(con, biz["Cafe Bodega"][0], biz["Cafe Bodega"][1]["id"], MINE)

# --- with no model the fixed questions are asked, as before ---------------------------------------------------
assert not interview.available() and "pay for every month" in say("919000000001", "QUESTIONS")
interview.model = lambda *a: "{}"
assert interview.available() and not interview.enabled() and "pay for every month" in say("919000000001", "TALK")   # rehearsable, but not yet open to businesses
os.environ["PB_TALK"] = "1"
interview.model = interview._call
say("919000000001", "cancel")
with db.tx(con):
    con.execute("DELETE FROM intake_answers")

# --- with the model: QUESTIONS (nothing asked of everyone) opens the conversation ------------------------------
interview.model = fake
assert interview.enabled()
posts.clear()
q1 = say("919000000001", "QUESTIONS")
assert q1.startswith("This is where your business has its say") and "I'm the Commons' AI assistant" in q1 and "you can correct me" in q1 and q1.endswith(QUESTIONS[0])
_, system, messages = calls[-1]
assert "Cafe Bodega" in system and "a quieter generator" in system and "market lane" in system
assert "Asha" not in system and "9190000" not in system                       # no person, no number
assert '"earn": 2' not in system and "sliders" not in system.lower()            # and not what the owner set themselves
assert "Never suggest an answer" in system and messages[0]["role"] == "user" and "roughly how much and how often" in system
assert "Question 1 of about 6\n\n" in q1 and "NO QUOTES" in q1 and "study of how this fund works" in q1 and "never under your name" in q1
# an answer that opens with a command word is an answer; a voice note is echoed, then the next question
assert say("919000000001", "Need to fix the electricity bill, 9000 a month, it eats everything") == "Question 2 of about 6\n\n" + QUESTIONS[1]
stt.transcriber = lambda audio, mime: "We asked the board twice. The tailor has the same meter problem."
out = say("919000000001", media="https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages/MM1/Media/ME1")
assert out.startswith('I heard: "We asked the board twice.') and out.endswith(QUESTIONS[2])
# CANCEL keeps the conversation; TALK picks it up at the same question without the introduction again
say("919000000001", "cancel")
assert say("919000000001", "TALK") == "Question 3 of about 6\n\n" + QUESTIONS[2]
assert "Question" not in json.dumps([t["text"] for t in interview.turns(con, interview.of_node(con, biz["Cafe Bodega"][0])["id"])])   # the count is shown, not stored or sent to the model

# --- the reading: plain words, "could not tell" where the words did not speak, an unsaid quote dropped ----------
out = say("919000000001", "Half the lane. If it were fixed we would open evenings")
assert out.startswith("Thank you, that is clear.") and "Here is how I understand Cafe Bodega" in out
assert "1. Earn more or spend less: You would rather cut a cost" in out and "2. This season or the long run: I could not tell from what you said." in out
assert "What you want from the fund:\n- A cheaper power connection for the lane" in out and "Reply YES if this is right" in out
iv = interview.of_node(con, biz["Cafe Bodega"][0])
r = json.loads(iv["reading"])["dimensions"]
assert iv["status"] == "reading" and r["earn"]["quote_found"] and r["earn"]["evidence"] and r["risk"]["quote_found"]
assert r["scope"]["lean"] == 8 and r["scope"]["evidence"] is None and not r["scope"]["quote_found"]      # the lean stands for the owner to judge; the invented quote does not
read_call = [c for c in calls if c[1].startswith("You read an interview")][-1]
assert '"earn": 2' not in json.dumps(read_call) and "Asha" not in json.dumps(read_call)                 # the reader is blind to the sliders too
assert not core.values_of(con, biz["Cafe Bodega"][0], phase="talk", include_children=False)             # nothing counts yet
# what the business is short of, and what it costs today: a figure stays only with words the owner really said
assert "What you are short of:\n- A power connection that does not trip\n- Somewhere to store stock" in out
assert "What it costs you today:\n- Electricity: 9000 a month" in out and "20000" not in out
full = json.loads(iv["reading"])
assert [b["what"] for b in full["baseline"]] == ["Electricity"] and full["needs"][1] == {"text": "Somewhere to store stock", "evidence": None}

# --- the owner corrects it, then says yes ----------------------------------------------------------------------
out = say("919000000001", "2 is wrong, we think long term")
assert out.startswith("Changed. Here is how I understand") and "2. This season or the long run: You are building for the long run." in out
out = say("919000000001", "YES")
# YES saves the vector at once; one question is left, in the owner's own confirmed sentences, with no model call
n_calls = len(calls)
assert out.startswith("Saved. One last question") and "1. You would rather cut a cost" in out and "2. You are building for the long run." in out and "4. You prefer what has already worked" in out
assert "could not tell" not in out and interview.of_node(con, biz["Cafe Bodega"][0])["status"] == "salience" and interview.done(con, biz["Cafe Bodega"][0])
assert core.values_of(con, biz["Cafe Bodega"][0], phase="talk", include_children=False)
assert "Reply with a number from 1 to 4" in say("919000000001", "the bill")
say("919000000001", "cancel")
assert say("919000000001", "TALK").startswith("Saved. One last question")                 # picked up at the last question
out = say("919000000001", "3")
assert "That is now how the Commons understands your business" in out and whatsapp.get_state("919000000001")[0] is None and len(calls) == n_calls
assert "Step 1 of 3 is done" in out and "1 of 3 businesses have had their conversation." in out and "reply FLAG" in out and "open for the vote" not in out
assert interview.of_node(con, biz["Cafe Bodega"][0])["salience"] == "scope"
talk = core.values_of(con, biz["Cafe Bodega"][0], phase="talk", include_children=False)[-1]["vector"]
assert talk == {"earn": 9, "horizon": 9, "scope": 8, "means": 4, "risk": 2}          # the confirmed leans, and the owner's own 4 where the reading could not tell
assert core.values_of(con, biz["Cafe Bodega"][0], include_children=False)[-1]["vector"] == MINE         # what they set themselves is untouched
assert core.values_now(con, biz["Cafe Bodega"][0]) == talk == twin.business_vector(con, biz["Cafe Bodega"][0])
with db.tx(con):   # later the owner moves the sliders in the app: the last thing they did wins
    con.execute("UPDATE value_vectors SET created_at=created_at+60 WHERE node_id=? AND phase='before'", (biz["Cafe Bodega"][0],))
assert core.values_now(con, biz["Cafe Bodega"][0]) == MINE
assert interview.done(con, biz["Cafe Bodega"][0]) and "Talk" not in say("919000000001", "menu")

# --- the record for the study -----------------------------------------------------------------------------------
d = interview.dataset(con, POOL)
assert len(d) == 1 and d[0]["status"] == "confirmed" and d[0]["salience"] == "scope" and d[0]["revisions"] == 1 and d[0]["sliders_before"] == MINE and d[0]["voice_turns"] == 1
assert d[0]["reading_first"]["dimensions"]["horizon"]["lean"] is None and d[0]["confirmed"]["dimensions"]["horizon"] == {"lean": 9, "confidence": "stated", "evidence": "we think long term", "quote_found": True, "plain": "You are building for the long run."}
assert "name" not in json.dumps(d[0].keys().__repr__()) and [t["role"] for t in d[0]["turns"]][:2] == ["ai", "owner"]
logged = db.rows(con.execute("SELECT purpose, ok, ms, request, response FROM ai_calls ORDER BY created_at, id").fetchall())
kinds = [x["purpose"] for x in logged]
assert kinds.count("interview_read") == 1 and kinds.count("interview_revise") == 1 and kinds.count("interview_turn") >= 4 and all(x["ok"] for x in logged)
assert any("You are interviewing" in x["request"] and QUESTIONS[0] in x["response"] for x in logged)

# --- the model fails: nothing is lost, and TALK carries on -------------------------------------------------------
FAIL["on"] = True
assert "can't hold the conversation just now" in say("919000000002", "TALK")
FAIL["on"] = False
assert say("919000000002", "TALK").endswith(QUESTIONS[0])
FAIL["on"] = True
assert "I kept what you said" in say("919000000002", "Rent for the godown we share with the tailor") and whatsapp.get_state("919000000002")[0] is None
FAIL["on"] = False
assert say("919000000002", "TALK").endswith(QUESTIONS[1]) and "Question 2 of" in say("919000000002", "TALK")   # the answer was kept, and is not asked for again
assert [t["text"] for t in interview.turns(con, interview.of_node(con, biz["Mapusa Print"][0])["id"]) if t["role"] == "owner"] == ["Rent for the godown we share with the tailor"]
assert db.row(con.execute("SELECT COUNT(*) AS c FROM ai_calls WHERE ok=0").fetchone())["c"] == 2     # the failures are in the log too
# a cap on questions: the reading comes even if the interviewer would go on; SKIP sets it aside and nothing is used
interview.MAX_TURNS, END_AFTER["n"] = 2, 99
out = say("919000000002", "We tried a second meter")
assert "Here is how I understand Mapusa Print" in out
assert "nothing from this reading is used" in say("919000000002", "skip")
assert not core.values_of(con, biz["Mapusa Print"][0], phase="talk", include_children=False) and core.values_now(con, biz["Mapusa Print"][0]) is None
assert interview.of_node(con, biz["Mapusa Print"][0])["status"] == "set_aside"
interview.MAX_TURNS, END_AFTER["n"] = 6, 3

# --- a question put to everyone still comes first; the conversation is offered after -----------------------------
tre = whatsapp.recognise("919000000200", None)
intake.ask(con, POOL, "Would you use a shared delivery rider on weekends?", tre["id"])
out = say("919000000003", "QUESTIONS")
assert "shared delivery rider" in out and "pay for every month" not in out              # the fixed script is not asked where the conversation exists
out = say("919000000003", "Yes, Saturdays")
assert "That's all for now" in out and "Reply TALK" in out

# --- the treasurer's rehearsal: the whole conversation, marked, and no vector anywhere ---------------------------
before = db.row(con.execute("SELECT COUNT(*) AS c FROM value_vectors").fetchone())["c"]
out = say("919000000200", "TRY TALK")
assert out.startswith("Rehearsal:") and out.endswith(QUESTIONS[0])
assert "Test Business" in calls[-1][1]
for ans in ("Power cuts", "A generator", "Everyone on the lane"):
    out = say("919000000200", ans)
assert "Here is how I understand Test Business" in out
assert say("919000000200", "yes").startswith("Saved. One last question")
assert "rehearsal: nothing was saved" in say("919000000200", "none")
assert db.row(con.execute("SELECT COUNT(*) AS c FROM value_vectors").fetchone())["c"] == before
assert db.row(con.execute("SELECT COUNT(*) AS c FROM interviews WHERE rehearsal=1").fetchone())["c"] == 1 and len(interview.dataset(con, POOL)) == 2
assert "TRY is for" in say("919000000003", "TRY TALK")

# --- the fund is the study: everyone is in its results; NO QUOTES only stops a business's words being quoted or passed on
assert len(interview.dataset(con, POOL)) == 2 and all(r["quotable"] for r in interview.dataset(con, POOL))
out = say("919000000001", "No quotes.")
assert "Nothing Cafe Bodega says will be quoted" in out and "It still counts in the results" in out
d = {r["node"]: r for r in interview.dataset(con, POOL)}
assert len(d) == 2 and d[biz["Cafe Bodega"][0]]["quotable"] is False and d[biz["Mapusa Print"][0]]["quotable"] is True
assert "may be quoted again" in say("919000000001", "QUOTES") and all(r["quotable"] for r in interview.dataset(con, POOL))
say("919000000003", "TALK")                                   # mid-conversation it is still a command, and the conversation stays open
assert "will be quoted" in say("919000000003", "no quotes") and whatsapp.get_state("919000000003")[0] == "tk"
say("919000000003", "quotes"); say("919000000003", "cancel")

# --- the alarm line: any business, straight to whoever checks the Commons ------------------------------------------
whatsapp.AUDITORS[:] = ["919000000300"]
posts.clear()
out = say("919000000002", "FLAG The scooter has been at one shop all week")
assert "Recorded, and sent to 2 people who check Goa Business Commons" in out
sent = {p["To"]: p["Body"] for p in posts if "Flag from" in p.get("Body", "")}
assert set(sent) == {"whatsapp:+919000000300", "whatsapp:+919000000200"} and "Flag from Mapusa Print in Goa Business Commons: The scooter has been at one shop all week" in sent["whatsapp:+919000000300"]
assert "Tell me what is wrong" in say("919000000002", "flag")
stt.transcriber = lambda audio, mime: "Nobody told us the vendor changed"
out = say("919000000002", media="https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages/MM2/Media/ME2")
assert out.startswith('I heard: "Nobody told us the vendor changed"') and "Recorded" in out and whatsapp.get_state("919000000002")[0] is None
al = db.rows(con.execute("SELECT * FROM alarms ORDER BY created_at, id").fetchall())
assert sorted(a["via"] for a in al) == ["text", "voice"] and all(a["status"] == "open" and a["node_id"] == biz["Mapusa Print"][0] for a in al)
assert "for businesses in the Commons" in say("919000000999", "FLAG something")

# --- a goal for the group, when one is set: counts only -------------------------------------------------------------
os.environ["PB_TALK_GOAL"] = "3"
assert interview.progress(con, POOL) == (2, 3)
say("919000000003", "TALK")
for ans in ("Flour prices", "We buy in bulk with the cafe", "The whole lane"):
    out = say("919000000003", ans)
out = say("919000000003", "yes"); out = say("919000000003", "1")
assert "3 of 3 businesses have had their conversation." in out and "open for the vote" not in out
os.environ["PB_TALK_GOAL"] = "5"
assert "The proposals open for the vote at 5." in interview._closing(con, interview.of_node(con, biz["Anjuna Bakes"][0]))

# --- what it costs: every call counted, COSTS for whoever runs the pool, and nothing called past the budget ---------
from publicbank import aicost  # noqa: E402
assert aicost.price("claude-opus-5-5") == (4.0, 20.0) and aicost.price("some-new-model") == (4.0, 20.0)
r0 = db.row(con.execute("SELECT COUNT(*) AS c, SUM(micros) AS m, SUM(estimated) AS e, MIN(tokens_in) AS i FROM ai_calls").fetchone())
assert r0["c"] > 15 and r0["m"] > 0 and r0["e"] == r0["c"] and r0["i"] > 0             # the scripted model reports no tokens, so all are estimated
aicost.record(con, "ask", "m_x", "claude-opus-5-5", "{}", "ok", 5, True, (1_000_000, 100_000))
assert abs(aicost.spent(con) - (r0["m"] / 1e6 + 6.0)) < 1e-6                              # 1M in at $4 + 0.1M out at $20
out = say("919000000200", "COSTS")
assert out.startswith("AI cost this month: $") and "of a $25 budget" in out and "- ask: 1 calls, $6.00" in out and "interview_turn" in out
assert "COSTS is for" in say("919000000003", "costs")
from decimal import Decimal  # noqa: E402
assert aicost._usd(Decimal("6000000")) == 6.0 and aicost._usd(None) == 0.0             # Postgres returns a SUM as a Decimal
class Broken:                                                                           # and a fault in the counting never stops a conversation
    def execute(self, *a): raise RuntimeError("db")
assert aicost.over(Broken()) is False
aicost.BUDGET_USD = 5.0
assert aicost.over(con) and not interview.enabled(con) and interview.enabled()
posts.clear(); n = len(calls)
assert "pay for every month" in say("919000000002", "TALK") and len(calls) == n          # past the budget: the fixed questions, and no model call
told = [p["Body"] for p in posts if p["To"] == "whatsapp:+919000000200"]
assert any("The AI budget for" in b and "is spent" in b for b in told)
posts.clear(); say("919000000002", "cancel")
assert not [p for p in posts if p["To"] == "whatsapp:+919000000200"]                     # told once, not on every message
aicost.BUDGET_USD = 25.0

# --- the reading fails after the last question: picking up goes to the reading, never back to a question ----------
interview.MAX_TURNS = 6
BAD = {"n": 0}
real = fake
def flaky(model_name, system, messages, max_tokens):
    if system.startswith("You read an interview") and BAD["n"] > 0:
        BAD["n"] -= 1
        calls.append((model_name, system, messages))
        return "Here is my reading. I could not format it."
    return real(model_name, system, messages, max_tokens)
interview.model = flaky
with db.tx(con):
    con.execute("UPDATE interviews SET updated_at=0 WHERE rehearsal=1")           # the earlier rehearsal is long finished
out = say("919000000200", "TRY TALK")
assert out.startswith("Rehearsal: answer as") and "Question 1 of about 6" in out
say("919000000200", "Rent"); say("919000000200", "The landlord")
BAD["n"] = 1                                                                       # one unusable answer: asked again, and the owner never sees it
out = say("919000000200", "Nothing more")
assert "Here is how I understand Test Business" in out
with db.tx(con):
    con.execute("UPDATE interviews SET updated_at=0 WHERE rehearsal=1")
say("919000000200", "cancel"); say("919000000200", "TRY TALK")
say("919000000200", "Rent"); say("919000000200", "The landlord")
BAD["n"] = 2                                                                       # unusable twice: it gives up politely and says how to carry on
out = say("919000000200", "Nothing more")
assert "I kept what you said. Reply TRY TALK" in out and whatsapp.get_state("919000000200")[0] is None
iv = db.row(con.execute("SELECT * FROM interviews WHERE rehearsal=1 ORDER BY updated_at DESC LIMIT 1").fetchone())
assert iv["status"] == "closing"
n_iv = db.row(con.execute("SELECT COUNT(*) AS c FROM interviews").fetchone())["c"]
out = say("919000000200", "TALK")                                                  # whoever runs the pool: TALK is their rehearsal, and it resumes
assert out.startswith("Rehearsal, picked up where it stopped.") and "Here is how I understand Test Business" in out and "Question" not in out
assert db.row(con.execute("SELECT COUNT(*) AS c FROM interviews").fetchone())["c"] == n_iv
say("919000000200", "yes"); assert "rehearsal: nothing was saved" in say("919000000200", "none")
interview.model = fake
# an answer wrapped in a code fence, or with words and a second object after it, is still read
assert interview._parse('Sure.\n```json\n{"say": "Hi", "done": false}\n```\nHope that helps {x}') == {"say": "Hi", "done": False}
assert interview._parse('{"a": 1} and then {"b": 2}') == {"a": 1}
# what the first live reading did: a bare word where a quoted string belongs, at character 50
bare = '{"dimensions": {"earn": {"lean": 7, "confidence": medium, "evidence": null, "plain": "x"}}}'
assert bare[50:56] == "medium" and interview._parse(bare)["dimensions"]["earn"]["confidence"] == "medium"
shape = interview.READ_SYSTEM.format(dims="-")
assert json.loads(shape[shape.index('{"dimensions"'):])["dimensions"]["horizon"]["lean"] is None          # the shape shown to the model is itself valid JSON

# --- the working views: what businesses said and did, in full, with nobody's name, number or address ------------------
FORBIDDEN = {"member_id", "applicant", "phone", "wa_phone", "address", "pin", "token", "display", "upi_id", "payee_upi", "payee_name", "created_by", "lead_id", "asked_by"}
for v in db.VIEWS:
    cols = set(db.rows(con.execute(f"SELECT * FROM {v} LIMIT 1").fetchall())[0].keys()) if con.execute(f"SELECT COUNT(*) AS c FROM {v}").fetchone()["c"] else set()
    assert not (cols & FORBIDDEN), (v, cols & FORBIDDEN)
w = db.work_export(con, POOL)
assert set(w) == set(db.VIEWS) and {b["name"] for b in w["work_businesses"]} == set(biz)
real_turns = db.row(con.execute("SELECT COUNT(*) AS c FROM interview_turns t JOIN interviews i ON i.id=t.interview_id WHERE i.rehearsal=0").fetchone())["c"]
assert len(w["work_turns"]) == real_turns > 0 and any("9000 a month" in t["text"] for t in w["work_turns"])            # the transcript, whole
assert not any("Test Business" in json.dumps(r) for r in w["work_turns"] + w["work_readings"])                          # rehearsals stay out
blob = json.dumps(w)
assert "919000000001" not in blob and "9000000001" not in blob and all(r["business"] in {b["business"] for b in w["work_businesses"]} for r in w["work_values"])
assert db.work_export(con, "no-such-pool") == {v: [] for v in db.VIEWS}

# --- business 16: who you are, what you need, what you think of these (in rupees of your share), and a recap ---------
from publicbank import rehearse  # noqa: E402
rnd16 = core.open_round(con, POOL, budget_paise=500000 * 100) if not core.current_round(con, POOL) else core.current_round(con, POOL)
with db.tx(con):
    con.execute("UPDATE proposals SET status='withdrawn' WHERE round_id=?", (rnd16["id"],))      # only the four below are on the table
    for k, (title, cost, backers) in enumerate([("Shared licence liaison", 48000, 4), ("Shared content creator", 50000, 2), ("Delivery scooter", 60000, 0), ("Billing system", 50000, 1)]):
        con.execute("INSERT INTO proposals (id,round_id,title,text,min_paise,ideal_paise,source,cosign_nodes,status,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (f"p16_{k}", rnd16["id"], title, f"{title} for businesses to share. More detail follows here.", 0, cost * 100, "twin",
                     json.dumps([f"x{i}" for i in range(backers)]), "draft", db.rows(con.execute("SELECT id FROM members LIMIT 1").fetchall())[0]["id"], db.now() + k))
assert rehearse._rupees(125000) == "₹1,25,000" and rehearse._rupees(31250) == "₹31,250" and rehearse._rupees(900) == "₹900"
b16 = rehearse.board(con, POOL, "last")
assert b16["businesses"] == 4 and b16["share"] == b16["pot"] // 4 and len(b16["proposals"]) == 4 and rehearse.board(con, POOL, "first")["proposals"] == []
assert [p["backers"] for p in rehearse.board(con, POOL, "middle")["proposals"]] == [2, 1]
def fake16(model_name, system, messages, max_tokens):
    calls.append((model_name, system, messages))
    if system.startswith("Someone describes"):
        return json.dumps({"name": "Kokum Press", "place": "Aldona", "about": "prints menus and labels", "team": "3", "need": "a cutter" if "cutter" in messages[0]["content"] else None, "offer": "a spare room"})
    if system.startswith("You are talking with the owner"):
        return json.dumps({"say": "How many orders a week does that cost you?"})
    if system.startswith("You help a fund"):
        return json.dumps({"probes": [{"id": "p16_1", "why": "prints for marketing"}, {"id": "nope", "why": "x"}, {"id": "p16_2", "why": "delivers orders"}]})
    return fake(model_name, system, messages, max_tokens)
interview.model = fake16
out = say("919000000200", "TRY 16 LAST")
assert "Rehearsal as business 4: all 3 others have answered" in out and "describe the business you are playing" in out
out = say("919000000200", "Kokum Press in Aldona, we print menus and labels, three of us, we have a spare room")
assert "Name: Kokum Press" in out and "Needs: not said" in out and "Could share: a spare room" in out and "Reply OK" in out
out = say("919000000200", "we need a cutter")
assert "Needs: a cutter" in out
assert say("919000000200", "ok") == "Question 1 of 2\n\n" + rehearse.OPEN_1
assert say("919000000200", "Cutting by hand takes all day") == "Question 2 of 2\n\nHow many orders a week does that cost you?"
out = say("919000000200", "About ten orders")
share = b16["share"]
assert "Now 2 proposals other businesses have put forward" in out and "₹16,667" not in out
assert "Proposal 1 of 2" in out and "*Shared content creator*" in out and "2 businesses back it so far" in out and "your share" not in out
assert "Would your business use this? Reply YES or NO, and say why if you can." in out and "prints for marketing" not in out            # the model chose which; the words are the fixed form
out = say("919000000200", "maybe, depends who runs it")
assert "Would you say yes or no for now?" in out
out = say("919000000200", "Yes, if someone local runs it")
assert "Proposal 2 of 2" in out and "*Delivery scooter*" in out and "No business backs it yet" in out
out = say("919000000200", "No, we walk our orders over")
assert "Here is what I have for Kokum Press" in out and "- Cutting by hand takes all day" in out and "- About ten orders" in out
assert f"Your share of the fund is {rehearse._rupees(share)}. If it went where you said yes:" in out
assert '- Shared content creator: yes, about ₹16,667 of your share. With you it has 3 backers, who between them could cover its ₹50,000. You said: "maybe, depends who runs it / Yes, if someone local runs it"' in out
assert '- Delivery scooter: no. You said: "No, we walk our orders over"' in out
assert f"{rehearse._rupees(share - 16667)} is not yet spoken for." in out and "This isn't the vote yet" in out
assert "Rehearsal done. Nothing was saved" in say("919000000200", "yes") and whatsapp.get_state("919000000200")[0] is None
# first to answer: nothing to react to, so it is asked what it would propose
say("919000000200", "TRY 16 FIRST"); say("919000000200", "Kokum Press in Aldona"); say("919000000200", "OK")
say("919000000200", "Paper prices"); out = say("919000000200", "Every week")
assert out == rehearse.FIRST_ASK
out = say("919000000200", "One paper order for everyone")
assert "What you would propose:\n- One paper order for everyone" in out and "Your ₹" not in out
say("919000000200", "yes")
assert not db.row(con.execute("SELECT COUNT(*) AS c FROM interviews WHERE member_id=(SELECT id FROM members WHERE wa_phone='919000000200') AND rehearsal=0").fetchone())["c"]
# --- the same three moves for a real business: profile from the form, everything kept, picked up where it stopped ----
os.environ["PB_TALK_STYLE"] = "moves"
assert rehearse._answer("No, we already have one") == "no" and rehearse._answer("haan zaroor") == "yes" and rehearse._answer("nobody knows") == "unclear"
biz = core.children(con, POOL)[0]
owner = db.row(con.execute("SELECT m.* FROM members m JOIN memberships ms ON ms.member_id=m.id WHERE ms.node_id=? AND ms.status='active' AND m.wa_phone IS NOT NULL LIMIT 1", (biz["id"],)).fetchone())
con.execute("DELETE FROM interview_turns WHERE interview_id IN (SELECT id FROM interviews WHERE node_id=?)", (biz["id"],)); con.execute("DELETE FROM interviews WHERE node_id=?", (biz["id"],)); con.commit()
con.execute("UPDATE proposals SET cosign_nodes=? WHERE id='p16_1'", (json.dumps([biz["id"], "x"]),)); con.commit()        # it already backs this one
assert all(p["id"] != "p16_1" for p in rehearse.board(con, POOL, "last", biz["id"])["proposals"]) and rehearse.board(con, POOL, "last", biz["id"])["businesses"] == 3
vecs = lambda: db.row(con.execute("SELECT COUNT(*) AS c FROM value_vectors WHERE node_id=?", (biz["id"],)).fetchone())["c"]
vecs_before = vecs()
whatsapp.clear_state(owner["wa_phone"])
out = say(owner["wa_phone"], "TALK")
assert "I'm the Commons' AI assistant" in out and "here is what we have for your business from when you registered" in out and f"Name: {biz['name']}" in out
assert "Earn more" not in out
assert say(owner["wa_phone"], "ok") == "Question 1 of 2\n\n" + rehearse.OPEN_1
whatsapp.clear_state(owner["wa_phone"])                                   # they wander off; TALK picks up at the same question, with no second intro
assert say(owner["wa_phone"], "TALK") == "Question 1 of 2\n\n" + rehearse.OPEN_1
say(owner["wa_phone"], "Deliveries eat my mornings"); out = say(owner["wa_phone"], "Most days")
assert "Proposal 1 of" in out and "*Shared content creator*" not in out
while "Proposal" in out and "Here is what I have" not in out:
    out = say(owner["wa_phone"], "Yes, we would use it weekly")
assert "If it went where you said yes" in out and "Earn more" not in out
assert say(owner["wa_phone"], "yes") == rehearse.DONE and whatsapp.get_state(owner["wa_phone"])[0] is None
iv = interview.of_node(con, biz["id"]); rec = json.loads(iv["confirmed"])
assert iv["status"] == "confirmed" and iv["rehearsal"] == 0 and rec["kind"] == "three_moves" and rec["open"] == ["Deliveries eat my mornings", "Most days"]
assert rec["probes"] and all(p["answer"] == "yes" and p["said"] == "Yes, we would use it weekly" for p in rec["probes"])
ts = interview.turns(con, iv["id"])
assert [t["text"] for t in ts if t["role"] == "owner"][:3] == ["ok", "Deliveries eat my mornings", "Most days"] and ts[0]["role"] == "ai" and ts[-1]["text"] == rehearse.DONE
assert vecs() == vecs_before                                             # nothing is read onto the five trade-offs
assert interview.done(con, biz["id"])
os.environ["PB_TALK_STYLE"] = "tradeoffs"
interview.model = fake

print("TALK OK · model told the business, never the person, the number or the sliders · follow-ups by text and voice · reading in plain words with unsaid quotes dropped · "
      "needs and a baseline figure only in the owner's words · correction then YES → vector (phase talk) over the owner's own · what matters most, asked without the model · place and progress shown · NO QUOTES · FLAG · last thing the owner did wins · failure keeps the answer · cap and set-aside · rehearsal · study record and call log · cost counted, COSTS, budget stops the model · a failed reading is retried and resumed · business 16: yes or no and why, rupees only in the receipt · the same three moves for a real business, kept in full and picked up where it stopped")
