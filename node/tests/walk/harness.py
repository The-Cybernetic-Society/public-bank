"""A local stand-in for the live setup: Twilio as the provider with ONLY the two templates the real number has,
the 24-hour rule enforced, a clock that can be moved forward, a scripted model, and 15 made-up businesses.
Nothing here touches a network. Import this, then drive the service the way owners and the treasurer would."""
import json
import os
import re
import sys
import tempfile
import time

NODE = os.environ.get("PB_NODE_DIR") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["PB_DB"] = os.path.join(tempfile.mkdtemp(), "e2e.sqlite")
os.environ.update({
    "PB_SECRET": "test", "PB_TWIN_INLINE": "1", "PB_TWIN_WARM": "0", "PB_BASE_URL": "https://commons.example",
    "PB_WA_PROVIDER": "twilio", "PB_WA_NUMBER": "911234567890", "PB_WA_POOL": "goa-business-commons",
    "PB_WA_TREASURERS": "919000000200", "PB_WA_TEMPLATE": "pb_notify", "PB_WA_QUESTION_TEMPLATE": "pb_question",
    "PB_TW_CONTENT": json.dumps({"pb_notify": "HXnotify", "pb_question": "HXquestion"}),
    "PB_TW_ACCOUNT_SID": "ACtest", "PB_TW_API_KEY_SID": "SKtest", "PB_TW_API_KEY_SECRET": "k", "PB_TW_WEBHOOK_SECRET": "hook",
    "PB_TW_FROM": "911234567890", "PB_TALK": "1", "PB_APPLY_PER_HOUR": "1000", "PB_APPLY_PER_HOUR_ALL": "1000", "PB_ALIASES": "goa=goa-business-commons",
})
for k in ("TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "PB_WA_TOKEN", "PB_STT_URL", "PB_TW_AUTH_TOKEN", "DATABASE_URL"):
    os.environ.pop(k, None)
sys.path.insert(0, NODE)

# --- a clock we can move: everything in the service reads time.time() through db.now() ---
_real_time = time.time
SKEW = [0.0]
time.time = lambda: _real_time() + SKEW[0]


def days_pass(n: float) -> None:
    SKEW[0] += n * 86400


import httpx  # noqa: E402
from publicbank import core, db, interview, main, whatsapp  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

con = whatsapp.con
BOSS = "919000000200"
POOL = "goa-business-commons"

# --- the provider: what really reaches a phone, and what silently does not ---
delivered: list[dict] = []     # {"to", "kind": text|template, "body"}
lost: list[dict] = []          # accepted by the API but WhatsApp would drop it: free text outside the 24h window
refused: list[dict] = []       # the API said no
last_in: dict[str, float] = {}
WRAPS = {"HXnotify": "An update for your business: {1} Reply STOP if you no longer want these messages.",
         "HXquestion": "The Commons has a question for {1}: {2} Reply QUESTIONS to answer by text or voice note."}


class Resp:
    def __init__(self, status=201, text=""): self.status_code, self.text, self.content, self.headers = status, text, b"", {}
    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(self.text, request=httpx.Request("POST", "https://api.twilio.com"), response=self)
    def json(self): return {"sid": "SM1"}


class Twilio:
    def post(self, url, auth=None, data=None, **kw):
        to = data["To"].split("+")[1]
        if "ContentSid" in data:
            v = json.loads(data["ContentVariables"])
            bad = [k for k, x in v.items() if "\n" in x or "\t" in x or "    " in x or not x.strip()]
            if bad or data["ContentSid"] not in WRAPS:
                refused.append({"to": to, "why": "template variable has a line break, tab, 4 spaces or is empty" if bad else "unknown template", "vars": v})
                return Resp(400, "21656 invalid ContentVariables")
            body = WRAPS[data["ContentSid"]]
            for k, x in v.items():
                body = body.replace("{" + k + "}", x)
            delivered.append({"to": to, "kind": "template", "body": body}); return Resp()
        inside = to in last_in and time.time() - last_in[to] < 24 * 3600
        (delivered if inside else lost).append({"to": to, "kind": "text", "body": data.get("Body", "")})
        return Resp()

    def get(self, url, auth=None, **kw): return Resp(200)
    def delete(self, url, auth=None, **kw): return Resp(204)


whatsapp.sender.client = Twilio()
client = TestClient(main.app, base_url="https://commons.example")
_n = [0]


def say(phone: str, body: str, show: bool = False) -> list[str]:
    """An owner (or the treasurer) sends a WhatsApp message. Returns every message that reached their phone in answer."""
    _n[0] += 1
    last_in[phone] = time.time()
    before = len(delivered)
    r = client.post("/wa/twilio", data={"WaId": phone, "From": f"whatsapp:+{phone}", "Body": body, "MessageSid": f"SM{_n[0]:06d}", "NumMedia": "0"}, auth=("twilio", "hook"))
    assert r.status_code == 200, (r.status_code, r.text[:200])
    got = [d["body"] for d in delivered[before:] if d["to"] == phone]
    if show:
        print(f"\n  [{phone[-3:]}] > {body}")
        for g in got or ["(NO REPLY)"]:
            print("      < " + g.replace("\n", "\n        "))
    return got


def inbox(phone: str, since: int = 0) -> list[str]:
    return [d["body"] for d in delivered[since:] if d["to"] == phone]


# --- the model, scripted. Each business has a line it would say; the model never sees more than the code sends it ---
model_calls: list[tuple[str, str, list]] = []
IDEAS: list[dict] = []          # what "Agent 2" answers; set by the driver


def model(model_name, system, messages, max_tokens):
    model_calls.append((model_name, system, messages))
    user = messages[0]["content"] if messages else ""
    if system.startswith("Someone describes"):
        return json.dumps({"name": None, "place": None, "about": user[-200:], "team": None, "need": None, "offer": None})
    if system.startswith("You are talking with the owner"):
        return json.dumps({"say": "How many hours a week does that cost you?"})
    if system.startswith("You help a fund"):
        props = json.loads(user)["proposals"]
        return json.dumps({"probes": [{"id": p["id"], "why": "might use it"} for p in props[:3]]})
    if system.startswith("You are Agent 1"):
        payload = json.loads(user)
        words = " ".join(t["text"] for t in payload.get("turns", []) if t.get("role") == "owner")[:90]
        s = "A business loses time each week on: " + re.sub(r"\d{6,}", "", words)
        return json.dumps({"public_summary": s, "consent_question": f'May we share this with the group, without your name: "{s}"?'})
    if system.startswith("You are Agent 2"):
        items = json.loads(user)
        ids = [it["summary_id"] for it in items]
        out = []
        for k, idea in enumerate(IDEAS):
            out.append(dict(idea, supporting_summary_ids=ids[k::len(IDEAS)] or ids[:1]))
        return json.dumps({"ideas": out})
    return json.dumps({"answer": "unclear", "say": "ok"})


interview.model = model

# --- 15 made-up businesses, shaped like the pilot: 10 verified, 5 not; varied trades and ways of writing ---
SHOPS = [
    # name, phone, about, need, first-open-answer, verified
    ("Aldona Print House", "919000000001", "prints menus and labels", "a paper cutter", "Cutting labels by hand takes two people every evening", True),
    ("Betim Bakes", "919000000002", "bakery and cafe", "a bigger oven", "Our oven is small so we bake three times a day", True),
    ("Chorao Cycles", "919000000003", "cycle hire and repair", "more helmets", "Tourists find us late, marketing is the hard part", True),
    ("Divar Dairy", "919000000004", "milk and paneer", "cold storage", "Milk spoils when the power goes, we lose 20 litres a week", True),
    ("Ella Looms", "919000000005", "handloom studio", "a website", "I spend hours packing and posting each order", True),
    ("Fatorda Fish", "919000000006", "fresh fish stall", "ice", "Ice costs me 400 rupees every day", True),
    ("Guirim Greens", "919000000007", "organic vegetables", "a delivery scooter", "Delivery to hotels eats my whole morning", True),
    ("Harmal Herbs", "919000000008", "ayurvedic oils", "labels and bottles", "Licence renewals and panchayat papers take me days", True),
    ("Ibrampur Ink", "919000000009", "tattoo and art studio", "an accountant", "GST filing, I pay someone 3000 a month", True),
    ("Jua Juice", "919000000010", "juice cart", "a second blender", "Fruit goes bad in the heat before I can sell it", True),
    ("Keri Kiln", "919000000011", "pottery", "a kiln shed", "Firing costs, gas is expensive", False),
    ("Loutolim Leather", "919000000012", "bags and belts", "a stitching machine", "Staff leave after training, I train again and again", False),
    ("Moira Music", "919000000013", "music classes", "a room", "Rent for the hall", False),
    ("Nerul Nets", "919000000014", "fishing nets repair", "a shed", "No time for anything, repairs come all at once in June", False),
    ("Olaulim Oils", "919000000015", "coconut oil press", "packaging", "Packaging and branding, we look cheap next to big brands", False),
]
node_of: dict[str, str] = {}
web_of: dict[str, TestClient] = {}


def setup_pool() -> dict:
    core.create_node(con, POOL, "Goa Business Commons", kind="pool", pool_vote="nodes", cosign_min=2, pool_ratify="majority")
    return core.open_round(con, POOL, 500000_00)


def register_all() -> None:
    """Each business registers through the public web form, as on the live site, then goes through onboarding."""
    for name, ph, about, need, _, verified in SHOPS:
        c = TestClient(main.app, base_url="https://commons.example")
        r = c.post("/apply/goa", data={"business": name, "applicant": f"Owner of {name}", "role": "owner", "phone": ph[2:], "cc": "IN", "about": about,
                                       "challenge": ["equipment"], "team_size": "3", "need": need, "share": ["space"], "contribute": "maybe", "consent": "on",
                                       "address": "12 Market Road, Mapusa", "place": "Mapusa"}, follow_redirects=False)
        assert r.status_code == 303, (name, r.status_code, r.text[:300])
        nid = r.headers["location"].split("/start/")[1].rsplit("/values", 1)[0]
        node_of[name] = nid
        web_of[name] = c
        c.post(f"/start/{nid}/values", data={"earn": "5", "horizon": "5", "scope": "5", "means": "5", "risk": "5"})
        c.post(f"/n/{nid}/charter", data={})


def verify(names: list[str]) -> None:
    boss = whatsapp.member_for(BOSS)
    for a in core.applications_of(con, POOL):
        if a["business"] in names and a["status"] != "verified":
            core.verify_application(con, a["id"], boss["id"])
