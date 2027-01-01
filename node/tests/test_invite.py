"""The first message (invite.py, WhatsApp INVITE): the preview sends nothing, a send needs the preview's code, nobody is
messaged twice, refusals and unclear sends are told apart, who is left out and why, and any answer starts the conversation."""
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
os.environ["PB_WA_TEMPLATE"] = "pb_notify"
os.environ["PB_TW_CONTENT"] = json.dumps({"pb_notify": "HXnotify"})
os.environ["PB_TW_ACCOUNT_SID"] = "ACtest"
os.environ["PB_TW_API_KEY_SID"] = "SKtest"
os.environ["PB_TW_API_KEY_SECRET"] = "key-secret"
os.environ["PB_TW_WEBHOOK_SECRET"] = "hook-secret"
os.environ["PB_TW_FROM"] = "911234567890"
for k in ("TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "PB_WA_TOKEN", "PB_STT_URL", "PB_TW_AUTH_TOKEN", "PB_TALK"):
    os.environ.pop(k, None)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import httpx  # noqa: E402
from publicbank import core, db, interview, invite, main, whatsapp  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

con = whatsapp.con
posts: list[dict] = []
MODE: dict[str, str] = {}        # phone -> "refuse" | "timeout" | "500": how the provider answers a template to that number


class FakeResp:
    def __init__(self, status=201, text=""): self.status_code, self.text = status, text
    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("no", request=httpx.Request("POST", "https://api.twilio.com"), response=self)
    def json(self): return {"sid": "SM1"}


class FakeHttp:
    def post(self, url, auth=None, data=None, **kw):
        how = MODE.get(data["To"].split("+")[1]) if "ContentSid" in data else None
        if how == "timeout":
            raise httpx.ReadTimeout("slow")
        if how in ("refuse", "500"):
            return FakeResp(400 if how == "refuse" else 500, "63016")
        posts.append(dict(data)); return FakeResp()


whatsapp.sender.client = FakeHttp()
client = TestClient(main.app)
N = 0
BOSS = "919000000200"


def say(phone, body, media=None):
    global N
    N += 1
    form = {"WaId": phone, "From": f"whatsapp:+{phone}", "Body": body, "MessageSid": f"SM{N:05d}", "NumMedia": "1" if media else "0"}
    if media:
        form |= {"MediaUrl0": media, "MediaContentType0": "audio/ogg"}
    r = client.post("/wa/twilio", data=form, auth=("twilio", "hook-secret")); assert r.status_code == 200, r.status_code
    return [p.get("Body") or p.get("ContentVariables") for p in posts if p["To"] == f"whatsapp:+{phone}"][-1]


def templates_to(phone=None):
    return [p for p in posts if "ContentSid" in p and (phone is None or p["To"] == f"whatsapp:+{phone}")]


# --- a pool and six made-up businesses: four verified, one not, one with no number; one of the four said STOP ----
POOL = "goa-biz"
core.create_node(con, POOL, "Goa Business Commons", kind="pool", pool_vote="nodes", cosign_min=2, pool_ratify="majority")
core.open_round(con, POOL, 500000_00)
SHOPS = [("Aldona Print", "919000000001"), ("Betim Bakes", "919000000002"), ("Chorao Cycles", "919000000003"),
         ("Divar Dairy", "919000000004"), ("Ella Looms", "919000000005")]
node = {}
for name, ph in SHOPS:
    a = core.apply(con, POOL, business=name, applicant="Owner Person", role="owner", phone=ph, about="a small place", need="a cutter")
    node[name] = a["node_id"]
    if name != "Ella Looms":
        with db.tx(con):
            con.execute("UPDATE applications SET status='verified' WHERE node_id=?", (a["node_id"],))
core.create_node(con, "fontainhas-frames", "Fontainhas Frames", parent_id=POOL)        # seeded by hand, nobody's number on file
say("919000000004", "STOP")                                                              # Divar Dairy opted out
posts.clear()

# --- only whoever runs the pool; the preview sends nothing, says who and why not, and shows the whole message ----
assert "treasurer or coordinator" in say("919000000001", "INVITE")
posts.clear()
out = say(BOSS, "INVITE")
assert out.startswith("First message: 4 businesses would get it. Nothing is sent yet.")
assert "To: Aldona Print, Betim Bakes, Chorao Cycles, Ella Looms (not verified)" in out
assert "Divar Dairy (said STOP)" in out and "Fontainhas Frames (no WhatsApp number)" in out
assert ("An update for your business: Hi from the Goa Business Commons. We're ready to hear what Aldona Print needs from the "
        "₹5,00,000 fund.") in out and out.count("Reply STOP if you no longer want these messages.") == 1
assert "conversation is switched off" in out and not templates_to()
code = out.split("INVITE SEND ")[1].split()[0]
assert "919000000001" not in out and "Owner Person" not in out                          # names of businesses only

# --- the message says Reply TALK, so nothing goes while the conversation is off; and not without the code --------
assert "Switch it on first" in say(BOSS, f"INVITE SEND {code}") and not templates_to()
interview.model = lambda *a, **k: json.dumps({"say": "And how often?"})
os.environ["PB_TALK"] = "1"
assert "code does not match" in say(BOSS, "INVITE SEND ZZZZZZ") and not templates_to()
whatsapp.clear_state(BOSS)
assert "Reply INVITE first" in say(BOSS, f"INVITE SEND {code}") and not templates_to()

# --- the test goes to the sender's own number only and leaves no mark --------------------------------------------
assert "this number only" in say(BOSS, "INVITE TEST")
assert len(templates_to()) == 1 and "Your Business" in templates_to(BOSS)[0]["ContentVariables"]
assert not db.rows(con.execute("SELECT * FROM invite_log").fetchall())
posts.clear()

# --- a few friendly businesses first: ONLY, by part of a name; a name that matches nothing stops it --------------
assert "No business matches: zzz" in say(BOSS, "INVITE ONLY aldona, zzz")
out = say(BOSS, "INVITE ONLY aldona, betim")
assert out.startswith("First message: 2 businesses") and "Chorao" not in out
c2 = out.split("INVITE SEND ")[1].split()[0]
assert c2 != code
# the list changes between preview and send (a business opts out): the old code no longer sends
say("919000000002", "STOP"); posts.clear()
assert "code does not match" in say(BOSS, f"INVITE SEND {c2}") and not templates_to()
say("919000000002", "START"); posts.clear()
out = say(BOSS, "INVITE ONLY aldona, betim")
out = say(BOSS, "INVITE SEND " + out.split("INVITE SEND ")[1].split()[0])
assert out.startswith("Sent to 2: Aldona Print, Betim Bakes")
got = templates_to()
assert len(got) == 2 and {p["To"] for p in got} == {"whatsapp:+919000000001", "whatsapp:+919000000002"}
v = json.loads(got[0]["ContentVariables"])
assert list(v) == ["1"] and "\n" not in v["1"] and "Aldona Print" in v["1"] and "Reply TALK to start" in v["1"] and got[0]["ContentSid"] == "HXnotify"

# --- the rest: nobody twice; a refusal can be tried again; an unclear send is not sent again by itself -----------
MODE.update({"919000000003": "timeout", "919000000005": "refuse"})
out = say(BOSS, "INVITE")
assert out.startswith("First message: 2 businesses") and "Aldona Print (already sent)" in out and "Betim Bakes (already sent)" in out
out = say(BOSS, "INVITE SEND " + out.split("INVITE SEND ")[1].split()[0])
assert "Sent to 0" in out and "Refused, nothing went (1): Ella Looms" in out and "Not confirmed (1): Chorao Cycles" in out
assert len(templates_to()) == 2
MODE.clear()
out = say(BOSS, "INVITE")
assert out.startswith("First message: 1 business would") and "To: Ella Looms (not verified)" in out and "Chorao Cycles (sent, not confirmed)" in out
out = say(BOSS, "INVITE SEND " + out.split("INVITE SEND ")[1].split()[0])
assert out.startswith("Sent to 1: Ella Looms") and len(templates_to()) == 3 and len(templates_to("919000000005")) == 1
st = say(BOSS, "INVITE STATUS")
assert "sent (3): Aldona Print, Betim Bakes, Ella Looms" in st and "unknown (1): Chorao Cycles" in st and "INVITE RESOLVE" in st
assert "one business whose send is not confirmed" in say(BOSS, "INVITE RESOLVE aldona RETRY")
assert "to send again" in say(BOSS, "INVITE RESOLVE chorao RETRY")
out = say(BOSS, "INVITE")
out = say(BOSS, "INVITE SEND " + out.split("INVITE SEND ")[1].split()[0])
assert out.startswith("Sent to 1: Chorao Cycles") and len(templates_to("919000000003")) == 1
assert say(BOSS, "INVITE").startswith("First message: 0 businesses")
assert len(templates_to()) == 4 and not templates_to("919000000004")                    # the one that said STOP never got it

# --- two sends at once: the claim lets one through -----------------------------------------------------------------
assert invite._claim(con, "other", node["Aldona Print"], "919000000001", "m") and not invite._claim(con, "other", node["Aldona Print"], "919000000001", "m")
boss = whatsapp.member_for(BOSS)
p = invite.plan(con, POOL, campaign="other")
sent_before = len(templates_to())
out2 = invite.send(con, POOL, boss["id"], p["code"], "all", None, whatsapp._invite_deliver, campaign="other")
assert "Aldona Print" not in out2["sent"] and len(templates_to()) - sent_before == len(out2["sent"]) == len(p["to"]) == 3
try:
    invite.send(con, POOL, whatsapp.member_for("919000000001")["id"], p["code"], "all", None, whatsapp._invite_deliver, campaign="x3")
    raise AssertionError("a business sent to everyone")
except core.PBError as e:
    assert e.code == "not_coordinator"

# --- what the owner does next: TALK, or any answer at all, starts the conversation; the old menu is not shown ------
out = say("919000000001", "ok")
assert out.startswith("Hi! I'm the AI assistant for the Goa Business Commons.") and "Name: Aldona Print" in out
out = say("919000000002", "Hi")
assert out.startswith("Hi! I'm the AI assistant for the Goa Business Commons.") and "Name: Betim Bakes" in out
out = say("919000000005", "talk")                                                       # not verified: it still has its conversation
assert out.startswith("Hi! I'm the AI assistant for the Goa Business Commons.") and "Name: Ella Looms" in out
assert "What would you like to do?" in say(BOSS, "hello")                               # someone never invited still gets the menu
st = say(BOSS, "INVITE STATUS")
assert "Wrote back since (3): Aldona Print, Betim Bakes, Ella Looms" in st and "Conversation started (3)" in st

# --- STOP holds: with a full stop, with please; a later "thanks" does not opt the owner back in; nothing more is sent ----
# an owner whose first answer to the invitation is a voice note: the conversation starts, it is not told to type TALK first
out = say("919000000003", "", media="https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages/MM9/Media/ME9")
assert out.startswith("Hi! I'm the AI assistant for the Goa Business Commons.") and "Name: Chorao Cycles" in out and "Reply TALK to start" not in out
# whoever runs the fund is told, by name only, that the business has started; the business is sent nothing extra
told = [str(p.get("Body") or p.get("ContentVariables")) for p in posts if p["To"] == f"whatsapp:+{BOSS}"]
assert "Chorao Cycles started the chat." in told[-1] and not any("started the chat" in str(p.get("Body")) for p in posts if p["To"] == "whatsapp:+919000000003")
assert say("919000000003", "Hello") .startswith("First, here's what you told us") or "Did I get that right?" in say("919000000003", "hi")   # a greeting re-asks, no menu
for words in ("Stop.", "please stop", "STOP!"):
    say("919000000003", "START"); say("919000000003", words)
    assert whatsapp.opted_out(whatsapp.member_for("919000000003")), words
say("919000000003", "thanks")
assert whatsapp.opted_out(whatsapp.member_for("919000000003"))
n = len(posts)
assert whatsapp.send("919000000003", "news") is False and len(posts) == n
assert "Chorao Cycles (said STOP)" in say(BOSS, "INVITE")
say("919000000003", "START")
assert not whatsapp.opted_out(whatsapp.member_for("919000000003"))

# --- a need of two letters on the form does not break the owner's first message --------------------------------------
a = core.apply(con, POOL, business="Goltim Glass", applicant="Owner Person", role="owner", phone="919000000007", about="glass", need="AC")
out = say("919000000007", "talk")
assert out.startswith("Hi! I'm the AI assistant for the Goa Business Commons.") and "Name: Goltim Glass" in out

# --- a bare no to the recap asks what to change, and does not close the conversation ---------------------------------
from publicbank import rehearse
d, said = rehearse._step(con, "x", {"step": "recap", "pool": POOL, "pos": "last", "node": node["Aldona Print"], "open": [], "probes": [], "profile": {}}, "No")
assert d is not None and d["step"] == "recap" and "What should I change?" in said

# --- mid-rehearsal, INVITE is still a command for whoever runs the pool --------------------------------------------
say(BOSS, "TRY 16")
assert say(BOSS, "INVITE STATUS").startswith("First message.")

print("INVITE OK · preview sends nothing · code tied to words and list · off switch blocks · test to self · ONLY · nobody twice · "
      "refused vs not confirmed · resolve · STOP and no number left out · any answer starts the conversation")
