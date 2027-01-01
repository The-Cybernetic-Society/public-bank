"""Later notices (WhatsApp NOTICE): the vote is open, the votes are counted. Each is one fixed line inside the approved notice
template, previewed first, sent once, only to businesses that still have the step to take; any answer then starts that step."""
import json
import os
import sys
import tempfile

os.environ["PB_DB"] = os.path.join(tempfile.mkdtemp(), "t.sqlite")
os.environ.update({"PB_SECRET": "test", "PB_TWIN_INLINE": "1", "PB_TWIN_WARM": "0", "PB_BASE_URL": "https://commons.example", "PB_WA_PROVIDER": "twilio",
                   "PB_WA_NUMBER": "911234567890", "PB_WA_POOL": "goa-biz", "PB_WA_TREASURERS": "919000000200", "PB_WA_TEMPLATE": "pb_notify",
                   "PB_TW_CONTENT": json.dumps({"pb_notify": "HXnotify"}), "PB_TW_ACCOUNT_SID": "ACtest", "PB_TW_API_KEY_SID": "SKtest",
                   "PB_TW_API_KEY_SECRET": "key-secret", "PB_TW_WEBHOOK_SECRET": "hook-secret", "PB_TW_FROM": "911234567890"})
for k in ("TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "PB_WA_TOKEN", "PB_STT_URL", "PB_TW_AUTH_TOKEN", "PB_TALK", "DATABASE_URL"):
    os.environ.pop(k, None)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from publicbank import core, db, main, whatsapp  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

con = whatsapp.con
posts: list[dict] = []


class FakeResp:
    status_code, text = 201, ""
    def raise_for_status(self): pass
    def json(self): return {"sid": "SM1"}


class FakeHttp:
    def post(self, url, auth=None, data=None, **kw): posts.append(dict(data)); return FakeResp()


whatsapp.sender.client = FakeHttp()
client = TestClient(main.app)
N = 0
BOSS = "919000000200"


def say(phone, body):
    global N
    N += 1
    r = client.post("/wa/twilio", data={"WaId": phone, "From": f"whatsapp:+{phone}", "Body": body, "MessageSid": f"SM{N:05d}", "NumMedia": "0"}, auth=("twilio", "hook-secret"))
    assert r.status_code == 200, r.status_code
    return [p.get("Body") or p.get("ContentVariables") for p in posts if p["To"] == f"whatsapp:+{phone}"][-1]


def templates_to(phone=None):
    return [p for p in posts if "ContentSid" in p and (phone is None or p["To"] == f"whatsapp:+{phone}")]


POOL = "goa-biz"
core.create_node(con, POOL, "Goa Business Commons", kind="pool", pool_vote="nodes", cosign_min=1, pool_ratify="majority")
rnd = core.open_round(con, POOL, 300000_00)
say(BOSS, "STATUS")
boss = whatsapp.member_for(BOSS)
mem = {}
for name, ph, ok in (("Aldona Print", "919000000001", True), ("Betim Bakes", "919000000002", True), ("Chorao Cycles", "919000000003", True), ("Ella Looms", "919000000005", False)):
    a = core.apply(con, POOL, business=name, applicant="Owner Person", role="owner", phone=ph)
    mem[name] = core.sign_in_by_phone(con, ph)
    with db.tx(con):
        con.execute("UPDATE nodes SET charter_at=? WHERE id=?", (db.now(), a["node_id"]))
    if ok:
        core.verify_application(con, a["id"], boss["id"])
core.add_proposal(con, rnd["id"], mem["Aldona Print"]["id"], title="Shared scooter", text="A scooter to share.", ideal_paise=120000_00, lead_id=mem["Aldona Print"]["id"])
core.add_proposal(con, rnd["id"], mem["Betim Bakes"]["id"], title="Shared cold room", text="A cold room to share.", ideal_paise=90000_00, lead_id=mem["Betim Bakes"]["id"])
posts.clear()

# --- only whoever runs the pool; and only when there is something to tell ------------------------------------------
assert "treasurer or coordinator" in say("919000000001", "NOTICE VOTE")
assert "NOTICE VOTE" in say(BOSS, "NOTICE") and "No vote is open" in say(BOSS, "NOTICE VOTE") and "No result is waiting" in say(BOSS, "NOTICE RESULT")
assert "No check-in is open" in say(BOSS, "NOTICE CHECKIN") and not templates_to()

# --- the vote opens: nobody is told until the notice is sent; the preview sends nothing -----------------------------
assert "2 eligible ideas" in say(BOSS, "OPEN TICKS") and not templates_to()
out = say(BOSS, "NOTICE VOTE")
assert out.startswith("Notice (vote): 3 businesses would get it. Nothing is sent yet.") and "Ella Looms (not verified)" in out
assert ("An update for your business: The vote is open at the Goa Business Commons. Aldona Print can now choose the ideas it would use. "
        "Reply VOTE to start. It takes about 2 minutes. Reply STOP if you no longer want these messages.") in out and not templates_to()
code = out.split("NOTICE SEND ")[1].split()[0]
assert "code does not match" in say(BOSS, "NOTICE SEND ZZZZZZ") and not templates_to()
assert say(BOSS, f"NOTICE SEND {code}").startswith("Sent to 3: Aldona Print, Betim Bakes, Chorao Cycles")
assert len(templates_to()) == 3 and not templates_to("919000000005") and "\n" not in json.loads(templates_to()[0]["ContentVariables"])["1"]

# --- any answer starts the vote; a business that has voted is not told again -----------------------------------------
out = say("919000000001", "ok")
assert "Tick the ideas your business would use" in out and "1. Shared scooter" in out
assert "Saved" in say("919000000001", "1")
assert "What would you like to do?" in say("919000000001", "ok")                        # voted: an answer no longer opens the vote
assert "Tick the ideas" in say("919000000002", "yes please") and "Saved" in say("919000000002", "1 2")
out = say(BOSS, "NOTICE VOTE")
assert out.startswith("Notice (vote): 0 businesses") and "Aldona Print (has voted)" in out and "Chorao Cycles (already sent)" in out
assert len(templates_to()) == 3

# --- the count: the result waits for the businesses; the same notice, its own words, once each -----------------------
assert "2 of 3 businesses have voted" in say(BOSS, "NEXT") and "Done" in say(BOSS, "NEXT YES")
assert core.get_round(con, rnd["id"])["status"] == "ratifying"
out = say(BOSS, "NOTICE RESULT")
assert out.startswith("Notice (result): 3 businesses") and "The votes are counted at the Goa Business Commons." in out and "Reply APPROVE to see it." in out
assert say(BOSS, "NOTICE SEND " + out.split("NOTICE SEND ")[1].split()[0]).startswith("Sent to 3")
assert len(templates_to()) == 6
out = say("919000000003", "ok")
assert "This is what the fund would pay for" in out and "is not used in this plan" in out and "more than half of the businesses that answer" in out and "Approve" in out
assert "Approved" in say("919000000003", "1")
out = say(BOSS, "NOTICE RESULT")
assert out.startswith("Notice (result): 0 businesses") and "Chorao Cycles (has answered)" in out

# --- a preview goes stale when the stage moves on ---------------------------------------------------------------------
say(BOSS, "NOTICE RESULT")
say(BOSS, "NEXT YES")
assert "Things changed since the preview" in say(BOSS, "NOTICE SEND ABCDEF") and len(templates_to()) == 6


# --- an answer that opens with a command word is an answer: it does not opt the owner out, start a chat or raise an alarm ---
for words in ("Stop the power cuts in our lane", "Cost of gas is too high", "Link road repair please", "Problem is the water supply", "Talk to the panchayat about parking"):
    assert "one thing your business needs" in say("919000000002", "NEED")
    out = say("919000000002", words)
    assert "Thank you, saved." in out, (words, out)
    assert not whatsapp.opted_out(whatsapp.member_for("919000000002")) and whatsapp.get_state("919000000002")[0] is None
needs = [n["text"] for n in core.needs_of(con, "goa-biz/betim-bakes", include_children=False)]
assert "Stop the power cuts in our lane" in needs and "Problem is the water supply" in needs

print("NOTICE OK · vote and result · preview sends nothing · code · nobody twice · unverified and done left out · any answer starts the step · stale preview refused")
