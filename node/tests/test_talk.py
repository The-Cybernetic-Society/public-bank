"""The conversation: three moves over WhatsApp (who you are, what you need, what you think of these), what the model is and
is not told, failure and pick-up, the record kept for the study, the treasurer's rehearsal, NO QUOTES, FLAG and cost."""
import json
import re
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

from publicbank import aicost, core, db, intake, interview, main, rehearse, stt, whatsapp  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

rehearse.SHOW_IDEAS = True      # most of this file walks the whole conversation, ideas and all; the live setting (off) has its own part below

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
FOLLOW: list[dict] = []          # what the model answers when asked whether to follow up, in order; empty = nothing to add
FOLLOW_SEEN: list[dict] = []     # what it was sent each time
LEARNED_SEEN: list[dict] = []    # what it was sent when asked to write down what was learned
FAIL = {"on": False}


def fake(model_name, system, messages, max_tokens):
    calls.append((model_name, system, messages))
    if FAIL["on"]:
        raise RuntimeError("network down")
    if system.startswith("Someone describes"):
        said = messages[0]["content"]
        return "Here you go: " + json.dumps({"name": "Kokum Press", "place": "Aldona", "about": "prints menus and labels", "team": "3",
                                             "need": "a cutter" if "cutter" in said else None, "offer": "a spare room"})
    if system.startswith("You are helping in a WhatsApp conversation"):
        asked = json.loads(messages[0]["content"])
        FOLLOW_SEEN.append(asked)
        return json.dumps(FOLLOW.pop(0) if FOLLOW else {"ask": None, "reply": None, "belongs_to": asked["stage"]})
    if system.startswith("You read what the owner"):
        got = json.loads(messages[0]["content"])
        LEARNED_SEEN.append(got)
        return json.dumps({"haves": [{"what": "a drying rack", "when_free": "evenings", "from": [4, 5]}], "wants": [], "pays_outsiders_for": [], "chores": [],
                           "customers": [], "tried": [], "own_idea": [], "open_questions": ["How big is the drying rack?"], "extra": "dropped"})
    if system.startswith("You are talking with the owner"):
        return json.dumps({"say": "How many orders a week does that cost you?"})
    if system.startswith("You help a fund"):
        return json.dumps({"probes": [{"id": "p16_1", "why": "prints for marketing"}, {"id": "nope", "why": "x"}, {"id": "p16_2", "why": "delivers orders"}]})
    raise AssertionError("unexpected prompt")


# --- a pool, three verified businesses, one with its own sliders set, and four proposals on the table ----------
POOL = "goa-biz"
core.create_node(con, POOL, "Goa Business Commons", kind="pool", pool_vote="nodes", cosign_min=2, pool_ratify="majority")
rnd = core.open_round(con, POOL, 500000_00)
biz = {}
for name, ph in (("Cafe Bodega", "919000000001"), ("Mapusa Print", "919000000002"), ("Anjuna Bakes", "919000000003")):
    a = core.apply(con, POOL, business=name, applicant="Owner Asha Naik", role="owner", phone=ph, about="a small place by the market", need="a quieter generator")
    biz[name] = (a["node_id"], core.sign_in_by_phone(con, ph))
CAFE = biz["Cafe Bodega"][0]
MINE = {"earn": 2, "horizon": 8, "scope": 5, "means": 4, "risk": 3}
core.set_values(con, CAFE, biz["Cafe Bodega"][1]["id"], MINE)
with db.tx(con):
    con.execute("UPDATE proposals SET status='withdrawn' WHERE round_id=?", (rnd["id"],))      # only the four below are on the table
    for k, (title, cost, backers) in enumerate([("Shared licence liaison", 48000, ["x0", "x1", "x2", "x3"]), ("Shared content creator", 50000, [CAFE, "x1"]),
                                                ("Delivery scooter", 60000, []), ("Billing system", 50000, ["x0"])]):
        con.execute("INSERT INTO proposals (id,round_id,title,text,min_paise,ideal_paise,source,cosign_nodes,status,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (f"p16_{k}", rnd["id"], title, f"{title} for businesses to share. More detail follows here.", 0, cost * 100, "twin",
                     json.dumps(backers), "draft", biz["Cafe Bodega"][1]["id"], db.now() + k))

# --- with no model, or before it is opened to businesses, the fixed questions are asked ------------------------
assert not interview.available() and "pay for every month" in say("919000000001", "QUESTIONS")
interview.model = fake
assert interview.available() and not interview.enabled() and "pay for every month" in say("919000000001", "TALK")
os.environ["PB_TALK"] = "1"
say("919000000001", "cancel")
with db.tx(con):
    con.execute("DELETE FROM intake_answers")

# --- move 1: who you are. The profile from the form, shown back; the model is not needed to show it ------------
assert rehearse._answer("No, we already have one") == "no" and rehearse._answer("haan zaroor") == "yes" and rehearse._answer("nobody knows") == "unclear"
assert rehearse._rupees(125000) == "₹1,25,000" and rehearse._rupees(31250) == "₹31,250" and rehearse._rupees(900) == "₹900"
b = rehearse.board(con, POOL, "last", CAFE)
assert b["businesses"] == 3 and b["share"] == b["pot"] // 3 and [p["id"] for p in b["proposals"]] == ["p16_0", "p16_2", "p16_3"]      # not the one it already backs
vecs = lambda: db.row(con.execute("SELECT COUNT(*) AS c FROM value_vectors").fetchone())["c"]      # noqa: E731
vecs_before, n = vecs(), len(calls)
out = say("919000000001", "TALK")
assert out.startswith("Hi! I'm the AI assistant for the Goa Business Commons.") and "I've got 3 short questions for you" in out and "NO QUOTES" not in out and "study" not in out
assert "here's what you told us when you signed up" in out and "Name: Cafe Bodega" in out and "Needs: a quieter generator" in out
assert "Owner Asha Naik" not in out and "919000000001" not in out and len(calls) == n
# the first two questions start from what the owner told us when registering, in its own words; no general question is asked again
assert say("919000000001", "ok") == "Question 1 of 3\n\n" + 'You told us you need:\n"a quieter generator"\n\nHow do you manage without it today?'

# --- picked up where it stopped, with no second introduction; a command mid-conversation leaves it open ---------
whatsapp.clear_state("919000000001")
assert say("919000000001", "TALK") == "Question 1 of 3\n\n" + 'You told us you need:\n"a quieter generator"\n\nHow do you manage without it today?'
assert "We will not quote anything" in say("919000000001", "no quotes") and whatsapp.get_state("919000000001")[0] == "p16"
say("919000000001", "quotes")

