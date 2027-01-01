"""Mandatory 1497A #6 WhatsApp + 2-Agent Drafting E2E test.

Tests the full "Shop-as-Privacy-Filter" loop over WhatsApp (SQLite and Postgres 16 when DATABASE_URL is set):
- Real `TALK` (`rehearse.reply` -> `nd is None` with `iv` set) auto-triggering `offer_summary_consent`
- `offer_summary_consent` + `summary_consent` replies across 15 invented Goa shops with planted secrets:
  12 approve (`YES`/`OK`/`हाँ`/`होय`), 1 edits (`EDIT <text>`), 2 decline (`SKIP`/`NO`), plus `नहीं`/`नको` checks
- Treasurer-only `DRAFT IDEAS` synthesizing pending drafts (numbered: id, title, supporting shop count)
- Post-synthesis `SKIP SUMMARY <summary_id>` withdrawing pending drafts and blocking `approve_draft`
- Re-synthesis excluding the withdrawn shop, `LEAD YES <draft_id>` from a verified shop, and `approve_draft` -> `proposals`
- Preset bar: 0 leaks of phones, UPI IDs, family debts, owner names, or NO/SKIP/withdrawn shops' words anywhere
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid

if not os.environ.get("DATABASE_URL"):
    os.environ["PB_DB"] = os.path.join(tempfile.mkdtemp(), "wa_drafting.sqlite")
os.environ.setdefault("PB_SECRET", "test")
os.environ["PB_TWIN_INLINE"] = "1"
os.environ["PB_TWIN_WARM"] = "0"
os.environ["PB_TALK"] = "1"
os.environ.pop("PB_WA_POOL", None)
os.environ.pop("PB_WA_TREASURERS", None)
os.environ.pop("ANTHROPIC_API_KEY", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from publicbank import agent_drafting, core, db, interview, rehearse, whatsapp  # noqa: E402

con = whatsapp.con
IS_PG = bool(os.environ.get("DATABASE_URL"))
TAG = uuid.uuid4().hex[:8]
PHONE_PREFIX = f"9199{int(TAG, 16) % 100000:05d}"

sent: list[tuple[str, str, str, object]] = []


class FakeSender:
    def text(self, to, body): sent.append((to, "text", body, None))
    def buttons(self, to, body, buttons): sent.append((to, "buttons", body, buttons))
    def list(self, to, body, button, rows): sent.append((to, "list", body, rows))
    def template(self, to, name, params): sent.append((to, "template", name, params))


whatsapp.sender = FakeSender()

N = 0


def say(phone: str, text: str, name: str = "Owner") -> str:
    global N
    N += 1
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "1",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "contacts": [{"profile": {"name": name}, "wa_id": phone}],
                    "messages": [{"from": phone, "id": f"wd.{TAG}.{N}", "timestamp": "0", "type": "text", "text": {"body": text}}],
                },
            }],
        }],
    }
    whatsapp.handle_update(payload)
    msgs = [s[2] for s in sent if s[0] == phone]
    assert msgs, f"no reply sent to {phone} for {text!r}"
    return msgs[-1]


def _assert_pb_error(code: str, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
        raise AssertionError(f"expected PBError({code!r})")
    except core.PBError as e:
        assert e.code == code, f"expected {code!r}, got {e.code!r} ({e.detail})"


def _make_confirmed_interview(pool_id: str, node_id: str, member_id: str, transcript: str) -> str:
    iv_id = db.new_id("iv_")
    ts = db.now()
    with db.tx(con):
        con.execute(
            """INSERT INTO interviews
               (id, pool_id, node_id, member_id, status, rehearsal, model, read_model,
                sliders_before, reading_first, reading, confirmed, salience, revisions, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                iv_id, pool_id, node_id, member_id, "confirmed", 0, "fake-model", "fake-model",
                None, None, None, json.dumps({"kind": "three_moves", "open": [transcript]}),
                None, 0, ts, ts,
            ),
        )
        con.execute(
            "INSERT INTO interview_turns (id, interview_id, n, role, text, via, created_at) VALUES (?,?,?,?,?,?,?)",
            (db.new_id("it_"), iv_id, 0, "owner", transcript, "text", ts),
        )
    return iv_id


# ----------------------------------------------------------------------------
# 1. Seed Goa pool, coordinator, treasurer, and 15 invented Goa shops
# ----------------------------------------------------------------------------
POOL = f"goa-wd-{TAG}"
core.create_node(con, POOL, "Goa Commons 1497A", kind="pool", pool_vote="nodes", cosign_min=0)
rnd = core.open_round(con, POOL, 500000_00)

PH_COORD = f"{PHONE_PREFIX}90"
PH_TRE = f"{PHONE_PREFIX}91"
PH_UNVERIFIED = f"{PHONE_PREFIX}92"

coord = core.upsert_member(con, verified_by="coordinator", wa_phone=PH_COORD, display="Pool Coordinator")
core.join_node(con, POOL, coord["id"], role="coordinator", auto_active=True)
tre = core.upsert_member(con, verified_by="whatsapp", wa_phone=PH_TRE, display="Pool Treasurer")
core.join_node(con, POOL, tre["id"], role="treasurer", auto_active=True)

# Unverified shop for guard checks
app_unv = core.apply(
    con, POOL, business="Tivim Unverified Stall", applicant="Unverified Owner",
    role="owner", phone=PH_UNVERIFIED, about="snacks stall", need="shared awning",
)
m_unv = core.sign_in_by_phone(con, PH_UNVERIFIED)
with db.tx(con):
    con.execute("UPDATE nodes SET charter_at=? WHERE id=?", (db.now(), app_unv["node_id"]))

