"""The Commons' questions over WhatsApp through Twilio: the webhook's signature, numbered choices in place of buttons,
the first interview answered by text and by voice note, REDO and SKIP, a question to everyone and a pressure test of a
proposal, and who sees which answers: verified businesses by business name, the public with no names and no words
until three have answered."""
import json
import os
import sys
import tempfile

os.environ["PB_DB"] = os.path.join(tempfile.mkdtemp(), "i.sqlite")
os.environ["PB_SECRET"] = "test"
os.environ["PB_TWIN_INLINE"] = "1"
os.environ["PB_TWIN_WARM"] = "0"
os.environ["PB_BASE_URL"] = "https://commons.example"
os.environ["PB_WA_PROVIDER"] = "twilio"
os.environ["PB_WA_NUMBER"] = "+91 12345 67890"
os.environ["PB_WA_TEMPLATE"] = "pb_notify"
os.environ["PB_WA_POOL"] = "goa-biz"
os.environ["PB_WA_TREASURERS"] = "+91 90000 00200"
os.environ["PB_TW_ACCOUNT_SID"] = "ACtest"
os.environ["PB_TW_API_KEY_SID"] = "SKtest"
os.environ["PB_TW_API_KEY_SECRET"] = "key-secret"
os.environ["PB_TW_WEBHOOK_SECRET"] = "hook-secret"
os.environ["PB_TW_FROM"] = "+91 12345 67890"
os.environ["PB_WA_QUESTION_TEMPLATE"] = "pb_question"
os.environ["PB_TW_CONTENT"] = json.dumps({"pb_notify": "HXnotify", "pb_question": "HXquestion"})
for k in ("TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "PB_WA_TOKEN", "PB_STT_URL", "PB_TW_AUTH_TOKEN"):   # the account's auth token is never on the service
    os.environ.pop(k, None)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from publicbank import app_api, auth, core, db, intake, main, stt, wa_twilio, web, whatsapp  # noqa: E402,F401
from starlette.testclient import TestClient  # noqa: E402

con = whatsapp.con
assert isinstance(whatsapp.sender, wa_twilio.TwilioSender) and whatsapp.TOKEN and wa_twilio.api_auth() == ("SKtest", "key-secret")

# --- every outbound call to Twilio is recorded instead of sent -----------------------------------------------
posts: list[dict] = []          # the form of each Messages.json call
fetched: list[tuple] = []       # (method, url) of each media call


class FakeResp:
    def __init__(self, status=200, body=None, content=b"", headers=None):
        self.status_code, self._body, self.content, self.headers = status, body or {}, content, headers or {}
    def raise_for_status(self): assert self.status_code < 400
    def json(self): return self._body


class FakeHttp:
    def post(self, url, auth=None, data=None, **kw):
        assert url.endswith("/Accounts/ACtest/Messages.json") and auth == ("SKtest", "key-secret")
        posts.append(dict(data)); return FakeResp(body={"sid": "SM1"})
    def get(self, url, auth=None, **kw):
        if auth is not None:       # the send-only key may not read Messages: the first, authenticated try is refused
            assert auth == ("SKtest", "key-secret"); return FakeResp(403)
        fetched.append(("GET", url)); return FakeResp(content=b"OggS-voice", headers={"content-type": "audio/ogg"})
    def delete(self, url, auth=None, **kw):
        fetched.append(("DELETE", url)); return FakeResp(204)


whatsapp.sender.client = FakeHttp()
heard: list[tuple] = []
stt.transcriber = lambda audio, mime: (heard.append((audio, mime)) or "We all pay for garbage pickup, and it is the worst one")
client = TestClient(main.app)
URL = "https://commons.example/wa/twilio"
N = 0


def hook(phone, body="", name="Asha", media=None, sign=True, sid=None):
    global N
    N += 1
    form = {"From": f"whatsapp:+{phone}", "To": "whatsapp:+911234567890", "WaId": phone, "ProfileName": name, "Body": body,
            "MessageSid": sid or f"SM{N:04d}", "NumMedia": "1" if media else "0"}
    if media:
        form |= {"MediaUrl0": media, "MediaContentType0": "audio/ogg"}
    return client.post("/wa/twilio", data=form, auth=("twilio", "hook-secret" if sign else "wrong"))


def said(phone):
    return [p["Body"] for p in posts if p["To"] == f"whatsapp:+{phone}" and "Body" in p]


def say(phone, body="", **kw):
    r = hook(phone, body, **kw); assert r.status_code == 200 and r.text == "<Response/>", (r.status_code, r.text)
    return said(phone)[-1]


# --- a pool, a treasurer on WhatsApp, three verified businesses and one that is not ---------------------------
POOL = "goa-biz"
core.create_node(con, POOL, "Goa Business Commons", kind="pool", pool_vote="nodes", cosign_min=2, pool_ratify="majority")
TRE = "919000000100"
tre = core.upsert_member(con, verified_by="whatsapp", wa_phone=TRE, display="Treasurer")
core.join_node(con, POOL, tre["id"], role="treasurer", auto_active=True)
rnd = core.open_round(con, POOL, 500000_00)
phones = {"Cafe Bodega": "919000000001", "Mapusa Print": "919000000002", "Anjuna Bakes": "919000000003", "New Shop": "919000000004"}
owners, nodes = {}, {}
for biz, ph in phones.items():
    a = core.apply(con, POOL, business=biz, applicant="Owner " + biz.split()[0], role="owner", phone=ph)
    m = core.sign_in_by_phone(con, ph)
    owners[biz], nodes[biz] = m, a["node_id"]
    if biz != "New Shop":
        core.verify_application(con, a["id"], tre["id"])

# --- the webhook: a bad signature is refused; the same message twice is handled once --------------------------
assert hook("919000000001", "hi", sign=False).status_code == 403 and not posts
r = client.post("/wa/twilio", data={"WaId": "919000000001", "MessageSid": "SMx", "Body": "hi"})    # Twilio's first try carries no credentials
assert r.status_code == 401 and r.headers["WWW-Authenticate"].startswith("Basic") and not posts
menu = say("919000000001", "hi")
assert "What would you like to do?" in menu and "Reply with the number." in menu and "Questions" not in menu   # no question is open yet
n_before = len(posts)
hook("919000000001", "hi", sid="SM0002")                    # Twilio retrying the same message
assert len(posts) == n_before

# --- numbered choices stand in for buttons: "1" on the menu is Status -----------------------------------------
assert "Goa Business Commons" in say("919000000001", "1") or "Cafe Bodega" in said("919000000001")[-1]
assert "What would you like to do?" in say("919000000001", "1")   # the list was used once; a stray "1" is just a message now

# --- the first interview: intro, then one question at a time ---------------------------------------------------
q1 = say("919000000001", "QUESTIONS")
intro = said("919000000001")[-2]
assert "voice note" in intro and "Reply SKIP to skip a question" in intro
assert q1.startswith("(5 to go) ") and "pay for every month" in q1
# an answer that opens with a command word is still an answer
q2 = say("919000000001", "Need I say it: electricity, 9000 a month. Call me on 98200 12345")
assert q2.startswith("Noted.") and "(4 to go)" in q2 and "last month" in q2
# a voice note: fetched from Twilio with the account's credentials, transcribed, deleted there, and echoed back
q3 = say("919000000001", media="https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages/MM1/Media/ME1")
assert heard == [(b"OggS-voice", "audio/ogg")] and [m for m, _ in fetched] == ["GET", "DELETE"]
assert 'I heard: "We all pay for garbage pickup' in q3 and "REDO" in q3 and "ONE thing" in q3
# REDO asks the last question again, and the new answer replaces the transcript
assert say("919000000001", "redo").startswith("Think of the last month")
q3 = say("919000000001", "Two rainy weekends with no delivery rider")
assert "ONE thing" in q3
# the "one thing" answer becomes the business's need when it has none
assert not core.has_need(con, nodes["Cafe Bodega"])
q4 = say("919000000001", "A shared delivery rider for Cafe Bodega and the lane")
assert core.has_need(con, nodes["Cafe Bodega"]) and "share with the others" in q4
q5 = say("919000000001", "skip")
assert q5.startswith("Passed.") and "say no to an idea" in q5
end = say("919000000001", "If it only helps one shop")
assert "That is all for now" in end
mine = {a["question"][:12]: a for a in intake.answers_of(con, nodes["Cafe Bodega"])}
assert len(mine) == 4 and mine["Think of the"]["text"] == "Two rainy weekends with no delivery rider" and mine["Think of the"]["via"] == "text"
# QUESTIONS again offers only the one that was passed
assert "share with the others" in say("919000000001", "questions") and "to go" not in said("919000000001")[-1]
say("919000000001", "cancel")

# a voice note with no question open is not kept; a note that cannot be transcribed asks for typing
assert "Reply TALK to start" in say("919000000002", media="https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages/MM2/Media/ME2")
say("919000000002", "questions")
stt.transcriber = lambda audio, mime: None
assert "could not understand that voice note" in say("919000000002", media="https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages/MM3/Media/ME3")
# a media link that is not Twilio's is never fetched (the account's credentials would go with it)
n_f = len(fetched)
assert "could not understand that voice note" in say("919000000002", media="https://evil.example/x.ogg") and len(fetched) == n_f
say("919000000002", "Rent for the godown we share with the tailor")
say("919000000002", "cancel")

# --- a question to everyone: only the pool's treasurer asks ----------------------------------------------------
assert "Only the Commons' treasurer" in say("919000000002", "ASKALL would you share a rider?")
assert "ASKALL and the question" in say(TRE, "ASKALL")
posts.clear()
out = say(TRE, "ASKALL Would you use a shared delivery rider on weekends?")
assert "It reached 4 business contacts" in out
# inside the window with nothing open: the question itself, answerable by a plain reply
direct = said("919000000002")[-1]
assert "A question for every business" in direct and "shared delivery rider" in direct
assert "Noted." in say("919000000002", "Yes, Saturdays especially")
# outside the window: one line through the content template, and QUESTIONS to answer
with db.tx(con):
    con.execute("UPDATE members SET wa_last_in_at=?, wa_opt_in_at=? WHERE wa_phone=?", (db.now() - 3 * 86400, db.now() - 3 * 86400, "919000000003"))   # wrote to us three days ago
posts.clear()
say(TRE, "ASKALL Which month is worst for sales?")
t = [p for p in posts if p["To"] == "whatsapp:+919000000003"]
assert len(t) == 1 and t[0]["ContentSid"] == "HXquestion" and json.loads(t[0]["ContentVariables"]) == {"1": "Anjuna Bakes", "2": "Which month is worst for sales?"}
assert "pay for every month" in say("919000000003", "QUESTIONS")     # the interview comes first, then what was asked since
for ans in ("Garbage and the generator diesel", "A week of power cuts", "A generator we can all draw on", "Our oven at night", "Paperwork",
            "Yes if it is cheap", "June"):
    last = say("919000000003", ans)
assert "That is all for now" in last

# --- a pressure test of one proposal ---------------------------------------------------------------------------
p = core.add_proposal(con, rnd["id"], owners["Cafe Bodega"]["id"], title="Shared weekend rider", text="One rider, four shops", ideal_paise=60000_00, lead_id=owners["Cafe Bodega"]["id"])
assert "Only the Commons' treasurer" in say("919000000001", "PRESSURE")
pick = say(TRE, "PRESSURE")
line = next(ln for ln in pick.split("\n") if "Shared weekend rider" in ln)     # the twin's drafts from the needs are on the list too
assert "Shared: " in pick and line[0].isdigit()
assert "It reached" in say(TRE, line.split(".")[0])
pq = [q for q in intake.questions(con, POOL) if q["kind"] == "proposal"]
assert len(pq) == 1 and "Shared weekend rider" in pq[0]["text"] and pq[0]["proposal_id"] == p["id"]
assert intake.pressure_test(con, POOL, p["id"], tre["id"])["id"] == pq[0]["id"]      # asked once per proposal
for ph, ans in (("919000000001", "Fails if the rider is shared by more than four shops"), ("919000000002", "We close Sundays, so only Saturday helps"),
                ("919000000003", "Fine if Anjuna Bakes gets mornings")):
    if whatsapp.get_state(ph)[0] != "iq":
        say(ph, "questions")
    while True:
        st, d = whatsapp.get_state(ph)
        if st != "iq":
            break
        say(ph, ans if d["q"] == pq[0]["id"] else "skip")
say("919000000004", "questions"); say("919000000004", "New Shop pays too much for water")   # the unverified business answers too

# --- who sees what ---------------------------------------------------------------------------------------------
named = {q["text"][:20]: q for q in intake.digest(con, POOL, named=True)}
public = {q["text"][:20]: q for q in intake.digest(con, POOL, named=False)}
cost = "What do you pay for "
assert {a["business"] for a in named[cost]["answers"]} == {"Cafe Bodega", "Mapusa Print", "Anjuna Bakes", "New Shop"}
assert [a["verified"] for a in named[cost]["answers"] if a["business"] == "New Shop"] == [False]
assert all("business" not in a and "via" not in a and "id" not in a for q in public.values() for a in q["answers"])
assert public[cost]["count"] == 3 and len(public[cost]["answers"]) == 3                     # the unverified business is not in the public view
words = " ".join(a["text"] for a in public[cost]["answers"])
assert "98200" not in words and "[number removed]" in words and "electricity" in words
rider = public['About the idea "Shar']
assert rider["proposal"] == "Shared weekend rider" and rider["count"] == 3
assert "Anjuna Bakes" not in json.dumps(rider) and "[name removed]" in json.dumps(rider)   # a business named inside someone's words
one = public["If the Commons could"]
assert one["count"] == 2 and one["held"] and one["answers"] == []                           # two answers: a count, no words
assert "Cafe Bodega" not in json.dumps(list(public.values()))

# the same through the web: public feed for anyone, names only behind a verified business's sign-in
web_client = TestClient(web.app)
feed = web_client.get(f"/commons/{POOL}/voices.json")
assert feed.status_code == 200 and "Cafe Bodega" not in feed.text and "Mapusa Print" not in feed.text and "Owner" not in feed.text
assert web_client.get("/me/voices.json").status_code == 401
tok = lambda biz: {"Authorization": "Bearer " + auth.mint(owners[biz]["id"])}  # noqa: E731
r = web_client.get("/me/voices.json", headers=tok("Mapusa Print"))
assert r.status_code == 200 and "Cafe Bodega" in r.text and "Owner" not in r.text and "9190000" not in r.text and len(r.json()["mine"]) >= 2
r = web_client.get("/me/voices.json", headers=tok("New Shop"))
assert r.status_code == 403 and r.json()["error"] == "not_verified" and "Cafe Bodega" not in r.text and len(r.json()["mine"]) == 1

# an answer can be taken down by its business or the treasurer, not by another business
aid = named[cost]["answers"][0]["id"]
owner_biz = named[cost]["answers"][0]["business"]
other = next(b for b in ("Cafe Bodega", "Mapusa Print") if b != owner_biz)
try:
    intake.withdraw(con, aid, owners[other]["id"]); raise SystemExit("another business withdrew an answer")
except core.PBError as e:
    assert e.code == "not_yours"
intake.withdraw(con, aid, tre["id"])
assert all(a["id"] != aid for q in intake.digest(con, POOL, named=True) for a in q["answers"])

# --- first contact: a business that registered on the form and never signed in is known by its number ----------
a = core.apply(con, POOL, business="Late Lane Tailors", applicant="Owner Late", role="owner", phone="919000000005")
assert whatsapp.member_for("919000000005") is None
out = say("919000000005", "QUESTIONS")
assert "pay for every month" in out and "voice note" in said("919000000005")[-2]
m5 = whatsapp.member_for("919000000005")
assert m5 and core.is_role(con, a["node_id"], m5["id"], ("coordinator",))
assert "To join, tap the link" in say("919000000099", "hi")                        # a number nobody registered is still a stranger
assert whatsapp.member_for("919000000099") is None
# a number listed in PB_WA_TREASURERS is the pool's treasurer from its first message
T2 = "919000000200"
assert whatsapp.member_for(T2) is None
assert "It reached" in say(T2, "ASKALL Should the Commons meet in person in January?")
assert core.is_role(con, POOL, whatsapp.member_for(T2)["id"], ("treasurer",))
say("919000000002", "cancel")                                                    # the question just asked is open in this chat: close it
assert "Only the Commons' treasurer" in say("919000000002", "ASKALL may I?")     # everyone else is still refused

# --- TRY: the treasurer rehearses on their own number; nothing is saved, nobody else is messaged -----------------
assert "TRY is for" in say("919000000002", "TRY")
n_ans = con.execute("SELECT COUNT(*) AS c FROM intake_answers").fetchone()["c"]
assert "Test mode" in say(T2, "TRY")
stt.transcriber = lambda audio, mime: "testing one two three"
assert 'Test: I heard: "testing one two three"' in say(T2, media="https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages/MM9/Media/ME9")
stt.transcriber = lambda audio, mime: None
assert "downloaded (1 KB, audio/ogg), but the transcription service heard no words" in say(T2, media="https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages/MM9/Media/ME10")
assert "could not download" in say(T2, media="https://evil.example/x.ogg")
assert "send a voice note" in say(T2, "typed words instead")
posts.clear()
out = say(T2, "TRY TEMPLATE")
assert "question (pb_question): sent" in out and "notice (pb_notify): sent" in out
assert [p["ContentSid"] for p in posts if "ContentSid" in p] == ["HXquestion", "HXnotify"] and all(p["To"] == f"whatsapp:+{T2}" for p in posts)
say(T2, "cancel")
assert con.execute("SELECT COUNT(*) AS c FROM intake_answers").fetchone()["c"] == n_ans

# --- Sarvam speaks its own shape: key in its header, `transcript` back -------------------------------------------
import httpx  # noqa: E402
sent = {}
class _R:
    def raise_for_status(self): pass
    def json(self): return {"transcript": " म्हजें दुकान  सोमारा बंद आसता ", "language_code": "kok-IN"}
def _post(url, headers=None, data=None, files=None, timeout=None):
    sent.update(url=url, headers=headers, data=data, name=files["file"][0]); return _R()
real_post, httpx.post = httpx.post, _post
stt.transcriber, stt.URL, stt.KEY, stt.SARVAM, stt.MODEL, stt.MODE = stt._http, "https://api.sarvam.ai/speech-to-text", "sk", True, "", ""
assert stt.configured() and stt.transcribe(b"OggS", "audio/ogg; codecs=opus") == "म्हजें दुकान सोमारा बंद आसता"
assert sent["headers"] == {"api-subscription-key": "sk"} and sent["data"] == {"model": "saaras:v4", "language_code": "unknown"} and sent["name"] == "voice.ogg"
httpx.post = real_post

# --- Twilio's signature scheme, against the worked example in its documentation's shape ------------------------
assert wa_twilio.signature("https://x.example/h", {"b": "2", "a": "1"}, "k") == wa_twilio.signature("https://x.example/h", {"a": "1", "b": "2"}, "k")
assert not wa_twilio.verify_signature({"a": "1"}, None) and not wa_twilio.verify_signature({"a": "1"}, "nope")
# with an auth token as well, both the secret and the signature must hold; with neither, everything is refused
import base64  # noqa: E402
basic = "Basic " + base64.b64encode(b"twilio:hook-secret").decode()
wa_twilio.AUTH_TOKEN = "tok"
good = wa_twilio.signature(wa_twilio.WEBHOOK_URL, {"a": "1"})
assert wa_twilio.verify_request({"a": "1"}, good, basic) and not wa_twilio.verify_request({"a": "1"}, "bad", basic) and not wa_twilio.verify_request({"a": "1"}, good, None)
wa_twilio.WEBHOOK_SECRET = ""
assert wa_twilio.verify_request({"a": "1"}, good, None)
wa_twilio.AUTH_TOKEN = ""
assert not wa_twilio.verify_request({"a": "1"}, good, basic)
long = "word " * 700
assert all(len(c) <= wa_twilio.BODY_MAX for c in wa_twilio._chunks(long)) and len(wa_twilio._chunks(long)) == 3

# --- a long voice note: cut into short pieces between pages, each a whole file, heard side by side, joined in order ----
def _note(seconds, per_page=1.0):      # an Ogg Opus stream of the right shape: two header pages, then one page of sound per second
    serial, mk = b"\x07\x00\x00\x00", lambda typ, body: {"type": typ, "serial": serial, "table": bytes([1, len(body)]), "body": body}
    out = stt._page(mk(2, b"OpusHead" + bytes(11)), 0, 0, False) + stt._page(mk(0, b"OpusTags" + bytes(8)), 1, 0, False)
    n = int(seconds / per_page)
    for i in range(n):
        out += stt._page(mk(0, bytes([i % 251]) * 40), 2 + i, int((i + 1) * per_page * 48000), i == n - 1)
    return out
note = _note(170)
assert stt.ogg_opus_seconds(note) == 170.0 and stt.ogg_opus_seconds(b"not ogg") is None and stt.split_ogg_opus(b"OggS") is None
pieces = stt.split_ogg_opus(note)
assert len(pieces) == 7 and all(stt.ogg_opus_seconds(x) <= stt.PIECE_SECONDS + 1 for x in pieces) and sum(stt.ogg_opus_seconds(x) for x in pieces) == 170.0
for x in pieces:      # every piece opens with the note's own two header pages, ends with a last-page mark, and every page's checksum is right
    pg, i = stt._pages(x), 0
    assert pg[0]["body"].startswith(b"OpusHead") and pg[1]["body"].startswith(b"OpusTags") and pg[-1]["type"] & 0x04 and not any(q["type"] & 0x04 for q in pg[:-1])
    while i < len(x):
        size = 27 + x[i + 26] + sum(x[i + 27:i + 27 + x[i + 26]])
        assert int.from_bytes(x[i + 22:i + 26], "little") == stt._crc(x[i:i + 22] + bytes(4) + x[i + 26:i + size])
        i += size
assert b"".join(q["body"] for x in pieces for q in stt._pages(x)[2:]) == b"".join(q["body"] for q in stt._pages(note)[2:])      # no sound lost or repeated
order = {x: n for n, x in enumerate(pieces)}
stt.transcriber, stt.URL = (lambda audio, mime: f"part{order[audio]}"), ""
assert stt.transcribe(note) == "part0 part1 part2 part3 part4 part5 part6"
short = _note(20)
stt.transcriber = lambda audio, mime: "whole" if audio == short else "cut"
assert stt.transcribe(short) == "whole"                                    # a short note goes as it came
ten = _note(600)                                                           # ten minutes: taken, in 24 pieces, joined in order
order10 = {x: n for n, x in enumerate(stt.split_ogg_opus(ten))}
stt.transcriber = lambda audio, mime: f"p{order10[audio]}"
assert stt.MAX_SECONDS == 600 and len(order10) == 24 and stt.transcribe(ten) == " ".join(f"p{n}" for n in range(24)) and not stt.too_long
flaky = {"n": 0}
def _once_bad(audio, mime):                                                # one piece failing once does not lose the note: it is tried again
    if order10[audio] == 7 and not flaky["n"]:
        flaky["n"] += 1
        raise RuntimeError("timeout")
    return f"p{order10[audio]}"
stt.transcriber = _once_bad
assert stt.transcribe(ten) == " ".join(f"p{n}" for n in range(24)) and flaky["n"] == 1
stt.transcriber = lambda audio, mime: (_ for _ in ()).throw(AssertionError("a note over the limit must not be sent anywhere"))
assert stt.transcribe(_note(stt.MAX_SECONDS + 30, 5.0)) is None and stt.too_long and "seconds" in stt.last_error
stt.transcriber = lambda audio, mime: "ok"
assert stt.transcribe(short) == "ok" and not stt.too_long
stt.transcriber = stt._http

print("INTAKE OK · a long voice note cut into short pieces and joined · twilio webhook: secret (and signature), API key, dedupe, empty TwiML · numbered choices for buttons · interview by text and voice note · REDO, SKIP · "
      "one-thing → need · ASKALL inside and outside the window · PRESSURE per proposal · named for verified businesses, anonymous and held under three for the public · withdraw · registered numbers and listed treasurers known on first contact")