# --- the questions are fixed, so a model that is down does not stop them (it is only needed to read a correction, below)
FAIL["on"] = True
out = say("919000000001", "About ten")
assert out == 'Question 2 of 3\n\nWhat does your business have that sits unused part of the week? For example a vehicle, a machine, a room or a skill. When is it free?'   # nothing to share was given on the form
FAIL["on"] = False
iv = interview.of_node(con, CAFE)
assert [t["role"] for t in interview.turns(con, iv["id"])].count("owner") == 2 and whatsapp.get_state("919000000001")[0] == "p16"

# --- move 2: what you need, by text and by voice; the model is told the business, never the person or the sliders
stt.transcriber = lambda audio, mime: "The power trips every evening"
out = say("919000000001", media="https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages/MM1/Media/ME1")
V = "\n\n" + rehearse.VOICE_LINE            # said with each main question once voice notes can be read (a transcriber is set from here on)
assert out == 'I heard: "The power trips every evening"\n\nQuestion 3 of 3\n\n' + rehearse.IDEA_ASK + V and "first to answer" not in out and "Delivery scooter" not in out
assert whatsapp.get_state("919000000001")[1]["idea_when"] == "before_ideas"

# --- move 3: what you think of these. Yes or no and why, in a fixed form, with no rupees of the share in the question
# every owner is asked for its own idea BEFORE it is shown anyone else's: an answer given after would be shaped by them
out = say("919000000001", "A generator we can all book")
sent = json.dumps(calls[-1][1:], ensure_ascii=False)                       # what the model is told when it picks which ideas to ask about
assert "Cafe Bodega" in sent and "Owner Asha Naik" not in sent and "919000000001" not in sent and '"earn"' not in sent and "horizon" not in sent
assert out.startswith("Thank you. Now here is 1 idea for the fund. It was written by AI from what businesses said they need.\n\nIdea 1 of 1") and "other businesses" not in out
# the line before the ideas is true for any mix of sources, and never says which idea is whose
_mk = lambda *src: [{"source": x} for x in src]      # noqa: E731
assert rehearse._ideas_intro(_mk("human", "twin", "agent")) == ("Thank you. Now here are 3 ideas for the fund. Some came from businesses. "
                                                                 "Some were written by AI from what businesses said they need.")
assert rehearse._ideas_intro(_mk("human", "human")) == "Thank you. Now here are 2 ideas for the fund. They came from businesses."
assert rehearse._ideas_intro(_mk("human")) == "Thank you. Now here is 1 idea for the fund. It came from a business."
assert rehearse._ideas_intro(_mk("twin", "agent")) == "Thank you. Now here are 2 ideas for the fund. They were written by AI from what businesses said they need."
assert rehearse._ideas_intro([{"title": "no source kept"}, {"source": "twin"}]) == "Thank you. Now here are 2 ideas for the fund."
assert "Now here is 1 idea for the fund" in out and "Idea 1 of 1" in out and "*Delivery scooter*" in out and "Cost: ₹60,000.\n\nWould your business use this?" in out
assert "said yes" not in out                       # how many others said yes is not shown with the question: it sways the answer
assert "Would your business use this? Reply YES or NO. If you can, tell me why." in out and "your share" not in out and "delivers orders" not in out
assert "Is that a yes or a no for now?" in say("919000000001", "depends who runs it")
out = say("919000000001", "Yes, if someone local runs it")
share = b["share"]
assert "Here's what I wrote down for Cafe Bodega" in out and "- The power trips every evening" in out and "- About ten" in out and "Earn more" not in out
assert "Your idea:\n- A generator we can all book" in out
assert f"Your share of the fund is {rehearse._rupees(share)}. Here is how your answers would use it:" in out
assert f'- Delivery scooter: yes. This uses about {rehearse._rupees(60000)} of your share.' in out and 'Your reason: "depends who runs it / Yes, if someone local runs it"' in out
assert "This isn't the vote." in out

# --- a correction at the end is taken in the owner's words; the record is kept whole and no vector is written ----
os.environ["PB_TALK_GOAL"] = "3"
out = say("919000000001", "We are five people now, not three")
assert out.startswith("Thanks. I've added that in your words.") and rehearse.DONE in out and out.endswith("1 of 3 businesses have had their conversation. The vote opens at 3.")
assert whatsapp.get_state("919000000001")[0] is None and vecs() == vecs_before and interview.done(con, CAFE) and interview.progress(con, POOL) == (1, 3)
d = interview.dataset(con, POOL)
assert d[0]["record"]["idea"] == "A generator we can all book" and d[0]["record"]["idea_when"] == "before_ideas"
assert len(d) == 1 and d[0]["node"] == CAFE and d[0]["status"] == "confirmed" and d[0]["sliders_before"] == MINE and d[0]["voice_turns"] == 1 and d[0]["quotable"]
rec = d[0]["record"]
assert rec["kind"] == "three_moves" and rec["open"] == ["About ten", "The power trips every evening"] and rec["changes"] == ["We are five people now, not three"]
assert rec["probes"] == [{"proposal": "p16_2", "title": "Delivery scooter", "answer": "yes", "said": "depends who runs it / Yes, if someone local runs it",
                          "share_rupees": 60000, "backers_then": 0, "saw_count": False, "source": "twin", "chosen_because": "delivers orders"}]
assert [t["role"] for t in d[0]["turns"]][:2] == ["ai", "owner"] and d[0]["turns"][-1]["text"] == out and "name" not in d[0]
kinds = [x["purpose"] for x in db.rows(con.execute("SELECT purpose FROM ai_calls WHERE ok=1").fetchall())]
assert kinds.count("rehearse_choose") == 1
assert rec["questions"][0].startswith("You told us you need:") and rec["questions"][1].startswith("What does your business have that sits unused part of the week?")
assert rec["share_answer"] == "The power trips every evening"                               # whatever was said to the sharing question, kept by itself
assert core.twin_answers_of(con, biz["Cafe Bodega"][1]["id"]).get("share:" + CAFE) or db.row(con.execute("SELECT answer FROM twin_answers WHERE kind='share' AND node_id=?", (CAFE,)).fetchone())["answer"] == "The power trips every evening"

# --- a question put to everyone still comes first; the conversation is offered after -----------------------------
tre = whatsapp.recognise("919000000200", None)
intake.ask(con, POOL, "Would you use a shared delivery rider on weekends?", tre["id"])
out = say("919000000003", "QUESTIONS")
assert "shared delivery rider" in out and "pay for every month" not in out
out = say("919000000003", "Yes, Saturdays")
assert "That is all for now" in out and "reply TALK" in out