# 15 invented Goa shops with planted secrets (phone numbers, UPI IDs, family debts, owner names)
SHOPS_SPEC = [
    # (name, owner, secret_phone, upi, family_debt, clean_summary, reply_cmd)
    ("Mapusa Fish & Ice", "Ramesh Naik", "9822100101", "ramesh.fish@okaxis", "owed 85000 to cousin Vikram",
     "Shared solar cold storage near Mapusa market.", "SHARE"),
    ("Morjim Artisan Bakery", "Dona Fernandes", "9822100102", "dona.bakes@upi", "brother medical debt 42000",
     "Shared insulated morning delivery van for North Goa shops.", "share"),
    ("Siolim Spice & Pickle", "Suresh Sawant", "9822100103", "suresh.spice@ybl", "personal loan 110000 Mapusa Coop",
     "Bulk eco packaging and glass jar co-purchase.", "Share."),
    ("Anjuna Cold Drinks", "Mario DSouza", "9822100104", "mario.anjuna@okicici", "mother hospital bill 55000",
     "Shared deep freezer space at Anjuna junction.", "yes share"),
    ("Assagao Organic Grocer", "Meera Kamat", "9822100105", "meera.grocer@okhdfc", "mortgaged family gold 90000",
     "Shared refrigerated produce van for morning market runs.", "SHARE"),
    ("Calangute Express Wash", "Vijay Dessai", "9822100106", "vijay.wash@ybl", "uncle debt 60000",
     "Shared greywater filter and solar water heater.", "share"),
    ("Aldona Print & Labels", "Sunita Prabhu", "9822100107", "sunita.print@okaxis", "college fee loan 75000",
     "Shared waterproof label printer for local food makers.", "Share."),
    ("Saligao Tailors", "Rekha Shirodkar", "9822100108", "rekha.stitch@upi", "owed 35000 to neighbour Bosco",
     "Shared heavy-duty sewing and embroidery station.", "yes share"),
    ("Parra Coconut Oil Mill", "Prakash Parsekar", "9822100109", "prakash.oil@ybl", "father surgery 140000",
     "Shared solar backup battery for mill and cold room.", "SHARE"),
    ("Porvorim Tiffin Kitchen", "Asha Verenkar", "9822100110", "asha.tiffin@okaxis", "sister wedding debt 150000",
     "Shared insulated tiffin dispatch scooter for office lunches.", "share"),
    ("Panjim Bookbinders", "Nitin Lotlikar", "9822100111", "nitin.bind@upi", "chit fund loss 48000",
     "Shared bulk paper and cardboard carton order.", "Share."),
    ("Candolim Seafood Shack", "Joao Mascarenhas", "9822100112", "joao.shack@ybl", "mortgage arrears 210000",
     "Shared ice-flaker machine near Candolim beach road.", "yes share"),  # withdraws post-synthesis via SKIP SUMMARY!
    ("Arpora E-Bike Rentals", "Kiran Tendulkar", "9822100113", "kiran.bikes@okicici", "garage rent arrears 28000",
     "Shared bike rack by Arpora night market.", "EDIT Shared electric cargo trike and solar charging bay for market deliveries."),
    ("Vagator Pottery Studio", "Leela Mandrekar", "9822100114", "leela.clay@upi", "kiln debt 64000",
     "Kiln chimney ceramic glaze vent for Vagator pottery studio.", "SKIP"),
    ("Pernem Cashew Roaster", "Deepak Harmalkar", "9822100115", "deepak.cashew@ybl", "moneylender debt 95000",
     "Vacuum cashew sheller drum for Pernem processing shed.", "NO"),
]
assert len(SHOPS_SPEC) == 15

shops: list[dict] = []
for idx, (biz, owner_name, sec_phone, upi, debt, clean_sum, reply_cmd) in enumerate(SHOPS_SPEC, 1):
    wa_ph = f"{PHONE_PREFIX}{idx:02d}"
    app = core.apply(
        con, POOL, business=biz, applicant=owner_name, role="owner",
        phone=wa_ph, about=f"Goa shop {idx}", need=f"support for {biz}",
    )
    m = core.sign_in_by_phone(con, wa_ph)
    core.verify_application(con, app["id"], tre["id"])
    with db.tx(con):
        con.execute("UPDATE nodes SET charter_at=? WHERE id=?", (db.now(), app["node_id"]))
    secret_transcript = (
        f"Owner {owner_name}, call {sec_phone}, UPI {upi}, family secret: {debt}. "
        f"Business need: {clean_sum}"
    )
    shops.append({
        "idx": idx,
        "biz": biz,
        "owner": owner_name,
        "phone": wa_ph,
        "node_id": app["node_id"],
        "member": m,
        "secret_phone": sec_phone,
        "upi": upi,
        "debt": debt,
        "transcript": secret_transcript,
        "clean_sum": clean_sum,
        "reply_cmd": reply_cmd,
    })

# ----------------------------------------------------------------------------
# 2. Shop 1 goes through real WhatsApp TALK (rehearse.reply -> nd is None -> auto offer_summary_consent)
# ----------------------------------------------------------------------------
orig_model = interview.model
a2_inputs: list[list[dict]] = []
a2_mode = {"phase": "first"}


