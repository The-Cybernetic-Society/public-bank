"""WhatsApp SEND ... treasurer broadcast command tests via whatsapp.on_text (SQLite and Postgres 16)."""
import os
import re
import sys
import tempfile

if not os.environ.get("DATABASE_URL"):
    os.environ["PB_DB"] = os.path.join(tempfile.mkdtemp(), "wa_b.sqlite")
os.environ.setdefault("PB_SECRET", "test")
os.environ["PB_TWIN_INLINE"] = "1"
os.environ["PB_TWIN_WARM"] = "0"
os.environ["PB_WA_PROVIDER"] = "meta"
os.environ["PB_WA_TOKEN"] = "graph-token"
os.environ["PB_WA_PHONE_ID"] = "1"
os.environ.pop("ANTHROPIC_API_KEY", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import httpx  # noqa: E402
from publicbank import core, db, whatsapp  # noqa: E402

con = whatsapp.con
TAG = db.new_id("wb_")
IS_PG = bool(os.environ.get("DATABASE_URL"))

texts: list[tuple[str, str]] = []
tpls: list[tuple[str, str, list[dict]]] = []


class FakeSender:
    def text(self, to, body):
        texts.append((to, body))

    def template_full(self, to, name, components):
        tpls.append((to, name, components))
        return {"messages": [{"id": "wamid.test"}]}


whatsapp.sender = FakeSender()
whatsapp.TOKEN = "graph-token"
whatsapp.PHONE_ID = "1"

# ----------------------------------------------------------------------------
# Fixture: pool, treasurer, 2 verified invented shops, 1 unverified, 1 opted-out
# ----------------------------------------------------------------------------
POOL = f"pool-{TAG}"
core.create_node(con, POOL, "Mapusa Test Commons", kind="pool", pool_vote="nodes", cosign_min=2)
tre = core.upsert_member(con, verified_by="coordinator", telegram_id=int(db.new_id("")[:8], 16), display="Treasurer")
core.join_node(con, POOL, tre["id"], role="treasurer", auto_active=True)

seed = int(TAG[3:7], 16) % 10000
TRE_PHONE = f"9197{seed:04d}0000"
P1 = f"9197{seed:04d}0001"
P2 = f"9197{seed:04d}0002"
P3 = f"9197{seed:04d}0003"
P4 = f"9197{seed:04d}0004"
STRANGER_PHONE = f"9197{seed:04d}0099"

with db.tx(con):
    con.execute("UPDATE members SET wa_phone=?, wa_last_in_at=?, wa_opt_in_at=? WHERE id=?", (TRE_PHONE, db.now(), db.now(), tre["id"]))

a1 = core.apply(con, POOL, business="Siolim Spice Mill", applicant="Lata", role="owner", phone=P1, need="Grinder")
core.verify_application(con, a1["id"], tre["id"])
m1 = core.sign_in_by_phone(con, P1)

a2 = core.apply(con, POOL, business="Assagao Pottery", applicant="Nikhil", role="owner", phone=P2, need="Kiln")
core.verify_application(con, a2["id"], tre["id"])
m2 = core.sign_in_by_phone(con, P2)

a3 = core.apply(con, POOL, business="Pending Florist", applicant="Meera", role="owner", phone=P3, need="Fridge")
# a3 deliberately unverified

a4 = core.apply(con, POOL, business="OptedOut Grocer", applicant="Dev", role="owner", phone=P4, need="Scale")
core.verify_application(con, a4["id"], tre["id"])
m4 = core.sign_in_by_phone(con, P4)
with db.tx(con):
    con.execute("UPDATE members SET wa_opt_in_at=NULL, wa_last_in_at=? WHERE id=?", (db.now() - 10, m4["id"]))

N1, N2 = a1["node_id"], a2["node_id"]


def send_wa(phone: str, m: dict | None, text: str) -> str:
    before = len(texts)
    whatsapp.on_text(phone, m.get("display") if m else None, m, text)
    mine = [b for to, b in texts[before:] if to == phone]
    assert mine, f"no reply to {phone} for {text!r}"
    return mine[-1]


# ----------------------------------------------------------------------------
# 1. Non-treasurer / stranger refused
# ----------------------------------------------------------------------------
for who_phone, who_m in ((P1, m1), (STRANGER_PHONE, None)):
    for cmd in ("SEND TEST commons_swap", f"SEND PREVIEW c1-{TAG} commons_swap", f"SEND STATUS c1-{TAG}"):
        reply = send_wa(who_phone, who_m, cmd)
        assert reply == "Only a pool coordinator or treasurer can send to the group.", (who_phone, cmd, reply)
assert len(tpls) == 0

# ----------------------------------------------------------------------------
# 2. SEND TEST hits only treasurer's phone (and exact param count for multi-param too)
# ----------------------------------------------------------------------------
reply_test = send_wa(TRE_PHONE, tre, "SEND TEST commons_swap")
assert "Test template commons_swap sent" in reply_test, reply_test
assert len(tpls) == 1
assert tpls[0][0] == TRE_PHONE and tpls[0][1] == "commons_swap"
body_params = [p["text"] for c in tpls[0][2] if c["type"] == "body" for p in c["parameters"]]
assert body_params == ["Mapusa Test Commons"], body_params

# Multi-param template uses exact expected param count and still hits only treasurer
reply_test_w = send_wa(TRE_PHONE, tre, "SEND TEST commons_welcome")
assert "Test template commons_welcome sent" in reply_test_w, reply_test_w
assert len(tpls) == 2 and tpls[1][0] == TRE_PHONE
w_params = [p["text"] for c in tpls[1][2] if c["type"] == "body" for p in c["parameters"]]
assert len(w_params) == 4, w_params
assert con.execute("SELECT COUNT(*) AS c FROM broadcast_log WHERE node_id IN (?,?)", (N1, N2)).fetchone()["c"] == 0
tpls.clear()

# ----------------------------------------------------------------------------
# 3. SEND PREVIEW sends 0 and returns hash + sample line + SEND CONFIRM command
# ----------------------------------------------------------------------------
camp1 = f"swap-{TAG}"
prev = send_wa(TRE_PHONE, tre, f"SEND PREVIEW {camp1} commons_swap")
assert len(tpls) == 0
assert "2 recipients" in prev and "0 skipped" in prev and "already_sent 0" in prev and "needs_check 0" in prev, prev
assert "Sample (first recipient):" in prev and ("Assagao Pottery" in prev or "Siolim Spice Mill" in prev), prev
m_cmd = re.search(rf"SEND CONFIRM {re.escape(camp1)} commons_swap ([0-9a-f]{{64}})", prev)
assert m_cmd, prev
h1 = m_cmd.group(1)

# Allowed live templates commons_link and commons_welcome also work with real recipient samples
prev_link = send_wa(TRE_PHONE, tre, f"SEND PREVIEW link-{TAG} commons_link")
assert "Sample (first recipient):" in prev_link and ("Lata" in prev_link or "Nikhil" in prev_link), prev_link
prev_wel = send_wa(TRE_PHONE, tre, f"SEND PREVIEW wel-{TAG} commons_welcome")
assert "Sample (first recipient):" in prev_wel and "Mapusa Test Commons" in prev_wel, prev_wel

# ----------------------------------------------------------------------------
# 3b. Bug #3: Non-allowlisted templates refused on SEND PREVIEW and SEND CONFIRM
# ----------------------------------------------------------------------------
for blocked_tpl in ("commons_paid", "commons_code", "commons_ballot", "commons_approve"):
    bad_prev = send_wa(TRE_PHONE, tre, f"SEND PREVIEW blk-{TAG} {blocked_tpl}")
    assert "cannot be broadcast" in bad_prev.lower() and "commons_welcome" in bad_prev, (blocked_tpl, bad_prev)
    bad_conf = send_wa(TRE_PHONE, tre, f"SEND CONFIRM blk-{TAG} {blocked_tpl} {'0' * 64}")
    assert "cannot be broadcast" in bad_conf.lower() and "commons_welcome" in bad_conf, (blocked_tpl, bad_conf)
assert len(tpls) == 0

# SEND TEST on a non-live template still sends ONLY to treasurer's phone
reply_test_paid = send_wa(TRE_PHONE, tre, "SEND TEST commons_paid")
assert "Test template commons_paid sent" in reply_test_paid and TRE_PHONE[-4:] in reply_test_paid, reply_test_paid
assert len(tpls) == 1 and tpls[0][0] == TRE_PHONE and tpls[0][1] == "commons_paid"
tpls.clear()

# ----------------------------------------------------------------------------
# 4. SEND CONFIRM with wrong hash refused (0 sends)
# ----------------------------------------------------------------------------
bad = send_wa(TRE_PHONE, tre, f"SEND CONFIRM {camp1} commons_swap {'0' * 64}")
assert "did not match" in bad.lower(), bad
assert len(tpls) == 0

# ----------------------------------------------------------------------------
# 5. SEND CONFIRM with right hash sends once to verified opted-in shops only
# ----------------------------------------------------------------------------
conf = send_wa(TRE_PHONE, tre, f"SEND CONFIRM {camp1} commons_swap {h1}")
assert "sent 2, failed 0, skipped 0, needs_check 0" in conf, conf
assert len(tpls) == 2 and {to for to, _, _ in tpls} == {P1, P2}

# ----------------------------------------------------------------------------
# 6. Repeat SEND CONFIRM sends 0
# ----------------------------------------------------------------------------
tpls.clear()
conf2 = send_wa(TRE_PHONE, tre, f"SEND CONFIRM {camp1} commons_swap {h1}")
assert "sent 0, failed 0, skipped 2, needs_check 0" in conf2, conf2
assert len(tpls) == 0

# Preview after send shows already_sent 2, skipped 2
prev_after = send_wa(TRE_PHONE, tre, f"SEND PREVIEW {camp1} commons_swap")
assert "2 recipients" in prev_after and "2 skipped" in prev_after and "already_sent 2" in prev_after, prev_after

# ----------------------------------------------------------------------------
# 7. SEND STATUS
# ----------------------------------------------------------------------------
st1 = send_wa(TRE_PHONE, tre, f"SEND STATUS {camp1}")
assert "sent 2, failed 0, needs_check 0" in st1, st1

# ----------------------------------------------------------------------------
# 8. Timeout -> needs_check -> SEND STATUS -> SEND RESOLVE (both sent and retry)
# ----------------------------------------------------------------------------
class TimeoutHttpClient:
    def post(self, url, headers=None, json=None):
        to = (json or {}).get("to", "")
        if (json or {}).get("type") == "text":
            texts.append((to, json["text"]["body"]))
        elif to == P1:
            raise httpx.ReadTimeout(f"timeout {to}")

        class Resp:
            def raise_for_status(self): pass
            def json(self): return {"messages": [{"id": "wamid.ok"}]}
        return Resp()


whatsapp.sender = whatsapp.GraphSender(client=TimeoutHttpClient())

camp2 = f"res-sent-{TAG}"
p2_msg = send_wa(TRE_PHONE, tre, f"SEND PREVIEW {camp2} commons_swap")
h2 = re.search(rf"SEND CONFIRM {re.escape(camp2)} commons_swap ([0-9a-f]{{64}})", p2_msg).group(1)
c2_msg = send_wa(TRE_PHONE, tre, f"SEND CONFIRM {camp2} commons_swap {h2}")
assert "sent 1, failed 0, skipped 0, needs_check 1" in c2_msg and N1 in c2_msg, c2_msg

st2 = send_wa(TRE_PHONE, tre, f"SEND STATUS {camp2}")
assert "sent 1, failed 0, needs_check 1" in st2 and N1 in st2, st2

# Non-treasurer cannot resolve
assert send_wa(P1, m1, f"SEND RESOLVE {camp2} {N1} sent") == "Only a pool coordinator or treasurer can send to the group."

res_sent = send_wa(TRE_PHONE, tre, f"SEND RESOLVE {camp2} {N1} sent")
assert f"Resolved {N1} in {camp2} as sent" in res_sent, res_sent
st2_after = send_wa(TRE_PHONE, tre, f"SEND STATUS {camp2}")
assert "sent 2, failed 0, needs_check 0" in st2_after, st2_after

# Second timeout campaign resolved as retry, then resent cleanly
camp3 = f"res-retry-{TAG}"
p3_msg = send_wa(TRE_PHONE, tre, f"SEND PREVIEW {camp3} commons_swap")
h3 = re.search(rf"SEND CONFIRM {re.escape(camp3)} commons_swap ([0-9a-f]{{64}})", p3_msg).group(1)
c3_msg = send_wa(TRE_PHONE, tre, f"SEND CONFIRM {camp3} commons_swap {h3}")
assert "sent 1, failed 0, skipped 0, needs_check 1" in c3_msg and N1 in c3_msg, c3_msg

res_retry = send_wa(TRE_PHONE, tre, f"SEND RESOLVE {camp3} {N1} retry")
assert "for retry" in res_retry and "failed" in res_retry, res_retry
st3_mid = send_wa(TRE_PHONE, tre, f"SEND STATUS {camp3}")
assert "sent 1, failed 1, needs_check 0" in st3_mid, st3_mid

whatsapp.sender = FakeSender()
tpls.clear()
c3_resend = send_wa(TRE_PHONE, tre, f"SEND CONFIRM {camp3} commons_swap {h3}")
assert "sent 1, failed 0, skipped 1, needs_check 0" in c3_resend, c3_resend
assert len(tpls) == 1 and tpls[0][0] == P1
st3_done = send_wa(TRE_PHONE, tre, f"SEND STATUS {camp3}")
assert "sent 2, failed 0, needs_check 0" in st3_done, st3_done

# ----------------------------------------------------------------------------
# 9. Bug #2: SEND commands bypass p16 (TRY TALK) state cleanly
# ----------------------------------------------------------------------------
whatsapp.set_state(TRE_PHONE, "p16", {"step": "open"})
assert whatsapp.get_state(TRE_PHONE)[0] == "p16"

tpls.clear()
assert "Test template commons_link sent" in send_wa(TRE_PHONE, tre, "SEND TEST commons_link")
assert len(tpls) == 1 and tpls[0][0] == TRE_PHONE
tpls.clear()

camp4 = f"p16-{TAG}"
whatsapp.sender = whatsapp.GraphSender(client=TimeoutHttpClient())
p4_msg = send_wa(TRE_PHONE, tre, f"SEND PREVIEW {camp4} commons_link")
h4 = re.search(rf"SEND CONFIRM {re.escape(camp4)} commons_link ([0-9a-f]{{64}})", p4_msg).group(1)
c4_msg = send_wa(TRE_PHONE, tre, f"SEND CONFIRM {camp4} commons_link {h4}")
assert "sent 1, failed 0, skipped 0, needs_check 1" in c4_msg, c4_msg
assert "needs_check 1" in send_wa(TRE_PHONE, tre, f"SEND STATUS {camp4}")
assert f"Resolved {N1} in {camp4} as sent" in send_wa(TRE_PHONE, tre, f"SEND RESOLVE {camp4} {N1} sent")
assert "sent 2, failed 0, needs_check 0" in send_wa(TRE_PHONE, tre, f"SEND STATUS {camp4}")
assert whatsapp.get_state(TRE_PHONE)[0] == "p16"
whatsapp.clear_state(TRE_PHONE)
whatsapp.sender = FakeSender()

engine = "Postgres 16" if IS_PG else "SQLite"
print(f"WA BROADCAST OK ({engine}) · non-treasurer refused · SEND TEST treasurer-only · "
      "SEND PREVIEW 0 sends + hash + sample · Bug #3 allowlist · Bug #2 p16 bypass · "
      "SEND CONFIRM / STATUS / RESOLVE sent & retry")