# --- NO QUOTES: the business still counts, its words are not quoted or passed on ---------------------------------
out = say("919000000001", "No quotes.")
assert "We will not quote anything Cafe Bodega says" in out and "Its answers still count in the results" in out
assert interview.dataset(con, POOL)[0]["quotable"] is False
assert "We may quote Cafe Bodega's words again" in say("919000000001", "QUOTES") and interview.dataset(con, POOL)[0]["quotable"]

# --- the alarm line: any business, straight to whoever checks the Commons ------------------------------------------
whatsapp.AUDITORS[:] = ["919000000300"]
posts.clear()
out = say("919000000002", "FLAG The scooter has been at one shop all week")
assert "Recorded, and sent to 2 people who check Goa Business Commons" in out
sent = {p["To"]: p["Body"] for p in posts if "Flag from" in p.get("Body", "")}
assert set(sent) == {"whatsapp:+919000000300", "whatsapp:+919000000200"} and "Flag from Mapusa Print in Goa Business Commons: The scooter has been at one shop all week" in sent["whatsapp:+919000000300"]
assert "Please tell me what is wrong" in say("919000000002", "flag")
stt.transcriber = lambda audio, mime: "Nobody told us the vendor changed"
out = say("919000000002", media="https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages/MM2/Media/ME2")
assert out.startswith('I heard: "Nobody told us the vendor changed"') and "Recorded" in out and whatsapp.get_state("919000000002")[0] is None
al = db.rows(con.execute("SELECT * FROM alarms ORDER BY created_at, id").fetchall())
assert sorted(a["via"] for a in al) == ["text", "voice"] and all(a["status"] == "open" and a["node_id"] == biz["Mapusa Print"][0] for a in al)
assert "for businesses in the Commons" in say("919000000999", "FLAG something")

# --- the rehearsal, as business 16: the same three moves, nothing saved, nobody messaged --------------------------
assert "TRY is for" in say("919000000003", "TRY TALK")
real = lambda: db.row(con.execute("SELECT COUNT(*) AS c FROM interviews").fetchone())["c"]      # noqa: E731
rows_before = real()
out = say("919000000200", "TRY TALK")                                   # TRY TALK is TRY 16 LAST
assert "Rehearsal as business 4: all 3 others have answered" in out and "describe the business you are playing" in out
out = say("919000000200", "Kokum Press in Aldona, we print menus and labels, three of us, we have a spare room")
assert "Name: Kokum Press" in out and "Needs: not said" in out and "Could share: a spare room" in out and "Reply OK" in out
assert "Needs: a cutter" in say("919000000200", "we need a cutter")
assert say("919000000200", "ok") == 'Question 1 of 3\n\nYou told us you need:\n"a cutter"\n\nHow do you manage without it today?' + V
assert say("919000000200", "Cutting by hand takes all day") == "Question 2 of 3\n\nYou said you could share a spare room. What exactly, and when is it free?" + V
assert say("919000000200", "About ten orders") == "Question 3 of 3\n\n" + rehearse.IDEA_ASK + V
out = say("919000000200", "A shared cutter")
assert "Now here are 2 ideas for the fund. They were written by AI from what businesses said they need." in out and "Idea 1 of 2" in out and "*Shared content creator*" in out and "said yes" not in out
out = say("919000000200", "yes")
assert "Idea 2 of 2" in out and "*Delivery scooter*" in out
out = say("919000000200", "No, we walk our orders over")
s16 = rehearse.board(con, POOL, "last")["share"]
assert "- Shared content creator: yes. This uses about ₹16,667 of your share. With you, 3 businesses said yes. Together that is enough to pay the ₹50,000." in out
assert '- Delivery scooter: no. Your reason: "No, we walk our orders over"' in out and f"{rehearse._rupees(s16 - 16667)} of your share is not used yet." in out
assert "Rehearsal done. Nothing was saved" in say("919000000200", "yes") and whatsapp.get_state("919000000200")[0] is None
assert [p["backers"] for p in rehearse.board(con, POOL, "middle")["proposals"]] == [2, 1] and rehearse.board(con, POOL, "first")["proposals"] == []
say("919000000200", "TRY 16 FIRST"); say("919000000200", "Kokum Press in Aldona"); say("919000000200", "OK")
say("919000000200", "Paper prices")
assert say("919000000200", "Every week") == "Question 3 of 3\n\n" + rehearse.FIRST_ASK + V
out = say("919000000200", "One paper order for everyone")
assert "Your idea:\n- One paper order for everyone" in out and "Your share" not in out
say("919000000200", "yes")
assert real() == rows_before and len(interview.dataset(con, POOL)) == 1

# --- TRY AS a real business: its owner's first message and its own proposals, and still nothing saved ------------
out = say("919000000200", "TRY AS")
assert "Reply TRY AS and one of these names" in out and "- Anjuna Bakes" in out and "- Mapusa Print" in out
assert say("919000000200", "TRY anjuna").startswith("Rehearsal as Anjuna Bakes.")          # the name alone is enough
say("919000000200", "cancel")
out = say("919000000200", "TRY AS mapusa")
assert out.startswith("Rehearsal as Mapusa Print.") and "Hi! I'm the AI assistant for the Goa Business Commons." in out and "Name: Mapusa Print" in out and "Needs: a quieter generator" in out
assert say("919000000200", "ok") == "Question 1 of 3\n\n" + 'You told us you need:\n"a quieter generator"\n\nHow do you manage without it today?' + V
say("919000000200", "Paper prices"); say("919000000200", "Every week"); out = say("919000000200", "A paper order")
assert "Idea 1 of 2" in out                                               # Mapusa Print backs neither, so both the model chose are asked
say("919000000200", "cancel")
assert real() == rows_before and not interview.of_node(con, biz["Mapusa Print"][0])

# --- an owner who was partway through when the question came in for everyone ----------------------------------------
# (a) already being shown ideas, with a state written by the earlier code (no idea_when): the ideas are finished first,
#     then the question is asked, and the record says it came after
say("919000000002", "TALK"); say("919000000002", "ok"); say("919000000002", "Paper prices"); say("919000000002", "Every week")
out = say("919000000002", "A shared cutter")
assert "Idea 1 of" in out
st, dd = whatsapp.get_state("919000000002")
old = {k: v for k, v in dd.items() if k not in ("idea", "idea_when", "answers")}                    # as the code before this change would have left it
whatsapp.set_state("919000000002", "p16", old)
out = ""
for _ in range(len(old["probes"])):
    out = say("919000000002", "yes")