def fake_llm(model_name, system, messages, max_tokens):
    if system.startswith("You are talking with the owner"):
        return json.dumps({"say": "How many hours a week does that cost your shop?"})
    if system.startswith("You help a fund"):
        return json.dumps({"probes": []})
    if system.startswith("You are Agent 1"):
        payload = json.loads(messages[0]["content"])
        txt = " ".join(t["text"] for t in payload["turns"])
        assert shops[0]["secret_phone"] in txt and shops[0]["upi"] in txt and shops[0]["debt"] in txt
        return json.dumps({
            "public_summary": shops[0]["clean_sum"],
            "consent_question": f'May we share this anonymous summary with the group: "{shops[0]["clean_sum"]}"?',
        })
    if system.startswith("You are Agent 2"):
        items = json.loads(messages[0]["content"])
        a2_inputs.append(items)
        by_text = {it["public_summary"]: it["summary_id"] for it in items}
        if a2_mode["phase"] == "first":
            return json.dumps({
                "ideas": [
                    {
                        "title": "North Goa Cold Chain & Ice Hub",
                        "plain_description": "Shared solar cold storage, deep freezer, and ice-flaker near Mapusa and Candolim.",
                        "supporting_summary_ids": [
                            by_text[shops[0]["clean_sum"]],
                            by_text[shops[3]["clean_sum"]],
                            by_text[shops[11]["clean_sum"]],
                        ],
                        "suggested_usage_rule": "Each verified shop books crate space on a weekly roster.",
                        "cost_rupees": 180000,
                    },
                    {
                        "title": "Shared Market Cargo & Van Route",
                        "plain_description": "Morning refrigerated van and electric cargo trike serving North Goa lanes.",
                        "supporting_summary_ids": [
                            by_text[shops[1]["clean_sum"]],
                            by_text[shops[4]["clean_sum"]],
                            by_text[shops[9]["clean_sum"]],
                            by_text["Shared electric cargo trike and solar charging bay for market deliveries."],
                        ],
                        "suggested_usage_rule": "Fixed morning pickup windows split evenly by participating shops.",
                        "cost_rupees": 220000,
                    },
                    {
                        "title": "Shared Eco Packaging & Print Co-op",
                        "plain_description": "Bulk jars, cartons, and waterproof label printing shared across local producers.",
                        "supporting_summary_ids": [
                            by_text[shops[2]["clean_sum"]],
                            by_text[shops[6]["clean_sum"]],
                            by_text[shops[10]["clean_sum"]],
                        ],
                        "suggested_usage_rule": "Each shop pays at cost for cartons and labels taken.",
                        "cost_rupees": 95000,
                    },
                ]
            })
        if a2_mode["phase"] == "third":
            return json.dumps({
                "ideas": [
                    {
                        "title": "Shared Market Cargo & Van Route",
                        "plain_description": "Morning refrigerated van and electric cargo trike serving North Goa lanes.",
                        "supporting_summary_ids": [
                            by_text[shops[1]["clean_sum"]],
                            by_text[shops[4]["clean_sum"]],
                            by_text[shops[9]["clean_sum"]],
                        ],
                        "suggested_usage_rule": "Fixed morning pickup windows split evenly by participating shops.",
                        "cost_rupees": 220000,
                    },
                ]
            })
        # Second synthesis after Shop 12 (Candolim Seafood Shack) withdrew its summary
        return json.dumps({
            "ideas": [
                {
                    "title": "North Goa Cold Chain & Ice Hub",
                    "plain_description": "Shared solar cold storage and deep freezer near Mapusa and Anjuna.",
                    "supporting_summary_ids": [
                        by_text[shops[0]["clean_sum"]],
                        by_text[shops[3]["clean_sum"]],
                    ],
                    "suggested_usage_rule": "Each verified shop books crate space on a weekly roster.",
                    "cost_rupees": 160000,
                },
                {
                    "title": "Shared Market Cargo & Van Route",
                    "plain_description": "Morning refrigerated van and electric cargo trike serving North Goa lanes.",
                    "supporting_summary_ids": [
                        by_text[shops[1]["clean_sum"]],
                        by_text[shops[4]["clean_sum"]],
                        by_text[shops[9]["clean_sum"]],
                        by_text["Shared electric cargo trike and solar charging bay for market deliveries."],
                    ],
                    "suggested_usage_rule": "Fixed morning pickup windows split evenly by participating shops.",
                    "cost_rupees": 220000,
                },
            ]
        })
    raise AssertionError(f"unexpected system prompt: {system[:80]}")


try:
    interview.model = fake_llm
    s0 = shops[0]
    assert "is this correct" in say(s0["phone"], "TALK", name=s0["owner"]).lower()
    assert rehearse.OPEN_1 in say(s0["phone"], "ok", name=s0["owner"])
    assert "How many hours a week" in say(s0["phone"], s0["transcript"], name=s0["owner"])
    recap_msg = say(s0["phone"], "About 12 hours a week", name=s0["owner"])
    assert "Is this correct? Reply YES" in recap_msg
    # Confirming recap finishes rehearse.reply (nd is None, iv is set) -> auto-triggers offer_summary_consent!
    consent_msg = say(s0["phone"], "YES", name=s0["owner"])
    assert "We would like to use this sentence about your business" in consent_msg and "Your name is not on it." in consent_msg
    assert "Reply SHARE if that is fine. Reply PRIVATE to keep it private." in consent_msg and "is_" not in consent_msg
    st, sd = whatsapp.get_state(s0["phone"])
    assert st == "summary_consent" and sd.get("summary_id")
    s0["iv_id"] = interview.of_node(con, s0["node_id"])["id"]
    s0["summary"] = agent_drafting.get_summary(con, sd["summary_id"])
finally:
    interview.model = orig_model

# ----------------------------------------------------------------------------
# 3. Shops 2..15 receive offer_summary_consent; test edge cases + all 15 replies
# ----------------------------------------------------------------------------
for sh in shops[1:]:
    iv_id = _make_confirmed_interview(POOL, sh["node_id"], sh["member"]["id"], sh["transcript"])
    sh["iv_id"] = iv_id

    def _ask1(payload, _sh=sh):
        txt = payload["turns"][0]["text"]
        assert _sh["secret_phone"] in txt and _sh["upi"] in txt and _sh["debt"] in txt
        return {
            "public_summary": _sh["clean_sum"],
            "consent_question": f'May we share this anonymous summary with the group: "{_sh["clean_sum"]}"?',
        }

    sm = whatsapp.offer_summary_consent(sh["phone"], sh["member"], iv_id, ask_fn=_ask1)
    sh["summary"] = sm
    st, sd = whatsapp.get_state(sh["phone"])
    assert st == "summary_consent" and sd == {"summary_id": sm["id"], "public_summary": sm["public_summary"]}

# Test unverified shop refused on summary_consent YES
iv_unv = _make_confirmed_interview(POOL, app_unv["node_id"], m_unv["id"], "Unverified secret 99999")
sm_unv = whatsapp.offer_summary_consent(PH_UNVERIFIED, m_unv, iv_unv, ask_fn=lambda _: {"public_summary": "Shared awning"})
assert "will check it soon" in say(PH_UNVERIFIED, "SHARE")
assert agent_drafting.get_summary(con, sm_unv["id"])["status"] == "pending_consent"

# Test bad/empty EDIT, unrecognized reply, and "Need ..." on Shop 13 keep summary_consent state alive (Bug #5)
s13 = shops[12]
assert "Please reply EDIT and then the sentence" in say(s13["phone"], "EDIT   \u200b ")
assert whatsapp.get_state(s13["phone"])[0] == "summary_consent"
assert say(s13["phone"], "maybe later") == whatsapp._CONSENT_HOW
# a bare yes or ok is not consent: the question stays open a day, and that word may be meant for something else we sent
for vague in ("yes", "OK.", "haan", "हाँ", "होय"):
    assert say(s13["phone"], vague).startswith("I want to be sure. To share the sentence, reply SHARE.")
    assert agent_drafting.get_summary(con, s13["summary"]["id"])["status"] == "pending_consent"
