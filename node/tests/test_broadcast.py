"""Release 2 tests: YES/NO answer classifier hardening, approval-gated idempotent WhatsApp broadcast,
not-configured/refused retryable failures, ReadTimeout -> needs_check, resolve_needs_check,
crash-after-send, and 2 concurrent runs (SQLite and Postgres 16)."""
import os
import sys
import tempfile
import threading

if not os.environ.get("DATABASE_URL"):
    os.environ["PB_DB"] = os.path.join(tempfile.mkdtemp(), "b.sqlite")
os.environ.setdefault("PB_SECRET", "test")
os.environ["PB_TWIN_INLINE"] = "1"
os.environ["PB_TWIN_WARM"] = "0"
os.environ["PB_WA_PROVIDER"] = "meta"
os.environ["PB_WA_TOKEN"] = "graph-token"
os.environ["PB_WA_PHONE_ID"] = "1"
os.environ.pop("ANTHROPIC_API_KEY", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import httpx  # noqa: E402
from publicbank import broadcast, core, db, interview, rehearse, whatsapp  # noqa: E402

con = whatsapp.con
TAG = db.new_id("t_")
IS_PG = bool(os.environ.get("DATABASE_URL"))

# ----------------------------------------------------------------------------
# 1. All 30+ YES / NO / UNCLEAR phrases + AI classifier seam
# ----------------------------------------------------------------------------
YES_PHRASES = [
    "yes",
    "हाँ",
    "होय",
    "✅",
    "haan zaroor",
    "yes, no problem",
    "haan koi baat nahi",
    "sure, no issue",
    "haan na",
    "ha na, why not",
    "no worries",
    "no doubt",
    "no objection",
    "no, why not",
    "nahi nahi, zaroor",
]
NO_PHRASES = [
    "no",
    "No, we already have one",
    "bilkul nahi",
    "ji nahi",
    "बिल्कुल नहीं",
    "जी नहीं",
    "नको",
    "नक्को",
    "नाही",
    "नहीं",
    "nahi ji",
    "na re",
]
HEDGE_PHRASES = [
    "maybe",
    "nobody knows",
    "ho sakta hai",
    "ha but not now",
    "yes if cheap",
    "ha, dekhte hain",
    "yes but don't",
    "yes i won't",
    "होय, नको",
    "depends who runs it",
    "Yes, if someone local runs it",
    "haan lekin baad mein",
    "haan magar baad mein",
    "haan par baad mein",
    "हाँ लेकिन बाद में",
    "हाँ मगर बाद में",
    "हाँ पर बाद में",
]
assert len(YES_PHRASES) + len(NO_PHRASES) + len(HEDGE_PHRASES) >= 30

for p in YES_PHRASES:
    assert rehearse._answer(p) == "yes", f"expected yes for {p!r}, got {rehearse._answer(p)!r}"
for p in NO_PHRASES:
    assert rehearse._answer(p) == "no", f"expected no for {p!r}, got {rehearse._answer(p)!r}"
for p in HEDGE_PHRASES:
    assert rehearse._answer(p) == "unclear", f"expected unclear on 1st try for {p!r}, got {rehearse._answer(p)!r}"

# Conditional yes passes on second try (allow_conditional_yes=True), while real hedges/contradictions stay unclear
assert rehearse._answer("yes if cheap", allow_conditional_yes=True) == "yes"
assert rehearse._answer("Yes, if someone local runs it", allow_conditional_yes=True) == "yes"
for stay_unclear in (
    "ho sakta hai",
    "ha but not now",
    "ha, dekhte hain",
    "yes but don't",
    "yes i won't",
    "होय, नको",
    "haan lekin baad mein",
    "haan magar baad mein",
    "haan par baad mein",
):
    assert rehearse._answer(stay_unclear, allow_conditional_yes=True) == "unclear", stay_unclear

# Ambiguous "no <word>" multi-word replies stay unclear offline and go to the AI seam when available
assert rehearse._answer("no idea") == "unclear"
assert rehearse._answer("no thanks") == "unclear"

# AI classifier seam via interview._ask
ai_prompts: list[str] = []
ai_fail = {"on": False}
orig_model = interview.model


def fake_classifier(model_name, system, messages, max_tokens):
    ai_prompts.append(messages[0]["content"])
    if ai_fail["on"]:
        raise RuntimeError("ai down")
    txt = messages[0]["content"].lower()
    if "bakery" in txt:
        return '{"answer": "yes"}'
    if "bought one" in txt or "no thanks" in txt:
        return '{"answer": "no"}'
    return '{"answer": "unclear"}'


try:
    interview.model = fake_classifier
    assert rehearse._answer("Count our bakery in, customers ask daily", con=con, who="m_test") == "yes"
    assert rehearse._answer("Already bought one last month", con=con, who="m_test") == "no"
    assert rehearse._answer("Ask my partner tomorrow", con=con, who="m_test") == "unclear"
    assert rehearse._answer("no thanks", con=con, who="m_test") == "no"
    assert rehearse._answer("no idea", con=con, who="m_test") == "unclear"
    assert len(ai_prompts) == 5
    ai_fail["on"] = True
    assert rehearse._answer("bilkul nahi", con=con, who="m_test") == "no"
    assert rehearse._answer("Ask my partner tomorrow", con=con, who="m_test") == "unclear"
finally:
    interview.model = orig_model

# ----------------------------------------------------------------------------
# Fixture: pool, treasurer, 3 shops (2 verified, 1 unverified), 1 opted-out shop
# ----------------------------------------------------------------------------
POOL = f"pool-{TAG}"
core.create_node(con, POOL, "Goa Test Commons", kind="pool", pool_vote="nodes", cosign_min=2)
tre = core.upsert_member(con, verified_by="coordinator", telegram_id=int(db.new_id("")[:8], 16), display="Treasurer")
core.join_node(con, POOL, tre["id"], role="treasurer", auto_active=True)

p1 = f"9198{int(TAG[2:6], 16) % 10000:04d}0001"
p2 = f"9198{int(TAG[2:6], 16) % 10000:04d}0002"
p3 = f"9198{int(TAG[2:6], 16) % 10000:04d}0003"
p4 = f"9198{int(TAG[2:6], 16) % 10000:04d}0004"
p1_new = f"9198{int(TAG[2:6], 16) % 10000:04d}0099"

a1 = core.apply(con, POOL, business="Mandrem Tailors", applicant="Rekha", role="owner", phone=p1, need="Scooter")
core.verify_application(con, a1["id"], tre["id"])
m1 = core.sign_in_by_phone(con, p1)

a2 = core.apply(con, POOL, business="Morjim Bakery", applicant="Joao", role="owner", phone=p2, need="Oven")
core.verify_application(con, a2["id"], tre["id"])
m2 = core.sign_in_by_phone(con, p2)

a3 = core.apply(con, POOL, business="Unverified Cafe", applicant="Sam", role="owner", phone=p3, need="Chairs")
# a3 deliberately not verified

a4 = core.apply(con, POOL, business="Stopped Shop", applicant="Nina", role="owner", phone=p4, need="Signs")
core.verify_application(con, a4["id"], tre["id"])
m4 = core.sign_in_by_phone(con, p4)
with db.tx(con):
    con.execute("UPDATE members SET wa_opt_in_at=NULL, wa_last_in_at=? WHERE id=?", (db.now() - 10, m4["id"]))

N1, N2, N3, N4 = a1["node_id"], a2["node_id"], a3["node_id"], a4["node_id"]


def welcome_params(r):
    return [r["member"]["display"], r["node"]["name"], "Goa Test Commons", "5,00,000"]


# ----------------------------------------------------------------------------
# 2. Template & param count validation + dry-run default + approval_hash + phone change refusal
# ----------------------------------------------------------------------------
for bad_call in (
    lambda: broadcast.run(con, POOL, f"c_{TAG}_bad1", "no_such_template", ["x"]),
    lambda: broadcast.run(con, POOL, f"c_{TAG}_bad2", "commons_welcome", ["only_one"]),
    lambda: broadcast.run(con, POOL, f"c_{TAG}_bad3", "commons_swap", ["a", "b"]),
):
    try:
        bad_call()
        raise AssertionError("expected PBError")
    except core.PBError:
        pass

sent_calls: list[tuple] = []
sent_lock = threading.Lock()


class RecordingSender:
    def __init__(self, mode="ok"):
        self.mode = mode

    def template_full(self, to, name, components):
        with sent_lock:
            sent_calls.append((to, name, components))
        if self.mode == "refused":
            return ("refused", f"template rejected for {to}")
        return {"messages": [{"id": "wamid.1"}]}


whatsapp.sender = RecordingSender()
whatsapp.TOKEN = "graph-token"
whatsapp.PHONE_ID = "1"

camp_gate = f"gate-{TAG}"
dry = broadcast.run(con, POOL, camp_gate, "commons_welcome", welcome_params)
assert dry["dry_run"] is True and dry["recipients"] == 2 and len(sent_calls) == 0
assert {x["node_id"] for x in dry["items"]} == {N1, N2}
assert con.execute("SELECT COUNT(*) AS c FROM broadcast_log WHERE campaign=?", (camp_gate,)).fetchone()["c"] == 0

for bad_live in (
    lambda: broadcast.run(con, POOL, camp_gate, "commons_welcome", welcome_params, dry_run=False),
    lambda: broadcast.run(con, POOL, camp_gate, "commons_welcome", welcome_params, dry_run=False, approved_by=m1["id"], approval_hash=dry["approval_hash"]),
    lambda: broadcast.run(con, POOL, camp_gate, "commons_welcome", welcome_params, dry_run=False, approved_by=tre["id"]),
    lambda: broadcast.run(con, POOL, camp_gate, "commons_welcome", welcome_params, dry_run=False, approved_by=tre["id"], approval_hash="0" * 64),
):
    try:
        bad_live()
        raise AssertionError("expected approval/auth refusal")
    except core.PBError:
        pass
assert len(sent_calls) == 0

# Phone changes after dry-run -> old approval_hash refused!
with db.tx(con):
    con.execute("UPDATE members SET wa_phone=? WHERE id=?", (p1_new, m1["id"]))
try:
    broadcast.run(con, POOL, camp_gate, "commons_welcome", welcome_params, dry_run=False, approved_by=tre["id"], approval_hash=dry["approval_hash"])
    raise AssertionError("expected approval_mismatch after phone change")
except core.PBError as e:
    assert e.code == "approval_mismatch"
assert len(sent_calls) == 0

# Restore p1 for remaining tests
with db.tx(con):
    con.execute("UPDATE members SET wa_phone=? WHERE id=?", (p1, m1["id"]))

# Payloads are included in dry-run preview and approval_hash (mismatched payloads refused)
camp_pl = f"pl-{TAG}"
pl_a = {"use:{pid}:y": "use:propA:y", "use:{pid}:n": "use:propA:n"}
pl_b = {"use:{pid}:y": "use:propB:y", "use:{pid}:n": "use:propB:n"}
dry_pl = broadcast.run(
    con, POOL, camp_pl, "commons_draft",
    lambda r: [r["member"]["display"], r["node"]["name"], "Scooter", "50,000"],
    node_ids=[N1], payloads=pl_a,
)
assert dry_pl["items"][0]["payloads"] == pl_a
try:
    broadcast.run(
        con, POOL, camp_pl, "commons_draft",
        lambda r: [r["member"]["display"], r["node"]["name"], "Scooter", "50,000"],
        node_ids=[N1], payloads=pl_b, dry_run=False, approved_by=tre["id"], approval_hash=dry_pl["approval_hash"],
    )
    raise AssertionError("expected approval_mismatch when payloads change")
except core.PBError as e:
    assert e.code == "approval_mismatch"
assert len(sent_calls) == 0
res_pl = broadcast.run(
    con, POOL, camp_pl, "commons_draft",
    lambda r: [r["member"]["display"], r["node"]["name"], "Scooter", "50,000"],
    node_ids=[N1], payloads=pl_a, dry_run=False, approved_by=tre["id"], approval_hash=dry_pl["approval_hash"],
)
assert res_pl["sent"] == 1 and len(sent_calls) == 1
sent_calls.clear()

# ----------------------------------------------------------------------------
# 3. WhatsApp NOT configured -> retryable 'failed' (NOT needs_check), then configured -> sends cleanly
# ----------------------------------------------------------------------------
camp_cfg = f"cfg-{TAG}"
dry_cfg = broadcast.run(con, POOL, camp_cfg, "commons_welcome", welcome_params)
whatsapp.TOKEN = ""
assert not whatsapp.configured()
res_unconf = broadcast.run(con, POOL, camp_cfg, "commons_welcome", welcome_params, dry_run=False, approved_by=tre["id"], approval_hash=dry_cfg["approval_hash"])
assert res_unconf["failed"] == 2 and res_unconf["sent"] == 0 and res_unconf["unknown"] == 0 and res_unconf["needs_check"] == 0
assert len(sent_calls) == 0

# Also sender returning ('refused', reason) -> retryable 'failed'
whatsapp.TOKEN = "graph-token"
whatsapp.sender = RecordingSender(mode="refused")
camp_ref = f"ref-{TAG}"
dry_ref = broadcast.run(con, POOL, camp_ref, "commons_welcome", welcome_params)
res_ref = broadcast.run(con, POOL, camp_ref, "commons_welcome", welcome_params, dry_run=False, approved_by=tre["id"], approval_hash=dry_ref["approval_hash"])
assert res_ref["failed"] == 2 and res_ref["needs_check"] == 0
sent_calls.clear()

# Now WhatsApp is configured and working -> retry camp_cfg and camp_ref -> sends cleanly
whatsapp.sender = RecordingSender(mode="ok")
res_ok = broadcast.run(con, POOL, camp_cfg, "commons_welcome", welcome_params, dry_run=False, approved_by=tre["id"], approval_hash=dry_cfg["approval_hash"])
assert res_ok["sent"] == 2 and res_ok["failed"] == 0 and res_ok["needs_check"] == 0 and len(sent_calls) == 2

# Re-running camp_cfg is idempotent (0 new sends)
res_idem = broadcast.run(con, POOL, camp_cfg, "commons_welcome", welcome_params, dry_run=False, approved_by=tre["id"], approval_hash=dry_cfg["approval_hash"])
assert res_idem["sent"] == 0 and res_idem["skipped"] == 2 and len(sent_calls) == 2

# ----------------------------------------------------------------------------
# 4. Real whatsapp.send_template + httpx.ReadTimeout -> 1 send + needs_check=1 + scrubbed phone
# ----------------------------------------------------------------------------
sent_calls.clear()


class TimeoutHttpClient:
    def post(self, url, headers=None, json=None):
        to = (json or {}).get("to", "")
        with sent_lock:
            sent_calls.append((to, url, json))
        if to == p1:
            raise httpx.ReadTimeout(f"read timeout sending to {p1}")

        class Resp:
            def raise_for_status(self): pass
            def json(self): return {"messages": [{"id": "wamid.ok"}]}
        return Resp()


whatsapp.sender = whatsapp.GraphSender(client=TimeoutHttpClient())
camp_to = f"to-{TAG}"
dry_to = broadcast.run(con, POOL, camp_to, "commons_swap", lambda r: [r["node"]["name"]])
res_to = broadcast.run(con, POOL, camp_to, "commons_swap", lambda r: [r["node"]["name"]], dry_run=False, approved_by=tre["id"], approval_hash=dry_to["approval_hash"])
assert res_to["sent"] == 1 and res_to["unknown"] == 1 and res_to["needs_check"] == 1, res_to
assert len(sent_calls) == 2

# Never auto-resent on re-run
res_to2 = broadcast.run(con, POOL, camp_to, "commons_swap", lambda r: [r["node"]["name"]], dry_run=False, approved_by=tre["id"], approval_hash=dry_to["approval_hash"])
assert res_to2["sent"] == 0 and res_to2["skipped"] == 2 and res_to2["needs_check"] == 1 and len(sent_calls) == 2

# Direct exception path in broadcast (scrubs phone from detail)
orig_send_tpl = whatsapp.send_template


def raising_send_template(phone, name, params, **kw):
    raise httpx.ReadTimeout(f"socket timeout for +{phone} ({phone})")


camp_scrub = f"scrub-{TAG}"
dry_scrub = broadcast.run(con, POOL, camp_scrub, "commons_swap", lambda r: [r["node"]["name"]], node_ids=[N1])
try:
    whatsapp.send_template = raising_send_template
    res_scrub = broadcast.run(con, POOL, camp_scrub, "commons_swap", lambda r: [r["node"]["name"]], node_ids=[N1],
                              dry_run=False, approved_by=tre["id"], approval_hash=dry_scrub["approval_hash"])
    assert res_scrub["unknown"] == 1 and res_scrub["needs_check"] == 1
    nc_rows = broadcast.needs_check(con, POOL, camp_scrub)
    assert len(nc_rows) == 1 and p1 not in (nc_rows[0]["detail"] or "") and "[phone]" in (nc_rows[0]["detail"] or "")
finally:
    whatsapp.send_template = orig_send_tpl

# ----------------------------------------------------------------------------
# 5. resolve_needs_check: both 'sent' and 'retry' + auth checks
# ----------------------------------------------------------------------------
for bad_res in (
    lambda: broadcast.resolve_needs_check(con, POOL, camp_to, N1, actor_member_id=m1["id"], outcome="sent"),
    lambda: broadcast.resolve_needs_check(con, POOL, camp_to, N1, actor_member_id=tre["id"], outcome="ignore"),
):
    try:
        bad_res()
        raise AssertionError("expected resolve_needs_check refusal")
    except core.PBError:
        pass

# Resolve camp_to N1 as 'sent'
r_sent = broadcast.resolve_needs_check(con, POOL, camp_to, N1, actor_member_id=tre["id"], outcome="sent")
assert r_sent["status"] == "sent" and r_sent["resolved_by"] == tre["id"]
assert broadcast.needs_check(con, POOL, camp_to) == []

# Real HTTP 4xx -> ('refused', ...) -> retryable 'failed'; HTTP 5xx -> 'unknown' (needs_check)
class HttpStatusClient:
    def __init__(self, status_code: int):
        self.status_code = status_code

    def post(self, url, headers=None, json=None):
        req = httpx.Request("POST", url)
        return httpx.Response(self.status_code, request=req, text=f"err_{self.status_code}")


whatsapp.sender = whatsapp.GraphSender(client=HttpStatusClient(400))
camp_4xx = f"h400-{TAG}"
dry_4xx = broadcast.run(con, POOL, camp_4xx, "commons_swap", lambda r: [r["node"]["name"]], node_ids=[N1])
res_4xx = broadcast.run(con, POOL, camp_4xx, "commons_swap", lambda r: [r["node"]["name"]], node_ids=[N1],
                        dry_run=False, approved_by=tre["id"], approval_hash=dry_4xx["approval_hash"])
assert res_4xx["failed"] == 1 and res_4xx["unknown"] == 0 and res_4xx["needs_check"] == 0

whatsapp.sender = whatsapp.GraphSender(client=HttpStatusClient(503))
camp_5xx = f"h503-{TAG}"
dry_5xx = broadcast.run(con, POOL, camp_5xx, "commons_swap", lambda r: [r["node"]["name"]], node_ids=[N1])
res_5xx = broadcast.run(con, POOL, camp_5xx, "commons_swap", lambda r: [r["node"]["name"]], node_ids=[N1],
                        dry_run=False, approved_by=tre["id"], approval_hash=dry_5xx["approval_hash"])
assert res_5xx["unknown"] == 1 and res_5xx["failed"] == 0 and res_5xx["needs_check"] == 1

# Resolve camp_scrub N1 as 'retry', then re-run broadcast cleanly
whatsapp.sender = RecordingSender(mode="ok")
sent_calls.clear()
r_retry = broadcast.resolve_needs_check(con, POOL, camp_scrub, N1, actor_member_id=tre["id"], outcome="retry")
assert r_retry["status"] == "failed" and r_retry["resolved_by"] == tre["id"]
res_retried = broadcast.run(con, POOL, camp_scrub, "commons_swap", lambda r: [r["node"]["name"]], node_ids=[N1],
                            dry_run=False, approved_by=tre["id"], approval_hash=dry_scrub["approval_hash"])
assert res_retried["sent"] == 1 and res_retried["needs_check"] == 0 and len(sent_calls) == 1

# ----------------------------------------------------------------------------
# 6. Crash-after-send: row stuck in 'sending' is never double-sent, refuses retry while <60s in flight,
# and allows retry once >=60s old
# ----------------------------------------------------------------------------
camp_crash = f"crash-{TAG}"
dry_crash = broadcast.run(con, POOL, camp_crash, "commons_swap", lambda r: [r["node"]["name"]], node_ids=[N1])
with db.tx(con):
    con.execute(
        "INSERT INTO broadcast_log (campaign,node_id,phone,template,status,approved_by,resolved_by,detail,sent_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (camp_crash, N1, p1, "commons_swap", "sending", tre["id"], None, None, db.now()),
    )
sent_calls.clear()
res_crash = broadcast.run(con, POOL, camp_crash, "commons_swap", lambda r: [r["node"]["name"]], node_ids=[N1],
                          dry_run=False, approved_by=tre["id"], approval_hash=dry_crash["approval_hash"])
assert res_crash["sent"] == 0 and res_crash["skipped"] == 1 and res_crash["needs_check"] == 1 and len(sent_calls) == 0
try:
    broadcast.resolve_needs_check(con, POOL, camp_crash, N1, actor_member_id=tre["id"], outcome="retry")
    raise AssertionError("expected send_in_flight refusal")
except core.PBError as e:
    assert e.code == "send_in_flight"
with db.tx(con):
    con.execute("UPDATE broadcast_log SET sent_at=? WHERE campaign=? AND node_id=?", (db.now() - 61, camp_crash, N1))
r_crash_retry = broadcast.resolve_needs_check(con, POOL, camp_crash, N1, actor_member_id=tre["id"], outcome="retry")
assert r_crash_retry["status"] == "failed"

# ----------------------------------------------------------------------------
# 7. Two concurrent runs (real Postgres 16 when DATABASE_URL is set; SQLite otherwise)
# ----------------------------------------------------------------------------
camp_conc = f"conc-{TAG}"
dry_conc = broadcast.run(con, POOL, camp_conc, "commons_swap", lambda r: [r["node"]["name"]])
sent_calls.clear()
barrier = threading.Barrier(2)
results: list[dict] = []
errors: list[BaseException] = []


def worker():
    wcon = db.connect() if IS_PG else con
    try:
        barrier.wait(timeout=10)
        r = broadcast.run(
            wcon, POOL, camp_conc, "commons_swap", lambda rec: [rec["node"]["name"]],
            dry_run=False, approved_by=tre["id"], approval_hash=dry_conc["approval_hash"],
        )
        with sent_lock:
            results.append(r)
    except BaseException as e:
        with sent_lock:
            errors.append(e)


t1 = threading.Thread(target=worker)
t2 = threading.Thread(target=worker)
t1.start(); t2.start()
t1.join(timeout=15); t2.join(timeout=15)
assert not errors, errors
assert len(results) == 2
assert sum(r["sent"] for r in results) == 2
assert sum(r["skipped"] for r in results) == 2
assert broadcast.needs_check(con, POOL, camp_conc) == []
assert len(sent_calls) == 2 and {c[0] for c in sent_calls} == {p1, p2}

engine = "Postgres 16" if IS_PG else "SQLite"
phrase_n = len(YES_PHRASES) + len(NO_PHRASES) + len(HEDGE_PHRASES)
print(f"BROADCAST OK ({engine}) · {phrase_n} yes/no/unclear phrases · AI seam · approval_hash & phone-change refusal · "
      "unconfigured/refused -> retryable failed · ReadTimeout -> needs_check=1 & scrubbed phone · "
      "resolve sent & retry · crash-after-send · 2 concurrent runs exact-once")