assert out == "One more question.\n\n" + rehearse.IDEA_ASK and whatsapp.get_state("919000000002")[1]["idea_when"] == "after_ideas"
out = say("919000000002", "One paper order for everyone")
assert "Here's what I wrote down for Mapusa Print" in out and "Your idea:\n- One paper order for everyone" in out
say("919000000002", "yes")
rec = next(x for x in interview.dataset(con, POOL) if x["node"] == biz["Mapusa Print"][0])["record"]
assert rec["idea"] == "One paper order for everyone" and rec["idea_when"] == "after_ideas"
# (b) still on the second question, with a state from the earlier code: asked before any idea is shown
say("919000000003", "TALK"); say("919000000003", "ok"); say("919000000003", "Flour prices")
st, dd = whatsapp.get_state("919000000003")
assert dd["step"] == "open2" and "idea_when" not in dd
out = say("919000000003", "Every month")
assert out == "Question 3 of 3\n\n" + rehearse.IDEA_ASK + V and whatsapp.get_state("919000000003")[1]["idea_when"] == "before_ideas"
# (c) already at the recap with a state from the earlier code: not asked, and the record says nothing about when
out = say("919000000003", "A shared oven")
while "Did I get that right? Reply YES" not in out:
    out = say("919000000003", "yes")
st, dd = whatsapp.get_state("919000000003")
whatsapp.set_state("919000000003", "p16", {k: v for k, v in dd.items() if k not in ("idea", "idea_when", "answers")})
assert rehearse.DONE in say("919000000003", "yes")
rec = next(x for x in interview.dataset(con, POOL) if x["node"] == biz["Anjuna Bakes"][0])["record"]
assert rec["idea"] is None and rec["idea_when"] is None

# --- how sign-up answers read when shown back: long or joined ones are clipped at a word, missing ones get a plain question
_long = "equipment; marketing; " + "a bigger oven and a second fridge and a dough mixer and a delivery scooter and help with GST and a new signboard, " * 3
_q = rehearse.need_question({"need": _long})
assert _q.startswith('You told us you need:\n"equipment; marketing; a bigger oven') and _q.endswith('…"\n\nHow do you manage without it today?') and len(_q) < 260 and "  " not in _q
assert rehearse.need_question({"need": "AC\n\nand   a fan"}) == 'You told us you need:\n"AC and a fan"\n\nHow do you manage without it today?'
assert rehearse.need_question({"need": None}) == rehearse.NEED_BLANK == "What would help your business most right now?"
assert rehearse.share_question({"offer": "equipment"}) == "You said you could share equipment. What exactly, and when is it free?"
assert rehearse.share_question({"offer": "space; staff time"}) == "You said you could share space and staff time. What exactly, and when is it free?"
assert rehearse.share_question({"offer": "equipment; space; a skill or training; contacts"}) == "You said you could share equipment, space, a skill or training and contacts. What exactly, and when is it free?"
assert rehearse.share_question({"offer": "equipment, space, staff time"}) == "You said you could share equipment, space and staff time. What exactly, and when is it free?"   # as the form stores it
assert rehearse.share_question({"offer": " ; "}) == rehearse.SHARE_BLANK
assert rehearse.share_question({}) == rehearse.SHARE_BLANK
assert rehearse.need_question({"need": "एक बड़ा ओवन"}) == 'You told us you need:\n"एक बड़ा ओवन"\n\nHow do you manage without it today?'     # their words, in their language
# a conversation begun with the earlier first question keeps saying so in its record
assert rehearse.record({"profile": {}, "open": ["labour", "every day"], "q2": "How often?", "probes": []})["questions"] == [rehearse.OPEN_1, "How often?"]
assert rehearse.record({"profile": {}, "open": ["labour", "every day"], "q2": "How often?", "probes": []})["share_answer"] is None

# --- an idea is described to an owner by what it is, never by the lines a draft carries about where it came from ---------
_draft = ("Suggested from what Mandrem Tailors said it needs, as something businesses could share. Nobody owns it yet: lead it if you'll "
          "organise it, back it if your business wants it too.\n- Mandrem Tailors: a scooter for deliveries")
assert rehearse.describe_for_owner(_draft) == ""                                           # nothing usable: title and cost only
assert rehearse.describe_for_owner("The fund buys one scooter for deliveries. Shops book it by the hour.\n\n" + _draft) == "The fund buys one scooter for deliveries."
assert rehearse.describe_for_owner("Suggested from 3 needs across 2 businesses. Nobody owns it yet: lead it.\n- A: x\n- B: y\nOne bulk order of boxes.") == "One bulk order of boxes."
_q = rehearse._probe_text({"i": 0, "probes": [{"title": "Shared: scooter, delivery", "text": _draft, "cost": 10000, "backers": 0}]}, {})
assert _q == "Idea 1 of 1\n\n*Shared: scooter, delivery*\n\nCost: ₹10,000.\n\nWould your business use this? Reply YES or NO. If you can, tell me why."
assert "Mandrem" not in _q and "Suggested" not in _q and "Nobody owns" not in _q

# --- CANCEL partway through a real conversation says what is true: the answers so far are kept ------------------------
say("919000000001", "TALK")
_turns = db.row(con.execute("SELECT COUNT(*) AS c FROM interview_turns").fetchone())["c"]
out = say("919000000001", "CANCEL")
assert out == "Okay, I've stopped. Your answers so far are saved. To carry on, reply TALK. If you want them deleted, reply FLAG and tell us."
assert db.row(con.execute("SELECT COUNT(*) AS c FROM interview_turns").fetchone())["c"] == _turns and whatsapp.get_state("919000000001")[0] is None
say("919000000200", "TRY 16")                                                              # a rehearsal keeps nothing, and says so
assert say("919000000200", "CANCEL") == "Okay, I stopped. Nothing was saved. To start again, reply TALK."

# --- what each owner saw is recorded: an idea put to it by the earlier code, count and all, is marked as seen -----------
assert rehearse.record({"profile": {}, "open": [], "probes": [{"id": "p", "title": "t", "answer": "yes", "ask": 1, "backers": 4}]})["probes"][0]["saw_count"] is True
assert rehearse.record({"profile": {}, "open": [], "probes": [{"id": "p", "title": "t", "answer": "yes", "ask": 1, "backers": 4, "saw_count": False}]})["probes"][0]["saw_count"] is False