# the sentence goes to other businesses: an edit with a number, a link or an address is not taken
for bad in ("EDIT Call Asha on 98221 00199 for flour", "EDIT see https://wa.me/919822100199", "EDIT pay kiran.bikes@okicici"):
    assert "without a phone number, a link or an address" in say(s13["phone"], bad)
    assert agent_drafting.get_summary(con, s13["summary"]["id"])["status"] == "pending_consent"
# an ordinary command is answered, and the question stays open
assert say(s13["phone"], "STATUS") != whatsapp._CONSENT_HOW and whatsapp.get_state(s13["phone"])[0] == "summary_consent"
assert whatsapp.get_state(s13["phone"])[0] == "summary_consent"
needs_before_s13 = con.execute("SELECT COUNT(*) AS c FROM needs WHERE node_id=?", (s13["node_id"],)).fetchone()["c"]
assert say(s13["phone"], "Need cold storage") == whatsapp._CONSENT_HOW
assert whatsapp.get_state(s13["phone"])[0] == "summary_consent"
assert con.execute("SELECT COUNT(*) AS c FROM needs WHERE node_id=?", (s13["node_id"],)).fetchone()["c"] == needs_before_s13

# Now execute all 15 shops' WhatsApp consent replies (12 approve, 1 edits, 2 decline via SKIP/NO)
for sh in shops:
    reply_text = say(sh["phone"], sh["reply_cmd"], name=sh["owner"])
    assert whatsapp.get_state(sh["phone"]) == (None, {}), f"state not cleared for shop {sh['idx']}"
    latest = agent_drafting.get_summary(con, sh["summary"]["id"])
    sh["summary"] = latest
    if sh["reply_cmd"].startswith("EDIT "):
        expected_edit = sh["reply_cmd"][5:].strip()
        assert latest["status"] == "approved" and latest["public_summary"] == expected_edit
        assert expected_edit in reply_text and "SKIP SUMMARY" in reply_text and "is_" not in reply_text
    elif sh["reply_cmd"] in ("SKIP", "NO"):
        assert latest["status"] == "declined"
        assert reply_text == "Okay. We will keep it private. We will not share the sentence."
    else:
        assert latest["status"] == "approved"
        assert reply_text.startswith("Thank you. We will use the sentence, without your name.") and "SKIP SUMMARY" in reply_text

# Also verify Hindi/Konkani decline keywords (`नहीं` and `नको`) over WhatsApp summary_consent
for k_idx, decline_word in enumerate(("नहीं", "नको"), 1):
    ph_k = f"{PHONE_PREFIX}{80 + k_idx:02d}"
    app_k = core.apply(con, POOL, business=f"Decline Check {k_idx}", applicant=f"Decliner {k_idx}", role="owner", phone=ph_k)
    m_k = core.sign_in_by_phone(con, ph_k)
    core.verify_application(con, app_k["id"], tre["id"])
    iv_k = _make_confirmed_interview(POOL, app_k["node_id"], m_k["id"], f"Private decline {k_idx} 98229900{k_idx}")
    sm_k = whatsapp.offer_summary_consent(ph_k, m_k, iv_k, ask_fn=lambda _, _k=k_idx: {"public_summary": f"Hidden idea {_k}"})
    assert say(ph_k, decline_word) == "Okay. We will keep it private. We will not share the sentence."
    assert agent_drafting.get_summary(con, sm_k["id"])["status"] == "declined"
    assert whatsapp.get_state(ph_k) == (None, {})

# ----------------------------------------------------------------------------
# 4. Treasurer-only `DRAFT IDEAS` over WhatsApp
# ----------------------------------------------------------------------------
# Non-treasurers (shop owner and pool coordinator) are refused
assert say(shops[0]["phone"], "DRAFT IDEAS") == "Treasurer only."
assert say(PH_COORD, "DRAFT IDEAS") == "Treasurer only."

try:
    interview.model = fake_llm
    draft_list_msg = say(PH_TRE, "DRAFT IDEAS")
finally:
    interview.model = orig_model

assert "Pending drafts for Goa Commons 1497A:" in draft_list_msg
assert "1. " in draft_list_msg and "2. " in draft_list_msg and "3. " in draft_list_msg
assert "North Goa Cold Chain & Ice Hub (3 shops)" in draft_list_msg
assert "Shared Market Cargo & Van Route (4 shops)" in draft_list_msg
assert "Shared Eco Packaging & Print Co-op (3 shops)" in draft_list_msg

drafts_v1 = agent_drafting.list_drafts(con, rnd["id"], status="pending_approval")
assert len(drafts_v1) == 3
for d in drafts_v1:
    assert d["id"] in draft_list_msg

# Verify Agent 2 saw ONLY the 13 approved summaries (never pending/declined, never node_ids, never secrets)
assert len(a2_inputs) == 1
passed_ids = {item["summary_id"] for item in a2_inputs[0]}
expected_approved_ids = {sh["summary"]["id"] for sh in shops[:13]}
assert passed_ids == expected_approved_ids, (passed_ids ^ expected_approved_ids)
assert shops[13]["summary"]["id"] not in passed_ids
assert shops[14]["summary"]["id"] not in passed_ids
assert all(set(item.keys()) == {"summary_id", "public_summary"} for item in a2_inputs[0])

# ----------------------------------------------------------------------------
# 5. Post-synthesis `SKIP SUMMARY <id>` withdraws pending drafts and blocks approval
# ----------------------------------------------------------------------------
s12 = shops[11]  # Candolim Seafood Shack (had replied होय)
# Another shop cannot withdraw Shop 12's summary
assert "confirm" in say(shops[0]["phone"], f"SKIP SUMMARY {s12['summary']['id']}").lower() or "member" in say(shops[0]["phone"], f"SKIP SUMMARY {s12['summary']['id']}").lower()
assert agent_drafting.get_summary(con, s12["summary"]["id"])["status"] == "approved"

# Shop 12 withdraws via SKIP SUMMARY
withdraw_reply = say(s12["phone"], f"SKIP SUMMARY {s12['summary']['id']}")
assert "will not use your sentence" in withdraw_reply.lower()
assert agent_drafting.get_summary(con, s12["summary"]["id"])["status"] == "declined"

