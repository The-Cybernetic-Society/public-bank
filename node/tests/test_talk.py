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
    "wants": ["A cheaper power connection for the lane"]}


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
assert q1.startswith("I'd like to understand") and "I am an AI" in q1 and "nothing counts until you say it is right" in q1 and q1.endswith(QUESTIONS[0])
_, system, messages = calls[-1]
assert "Cafe Bodega" in system and "a quieter generator" in system and "market lane" in system
assert "Asha" not in system and "9190000" not in system                       # no person, no number
assert '"earn": 2' not in system and "sliders" not in system.lower()            # and not what the owner set themselves
assert "Never suggest an answer" in system and messages[0]["role"] == "user"
# an answer that opens with a command word is an answer; a voice note is echoed, then the next question
assert say("919000000001", "Need to fix the electricity bill, 9000 a month, it eats everything") == QUESTIONS[1]
stt.transcriber = lambda audio, mime: "We asked the board twice. The tailor has the same meter problem."
out = say("919000000001", media="https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages/MM1/Media/ME1")
assert out.startswith('I heard: "We asked the board twice.') and out.endswith(QUESTIONS[2])
# CANCEL keeps the conversation; TALK picks it up at the same question without the introduction again
say("919000000001", "cancel")
assert say("919000000001", "TALK") == QUESTIONS[2]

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

# --- the owner corrects it, then says yes ----------------------------------------------------------------------
out = say("919000000001", "2 is wrong, we think long term")
assert out.startswith("Changed. Here is how I understand") and "2. This season or the long run: You are building for the long run." in out
out = say("919000000001", "YES")
assert "That is now how the Commons understands your business" in out and whatsapp.get_state("919000000001")[0] is None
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
assert len(d) == 1 and d[0]["status"] == "confirmed" and d[0]["revisions"] == 1 and d[0]["sliders_before"] == MINE and d[0]["voice_turns"] == 1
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
assert say("919000000002", "TALK") == QUESTIONS[1]                                        # the answer was kept, and is not asked for again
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
assert "rehearsal: nothing was saved" in say("919000000200", "yes")
assert db.row(con.execute("SELECT COUNT(*) AS c FROM value_vectors").fetchone())["c"] == before
assert db.row(con.execute("SELECT COUNT(*) AS c FROM interviews WHERE rehearsal=1").fetchone())["c"] == 1 and len(interview.dataset(con, POOL)) == 2
assert "TRY is for" in say("919000000003", "TRY TALK")

print("TALK OK · model told the business, never the person, the number or the sliders · follow-ups by text and voice · reading in plain words with unsaid quotes dropped · "
      "correction then YES → vector (phase talk) over the owner's own · last thing the owner did wins · failure keeps the answer · cap and set-aside · rehearsal · study record and call log")