# --- the AI follow-up: the three questions are fixed, what comes back is not ------------------------------------------
a4 = core.apply(con, POOL, business="Siolim Soaps", applicant="Owner Person", role="owner", phone="919000000004", about="handmade soap", need="a label printer", share="equipment, space")
biz["Siolim Soaps"] = (a4["node_id"], core.sign_in_by_phone(con, "919000000004"))
S4 = "919000000004"
say(S4, "TALK"); FOLLOW_SEEN.clear(); LEARNED_SEEN.clear()
assert say(S4, "ok") == 'Question 1 of 3\n\nYou told us you need:\n"a label printer"\n\nHow do you manage without it today?' + V
# a one-word answer: one thing missing, so one follow-up; then a second; never a third
FOLLOW[:] = [{"ask": "How often do you need labels?", "reply": None, "belongs_to": "need", "cost": 2, "want": "how often", "changes": "whether one shared printer is enough"},
             {"ask": "What have you tried so far?", "reply": None, "belongs_to": "need", "cost": 3},
             {"ask": None, "reply": None, "belongs_to": "need"}]
assert say(S4, "handwriting") == "How often do you need labels?"
assert FOLLOW_SEEN[-1]["stage"] == "need" and FOLLOW_SEEN[-1]["owner_latest_message"] == "handwriting" and "Owner Person" not in json.dumps(FOLLOW_SEEN[-1]) and S4 not in json.dumps(FOLLOW_SEEN[-1])
assert say(S4, "every week, maybe two hundred labels") == "What have you tried so far?"
assert say(S4, "we borrowed one from a cafe once but it is far") == "Question 2 of 3\n\nYou said you could share equipment and space. What exactly, and when is it free?" + V
# the owner asks a question back: one line from the facts, then what was missing; the model is given the facts and nothing else to answer from
FOLLOW[:] = [{"ask": "When is the drying rack free?", "reply": "This chat isn't the vote. The vote comes later.", "belongs_to": "share", "cost": 2}]
assert say(S4, "a drying rack. is this the vote?") == "This chat isn't the vote. The vote comes later.\n\nWhen is the drying rack free?"
assert any("isn't the vote" in x for x in FOLLOW_SEEN[-1]["facts"]) and any("₹5,00,000" in x for x in FOLLOW_SEEN[-1]["facts"])
# the facts cover what owners ask first; each names where it comes from; a thing not decided is said to be not decided; none breaks the plain-words rule
fx = " ".join(FOLLOW_SEEN[-1]["facts"])
assert FOLLOW_SEEN[-1]["facts"][1] == "This is a grant. It is not a loan. Nobody has to pay it back." and FOLLOW_SEEN[-1]["facts"][2] == "You do not have to pay anything to take part." and "doesn't give money" in FOLLOW_SEEN[-1]["facts"][3]
for must in ("doesn't give money to a business", "isn't a bank", "Each business has one vote", "never decides anything", "The date of the vote isn't decided yet.",
             "remove the names of people and businesses", "The Cybernetic Society runs", "I'm not a person", "reply CANCEL", "reply STOP", "reply FLAG", "don't keep the recording"):
    assert must in fx, must
assert all(src.strip() and len(f) < 170 for f, src in rehearse.FACTS) and not any(w in fx for w in ("node", "pool", "ballot", "twin", "proposal"))
assert "That's not decided yet." in rehearse.FOLLOW_SYSTEM and "I don't know that one. Reply FLAG and a person will answer." in rehearse.FOLLOW_SYSTEM
# the model decides when it has enough: nothing more to ask, so the next fixed question comes
assert say(S4, "evenings") == "Question 3 of 3\n\n" + rehearse.IDEA_ASK + V
assert FOLLOW_SEEN[-1]["points_left"] == rehearse.BUDGET - 2 - 3 - 2 and FOLLOW_SEEN[-1]["follow_ups_left_at_this_stage"] == 2
# the rest of an earlier answer arrives as its own message after the next question has gone out: it is filed where it
# belongs and the question is asked again, once
FOLLOW[:] = [{"ask": None, "reply": None, "belongs_to": "share"}, {"ask": None, "reply": None, "belongs_to": "share"}]
assert say(S4, "also we have a spare table on Sundays") == "Thanks, I've added that.\n\n" + rehearse.IDEA_ASK
# at the idea question: at most one follow-up, and a link or an empty answer from the model is never passed on
FOLLOW[:] = [{"ask": "What would the shared thing be?", "reply": None, "belongs_to": "idea"}, {"ask": "And one more?", "reply": None, "belongs_to": "idea"}]
assert say(S4, "something for packaging") == "What would the shared thing be?"
out = say(S4, "one machine that seals pouches, for all the food makers")
assert "And one more?" not in out and ("ideas for the fund" in out or "idea for the fund" in out)
while "Did I get that right? Reply YES" not in out:
    out = say(S4, "yes")
# the recap shows every point, under the question it was about
assert "About what you need, you said:\n- handwriting\n- every week, maybe two hundred labels\n- we borrowed one from a cafe once but it is far" in out
assert "About what you could share, you said:\n- a drying rack. is this the vote?\n- evenings\n- also we have a spare table on Sundays" in out
assert "Your idea:\n- something for packaging\n- one machine that seals pouches, for all the food makers" in out
say(S4, "yes")
rec = next(x for x in interview.dataset(con, POOL) if x["node"] == a4["node_id"])["record"]
assert [(x["q"], x["kind"]) for x in rec["answers"]] == [("need", "main"), ("need", "follow_up"), ("need", "follow_up"), ("share", "main"), ("share", "follow_up"),
                                                          ("share", "late"), ("idea", "main"), ("idea", "follow_up")]