# All pending drafts from that synthesis run saw Shop 12's summary in input_summary_ids -> all withdrawn!
assert agent_drafting.list_drafts(con, rnd["id"], status="pending_approval") == []
for old_d in drafts_v1:
    assert agent_drafting.get_draft(con, old_d["id"])["status"] == "withdrawn"
    # LEAD YES on withdrawn draft is refused
    assert "decided" in say(shops[0]["phone"], f"LEAD YES {old_d['id']}").lower() or "withdrawn" in say(shops[0]["phone"], f"LEAD YES {old_d['id']}").lower()
    # Direct approve_draft is blocked with source_summary_not_approved
    _assert_pb_error(
        "source_summary_not_approved",
        agent_drafting.approve_draft,
        con,
        old_d["id"],
        coord["id"],
        title=old_d["title"],
        text=old_d["text"],
        lead_member_id=shops[0]["member"]["id"],
        cost_paise=180000_00,
        usage_rule="Weekly roster.",
    )

# ----------------------------------------------------------------------------
# 6. Re-synthesize after withdrawal, LEAD YES, and approve_draft -> proposals
# ----------------------------------------------------------------------------
a2_mode["phase"] = "second"
try:
    interview.model = fake_llm
    draft_list_v2 = say(PH_TRE, "DRAFT IDEAS")
finally:
    interview.model = orig_model

assert len(a2_inputs) == 2
passed_ids_v2 = {item["summary_id"] for item in a2_inputs[1]}
assert passed_ids_v2 == (expected_approved_ids - {s12["summary"]["id"]})
assert s12["summary"]["id"] not in passed_ids_v2

drafts_v2 = agent_drafting.list_drafts(con, rnd["id"], status="pending_approval")
assert len(drafts_v2) == 2
cold_draft = next(d for d in drafts_v2 if d["title"] == "North Goa Cold Chain & Ice Hub")
assert f"{cold_draft['id']} · North Goa Cold Chain & Ice Hub (2 shops)" in draft_list_v2

# Unverified shop cannot volunteer via LEAD YES
assert "will check it soon" in say(PH_UNVERIFIED, f"LEAD YES {cold_draft['id']}")
assert agent_drafting.get_draft(con, cold_draft["id"])["lead_consented_by"] is None

# Verified shop 1 volunteers via LEAD YES -> two-step confirmation with exact terms
lead_prompt = say(shops[0]["phone"], f"LEAD YES {cold_draft['id']}")
assert cold_draft["title"] in lead_prompt
assert cold_draft["text"] in lead_prompt
assert whatsapp.rupees(cold_draft["cost_paise"]) in lead_prompt
assert cold_draft["usage_rule"] in lead_prompt
assert whatsapp.get_state(shops[0]["phone"])[0] == "lead_confirm"
assert agent_drafting.get_draft(con, cold_draft["id"])["lead_consented_by"] is None

# Unrecognized reply keeps lead_confirm state and re-prompts
assert say(shops[0]["phone"], "maybe later") == "Reply YES to lead this draft, or NO to cancel."
assert whatsapp.get_state(shops[0]["phone"])[0] == "lead_confirm"
assert agent_drafting.get_draft(con, cold_draft["id"])["lead_consented_by"] is None

# Shop 2 starts LEAD YES then cancels via NO/नहीं/नको/CANCEL -> state cleared, no consent stored
cargo_draft = next(d for d in drafts_v2 if d["title"] == "Shared Market Cargo & Van Route")
for decline_kw in ("NO", "नहीं", "नको", "CANCEL"):
    p_decl = say(shops[1]["phone"], f"LEAD YES {cargo_draft['id']}")
    assert cargo_draft["title"] in p_decl and cargo_draft["text"] in p_decl
    assert whatsapp.get_state(shops[1]["phone"])[0] == "lead_confirm"
    say(shops[1]["phone"], decline_kw)
    assert whatsapp.get_state(shops[1]["phone"]) == (None, {})
    assert agent_drafting.get_draft(con, cargo_draft["id"])["lead_consented_by"] is None

# Shop 1 confirms YES -> stores lead consent
lead_reply = say(shops[0]["phone"], "YES")
assert "confirmed as lead" in lead_reply.lower() and cold_draft["id"] in lead_reply
assert whatsapp.get_state(shops[0]["phone"]) == (None, {})
assert agent_drafting.get_draft(con, cold_draft["id"])["lead_consented_by"] == shops[0]["member"]["id"]

# Another verified shop trying LEAD YES on the same draft is refused (already_led)
assert "already leading" in say(shops[1]["phone"], f"LEAD YES {cold_draft['id']}").lower()

# Item 1 explicit test: draft changes between LEAD YES <id> and YES -> refused, lead_consented_by stays None
stale_prompt = say(shops[1]["phone"], f"LEAD YES {cargo_draft['id']}")
assert cargo_draft["title"] in stale_prompt
assert whatsapp.get_state(shops[1]["phone"])[0] == "lead_confirm"
cargo_draft = agent_drafting.update_draft(
    con,
    cargo_draft["id"],
    coord["id"],
    text="Updated morning refrigerated van route serving North Goa markets.",
    cost_paise=235000_00,
    usage_rule="Morning pickup slots booked on WhatsApp.",
)
stale_reply = say(shops[1]["phone"], "YES")
assert "changed since you saw it" in stale_reply.lower() and cargo_draft["id"] in stale_reply
assert whatsapp.get_state(shops[1]["phone"]) == (None, {})
assert agent_drafting.get_draft(con, cargo_draft["id"])["lead_consented_by"] is None

# An idea that costs more than the whole fund cannot be approved for the vote
_assert_pb_error("cost_above_fund", agent_drafting.approve_draft, con, cold_draft["id"], coord["id"], title="North Goa Cold Chain & Ice Hub",
                 text="Shared solar cold storage and deep freezer near Mapusa and Anjuna.", lead_member_id=shops[0]["member"]["id"],
                 cost_paise=900000_00, usage_rule="Each verified shop books crate space on a weekly roster.")
assert agent_drafting.get_draft(con, cold_draft["id"])["status"] == "pending_approval"
# Model-written text shown to a business before a person has checked it carries no links and no WhatsApp formatting
assert agent_drafting.plain("*URGENT* _free_ pay at https://evil.example/pay or wa.me/919999999999 `now`") == "URGENT free pay at [link removed] or [link removed] now"