assert rec["answers"][1]["asked"] == "How often do you need labels?" and rec["open"] == ["handwriting", "a drying rack. is this the vote?"] and rec["idea"] == "something for packaging"
assert rec["share_answer"] == "a drying rack. is this the vote? / evenings / also we have a spare table on Sundays"
assert db.row(con.execute("SELECT answer FROM twin_answers WHERE kind='share' AND node_id=?", (a4["node_id"],)).fetchone())["answer"] == rec["share_answer"]
# each follow-up is kept with what it cost, why it was asked, and how the owner took it; the owner never sees points
fu = rec["answers"][1]
assert fu["cost"] == 2 and fu["want"] == "how often" and fu["changes"] == "whether one shared printer is enough" and fu["reply_words"] == 6 and fu["skipped"] is False and fu["reply_seconds"] >= 0
assert rec["answers"][2]["cost"] == 3 and rec["follow_up_points"] == 2 + 3 + 2 + 2 and "cost" not in rec["answers"][0]      # a cost the model left out counts as 2
assert "point" not in json.dumps([t["text"] for t in interview.turns(con, interview.of_node(con, a4["node_id"])["id"]) if t["role"] != "owner"]).lower()
# what was learned is written once, before any idea from another business is shown, as lists that point at the owner's own answers
assert len(LEARNED_SEEN) == 1 and [x["about"] for x in LEARNED_SEEN[0]["answers"]][:4] == ["need", "need", "need", "share"] and "Owner Person" not in json.dumps(LEARNED_SEEN[0])
assert rec["learned"]["haves"] == [{"what": "a drying rack", "when_free": "evenings", "from": [4, 5]}] and rec["learned"]["open_questions"] == ["How big is the drying rack?"]
assert "extra" not in rec["learned"] and set(rec["learned"]) == {"haves", "wants", "pays_outsiders_for", "chores", "customers", "tried", "own_idea", "open_questions", "by"}
assert rec["learned"]["by"] is None and fu["asked_by"] is None          # the scripted model does not say which model it is: not guessed
# the budget is counted here, not left to the model: a question that costs more than what is left is not asked
d9 = {"step": "open1", "pos": "last", "pool": POOL, "node": a4["node_id"], "profile": {"need": "a fan", "offer": None}, "open": [], "probes": [], "q1": "q", "fu_pts": rehearse.BUDGET - 1}
FOLLOW[:] = [{"ask": "What does it cost you each month?", "reply": None, "belongs_to": "need", "cost": 3}]
d1, said = rehearse._step(con, "x", dict(d9), "we use the neighbour's fan")
assert said.startswith("Question 2 of 3") and d1["fu_pts"] == rehearse.BUDGET - 1 and FOLLOW_SEEN[-1]["points_left"] == 1
FOLLOW[:] = [{"ask": "Is it every day?", "reply": None, "belongs_to": "need", "cost": 1}]
d1, said = rehearse._step(con, "x", dict(d9), "we use the neighbour's fan")
assert said == "Is it every day?" and d1["fu_pts"] == rehearse.BUDGET and d1["fu_meta"]["cost"] == 1
FOLLOW[:] = [{"ask": "A cost out of range?", "reply": None, "belongs_to": "need", "cost": 40}]
d1, said = rehearse._step(con, "x", dict(d9, fu_pts=0), "we use the neighbour's fan")
assert said == "A cost out of range?" and d1["fu_pts"] == 4
# --- the promise at the start, and that it holds: nothing said in the conversation reaches another business or the public ----
assert "You can answer in Konkani, Hindi, Marathi, English or most other Indian languages." in whatsapp.talk_intro() and "in any language" not in whatsapp.talk_intro()
assert whatsapp.talk_intro().endswith(rehearse.PROMISE) and rehearse.PROMISE == "I may tell other businesses what you need or can share, without your name."
assert any("without your name" in f for f, _ in rehearse.FACTS)
# nothing an owner can be sent promises that something will be kept private: a model reads the answers, and that cannot be promised
assert rehearse.KEPT == "Okay, I've noted that." and not any(re.search(r"(keep|kept|stay)\w* (that |it |this )?(private|secret)|will not tell", x.lower()) for x in [rehearse.PROMISE, rehearse.KEPT, whatsapp.talk_intro()] + [f for f, _ in rehearse.FACTS])
# an owner asks for something to be kept private: it is marked on the answer, said back, left out of what is kept for finding swaps,
# and carried onto what was learned from it. By the model's reading, and by plain words when the model is down.
dp = {"step": "open2", "pos": "last", "pool": POOL, "node": a4["node_id"], "profile": {"need": "a fan", "offer": "space"}, "open": ["by hand"], "probes": [], "q1": "q", "q2": "What exactly, and when is it free?",
      "answers": [{"q": "need", "kind": "main", "asked": "q", "said": "by hand"}]}
FOLLOW[:] = [{"ask": None, "reply": None, "belongs_to": "share", "private": "this"}]
d1, said = rehearse._step(con, "x", json.loads(json.dumps(dp)), "the back room is empty because we owe rent. keep that private")
assert said.startswith(rehearse.KEPT + "\n\nQuestion 3 of 3") and d1["answers"][-1]["private"] is True and "private" not in d1["answers"][0]
assert rehearse.record(dict(d1, probes=[]))["share_answer"] is None and "private)" not in rehearse._recap(dict(d1, probes=[]), rehearse.board(con, POOL, "last", a4["node_id"]))
FOLLOW[:] = [{"ask": None, "reply": None, "belongs_to": "other", "private": "earlier"}]
d2, said = rehearse._step(con, "x", json.loads(json.dumps(dp)), "please do not tell anyone that")
assert said == rehearse.KEPT + "\n\nWhat exactly, and when is it free?" and d2["answers"][0]["private"] is True and len(d2["answers"]) == 1 and d2["step"] == "open2"
FOLLOW[:] = [{"ask": None, "reply": None, "belongs_to": "share", "private": "all"}]
d3, said = rehearse._step(con, "x", json.loads(json.dumps(dp)), "a table. keep everything I say private")
assert d3["private_all"] and all(a["private"] for a in d3["answers"]) and rehearse.record(dict(d3, probes=[]))["private_all"] is True
FOLLOW.clear(); FAIL["on"] = True                                          # the model is down: plain words still work
d4, said = rehearse._step(con, "x", json.loads(json.dumps(dp)), "keep that private")
d5, _ = rehearse._step(con, "x", json.loads(json.dumps(dp)), "we have a spare van on Sundays but do not share that with anyone please, it is my brother's")
d6, _ = rehearse._step(con, "x", json.loads(json.dumps(dp)), "a private room upstairs, free on Mondays")
FAIL["on"] = False
assert said.startswith(rehearse.KEPT) and d4["answers"][0]["private"] is True and d5["answers"][-1]["private"] is True and "private" not in d6["answers"][-1]
d1["step"], d1["learned"] = "idea", None      # what was learned from a private answer carries the mark
LEARNED_SEEN.clear()
got = rehearse._learned(con, "x", dict(d1, answers=d1["answers"] + [{"q": "share", "kind": "main", "asked": "q", "said": "x"}, {"q": "share", "kind": "main", "asked": "q", "said": "y"},
                                                                       {"q": "share", "kind": "main", "asked": "q", "said": "z", "private": True}]))
assert got["haves"][0]["from"] == [4, 5] and got["haves"][0]["private"] is True
got = rehearse._learned(con, "x", dict(d1, answers=[{"q": "need", "kind": "main", "asked": "q", "said": "n"}] * 5))
assert "private" not in got["haves"][0]
from publicbank import auth  # noqa: E402
other = {"Authorization": "Bearer " + auth.mint(biz["Cafe Bodega"][1]["id"])}                   # another business's owner, signed in
seen = ""
for url, h in (("/", {}), (f"/b/{POOL}", {}), (f"/commons/{POOL}/summary.json", {}), (f"/commons/{POOL}/map.json", {}), (f"/commons/{POOL}/map.svg", {}),
               (f"/commons/{POOL}/voices.json", {}), ("/me/home.json", other), ("/me/voices.json", other)):
    r = client.get(url, headers=h)
    assert r.status_code in (200, 403), (url, r.status_code)
    seen += r.text