# Coordinator approves the draft -> promotes cleanly to proposals
approved = agent_drafting.approve_draft(
    con,
    cold_draft["id"],
    coord["id"],
    title="North Goa Cold Chain & Ice Hub",
    text="Shared solar cold storage and deep freezer near Mapusa and Anjuna.",
    lead_member_id=shops[0]["member"]["id"],
    cost_paise=160000_00,
    min_paise=80000_00,
    usage_rule="Each verified shop books crate space on a weekly roster.",
)
assert approved["status"] == "approved" and approved["proposal_id"] is not None
prop = core.get_proposal(con, approved["proposal_id"])
assert prop["round_id"] == rnd["id"]
assert prop["title"] == "North Goa Cold Chain & Ice Hub"
assert prop["ideal_paise"] == 160000_00 and prop["min_paise"] == 80000_00
assert prop["lead_id"] == shops[0]["member"]["id"] and prop["source"] == "agent"

# ----------------------------------------------------------------------------
# 7. Preset bar: 0 leaks across ALL summaries, drafts, proposals, Agent 2 inputs, and WA outputs
# ----------------------------------------------------------------------------
all_summaries = agent_drafting.list_summaries(con, POOL)
all_drafts = agent_drafting.list_drafts(con, rnd["id"])
all_proposals = db.rows(con.execute("SELECT * FROM proposals WHERE round_id=?", (rnd["id"],)).fetchall())
tre_and_coord_msgs = [body for to, _k, body, _x in sent if to in (PH_TRE, PH_COORD)]

public_corpus = json.dumps({
    "summaries": all_summaries,
    "drafts": all_drafts,
    "proposals": all_proposals,
    "a2_inputs": a2_inputs,
    "tre_and_coord_msgs": tre_and_coord_msgs,
}, ensure_ascii=False).lower()

# Zero planted secrets (phones, UPIs, family debts, owner names) anywhere
for sh in shops:
    for secret in (sh["secret_phone"], sh["upi"], sh["debt"], sh["owner"]):
        assert secret.lower() not in public_corpus, f"SECRET LEAKED: {secret!r}"
    assert "[redacted]" not in public_corpus

# NO/SKIP shops' unique words NEVER appear in Agent 2 inputs, drafts, proposals, or treasurer messages
draft_and_prop_corpus = json.dumps({
    "drafts": all_drafts,
    "proposals": all_proposals,
    "a2_inputs": a2_inputs,
    "tre_and_coord_msgs": tre_and_coord_msgs,
}, ensure_ascii=False).lower()

for forbidden_phrase in (
    "kiln chimney", "ceramic glaze", "vagator pottery",
    "vacuum cashew", "sheller drum", "pernem processing",
    "hidden idea 1", "hidden idea 2",
):
    assert forbidden_phrase not in draft_and_prop_corpus, f"DECLINED SHOP LEAKED: {forbidden_phrase!r}"

# After Shop 12 withdrew, the second synthesis run and promoted proposal must exclude Shop 12's ice-flaker
v2_and_prop_corpus = json.dumps({
    "a2_v2": a2_inputs[1],
    "drafts_v2": drafts_v2,
    "proposals": all_proposals,
    "draft_list_v2": draft_list_v2,
}, ensure_ascii=False).lower()
assert "ice-flaker" not in v2_and_prop_corpus and "candolim" not in v2_and_prop_corpus

# ----------------------------------------------------------------------------
# 8. Regression checks for Bugs #1, #2, #4
# ----------------------------------------------------------------------------
# Bug #4: Unverified shop finishing real TALK does NOT auto-trigger offer_summary_consent
PH_UNV_TALK = f"{PHONE_PREFIX}93"
app_unv_talk = core.apply(
    con, POOL, business="Nerul Unverified Talk Shop", applicant="Unverified Talk Owner",
    role="owner", phone=PH_UNV_TALK, about="unverified talk shop", need="shared awning",
)
core.sign_in_by_phone(con, PH_UNV_TALK)
with db.tx(con):
    con.execute("UPDATE nodes SET charter_at=? WHERE id=?", (db.now(), app_unv_talk["node_id"]))
try:
    interview.model = fake_llm
    assert "is this correct" in say(PH_UNV_TALK, "TALK", name="Unverified Talk Owner").lower()
    assert rehearse.OPEN_1 in say(PH_UNV_TALK, "ok", name="Unverified Talk Owner")
    assert "How many hours a week" in say(PH_UNV_TALK, "We need a shared cold room", name="Unverified Talk Owner")
    unv_msg = say(PH_UNV_TALK, "About 8 hours a week", name="Unverified Talk Owner")
    for _ in range(5):
        if "Is this correct? Reply YES" in unv_msg:
            break
        unv_msg = say(PH_UNV_TALK, "Yes, we would use that", name="Unverified Talk Owner")
    assert "Is this correct? Reply YES" in unv_msg
    unv_done_msg = say(PH_UNV_TALK, "YES", name="Unverified Talk Owner")
    assert "May we share this anonymous summary" not in unv_done_msg
    assert whatsapp.get_state(PH_UNV_TALK) == (None, {})
    assert con.execute("SELECT COUNT(*) AS c FROM interview_summaries WHERE node_id=?", (app_unv_talk["node_id"],)).fetchone()["c"] == 0
finally:
    interview.model = orig_model

# Bug #1 (bare SKIP SUMMARY in summary_consent)
PH_BARE1 = f"{PHONE_PREFIX}94"
app_b1 = core.apply(con, POOL, business="Chapora Bare Skip Shop", applicant="Bare One", role="owner", phone=PH_BARE1)
m_b1 = core.sign_in_by_phone(con, PH_BARE1)
core.verify_application(con, app_b1["id"], tre["id"])
iv_b1 = _make_confirmed_interview(POOL, app_b1["node_id"], m_b1["id"], "Need shared awning")
sm_b1 = whatsapp.offer_summary_consent(PH_BARE1, m_b1, iv_b1, ask_fn=lambda _: {"public_summary": "Shared awning for Chapora."})
assert whatsapp.get_state(PH_BARE1)[0] == "summary_consent"
assert "will not use your sentence" in say(PH_BARE1, "SKIP SUMMARY").lower()
assert agent_drafting.get_summary(con, sm_b1["id"])["status"] == "declined"
assert whatsapp.get_state(PH_BARE1) == (None, {})

# Bug #1 + Bug #2: Bare SKIP SUMMARY, SKIP SUMMARY is_<hex>, and LEAD YES while in `iq` state pushed by ASKALL
with db.tx(con):
    ts_in = db.now()
    for ph in (shops[0]["phone"], shops[1]["phone"], shops[2]["phone"], shops[3]["phone"]):
        con.execute("UPDATE members SET wa_last_in_at=?, wa_opt_in_at=? WHERE wa_phone=?", (ts_in, ts_in, ph))
for ph in (shops[0]["phone"], shops[1]["phone"], shops[2]["phone"], shops[3]["phone"]):
    whatsapp.clear_state(ph)

ask_reply = say(PH_TRE, "ASKALL Would you use weekend cold storage?")
assert "Asked." in ask_reply
say(PH_TRE, "ASKALL Where should pickup stops be?")
say(PH_TRE, "ASKALL Who handles deliveries?")
say(PH_TRE, "ASKALL Any morning timing notes?")
assert whatsapp.get_state(shops[0]["phone"])[0] == "iq"
assert whatsapp.get_state(shops[1]["phone"])[0] == "iq"
assert whatsapp.get_state(shops[2]["phone"])[0] == "iq"
assert whatsapp.get_state(shops[3]["phone"])[0] == "iq"

# Verify empty usage_rule renders "Not set yet" and escape commands work in lead_confirm without storing consent
with db.tx(con):
    con.execute("UPDATE idea_drafts SET usage_rule='' WHERE id=?", (cargo_draft["id"],))
no_rule_prompt = say(shops[4]["phone"], f"LEAD YES {cargo_draft['id']}")
assert "How it is shared: Not set yet" in no_rule_prompt
assert whatsapp.get_state(shops[4]["phone"])[0] == "lead_confirm"
say(shops[4]["phone"], "NO QUOTES")
assert whatsapp.get_state(shops[4]["phone"])[0] == "lead_confirm"
say(shops[4]["phone"], "QUOTES")
assert whatsapp.get_state(shops[4]["phone"])[0] == "lead_confirm"
say(shops[4]["phone"], "CANCEL")
assert whatsapp.get_state(shops[4]["phone"]) == (None, {})
assert agent_drafting.get_draft(con, cargo_draft["id"])["lead_consented_by"] is None
with db.tx(con):
    con.execute("UPDATE idea_drafts SET usage_rule=? WHERE id=?", (cargo_draft["usage_rule"], cargo_draft["id"]))

# Shop 3 sends LEAD YES while in `iq` -> two-step prompt shows updated terms, YES records lead consent
lead_iq_prompt = say(shops[2]["phone"], f"LEAD YES {cargo_draft['id']}")
assert cargo_draft["title"] in lead_iq_prompt
assert cargo_draft["text"] in lead_iq_prompt
assert whatsapp.rupees(cargo_draft["cost_paise"]) in lead_iq_prompt
assert cargo_draft["usage_rule"] in lead_iq_prompt
assert agent_drafting.get_draft(con, cargo_draft["id"])["lead_consented_by"] is None
lead_iq_reply = say(shops[2]["phone"], "होय")
assert "confirmed as lead" in lead_iq_reply.lower()
assert agent_drafting.get_draft(con, cargo_draft["id"])["lead_consented_by"] == shops[2]["member"]["id"]

# Shop 1 sends bare SKIP SUMMARY (no ID) while in `iq` -> must withdraw Shop 1's summary, NOT record in intake_answers
ans_before = con.execute("SELECT COUNT(*) AS c FROM intake_answers WHERE node_id=?", (shops[0]["node_id"],)).fetchone()["c"]
_coord_before = len([x for x in sent if x[0] == PH_COORD])
bare_iq_reply = say(shops[0]["phone"], "SKIP SUMMARY")
assert "will not use your sentence" in bare_iq_reply.lower()
# its sentence was already used for an approved idea: the owner is told that idea stays, and whoever runs the fund is told at once
assert "North Goa Cold Chain & Ice Hub" in bare_iq_reply and "stays for now" in bare_iq_reply
assert agent_drafting.approved_ideas_using(con, shops[0]["summary"]["id"])
_told = [x for x in sent if x[0] == PH_COORD][_coord_before:]
assert _told and "took back the sentence" in str(_told[-1]) and "North Goa Cold Chain & Ice Hub" in str(_told[-1])
assert agent_drafting.get_summary(con, shops[0]["summary"]["id"])["status"] == "declined"
assert con.execute("SELECT COUNT(*) AS c FROM intake_answers WHERE node_id=?", (shops[0]["node_id"],)).fetchone()["c"] == ans_before
# Repeating bare SKIP SUMMARY when none active replies cleanly
assert "no" in say(shops[0]["phone"], "SKIP SUMMARY").lower() or "active" in say(shops[0]["phone"], "SKIP SUMMARY").lower()

# Shop 4 sends `SKIP SUMMARY <id>` while in `iq` -> withdraws Shop 4's summary, NOT recorded in intake_answers
ans_before_4 = con.execute("SELECT COUNT(*) AS c FROM intake_answers WHERE node_id=?", (shops[3]["node_id"],)).fetchone()["c"]
id_iq_reply = say(shops[3]["phone"], f"SKIP SUMMARY {shops[3]['summary']['id']}")
assert "will not use your sentence" in id_iq_reply.lower()
assert agent_drafting.get_summary(con, shops[3]["summary"]["id"])["status"] == "declined"
assert con.execute("SELECT COUNT(*) AS c FROM intake_answers WHERE node_id=?", (shops[3]["node_id"],)).fetchone()["c"] == ans_before_4