assert "Siolim Soaps" in seen and "Cafe Bodega" in seen                                   # the pages were really read: names of businesses are public
for words in ("handwriting", "two hundred labels", "borrowed one from a cafe", "drying rack", "spare table", "seals pouches", "something for packaging"):
    assert words not in seen, words                                                       # what Siolim Soaps said in its conversation is on none of them
assert rehearse._line("see https://x.example") == "" and rehearse._line("null") == "" and rehearse._line("  When   is it free? ") == "When is it free?"
d0 = {"step": "open1", "pos": "last", "pool": POOL, "node": a4["node_id"], "profile": {"need": "a fan", "offer": None}, "open": [], "probes": [], "q1": "q"}
FOLLOW[:] = [{"ask": "Should never be asked?", "reply": None, "belongs_to": "need"}]
d1, said = rehearse._step(con, "x", dict(d0), "skip")
assert said.startswith("Question 2 of 3") and FOLLOW and d1["answers"][0]["said"] == "skip"
FOLLOW.clear(); FAIL["on"] = True
d1, said = rehearse._step(con, "x", dict(d0, open=[]), "we use the neighbour's fan")
FAIL["on"] = False
assert said.startswith("Question 2 of 3") and d1["open"] == ["we use the neighbour's fan"]

# a long answer (a voice note of several minutes) is kept whole; the recap shows its start
long_said = " ".join(f"word{n}" for n in range(1200))                    # about 9,000 characters
dl = {"step": "open1", "pos": "last", "pool": POOL, "node": a4["node_id"], "profile": {"need": "a fan", "offer": None}, "open": [], "probes": [], "q1": "q"}
FOLLOW.clear()
dl, _ = rehearse._step(con, "x", dl, long_said)
assert dl["answers"][-1]["said"] == long_said and len(long_said) > 8000
rc = rehearse._recap(dict(dl, probes=[]), rehearse.board(con, POOL, "last", a4["node_id"]))
assert "word0 word1" in rc and "word1199" not in rc and "…" in rc

# --- ideas are not shown (the live setting): the conversation ends after the owner's own idea and the recap -------------
assert os.environ.get("PB_TALK_IDEAS", "") != "1"
rehearse.SHOW_IDEAS = False
a5 = core.apply(con, POOL, business="Anjuna Threads", applicant="Owner Five", role="owner", phone="919000000005", about="tailoring", need="a second machine", share="space")
biz["Anjuna Threads"] = (a5["node_id"], core.sign_in_by_phone(con, "919000000005"))
S5 = "919000000005"
FOLLOW.clear(); n_choose = len([c for c in calls if c[1].startswith("You help a fund")])
out = say(S5, "TALK")
assert "I've got 3 short questions for you. You can type" in out and "show you a few ideas" not in out and out.count(rehearse.PROMISE) == 1
say(S5, "ok"); say(S5, "we send work to Panjim"); say(S5, "the back room, mornings")
out = say(S5, "one cutting table for all the tailors")
assert out.startswith("Here's what I wrote down for Anjuna Threads") and "Idea 1 of" not in out and "ideas for the fund" not in out and "Delivery scooter" not in out
assert "Your idea:\n- one cutting table for all the tailors" in out and "Your share of the fund" not in out and "Did I get that right? Reply YES" in out
assert len([c for c in calls if c[1].startswith("You help a fund")]) == n_choose          # the model is not asked to pick ideas either
out = say(S5, "yes")
told = [str(p.get("Body") or p.get("ContentVariables")) for p in posts if p["To"] == "whatsapp:+919000000200"]      # the treasurer hears of it, with the count and no words of the owner's
assert "Anjuna Threads finished the chat." in told[-1] and " done." in told[-1] and "cutting table" not in told[-1] and any("Anjuna Threads started the chat." in x for x in told)
assert out.startswith("Thanks! I've saved your answers.") and "written by AI" not in out          # the closing message is unchanged
fl = [f for f, _ in rehearse.FACTS]                                                                # how the vote works is a fact the assistant may answer from
assert any("equal say. Its yes votes steer about ₹33,000" in f for f in fl) and any("say yes to every idea your business would use" in f for f in fl)
assert any("not money for the business, and no business is owed it" in f for f in fl) and any("half were written by AI. We say which is which after the vote." in f for f in fl)
assert not any("your share" in f.lower() or "share of the fund" in f.lower() for f in fl)      # nothing that reads as money belonging to a business
rec5 = next(x for x in interview.dataset(con, POOL) if x["node"] == a5["node_id"])["record"]
assert rec5["probes"] == [] and rec5["ideas_shown"] is False and rec5["idea"] == "one cutting table for all the tailors" and rec5["idea_when"] == "before_ideas" and rec["ideas_shown"] is True
rehearse.SHOW_IDEAS = True

# --- an owner who passes on the idea question is asked once more, in other words; a second pass is taken ---------------
di = {"step": "idea", "pos": "last", "pool": POOL, "node": a4["node_id"], "profile": {"need": "a fan", "offer": None}, "open": ["a", "b"], "probes": [], "q1": "q", "q2": "q2",
      "idea_when": "before_ideas", "answers": [{"q": "need", "kind": "main", "asked": "q", "said": "a"}, {"q": "share", "kind": "main", "asked": "q2", "said": "b"}]}
FOLLOW.clear(); rehearse.SHOW_IDEAS = False
d1, said = rehearse._step(con, "x", json.loads(json.dumps(di)), "nothing")
assert said == rehearse.IDEA_AGAIN and d1["step"] == "idea" and d1["answers"][-1]["skipped"] is True and not d1.get("idea")
d2, said = rehearse._step(con, "x", json.loads(json.dumps(d1)), "a shared van for deliveries")
assert d2["idea"] == "a shared van for deliveries" and d2["answers"][-1]["asked"] == rehearse.IDEA_AGAIN and d2["step"] == "recap" and "Your idea:" in said
d3, said = rehearse._step(con, "x", json.loads(json.dumps(d1)), "no")                      # a second pass: not asked a third time
assert d3["idea"] is None and d3["step"] == "recap" and rehearse.IDEA_AGAIN not in said
d4, said = rehearse._step(con, "x", json.loads(json.dumps(di)), "one cold room for the lane")   # an owner who answers is not asked again
assert d4["idea"] == "one cold room for the lane" and rehearse.IDEA_AGAIN not in said
rehearse.SHOW_IDEAS = True

# --- which model answered: the one asked for is not always the one that wrote the reply, and the log keeps both -------
class _R:      # a provider response, as much of it as is read
    def __init__(self, model, iterations=None): self.model, self.usage = model, type("U", (), {"iterations": iterations})()
assert aicost.served(_R("claude-sonnet-5-5")) == ("claude-sonnet-5-5", 0)
assert aicost.served(_R("claude-sonnet-5", [{"type": "message"}, {"type": "fallback_message"}])) == ("claude-sonnet-5", 1)
assert aicost.served(_R("claude-sonnet-5", [type("E", (), {"type": "fallback_message"})()])) == ("claude-sonnet-5", 1)      # sticky turns carry only this
assert aicost.served(object()) == (None, None) and aicost.served(_R("")) == (None, None)
assert db.row(con.execute("SELECT COUNT(*) AS c FROM ai_calls WHERE served_model IS NOT NULL OR fallback IS NOT NULL").fetchone())["c"] == 0   # the scripted model says nothing: not recorded, not guessed
def _answered_by_fallback(model_name, system, messages, max_tokens):
    interview.last_served = aicost.served(_R("claude-sonnet-5", [{"type": "fallback_message"}]))
    return json.dumps({"say": "How often?"})
def _follow_by_fallback(model_name, system, messages, max_tokens):
    interview.last_served = aicost.served(_R("claude-opus-5-6", [{"type": "fallback_message"}]))
    return json.dumps({"ask": "Is it every day?", "reply": None, "belongs_to": "need", "cost": 1})
_keep, interview.model = interview.model, _follow_by_fallback      # a follow-up written by a fallback model is marked so in the owner's record
d1, said = rehearse._step(con, "x", dict(d0), "we use the neighbour's fan")
d1, _ = rehearse._step(con, "x", d1, "yes")
assert said == "Is it every day?" and d1["answers"][-1]["asked_by"] == {"model": "claude-opus-5-6", "fallback": 1}
interview.model = _keep
_keep, interview.model = interview.model, _answered_by_fallback
interview._ask(con, "rehearse_follow", "m_served", "claude-sonnet-5-5", "You are talking with the owner", [{"role": "user", "content": "x"}], 50)
interview.model = _keep
_row = db.row(con.execute("SELECT model, served_model, fallback, ok FROM ai_calls WHERE ref='m_served'").fetchone())
assert (_row["model"], _row["served_model"], int(_row["fallback"]), int(_row["ok"])) == ("claude-sonnet-5-5", "claude-sonnet-5", 1, 1), dict(_row)
interview._ask(con, "rehearse_follow", "m_served2", "claude-sonnet-5-5", "You are talking with the owner", [{"role": "user", "content": "x"}], 50)
_row = db.row(con.execute("SELECT served_model, fallback FROM ai_calls WHERE ref='m_served2'").fetchone())
assert _row["served_model"] is None and _row["fallback"] is None      # nothing carried over from the call before

# --- what it costs: every call counted, COSTS for whoever runs the pool, and nothing called past the budget ---------
assert aicost.price("claude-opus-5-5") == (4.0, 20.0) and aicost.price("claude-fable-5-2") == (8.0, 40.0) and aicost.price("some-new-model") == (8.0, 40.0)
assert interview._turn_model() == "claude-opus-5-6" and aicost.price(interview._turn_model()) == (4.0, 20.0) and interview.ROOM >= 2000      # it thinks before it answers, and that must not eat the answer
r0 = db.row(con.execute("SELECT COUNT(*) AS c, SUM(micros) AS m, SUM(estimated) AS e, MIN(tokens_in) AS i FROM ai_calls").fetchone())
assert r0["c"] > 8 and r0["m"] > 0 and r0["e"] == r0["c"] and r0["i"] > 0             # the scripted model reports no tokens, so all are estimated
aicost.record(con, "ask", "m_x", "claude-opus-5-5", "{}", "ok", 5, True, (1_000_000, 100_000))
assert abs(aicost.spent(con) - (float(r0["m"]) / 1e6 + 6.0)) < 1e-6                              # 1M in at $4 + 0.1M out at $20
out = say("919000000200", "COSTS")
assert out.startswith("AI cost this month: $") and "of a $25 budget" in out and "- ask: 1 calls, $6.00" in out and "rehearse_follow" in out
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
assert any("The AI budget for" in x and "is spent" in x for x in told)
posts.clear(); say("919000000002", "cancel")
assert not [p for p in posts if p["To"] == "whatsapp:+919000000200"]                     # told once, not on every message
aicost.BUDGET_USD = 25.0

# --- an answer the model wraps in other words, or gets slightly wrong, is still read -------------------------------
assert interview._parse('Sure:\n```json\n{"say": "x"}\n```') == {"say": "x"} and interview._parse('{"confidence": high}') == {"confidence": "high"}

# --- the working views: what businesses said and did, in full, with nobody's name, number or address ------------------
FORBIDDEN = {"member_id", "applicant", "phone", "wa_phone", "address", "pin", "token", "display", "upi_id", "payee_upi", "payee_name", "created_by", "lead_id", "asked_by"}
for v in db.VIEWS:
    cols = set(db.rows(con.execute(f"SELECT * FROM {v} LIMIT 1").fetchall())[0].keys()) if con.execute(f"SELECT COUNT(*) AS c FROM {v}").fetchone()["c"] else set()
    assert not (cols & FORBIDDEN), (v, cols & FORBIDDEN)
w = db.work_export(con, POOL)
assert set(w) == set(db.VIEWS) and {x["name"] for x in w["work_businesses"]} == set(biz)
real_turns = db.row(con.execute("SELECT COUNT(*) AS c FROM interview_turns t JOIN interviews i ON i.id=t.interview_id WHERE i.rehearsal=0").fetchone())["c"]
assert len(w["work_turns"]) == real_turns > 0 and any("The power trips every evening" in t["text"] for t in w["work_turns"])            # the transcript, whole
assert not any("Kokum Press" in json.dumps(r) for r in w["work_turns"] + w["work_readings"])                          # rehearsals stay out
blob = json.dumps(w)
assert "919000000001" not in blob and "9000000001" not in blob and all(r["business"] in {x["business"] for x in w["work_businesses"]} for r in w["work_values"])
assert db.work_export(con, "no-such-pool") == {v: [] for v in db.VIEWS}

print("TALK OK · profile from the form shown back with no model call · picked up where it stopped · a model failure loses nothing · the model is told the business, never the "
      "person, the number or the sliders · yes or no and why, rupees only in the receipt · a correction kept in the owner's words · the record whole, no vector written · "
      "progress in counts · NO QUOTES · FLAG · rehearsal as business 16 saves nothing · cost counted, COSTS, budget stops the model · working views carry no identifiers")