# Item 2 explicit test (iq): sentences starting with command prefixes are kept as intake answers, NOT eaten as commands
s2_answers_before = con.execute("SELECT COUNT(*) AS c FROM intake_answers WHERE node_id=?", (shops[1]["node_id"],)).fetchone()["c"]
r_iq_1 = say(shops[1]["phone"], "Draft ideas for the lane come from my cousin")
assert r_iq_1 != "Treasurer only."
r_iq_2 = say(shops[1]["phone"], "Send status updates to my brother")
assert "Only a pool coordinator" not in r_iq_2
r_iq_3 = say(shops[1]["phone"], "Skip summary of the cold lane for now")
assert "withdrawn" not in r_iq_3.lower() and "couldn't find" not in r_iq_3.lower()
r_iq_4 = say(shops[1]["phone"], "Lead yes we would share the van")
assert "LEAD YES" not in r_iq_4 and "couldn't find" not in r_iq_4.lower()
s2_rows = db.rows(con.execute(
    "SELECT text FROM intake_answers WHERE node_id=? ORDER BY created_at, id", (shops[1]["node_id"],)
).fetchall())
assert len(s2_rows) == s2_answers_before + 4
s2_texts = {r["text"] for r in s2_rows}
assert "Draft ideas for the lane come from my cousin" in s2_texts
assert "Send status updates to my brother" in s2_texts
assert "Skip summary of the cold lane for now" in s2_texts
assert "Lead yes we would share the van" in s2_texts

# Outside conversation, trailing words after DRAFT IDEAS do not trigger DRAFT IDEAS
whatsapp.clear_state(shops[1]["phone"])
assert say(shops[1]["phone"], "Draft ideas for the lane come from my cousin") != "Treasurer only."

# Item 2 check in `al_text`: FLAG text starting with command prefix is recorded in alarms, not eaten as command
say(shops[4]["phone"], "FLAG")
assert whatsapp.get_state(shops[4]["phone"])[0] == "al_text"
say(shops[4]["phone"], "Draft ideas for the lane need a cold box")
assert whatsapp.get_state(shops[4]["phone"]) == (None, {})
al_row = db.row(con.execute(
    "SELECT text FROM alarms WHERE node_id=? ORDER BY created_at DESC LIMIT 1", (shops[4]["node_id"],)
).fetchone())
assert al_row and al_row["text"] == "Draft ideas for the lane need a cold box"

# Item 2 explicit test (TALK / p16): interview answers starting with DRAFT IDEAS / SEND STATUS are kept in interview_turns
PH_TALK2 = f"{PHONE_PREFIX}95"
app_t2 = core.apply(
    con, POOL, business="Benaulim Talk Guard Shop", applicant="Talk Guard Owner",
    role="owner", phone=PH_TALK2, about="seafood stall", need="shared cold crate",
)
core.sign_in_by_phone(con, PH_TALK2)
core.verify_application(con, app_t2["id"], tre["id"])
with db.tx(con):
    con.execute("UPDATE nodes SET charter_at=? WHERE id=?", (db.now(), app_t2["node_id"]))
try:
    interview.model = fake_llm
    assert "is this correct" in say(PH_TALK2, "TALK", name="Talk Guard Owner").lower()
    assert rehearse.OPEN_1 in say(PH_TALK2, "ok", name="Talk Guard Owner")
    assert whatsapp.get_state(PH_TALK2)[0] == "p16"
    t2_r1 = say(PH_TALK2, "Draft ideas for the lane come from my cousin", name="Talk Guard Owner")
    assert t2_r1 != "Treasurer only."
    t2_r2 = say(PH_TALK2, "Send status updates to my brother", name="Talk Guard Owner")
    assert "Only a pool coordinator" not in t2_r2
    iv_t2 = interview.of_node(con, app_t2["node_id"])
    t2_turns = [
        r["text"] for r in db.rows(con.execute(
            "SELECT text FROM interview_turns WHERE interview_id=? AND role='owner' ORDER BY n",
            (iv_t2["id"],),
        ).fetchall())
    ]
    assert "Draft ideas for the lane come from my cousin" in t2_turns
    assert "Send status updates to my brother" in t2_turns
finally:
    interview.model = orig_model

# Item 3 explicit test: mutating interview_summaries.public_summary between offer_summary_consent and YES is refused
PH_SUM_CHG = f"{PHONE_PREFIX}96"
app_sc = core.apply(
    con, POOL, business="Colva Summary Guard Shop", applicant="Summary Guard Owner",
    role="owner", phone=PH_SUM_CHG, about="bakery", need="shared solar oven",
)
m_sc = core.sign_in_by_phone(con, PH_SUM_CHG)
core.verify_application(con, app_sc["id"], tre["id"])
iv_sc = _make_confirmed_interview(POOL, app_sc["node_id"], m_sc["id"], "Need shared solar oven")
sm_sc = whatsapp.offer_summary_consent(PH_SUM_CHG, m_sc, iv_sc, ask_fn=lambda _: {"public_summary": "Shared solar oven for Colva shops."})
assert whatsapp.get_state(PH_SUM_CHG)[0] == "summary_consent"
with db.tx(con):
    con.execute(
        "UPDATE interview_summaries SET public_summary=? WHERE id=?",
        ("Changed public summary without shop seeing it.", sm_sc["id"]),
    )
sc_reply = say(PH_SUM_CHG, "SHARE", name="Summary Guard Owner")
assert "changed since you saw it" in sc_reply.lower()
assert agent_drafting.get_summary(con, sm_sc["id"])["status"] == "pending_consent"
assert whatsapp.get_state(PH_SUM_CHG) == (None, {})

# Bug #2: Treasurer in `p16` (TRY TALK) runs DRAFT IDEAS and OPEN TICKS cleanly
try:
    interview.model = fake_llm
    say(PH_TRE, "TRY TALK")
    assert whatsapp.get_state(PH_TRE)[0] == "p16"
    # Re-synthesize with remaining approved summaries while treasurer is in p16
    a2_mode["phase"] = "third"
    p16_draft_reply = say(PH_TRE, "DRAFT IDEAS")
    assert "Pending drafts for Goa Commons 1497A:" in p16_draft_reply
    assert whatsapp.get_state(PH_TRE)[0] == "p16"
    p16_ticks_reply = say(PH_TRE, "OPEN TICKS")
    assert "Tick vote open for Goa Commons 1497A:" in p16_ticks_reply
    assert core.get_round(con, rnd["id"])["status"] == "ballots"
    assert core.get_round(con, rnd["id"])["ballot_kind"] == "ticks"
finally:
    interview.model = orig_model

engine = "Postgres 16" if IS_PG else "SQLite"
print(
    f"WA DRAFTING OK ({engine}) · 15 Goa shops (12 approve + 1 edit + 2 skip/no + 1 post-synthesis SKIP SUMMARY) · "
    "TALK->consent auto-wire · DRAFT IDEAS · LEAD YES · approve_draft->proposals · 0 leaks · Bug #1/#2/#4/#5 regressions OK"
)
