"""
WhatsApp adapter: the on-ramp and notification channel for nodes whose members live on WhatsApp
(Goan businesses, self-help groups, a ward), via the WhatsApp Business Platform (Meta's Cloud API).

Identity is the phone number WhatsApp verified. Nothing else is asked for. A member's first contact is a
tap on a click-to-chat link, https://wa.me/<our number>?text=JOIN%20<code>, which opens a chat with the
prefilled message; sending it is their opt-in and opens a 24-hour window in which we may reply freely.
Outside that window a notification must be an approved template (PB_WA_TEMPLATE, one body parameter).

  JOIN <code>   from an owner's card (a `join_coord` token: becomes the node's coordinator, is shown the
                parent's charter) or from a link the owner forwarded (a `join` token: joins as an active
                member straight away, because the owner shared it)
  JOIN          with no code and PB_WA_POOL set: registers a new business as a node under that pool
  STATUS        the member's nodes and stages, plus a one-tap link to the web page
  PROPOSE, VOTE, RANK, APPROVE   the round, as conversations; ballots and ranking also offer the web page
  LINK          coordinator: a fresh link to forward to staff
  NEED <text>   one thing the business needs (the twin drafts proposals from these); asked once after the charter
  COSIGN        coordinator: put the business behind a proposal in the pool's round
  CONTRIBUTE N  coordinator: record the business's ₹N co-contribution to the pool's round
  NEXT          coordinator: move a round to its next stage (what the web page's button does)
  PAYOUTS       treasurer: the queue, each item with a "Mark paid" button → reference
  LOGIN         a one-tap sign-in link to the web pages (the same link STATUS ends with)
  QUESTIONS     the Commons' questions for the business (intake.py): the first interview, then anything asked since;
                each is answered by typing or with a voice note (transcribed by stt.py, the recording is not kept)
  ASKALL <text> pool treasurer or coordinator: one question to every business
  PRESSURE      pool treasurer or coordinator: pick a proposal for every business to pressure-test
  TALK          the conversation (interview.py): an AI asks the business about itself, a few questions with follow-ups, then
                reads back how it understands the business on the five trade-offs; the owner corrects it or says YES, and
                only then does it count. Needs ANTHROPIC_API_KEY and PB_TALK=1; without them QUESTIONS runs the fixed script instead
  TRY           pool treasurer or coordinator: a rehearsal on their own number. Send a voice note and get back what was
                heard (nothing is saved); TRY TEMPLATE sends both approved templates to that number and says what happened
  SEND ...      pool treasurer or coordinator: test, preview, confirm, status, and resolve template broadcasts
  INVITE        pool treasurer or coordinator: the first message to every business (invite.py). INVITE shows who would get
                it and the exact words, and sends nothing; INVITE TEST sends it to their own number; INVITE SEND <code> sends;
                INVITE STATUS says who was sent it, who wrote back and who has had the conversation
  COSTS         pool treasurer or coordinator: what the AI has cost this month, by purpose, against the budget (aicost.py)
  NO QUOTES     the business's words are never quoted and its answers not passed on one by one; QUOTES undoes it
  FLAG <words>  something is wrong: recorded and sent straight to whoever audits the Commons and those who run it
  OPEN TICKS    treasurer: freeze proposals and open a tick-vote round
  RECEIPT       shop: see where your rupee share went in a tick-vote round
  MENU, CANCEL

PB_WA_PROVIDER=twilio sends through Twilio instead (wa_twilio.py; webhook /wa/twilio): same conversations, buttons
and lists as numbered text.

Sign-in codes for cyberneticsociety.com (`send_otp`) go as the authentication template PB_WA_OTP_TEMPLATE (body
parameter and copy-code button both carry the code, as Meta's authentication templates require); without one, as
plain text inside the member's 24-hour window; with no Cloud API token at all, the code is only logged (local dev).

Conversation state is a row in `wa_state` (any instance can continue it). Every step ends in the same core
call the web page and the Telegram bot make. Inbound messages are de-duplicated by WhatsApp message id.
Button and list ids carry what a Telegram callback would: `pl:y`, `bc:n`, `rk:<plan>`, `ra:<plan>:approve`…
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time
import urllib.parse

import httpx

from . import aicost, agent_drafting, checkins, convo, core, db, intake, interview, invite, rehearse, stt, templates, tick_ballot, twin
from .convo import (NEXT_STEP, RULE_NAMES, STAGES, advanceable, ballot_prompt, coordinated, cosignable, err_text, parse_points, parse_rupees,
                    plan_lines, proposal_summary, receipt_line, rounds_at, rupees)

log = logging.getLogger("publicbank.wa")
BASE_URL = os.environ.get("PB_BASE_URL", "http://localhost:8000").rstrip("/")
GRAPH = os.environ.get("PB_WA_GRAPH", "https://graph.facebook.com/v21.0").rstrip("/")
TOKEN = os.environ.get("PB_WA_TOKEN", "")               # Cloud API access token
PHONE_ID = os.environ.get("PB_WA_PHONE_ID", "")         # the phone number id the API sends from
NUMBER = re.sub(r"\D", "", os.environ.get("PB_WA_NUMBER", ""))   # that number as digits, for wa.me links
VERIFY_TOKEN = os.environ.get("PB_WA_VERIFY_TOKEN", "")  # webhook subscription handshake
APP_SECRET = os.environ.get("PB_WA_APP_SECRET", "")     # signs every webhook body (X-Hub-Signature-256)
POOL = os.environ.get("PB_WA_POOL", "")                  # node id a self-registered business joins under
TEMPLATE = os.environ.get("PB_WA_TEMPLATE", "")          # approved template name with one {{1}} body parameter
TREASURERS = {re.sub(r"\D", "", x) for x in os.environ.get("PB_WA_TREASURERS", "").split(",") if re.sub(r"\D", "", x)}   # numbers seated as the pool's treasurer on first contact
QUESTION_TEMPLATE = os.environ.get("PB_WA_QUESTION_TEMPLATE", "")   # approved template with {{1}} business and {{2}} question, for a question outside the 24h window
OTP_TEMPLATE = os.environ.get("PB_WA_OTP_TEMPLATE", "")  # approved AUTHENTICATION template (copy-code button) for sign-in codes
CHARTER = convo.CHARTER
WINDOW = 24 * 3600
STATE_TTL = 24 * 3600
con = db.connect()


# ----------------------------------------------------------------------------
# sending
# ----------------------------------------------------------------------------
class GraphSender:
    """The Cloud API. Tests replace `sender` with a fake that records calls."""

    def __init__(self, client: httpx.Client | None = None):
        self.client = client or httpx.Client(timeout=15)

    def _post(self, payload: dict) -> dict:
        r = self.client.post(f"{GRAPH}/{PHONE_ID}/messages", headers={"Authorization": f"Bearer {TOKEN}"},
                             json={"messaging_product": "whatsapp", "recipient_type": "individual", **payload})
        r.raise_for_status()
        return r.json()

    def text(self, to: str, body: str) -> dict:
        return self._post({"to": to, "type": "text", "text": {"body": body[:4096], "preview_url": False}})

    def buttons(self, to: str, body: str, buttons: list[tuple[str, str]]) -> dict:
        """Up to three reply buttons: [(id, title)]. Titles are cut at 20 characters, the platform's limit."""
        return self._post({"to": to, "type": "interactive", "interactive": {
            "type": "button", "body": {"text": body[:1024]},
            "action": {"buttons": [{"type": "reply", "reply": {"id": i[:256], "title": t[:20]}} for i, t in buttons[:3]]}}})

    def list(self, to: str, body: str, button: str, rows: list[tuple[str, str, str]]) -> dict:
        """A list message: up to ten rows of (id, title, description)."""
        return self._post({"to": to, "type": "interactive", "interactive": {
            "type": "list", "body": {"text": body[:1024]},
            "action": {"button": button[:20], "sections": [{"title": "Options", "rows": [
                {"id": i[:200], "title": t[:24], "description": (d or "")[:72]} for i, t, d in rows[:10]]}]}}})

    def template(self, to: str, name: str, params: list[str]) -> dict:
        return self._post({"to": to, "type": "template", "template": {
            "name": name, "language": {"code": "en"},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": p[:1024]} for p in params]}]}})

    def template_full(self, to: str, name: str, components: list[dict]) -> dict:
        """A template with body values, quick-reply payloads and a URL variable (`templates.send_components`)."""
        return self._post({"to": to, "type": "template", "template": {"name": name, "language": {"code": "en"}, "components": components}})

    def otp(self, to: str, name: str, code: str) -> dict:
        """An authentication template: Meta fixes the wording; the code goes in the body and on the copy-code button."""
        return self._post({"to": to, "type": "template", "template": {
            "name": name, "language": {"code": "en"},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": code}]},
                           {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": code}]}]}})


    def media(self, msg: dict) -> tuple[bytes, str] | None:
        """A voice note's bytes: the media id resolves to a short-lived URL, fetched with the same token."""
        a = msg.get("audio") or {}
        if not a.get("id"):
            return None
        h = {"Authorization": f"Bearer {TOKEN}"}
        meta = self.client.get(f"{GRAPH}/{a['id']}", headers=h)
        meta.raise_for_status()
        r = self.client.get(meta.json()["url"], headers=h)
        r.raise_for_status()
        return r.content, (a.get("mime_type") or meta.json().get("mime_type") or "audio/ogg")


sender = GraphSender()
PROVIDER = os.environ.get("PB_WA_PROVIDER", "meta").strip().lower()   # meta (the Cloud API) | twilio
if PROVIDER == "twilio":
    from . import wa_twilio
    sender = wa_twilio.TwilioSender(con)
    TOKEN = TOKEN or ("twilio" if wa_twilio.configured() else "")   # "is a transport configured" for the code and template senders


def send(phone: str, text: str) -> bool:
    """A notification: free text inside the member's 24-hour window, else the template. False if nothing could go."""
    m = member_for(phone)
    if opted_out(m):
        return False                                   # said STOP: no notification goes, by text or by template
    inside = bool(m and m.get("wa_last_in_at") and m["wa_last_in_at"] > db.now() - WINDOW)
    try:
        if inside or not TEMPLATE:
            sender.text(phone, text)
        else:
            sender.template(phone, TEMPLATE, [text])
        return True
    except Exception as e:  # outside the window with no template, a bad number, a Graph outage
        log.info("wa send to %s… skipped: %s", phone[:5], type(e).__name__)
        return False


def send_otp(phone: str, code: str) -> str:
    """Deliver a sign-in code. Returns how it went: 'template', 'text' (inside the window), 'log' (no Cloud API
    configured: the code is in the server log, for local development) or '' when nothing could be sent."""
    if not TOKEN:
        log.info("wa not configured; sign-in code for …%s is %s", phone[-4:], code)
        return "log"
    try:
        if OTP_TEMPLATE:
            sender.otp(phone, OTP_TEMPLATE, code)
            return "template"
        m = member_for(phone)
        inside = bool(m and m.get("wa_last_in_at") and m["wa_last_in_at"] > db.now() - WINDOW)
        if inside:
            sender.text(phone, f"Your sign-in code for the Commons is {code}. It works for 10 minutes. If you did not ask for it, you can ignore this message.")
            return "text"
        if TEMPLATE:
            sender.template(phone, TEMPLATE, [f"Your sign-in code for the Commons is {code}. It works for 10 minutes."])
            return "template"
        sender.text(phone, f"Your sign-in code for the Commons is {code}. It works for 10 minutes.")   # may be refused outside the window
        return "text"
    except Exception as e:
        log.info("wa otp to …%s failed: %s", phone[-4:], type(e).__name__)
        return ""


def configured() -> bool:
    """Whether a WhatsApp transport is configured and ready to dispatch."""
    if sender is None:
        return False
    if PROVIDER == "twilio":
        from . import wa_twilio
        return bool(TOKEN) and wa_twilio.configured() if isinstance(sender, wa_twilio.TwilioSender) else bool(TOKEN)
    if isinstance(sender, GraphSender):
        return bool(TOKEN and PHONE_ID)
    return bool(TOKEN)


def send_template(phone: str, name: str, params: list[str], payloads: dict[str, str] | None = None, member: dict | None = None) -> bool | tuple[str, str]:
    """Start a conversation with one of `templates.TEMPLATES`: the values for its placeholders, the payloads its
    quick-reply buttons send back (`{"use:{pid}:y": "use:p_12:y"}`), and, when the template has a URL button, a fresh
    one-time sign-in token for that member at the end of the link. False when nothing could be sent."""
    t = templates.get(name)
    token = None
    if any(b["type"] == "url" for b in t.get("buttons", [])):
        m = member or member_for(phone)
        token = core.mint_token(con, "login", member_id=m["id"]) if m else ""
    if not configured():
        log.info("wa not configured; template %s to …%s: %s", name, phone[-4:], templates.fill(t["body"], params)[:120])
        return False
    try:
        res = sender.template_full(phone, name, templates.send_components(t, params, payloads, token))
        if isinstance(res, tuple) and len(res) >= 1 and res[0] == "refused":
            return res
        return True
    except httpx.HTTPStatusError as e:
        code = e.response.status_code if e.response is not None else 0
        if 400 <= code < 500:
            body = ""
            try:
                body = (getattr(e.response, "text", "") or "")[:200]
            except Exception:
                pass
            log.info("wa template %s to …%s refused (%s): %s", name, phone[-4:], code, body[:80])
            return ("refused", f"http_{code}: {body}" if body else f"http_{code}")
        log.info("wa template %s to …%s failed: HTTP %s", name, phone[-4:], code)
        return False
    except Exception as e:
        log.info("wa template %s to …%s failed: %s", name, phone[-4:], type(e).__name__)
        return False


def notify_node(node_id: str, text: str) -> int:
    """Message every active member of a node who joined by WhatsApp. Returns how many were reached."""
    return sum(send(m["wa_phone"], text) for m in core.active_members(con, node_id) if m.get("wa_phone"))


def join_link(token: str) -> str:
    if NUMBER:
        return f"https://wa.me/{NUMBER}?text={urllib.parse.quote('JOIN ' + token)}"
    return f"{BASE_URL}/j/{token}"


# ----------------------------------------------------------------------------
# webhook
# ----------------------------------------------------------------------------
def verify_signature(body: bytes, header: str | None) -> bool:
    """X-Hub-Signature-256 over the raw body with the app secret. With no secret configured, nothing is checked."""
    if not APP_SECRET:
        return True
    if not header or not header.startswith("sha256="):
        return False
    mac = hmac.new(APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, header[7:])


def _first_time(key: str) -> bool:
    if con.execute("SELECT 1 FROM idempotency WHERE key=?", (key,)).fetchone():
        return False
    with db.tx(con):
        con.execute("INSERT OR IGNORE INTO idempotency (key,response,created_at) VALUES (?,?,?)", (key, "{}", db.now()))
    return True


def handle_update(payload: dict) -> None:
    """One webhook body: zero or more messages. Statuses (delivered, read) are ignored."""
    for entry in payload.get("entry") or []:
        for ch in entry.get("changes") or []:
            v = ch.get("value") or {}
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in v.get("contacts") or []}
            for msg in v.get("messages") or []:
                mid = msg.get("id") or ""
                if mid and not _first_time("wa:" + mid):
                    continue
                phone = re.sub(r"\D", "", str(msg.get("from") or ""))
                if not phone:
                    continue
                try:
                    handle_message(phone, names.get(phone), msg)
                except Exception:
                    log.exception("wa message %s", mid)


def handle_twilio(form: dict) -> None:
    """One Twilio webhook form (already checked against its signature): the same handling as a Cloud API message.
    A reply of "2" to a numbered list is turned back into the id a tapped button would have carried."""
    from . import wa_twilio
    got = wa_twilio.to_message(form)
    if not got:
        return
    phone, name, mid, msg = got
    if not _first_time("wa:" + mid):
        return
    if msg["type"] == "text":
        pick = wa_twilio.choice_for(con, phone, msg["text"]["body"])
        if pick:
            msg = {"type": "interactive", "interactive": {"button_reply": {"id": pick}}}
    try:
        handle_message(phone, name, msg)
    except Exception:
        log.exception("wa twilio message %s", mid)
        try:            # never silence: the owner would wait for an answer that is not coming
            sender.text(phone, "Sorry, something went wrong on our side. Please send that again.")
        except Exception:
            log.exception("wa twilio apology %s", mid)
    try:
        cost_watch()
    except Exception:
        log.exception("cost watch")


def cost_watch() -> None:
    """Tell whoever pays (PB_WA_TREASURERS) about the AI's cost without being asked: once at 80% and once at 100% of the
    month's budget, and one line a week while anything was spent. Checked as messages arrive; each note goes once."""
    if not TREASURERS:
        return
    g = time.gmtime()
    month, week = time.strftime("%Y-%m", g), time.strftime("%G-W%V", g)
    spent, note = aicost.spent(con), None
    if aicost.BUDGET_USD and spent >= aicost.BUDGET_USD and _first_time(f"cost:{month}:100"):
        note = (f"The AI budget for {month} is spent (${spent:.2f} of ${aicost.BUDGET_USD:.0f}). The model is no longer called: businesses get the "
                "fixed questions and plain answers until next month, or until PB_AI_BUDGET_USD is raised.")
    elif aicost.BUDGET_USD and spent >= 0.8 * aicost.BUDGET_USD and _first_time(f"cost:{month}:80"):
        note = f"The AI has used ${spent:.2f} of this month's ${aicost.BUDGET_USD:.0f} budget. Reply COSTS for the breakdown."
    elif aicost.spent(con, db.now() - 7 * 86400) > 0 and not con.execute("SELECT 1 FROM idempotency WHERE key=?", (f"cost:week:{week}",)).fetchone():
        if g.tm_wday >= 4 and _first_time(f"cost:week:{week}"):        # from Friday, once the week has something to report
            note = aicost.summary(con).split("\n")[0] + " Reply COSTS for the breakdown."
    if note:
        if spent >= aicost.BUDGET_USD > 0:
            _first_time(f"cost:{month}:80")        # the later note covers the earlier one
        _first_time(f"cost:week:{week}")           # and a week that had a note needs no weekly line
        for ph in sorted(TREASURERS):
            send(ph, note)


def recognise(phone: str, m: dict | None) -> dict | None:
    """Who this number is when no member holds it yet. WhatsApp has already proven the sender holds the number, which
    is all a sign-in code would prove, so a number a business registered with on the form is signed in as that
    business's coordinator on first contact (`core.sign_in_by_phone`, what the app's code flow ends in). And a number
    listed in PB_WA_TREASURERS is seated as treasurer of the pool (PB_WA_POOL, else the home pool), so the person who
    runs the Commons can ask everyone a question from WhatsApp without their number being written anywhere public."""
    if not m:
        try:
            if core.phone_registered(con, phone):
                m = core.sign_in_by_phone(con, phone)
        except core.PBError:
            m = None
    if phone in TREASURERS:
        try:
            pool_id = POOL
            if not pool_id:
                from . import web
                pool_id = web._resolve(web.HOME_POOL)
            core.get_node(con, pool_id)
            m = m or core.upsert_member(con, verified_by="whatsapp", wa_phone=phone)
            if not core.is_role(con, pool_id, m["id"], ("treasurer",)):
                core.join_node(con, pool_id, m["id"], role="treasurer", auto_active=True)
        except core.PBError:
            log.info("wa treasurer number could not be seated: no such pool")
    return m


def handle_message(phone: str, name: str | None, msg: dict) -> None:
    m = member_for(phone)
    if not m or phone in TREASURERS:
        m = recognise(phone, m)
    if m:
        touch(m)
    t = msg.get("type")
    if t in ("audio", "voice"):
        return on_audio(phone, name, m, msg)
    if t == "text":
        on_text(phone, name, m, ((msg.get("text") or {}).get("body") or "").strip())
    elif t == "interactive":
        i = msg.get("interactive") or {}
        r = i.get("button_reply") or i.get("list_reply") or {}
        on_button(phone, name, m, r.get("id") or "")
    elif t == "button":   # a quick-reply button on a template: the payload we set when sending, else the button's words
        b = msg.get("button") or {}
        on_button(phone, name, m, b.get("payload") or b.get("text") or "")
    elif not _reask(phone):
        menu(phone, m)


# ----------------------------------------------------------------------------
# members and state
# ----------------------------------------------------------------------------
def member_for(phone: str) -> dict | None:
    return db.row(con.execute("SELECT * FROM members WHERE wa_phone=?", (phone,)).fetchone())


def touch(m: dict) -> None:
    with db.tx(con):
        # opted in by writing to us the FIRST time only: after STOP a later "thanks" must not quietly opt the owner back in
        con.execute("UPDATE members SET wa_opt_in_at=CASE WHEN wa_last_in_at IS NULL THEN COALESCE(wa_opt_in_at,?) ELSE wa_opt_in_at END, wa_last_in_at=? WHERE id=?",
                    (db.now(), db.now(), m["id"]))


def opted_out(m: dict | None) -> bool:
    """Said STOP and has not said START since."""
    return bool(m and m.get("wa_last_in_at") and not m.get("wa_opt_in_at"))


STOP_WORDS = {"stop", "stop please", "please stop", "pls stop", "stop pls", "unsubscribe", "stop messages", "stop messaging me", "stop it"}


def _reask(phone: str) -> bool:
    """With a conversation open, say its open question again (for a greeting, a photo, a sticker). False when none is open."""
    state, d = get_state(phone)
    if state == "p16" and d.get("last"):
        sender.text(phone, d["last"]); return True
    return False


def ensure_member(phone: str, name: str | None, m: dict | None) -> dict:
    if m:
        if name and not m.get("display"):
            with db.tx(con):
                con.execute("UPDATE members SET display=? WHERE id=?", (name[:80], m["id"]))
        return m
    m = core.upsert_member(con, verified_by="whatsapp", wa_phone=phone, display=(name or "")[:80] or None)
    touch(m)
    return m


def coordinators(node_id: str) -> list[dict]:
    return db.rows(con.execute("SELECT m.* FROM members m JOIN memberships ms ON ms.member_id=m.id WHERE ms.node_id=? AND ms.role IN ('coordinator','treasurer') AND ms.status='active'", (node_id,)).fetchall())


def is_treasurer(m: dict) -> bool:
    return bool(db.row(con.execute("SELECT 1 FROM memberships WHERE member_id=? AND role='treasurer' AND status='active'", (m["id"],)).fetchone()))


def get_state(phone: str) -> tuple[str | None, dict]:
    r = db.row(con.execute("SELECT * FROM wa_state WHERE phone=?", (phone,)).fetchone())
    if not r or r["updated_at"] < db.now() - STATE_TTL:
        return None, {}
    return r["state"], db.j(r["data"], {})


def set_state(phone: str, state: str, data: dict) -> None:
    with db.tx(con):
        con.execute("""INSERT INTO wa_state (phone,state,data,updated_at) VALUES (?,?,?,?)
                       ON CONFLICT(phone) DO UPDATE SET state=excluded.state, data=excluded.data, updated_at=excluded.updated_at""",
                    (phone, state, json.dumps(data), db.now()))


def clear_state(phone: str) -> None:
    with db.tx(con):
        con.execute("DELETE FROM wa_state WHERE phone=?", (phone,))


def login_url(m: dict, node_id: str | None = None) -> str:
    tok = core.mint_token(con, "login", member_id=m["id"])
    return f"{BASE_URL}/l/{tok}" + (f"?next=/n/{node_id}" if node_id else "")


# ----------------------------------------------------------------------------
# text and button dispatch
# ----------------------------------------------------------------------------
COMMANDS = {"propose": "propose", "vote": "ballot", "ballot": "ballot", "rank": "rank", "approve": "approve"}


VOICE_STATES = ("iq", "try", "n_text", "swap_text", "ask_text", "p_text", "al_text", "p16", "checkin")   # the questions a voice note may answer


def on_audio(phone: str, name: str | None, m: dict | None, msg: dict) -> None:
    """A voice note: transcribed and taken as the answer to the question that is open. The recording is fetched,
    sent for transcription and dropped; only the words are kept, and only if a question was open."""
    if not m:
        return menu(phone, m)
    state, _ = get_state(phone)
    if state not in VOICE_STATES:
        sender.text(phone, "I can listen to a voice note after I ask you a question. Reply TALK to start."); return
    try:
        got = sender.media(msg) if hasattr(sender, "media") else None
    except Exception as e:
        log.info("wa media fetch failed: %s", type(e).__name__)
        got = None
    text = stt.transcribe(*got) if got else None
    if state == "try":      # the rehearsal says exactly which step gave out
        if not got:
            sender.text(phone, "Test: I could not download that voice note from the messaging service. Nothing reached the transcription step."); return
        if not text:
            sender.text(phone, f"Test: the voice note downloaded ({len(got[0]) // 1024 or 1} KB, {got[1]}), but {stt.last_error or 'no text came back'}."); return
        sender.text(phone, f'Test: I heard: "{text[:900]}"\n\nNothing was saved. Send another, or CANCEL to stop.'); return
    if not text:
        sender.text(phone, "Sorry, I could not understand that voice note. Please send it again, or type your answer."); return
    on_reply(phone, name, m, text, via="voice")


def on_text(phone: str, name: str | None, m: dict | None, text: str) -> None:
    word, _, rest = text.partition(" ")
    w = word.lower().strip()
    plain = " ".join(text.lower().split()).strip(" .!")
    if " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split()) in STOP_WORDS:     # "Stop.", "STOP!", "please stop": in any state, before anything else
        clear_state(phone)
        if m:
            with db.tx(con): con.execute("UPDATE members SET wa_opt_in_at=NULL WHERE id=?", (m["id"],))
        sender.text(phone, templates.REPLIES["stop"]); return
    low_norm = " ".join(text.lower().split())
    tokens = text.split()
    low_tokens = [t.lower() for t in tokens]
    st, sd = get_state(phone)
    in_conv = st in ("iq", "al_text", "p16")
    in_consent = st in ("summary_consent", "lead_confirm")
    is_pool_admin = bool(m and _send_pool(m))
    allow_pool_cmd = (not in_conv and not in_consent) or is_pool_admin
    if plain in ("no quotes", "no quote", "noquotes", "quotes"):
        if st == "checkin":
            clear_state(phone)
        return quotes(phone, m, plain == "quotes")     # works mid-conversation too, and leaves the conversation where it was
    if w == "invite" and m and _pool_run_by(m):
        return invite_cmd(phone, m, rest.strip())      # before anything else: whoever runs the pool may be mid-rehearsal
    if w == "notice" and m and _pool_run_by(m):
        return notice_cmd(phone, m, rest.strip())
    is_bare_skip = plain == "skip summary"
    is_id_skip = (
        len(tokens) == 3
        and low_tokens[:2] == ["skip", "summary"]
        and bool(re.fullmatch(r"is_[0-9a-f]+", tokens[2]))
    )
    if is_bare_skip or is_id_skip or (not in_conv and not in_consent and low_norm.startswith("skip summary ")):
        if st == "checkin":
            clear_state(phone)
        sid = tokens[2] if is_id_skip else (text.split(None, 2)[2].strip() if len(tokens) >= 3 else "")
        return skip_summary(phone, m, sid)
    is_id_lead = (
        len(tokens) == 3
        and low_tokens[:2] == ["lead", "yes"]
        and bool(re.fullmatch(r"id_[0-9a-f]+", tokens[2]))
    )
    is_outside_lead = (
        not in_conv
        and not in_consent
        and (plain == "lead yes" or (len(tokens) == 3 and low_tokens[:2] == ["lead", "yes"]))
    )
    if is_id_lead or is_outside_lead:
        if st == "checkin":
            clear_state(phone)
        return lead_yes(phone, m, tokens[2] if len(tokens) == 3 else "")
    tok1_ci = _norm_ci_code(tokens[1]) if len(tokens) >= 2 else ""
    is_close_checkin = (
        not in_conv
        and not in_consent
        and len(tokens) >= 2
        and low_tokens[:2] == ["checkin", "close"]
    )
    if is_close_checkin:
        if st == "checkin":
            clear_state(phone)
        return checkin_close(phone, m, _norm_ci_code(tokens[2]) if len(tokens) == 3 else "")
    is_id_checkin = (
        len(tokens) >= 2
        and low_tokens[0] == "checkin"
        and bool(re.fullmatch(r"ci_[0-9a-f]+", tok1_ci))
    )
    if is_id_checkin:
        parts_after = re.split(r"\s+", rest.strip(), maxsplit=1)
        return checkin_reply(phone, m, tok1_ci, parts_after[1] if len(parts_after) > 1 else "")
    if plain == "draft ideas" and allow_pool_cmd:
        if st == "checkin":
            clear_state(phone)
        return draft_ideas(phone, m)
    if plain == "open ticks" and allow_pool_cmd:
        if st == "checkin":
            clear_state(phone)
        return open_ticks(phone, m)
    send_sub = low_tokens[1] if len(low_tokens) >= 2 and low_tokens[0] == "send" else ""
    if send_sub in ("test", "preview", "confirm", "status", "resolve") and allow_pool_cmd:
        if st == "checkin":
            clear_state(phone)
        return send_cmd(phone, m, rest.strip())
    if in_consent:
        if w == "stop":
            clear_state(phone)
            if m:
                with db.tx(con): con.execute("UPDATE members SET wa_opt_in_at=NULL WHERE id=?", (m["id"],))
            sender.text(phone, templates.REPLIES["stop"]); return
        if w == "cancel":
            clear_state(phone); sender.text(phone, "Okay. We will keep it private." if st == "summary_consent" else "Okay, I stopped."); return
        if w == "flag":
            return alarm(phone, m, rest.strip())
        if m and not (not rest.strip() and w in ("status", "talk", "questions", "login", "menu", "help", "vote", "approve", "receipt", "checkin")):
            if st == "summary_consent":
                return summary_consent_reply(phone, m, sd, text)
            return lead_confirm_reply(phone, m, text, sd)
    # a question that takes words is open: a message of several words is its answer, even one that opens with a command word
    # ("Stop the power cuts in our lane", "Cost of gas is too high", "Link road repair", "need 1 and 3")
    # A check-in is left as it was built: there a command with words (NEED …, FLAG …) still leaves the check-in and runs.
    answer_open = in_conv or st in ("n_text", "p_title", "p_text", "swap_text", "ask_text", "tick_ballot")
    if rest.strip() and w != "join" and answer_open:
        return on_reply(phone, name, m, text)   # an answer in sentences, even one that opens with "need" or "stop"
    if st == "checkin" and plain in ("skip", "skip checkin", "skip check-in"):
        ci_skip_id = _norm_ci_code(sd.get("checkin_id") or "")
        if ci_skip_id and m:
            try:
                ci_obj = checkins.get_checkin(con, ci_skip_id)
                b = intake.business_of(con, m["id"], pool_id=ci_obj["pool_id"]) or intake.business_of(con, m["id"])
            except core.PBError:
                b = intake.business_of(con, m["id"])
            if b:
                _mark_checkin_skipped(ci_skip_id, b[0]["id"])
        clear_state(phone)
        sender.text(phone, "Skipped for today. Reply CHECKIN anytime to answer, or HELP for options."); return
    if w == "join":
        if st == "checkin": clear_state(phone)
        return do_join(phone, name, m, rest.strip())
    if w == "stop":
        clear_state(phone)
        if m:
            with db.tx(con): con.execute("UPDATE members SET wa_opt_in_at=NULL WHERE id=?", (m["id"],))
        sender.text(phone, templates.REPLIES["stop"]); return
    if w == "start" and m and not m.get("wa_opt_in_at"):
        if st == "checkin": clear_state(phone)
        with db.tx(con): con.execute("UPDATE members SET wa_opt_in_at=? WHERE id=?", (db.now(), m["id"]))
        sender.text(phone, "Welcome back. I will message you when there is news for your business."); return
    if w == "cancel":
        clear_state(phone); sender.text(phone, "Okay, I stopped. Nothing was saved. To start again, reply TALK."); return
    if w in ("hi", "hello", "start", "hey", "namaste", "namaskar"):
        if _reask(phone):
            return                                     # mid-conversation a greeting gets the open question again, not a menu of commands
        if not st or st == "checkin":
            ci = _pending_checkin_for(m)
            if ci:
                return prompt_checkin(phone, m, ci)
        if w != "start" and not st and _invited(m):
            return start_talk(phone, m)                # a greeting in answer to the first message starts the conversation
        if st == "checkin":
            clear_state(phone)
        return menu(phone, m)
    if w in ("menu", "help", "?"):
        if st == "checkin": clear_state(phone)
        return menu(phone, m)
    if w == "status":
        if st == "checkin": clear_state(phone)
        return status(phone, m)
    if w in ("login", "signin", "sign-in"):
        if st == "checkin": clear_state(phone)
        return login(phone, m)
    if w == "link":
        if st == "checkin": clear_state(phone)
        return staff_link(phone, m)
    if w == "payouts":
        if st == "checkin": clear_state(phone)
        return payouts(phone, m)
    if w == "need":
        if st == "checkin": clear_state(phone)
        return need(phone, m, rest.strip())
    if w == "cosign":
        if st == "checkin": clear_state(phone)
        return cosign(phone, m)
    if w in ("contribute", "pledge"):
        if st == "checkin": clear_state(phone)
        return contribute(phone, m, rest.strip())
    if w == "next" and rest.strip().lower() in ("", "yes"):      # the whole message: "next week maybe" must not move a round on
        if st == "checkin": clear_state(phone)
        return nxt(phone, m, confirmed=rest.strip().lower() == "yes")
    if w in ("receipt", "receipts"):
        if st == "checkin": clear_state(phone)
        return receipt(phone, m)
    if w in ("questions", "question", "intake"):
        if st == "checkin": clear_state(phone)
        return start_intake(phone, m)
    if w in ("talk", "interview", "chat"):
        if st == "checkin": clear_state(phone)
        return start_talk(phone, m)
    if w == "invite":
        return invite_cmd(phone, m, rest.strip())
    if w == "notice":
        return notice_cmd(phone, m, rest.strip())
    if w == "askall":
        if st == "checkin": clear_state(phone)
        return ask_all(phone, m, rest.strip())
    if w == "pressure":
        if st == "checkin": clear_state(phone)
        return pressure(phone, m)
    if w == "try":
        if st == "checkin": clear_state(phone)
        return try_out(phone, m, rest.strip().lower())
    if w == "send" and allow_pool_cmd:
        if st == "checkin": clear_state(phone)
        return send_cmd(phone, m, rest.strip())
    if w in ("costs", "cost"):
        if st == "checkin": clear_state(phone)
        if not (m and _pool_run_by(m)):
            sender.text(phone, "COSTS is for the Commons' treasurer or coordinator."); return
        sender.text(phone, aicost.summary(con)); return
    if w in ("flag", "alarm") or (w == "problem" and st != "checkin"):
        if st == "checkin": clear_state(phone)
        return alarm(phone, m, rest.strip())
    if w == "checkin" and not in_conv and not in_consent:
        if len(tokens) == 1:
            return checkin_prompt_or_usage(phone, m)
        if st == "checkin": clear_state(phone)
        return checkin_create(phone, m, tokens[1:])
    if w in COMMANDS:
        if st == "checkin": clear_state(phone)
        return begin(phone, m, COMMANDS[w])
    on_reply(phone, name, m, text)


def on_reply(phone: str, name: str | None, m: dict | None, text: str, via: str = "text") -> None:
    """Free text (typed, or a voice note's transcript) as the answer to whatever question is open."""
    state, d = get_state(phone)
    if not state:
        ci = _pending_checkin_for(m)
        if ci:
            return prompt_checkin(phone, m, ci)
        if _invited(m):
            return start_talk(phone, m)                # "ok", "yes", a sentence: any answer to the first message starts the conversation
        act = _noticed(m)
        if act:
            return begin(phone, m, act)                # the same for an answer to "the vote is open" or "the votes are counted"
        return menu(phone, m)
    if state == "j_name":
        return finish_self_join(phone, name, m, text)
    if not m:
        return menu(phone, m)
    if state == "checkin":
        return checkin_state_reply(phone, m, d, text)
    if state in ("iq", "iq_end"):
        return intake_reply(phone, m, state, d, text, via)
    if state == "al_text":
        clear_state(phone)
        return alarm(phone, m, text, via)
    if state == "p16":
        heard = f'I heard: "{text[:900]}"\n\n' if via == "voice" else ""
        try:
            nd, say = rehearse.reply(con, m["id"], d, text, via)
        except interview.Unavailable as e:
            log.warning("rehearse: %s", e)
            sender.text(phone, heard + "Sorry, I did not get that. Please send it again."); return
        clear_state(phone) if nd is None else set_state(phone, "p16", nd)
        sender.text(phone, heard + say)
        if nd is None and d.get("iv") and interview.available() and not (d.get("node") and core.is_unverified_child(con, d["node"])):
            try:
                offer_summary_consent(phone, m, d["iv"])
            except core.PBError as e:
                log.warning("summary consent skipped for %s: %s", d["iv"], e.code)
        return
    if state == "summary_consent":
        return summary_consent_reply(phone, m, d, text)
    if state == "lead_confirm":
        return lead_confirm_reply(phone, m, text, d)
    if state == "try":
        sender.text(phone, "Test mode: send a voice note and I'll show what I heard. TRY TEMPLATE tests the templates, TRY TALK the conversation. CANCEL to stop."); return
    if state == "swap_text":
        clear_state(phone)
        core.record_twin_answer(con, m["id"], d.get("node_id"), "swap", d.get("node_id") or "-", text)
        sender.text(phone, templates.REPLIES["swap_noted"]); return
    if state == "ask_text":
        clear_state(phone)
        from . import app_api
        h = app_api._home(m)
        a = twin.ask(con, text, app_api._ask_context(h), who=m["id"])
        sender.text(phone, a["answer"]); return
    if state == "n_text":
        clear_state(phone)
        if text.lower() == "skip":
            sender.text(phone, "No problem. To tell me later, reply NEED and what your business needs."); return
        return need(phone, m, text, d.get("node_id"))
    if state == "t_ref":
        clear_state(phone)
        try:
            core.require_payer(con, d["payout_id"], m["id"])
        except core.PBError as e:
            sender.text(phone, err_text(e)); return
        core.mark_paid(con, d["payout_id"], text)
        sender.text(phone, "Recorded. It's on the ledger.")
    elif state.startswith("p_") and state not in ("p_lead", "p_confirm"):
        propose_text(phone, m, state, d, text)
    elif state == "b_points":
        ballot_text(phone, m, d, text)
    elif state == "tick_ballot":
        tick_ballot_text(phone, m, d, text)
    else:
        sender.text(phone, "Use the buttons above, or reply CANCEL.")


def on_button(phone: str, name: str | None, m: dict | None, bid: str) -> None:
    key, _, val = bid.partition(":")
    if key == "cmd":
        if val == "checkin":
            return checkin_prompt_or_usage(phone, m)
        if val in ("done", "later", "ask", "swap"):
            return template_cmd(phone, m, val)
        return on_text(phone, name, m, val)
    if not m:
        return menu(phone, m)
    if key == "ci":
        ci_id, _, ans = val.rpartition(":")
        ci_id = _norm_ci_code(ci_id)
        ans = ans.strip().lower()
        st, sd = get_state(phone)
        same_ci = st == "checkin" and _norm_ci_code(sd.get("checkin_id") or "") == ci_id
        pending_note = sd.get("note") if (same_ci and sd.get("note")) else None
        try:
            rep = checkins.record_reply(con, ci_id, m["id"], ans, note=pending_note)
        except core.PBError as e:
            sender.text(phone, err_text(e))
        else:
            if pending_note is not None:
                sender.text(phone, f"Recorded {ans.upper()} for check-in {ci_id}. Note saved.")
            else:
                note_kept = " Existing note kept." if (rep.get("note") or "").strip() else ""
                sender.text(phone, f"Recorded {ans.upper()} for check-in {ci_id}.{note_kept}")
        if same_ci:
            clear_state(phone)
        return
    if key == "use":
        pid, _, ans = val.rpartition(":")
        return use_answer(phone, m, pid, ans)
    if key == "q":
        qkey, _, ans = val.rpartition(":")
        core.record_twin_answer(con, m["id"], None, "q", qkey, "yes" if ans == "y" else "no")
        sender.text(phone, "Noted, thank you."); return
    if key == "ch":
        node_id, _, ans = val.rpartition(":")
        return charter_answer(phone, m, node_id, ans)
    if key == "go":
        cmd, _, node_id = val.partition(":")
        if cmd in STAGES: begin(phone, m, cmd, node_id)
        return
    if key == "ra":
        plan_id, _, verdict = val.partition(":")
        return approve_button(phone, m, plan_id, verdict)
    if key == "paid":
        try:
            core.require_payer(con, val, m["id"])           # treasurer over THIS payout's round, not a treasurer somewhere
        except core.PBError:
            return
        set_state(phone, "t_ref", {"payout_id": val})
        sender.text(phone, "Reply with the UPI/IMPS reference number."); return
    if key == "cs":
        return cosign_pick(phone, m, val)
    if key == "nx":
        return nxt(phone, m, val)
    if key == "pt":
        return pressure_pick(phone, m, val)
    state, d = get_state(phone)
    expects = {"pl": "p_lead", "pc": "p_confirm", "bc": "b_confirm", "rk": "r_pick", "rc": "r_confirm"}
    if not state or expects.get(key) != state:
        sender.text(phone, "That question is too old. Please start again: reply PROPOSE, VOTE, RANK or APPROVE."); return
    if key in ("pl", "pc"): propose_button(phone, m, key, val, d)
    elif key == "bc": ballot_button(phone, m, val, d)
    else: rank_button(phone, m, key, val, d)


def use_answer(phone: str, m: dict, pid: str, ans: str) -> None:
    """The commons_draft and commons_one_short buttons: yes backs the proposal for the member's business, no is kept."""
    try:
        p = core.get_proposal(con, pid)
        rnd = core.get_round(con, p["round_id"])
        via = core.require_in_tree(con, rnd["node_id"], m["id"])
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    core.record_twin_answer(con, m["id"], via["id"], "use", pid, "yes" if ans == "y" else "no")
    if ans != "y":
        sender.text(phone, templates.REPLIES["use_no"]); return
    try:
        p = core.cosign_proposal(con, pid, via["id"], m["id"])
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    n = len(db.j(p["cosign_nodes"], []))
    need_n = core.get_node(con, rnd["node_id"]).get("cosign_min") or 0
    rest = ", and it's on the ballot" if p["status"] == "eligible" else (f" of the {need_n} it needs" if need_n else "")
    sender.text(phone, templates.REPLIES["use_yes"].format(title=p["title"], n=n, rest=rest))


def template_cmd(phone: str, m: dict | None, cmd: str) -> None:
    if not m:
        return menu(phone, m)
    if cmd == "swap":
        node = db.row(con.execute("SELECT n.* FROM nodes n JOIN memberships ms ON ms.node_id=n.id WHERE ms.member_id=? AND ms.status='active' ORDER BY ms.role='coordinator' DESC LIMIT 1", (m["id"],)).fetchone())
        set_state(phone, "swap_text", {"node_id": node["id"] if node else None})
        sender.text(phone, templates.REPLIES["swap_ask"].format(business=node["name"] if node else "your business")); return
    if cmd == "ask":
        set_state(phone, "ask_text", {})
        sender.text(phone, "What would you like to know?"); return
    sender.text(phone, templates.REPLIES[cmd])


def menu(phone: str, m: dict | None) -> None:
    if not m:
        sender.text(phone, "Hello. To join, tap the link we sent you, or scan the card for your business."
                    + (" To register a new business, reply JOIN." if POOL else "")); return
    rows = [("cmd:status", "Status", "Where each round is"), ("cmd:propose", "Propose", "Put something on the list"),
            ("cmd:vote", "Vote", "Split 100 points"), ("cmd:rank", "Rank", "Order the plans"), ("cmd:approve", "Approve", "Approve or reject the plan")]
    rows.append(("cmd:need", "Need", "One thing your business needs"))
    b = intake.business_of(con, m["id"])
    if b and _pending(b[1]["id"], b[0]["id"]):
        rows.append(("cmd:questions", "Questions", "Answer by text or voice note"))
    if b and interview.enabled(con) and not interview.done(con, b[0]["id"]):
        rows.append(("cmd:talk", "Talk", "Tell the Commons what you want"))
    if db.row(con.execute("SELECT 1 FROM memberships WHERE member_id=? AND role='coordinator' AND status='active'", (m["id"],)).fetchone()):
        rows.append(("cmd:link", "Team link", "A link to forward to your team"))
        if cosignable(con, m["id"]): rows.append(("cmd:cosign", "Co-sign", "Back a proposal in the pool"))
    if advanceable(con, m["id"]): rows.append(("cmd:next", "Next stage", "Move your round on"))
    if is_treasurer(m):
        rows.append(("cmd:payouts", "Payouts", "What's waiting to be paid"))
    if _pending_checkin_for(m) and len(rows) < 10:
        rows.append(("cmd:checkin", "Check-in", "Answer an open follow-up question"))
    sender.list(phone, "What would you like to do?", "Choose", rows)


# ----------------------------------------------------------------------------
# joining
# ----------------------------------------------------------------------------
def do_join(phone: str, name: str | None, m: dict | None, code: str) -> None:
    if code:
        tok = None
        for kind in ("join_coord", "join_team", "join"):
            try:
                tok = core.read_token(con, code, kind); break
            except core.PBError:
                pass
        if not tok:
            sender.text(phone, "That link is too old. Please ask us for a new one."); return
        m = ensure_member(phone, name, m)
        node = core.get_node(con, tok["node_id"])
        if tok["kind"] == "join_coord":
            core.join_node(con, node["id"], m["id"], role="coordinator", auto_active=True)
            core.claim_application(con, node["id"], m["id"])   # a business that registered on the web form
            sender.text(phone, f"You're the coordinator for {node['name']}. You decide who's in, and you freeze the list and move the round along.")
            if node.get("parent_id") and not node.get("charter_at"):
                ask_charter(phone, node)
            else:
                send_staff_link(phone, node)
            return
        if core.is_role(con, node["id"], m["id"], ("coordinator", "treasurer")):
            send_staff_link(phone, node); return   # the owner tapped their own team link: don't demote them
        core.join_node(con, node["id"], m["id"], auto_active=True)   # active at once: the owner shared the link
        sender.text(phone, f"You have joined {node['name']}. I will message you here when there is something to do.")
        for c in coordinators(node["id"]):
            if c.get("wa_phone") and c["wa_phone"] != phone:
                send(c["wa_phone"], f"{name or 'Someone'} joined {node['name']}.")
        return
    if not POOL:
        sender.text(phone, "To join, please ask us for a link."); return
    try:
        core.get_node(con, POOL)
    except core.PBError:
        sender.text(phone, "Registration isn't open yet. Ask your coordinator for a join link."); return
    set_state(phone, "j_name", {})
    sender.text(phone, "Welcome. What's your business called?")




def finish_self_join(phone: str, name: str | None, m: dict | None, text: str) -> None:
    biz = re.sub(r"\s+", " ", text).strip()[:80]
    if len(biz) < 2:
        sender.text(phone, "Send the business's name."); return
    m = ensure_member(phone, name, m)
    slug = re.sub(r"[^a-z0-9]+", "-", biz.lower()).strip("-") or "business"
    node = core.create_node(con, core.unique_node_id(con, f"{POOL}/{slug}"), biz, kind="group", parent_id=POOL)
    core.join_node(con, node["id"], m["id"], role="coordinator", auto_active=True)
    clear_state(phone)
    sender.text(phone, f"Created {biz}. You're its coordinator.")
    ask_charter(phone, node)


def ask_charter(phone: str, node: dict) -> None:
    parent = core.get_node(con, node["parent_id"])
    sender.buttons(phone, f"{parent['name']}: five rules.\n\n{CHARTER}\n\nAgree, for {node['name']}?",
                   [(f"ch:{node['id']}:y", "Accept"), (f"ch:{node['id']}:n", "Not now")])


def charter_answer(phone: str, m: dict, node_id: str, ans: str) -> None:
    if not core.is_role(con, node_id, m["id"], ("coordinator",)):
        return
    node = core.get_node(con, node_id)
    if ans != "y":
        sender.text(phone, "No problem. Reply LINK when you're ready and I'll ask again."); return
    with db.tx(con):
        con.execute("UPDATE nodes SET charter_at=COALESCE(charter_at,?) WHERE id=?", (db.now(), node_id))
    sender.text(phone, f"Accepted. {node['name']} is in {core.get_node(con, node['parent_id'])['name']}.")
    send_staff_link(phone, node)
    twin.schedule(node["parent_id"])
    if core.has_need(con, node_id):   # the form already asked
        return
    set_state(phone, "n_text", {"node_id": node_id})
    sender.text(phone, "One more question. What is one thing your business needs right now? A short answer is fine. Reply SKIP if you do not want to answer.")


def send_staff_link(phone: str, node: dict) -> None:
    tok = core.mint_token(con, "join", node_id=node["id"], ttl=core.TOKEN_TTL_JOIN)
    sender.text(phone, f"Share this with your team so they can vote too:\n{join_link(tok)}\n\n"
                       f"Anyone who taps it joins {node['name']} straight away. It works for a week; reply LINK for a fresh one.")


def staff_link(phone: str, m: dict | None) -> None:
    if not m:
        return menu(phone, m)
    mine = db.rows(con.execute("SELECT n.* FROM nodes n JOIN memberships ms ON ms.node_id=n.id WHERE ms.member_id=? AND ms.role='coordinator' AND ms.status='active' ORDER BY n.id", (m["id"],)).fetchall())
    if not mine:
        sender.text(phone, "Only a coordinator can make team links. Ask yours."); return
    for node in mine:
        if node.get("parent_id") and not node.get("charter_at"):
            ask_charter(phone, node)
        else:
            send_staff_link(phone, node)


# ----------------------------------------------------------------------------
# status and the round
# ----------------------------------------------------------------------------
def status(phone: str, m: dict | None) -> None:
    if not m:
        return menu(phone, m)
    out = []
    for x in db.rows(con.execute("SELECT node_id FROM memberships WHERE member_id=? AND status='active' ORDER BY node_id", (m["id"],)).fetchall()):
        node = core.get_node(con, x["node_id"])
        rnd = core.current_round(con, x["node_id"])
        if not rnd:
            out.append(f"{node['name']} · no round open"); continue
        out.append(f"{node['name']} · {rnd['status']} · budget {rupees(core.spendable_budget(con, rnd))}")
        for p in core.eligible_proposals(con, rnd["id"]):
            out.append(f"  – {p['title']} (ideal {rupees(p['ideal_paise'])})")
        if rnd.get("ballot_kind") == "ticks" and rnd["status"] in ("ratifying", "ratified", "paid"):
            plan = db.row(con.execute("SELECT id FROM plans WHERE round_id=? AND rule='mes'", (rnd["id"],)).fetchone())
            if plan:
                out.append("  " + tick_ballot.format_rupee_receipt(con, rnd, m["id"], plan["id"]))
        else:
            rec = receipt_line(con, rnd, m["id"])
            if rec:
                out.append("  your share went: " + rec)
    sender.text(phone, ("\n".join(out) or "Nothing open right now.") + f"\n\nOpen: {login_url(m)}")


def login(phone: str, m: dict | None) -> None:
    """A one-tap sign-in link, and a hint that the site's code also works now that this chat is open."""
    if not m:
        return menu(phone, m)
    sender.text(phone, f"Open this on your phone to sign in: {login_url(m)}\n\nOr go to cyberneticsociety.com/app and ask for a code; it comes here.")


def begin(phone: str, m: dict | None, cmd: str, node_id: str | None = None) -> None:
    if not m:
        return menu(phone, m)
    stage, verb = STAGES[cmd]
    found = [(n, r) for n, r in rounds_at(con, m["id"], stage) if node_id in (None, n["id"])]
    if cmd == "ballot" and found:
        ok, unverified = [], False
        for n, r in found:
            via = core.node_in_tree(con, r["node_id"], m["id"])
            if via and core.is_unverified_child(con, via["id"]):
                unverified = True
            elif core.can_ballot(con, r, m["id"]):
                ok.append((n, r))
        if not ok:
            sender.text(phone, err_text(core.PBError("not_verified" if unverified else "node_votes_by_coordinator"))); return
        found = ok
    if not found:
        sender.text(phone, f"Nothing to {verb} right now. Reply STATUS to see where each round is."); return
    if cmd == "propose" and _unverified_business(m):
        sender.text(phone, err_text(core.PBError("not_verified"))); return      # said before the six questions, not after them
    if len(found) > 1:
        sender.list(phone, "Which one?", "Choose", [(f"go:{cmd}:{n['id']}", n["name"], "") for n, _ in found]); return
    node, rnd = found[0]
    {"propose": start_propose, "ballot": start_ballot, "rank": start_rank, "approve": start_approve}[cmd](phone, m, node, rnd)


def _unverified_business(m: dict) -> bool:
    """This member's business registered on the form and the person who runs the Commons has not checked it yet."""
    b = intake.business_of(con, m["id"])
    return bool(b and core.is_unverified_child(con, b[0]["id"]))


# --- propose ----------------------------------------------------------------
def start_propose(phone: str, m: dict, node: dict, rnd: dict) -> None:
    set_state(phone, "p_title", {"round_id": rnd["id"], "node": node["name"]})
    sender.text(phone, f"A proposal for {node['name']}. What's it called? (Reply CANCEL to stop.)")


def propose_text(phone: str, m: dict, state: str, d: dict, text: str) -> None:
    if state == "p_title":
        if not text: sender.text(phone, "Send a short title."); return
        d["title"] = text[:120]; set_state(phone, "p_text", d)
        sender.text(phone, "Describe it in a few lines: what it is, who it's for, what the money buys.")
    elif state == "p_text":
        d["text"] = text[:2000]; set_state(phone, "p_ideal", d)
        sender.text(phone, "Ideal amount, in rupees?")
    elif state == "p_ideal":
        v = parse_rupees(text)
        if not v: sender.text(phone, "A whole number of rupees above 0, e.g. 5000."); return
        d["ideal"] = v; set_state(phone, "p_min", d)
        sender.text(phone, "The least that would still make it worth doing, in rupees? Send 0 if any amount helps.")
    elif state == "p_min":
        v = parse_rupees(text)
        if v is None or v > d["ideal"]: sender.text(phone, f"A whole number of rupees from 0 to {d['ideal']}."); return
        d["min"] = v; set_state(phone, "p_lead", d)
        sender.buttons(phone, "Will you lead it? The lead organises it and names the vendor; the fund pays them directly.",
                       [("pl:y", "Yes, I'll lead"), ("pl:n", "No")])
    elif state == "p_upi":
        if text.lower() != "skip":
            if not re.fullmatch(r"[\w.\-]{2,256}@[\w.\-]{2,64}", text):
                sender.text(phone, "That doesn't look like a UPI id (name@bank). Or send skip."); return
            d["upi"] = text
        set_state(phone, "p_confirm", d)
        sender.buttons(phone, proposal_summary(d), [("pc:y", "Submit"), ("pc:n", "Cancel")])


def propose_button(phone: str, m: dict, key: str, ans: str, d: dict) -> None:
    if key == "pl":
        d["lead"] = ans == "y"
        if d["lead"] and not m.get("upi_id"):
            set_state(phone, "p_upi", d)
            sender.text(phone, "The vendor's UPI id, if you have a quote (e.g. shop@okaxis)? Only the treasurer sees it. Send skip to add it later."); return
        set_state(phone, "p_confirm", d)
        sender.buttons(phone, proposal_summary(d), [("pc:y", "Submit"), ("pc:n", "Cancel")])
    elif key == "pc":
        clear_state(phone)
        if ans != "y":
            sender.text(phone, "Okay, I stopped. Nothing was saved."); return
        if d.get("upi"):
            with db.tx(con): con.execute("UPDATE members SET upi_id=? WHERE id=?", (d["upi"], m["id"]))
        try:
            p = core.add_proposal(con, d["round_id"], m["id"], title=d["title"], text=d["text"], ideal_paise=d["ideal"] * 100,
                                  min_paise=d["min"] * 100, lead_id=m["id"] if d["lead"] else None)
        except core.PBError as e:
            sender.text(phone, err_text(e)); return
        sender.text(phone, "Submitted. It's on the list." if p["status"] == "eligible" else "Saved as a draft. It reaches the ballot once someone leads it.")


# --- ballot -----------------------------------------------------------------
def start_ballot(phone: str, m: dict, node: dict, rnd: dict) -> None:
    if rnd.get("ballot_kind") == "ticks":
        cur = db.j((db.row(con.execute("SELECT picks FROM tick_ballots WHERE round_id=? AND member_id=?", (rnd["id"], m["id"])).fetchone()) or {}).get("picks"), [])
        text, pids, _ = tick_ballot.format_tick_prompt(con, node, rnd, cur)
        set_state(phone, "tick_ballot", {"round_id": rnd["id"], "pids": pids})
        sender.text(phone, text); return
    cur = db.j((db.row(con.execute("SELECT points FROM ballots WHERE round_id=? AND member_id=?", (rnd["id"], m["id"])).fetchone()) or {}).get("points"), {})
    text, ids, titles = ballot_prompt(con, node, rnd, cur)
    set_state(phone, "b_points", {"round_id": rnd["id"], "ids": ids, "titles": titles})
    sender.text(phone, text + f"\n\nOr do it on the page: {login_url(m, node['id'])}")


def tick_ballot_text(phone: str, m: dict, d: dict, text: str) -> None:
    picks = tick_ballot.parse_tick_reply(text, d["pids"])
    if isinstance(picks, str):
        sender.text(phone, picks); return
    clear_state(phone)
    try:
        tb = tick_ballot.submit_tick_ballot(con, d["round_id"], m["id"], picks)
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    if not picks:
        sender.text(phone, "Saved: you ticked no ideas."); return
    titles = {p["id"]: p["title"] for p in core.eligible_proposals(con, d["round_id"])}
    picked = ", ".join(titles.get(pid, pid) for pid in picks)
    again = " (This replaces your earlier ballot.)" if tb["revision"] > 1 else ""
    sender.text(phone, f"Saved: you ticked {picked}.{again}")


def ballot_text(phone: str, m: dict, d: dict, text: str) -> None:
    pts = parse_points(text, d["ids"])
    if isinstance(pts, str):
        sender.text(phone, pts + " Try again, or reply CANCEL."); return
    d["points"] = pts; set_state(phone, "b_confirm", d)
    names = dict(zip(d["ids"], d["titles"])) | {"_unspent": "left unspent"}
    sender.buttons(phone, "Your ballot:\n" + "\n".join(f"{v:>3}  {names[k]}" for k, v in pts.items()), [("bc:y", "Submit"), ("bc:n", "Cancel")])


def ballot_button(phone: str, m: dict, ans: str, d: dict) -> None:
    clear_state(phone)
    if ans != "y":
        sender.text(phone, "Okay, I stopped. Nothing was saved."); return
    try:
        b = core.submit_ballot(con, d["round_id"], m["id"], d["points"])
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    sender.text(phone, "Ballot saved." + (" (This replaces your earlier one.)" if b["revision"] > 1 else "") + " Reply VOTE to change it until ballots close.")


# --- rank -------------------------------------------------------------------
def start_rank(phone: str, m: dict, node: dict, rnd: dict) -> None:
    plans = core.plans_of(con, rnd["id"])
    lines = [f"{node['name']}: four ways to spend {rupees(core.spendable_budget(con, rnd))}."]
    for pl in plans:
        lines += [f"\n{RULE_NAMES.get(pl['rule'], pl['rule'])}" + ("" if pl["valid"] else " (not valid)")] + plan_lines(con, rnd, pl)
    rec = receipt_line(con, rnd, m["id"])
    if rec:
        lines.append("\nUnder Equal Shares your share went to: " + rec)
    lines.append(f"\nSee it laid out: {login_url(m, node['id'])}")
    d = {"round_id": rnd["id"], "plans": {pl["id"]: RULE_NAMES.get(pl["rule"], pl["rule"]) for pl in plans}, "order": []}
    set_state(phone, "r_pick", d)
    sender.text(phone, "\n".join(lines))
    sender.list(phone, "Which plan is best?", "Pick", rank_rows(d))


def rank_rows(d: dict) -> list[tuple[str, str, str]]:
    return [(f"rk:{pid}", name, "") for pid, name in d["plans"].items() if pid not in d["order"]]


def rank_button(phone: str, m: dict, key: str, val: str, d: dict) -> None:
    if key == "rk":
        if val not in d["plans"] or val in d["order"]: return
        d["order"].append(val)
        so_far = "\n".join(f"{i}. {d['plans'][p]}" for i, p in enumerate(d["order"], 1))
        if len(d["order"]) < len(d["plans"]):
            set_state(phone, "r_pick", d)
            sender.list(phone, f"{so_far}\n\nNext?", "Pick", rank_rows(d)); return
        set_state(phone, "r_confirm", d)
        sender.buttons(phone, f"Your ranking:\n{so_far}", [("rc:y", "Submit"), ("rc:n", "Start over")])
    elif key == "rc":
        if val != "y":
            d["order"] = []; set_state(phone, "r_pick", d)
            sender.list(phone, "From the top: which plan is best?", "Pick", rank_rows(d)); return
        clear_state(phone)
        try:
            core.submit_ranking(con, d["round_id"], m["id"], d["order"])
        except core.PBError as e:
            sender.text(phone, err_text(e)); return
        sender.text(phone, "Ranking saved. Reply RANK to change it until the winner is picked.")


# --- approve ----------------------------------------------------------------
def start_approve(phone: str, m: dict, node: dict, rnd: dict) -> None:
    plan = db.row(con.execute("SELECT * FROM plans WHERE id=?", (rnd["winner_plan_id"],)).fetchone())
    if rnd.get("ballot_kind") == "ticks" and core.children(con, node["id"]):
        # a pool's tick vote, in plain words and with the rule as it really is: businesses decide, and silence is neither yes nor no
        spent = sum(int(v or 0) for v in db.j(plan["amounts"], {}).values())
        fund = core.spendable_budget(con, rnd)
        rule = ("It goes ahead if more than half of the businesses that answer say yes." if node.get("pool_ratify") == "majority"
                else "It goes ahead only if every business says yes.")
        text = (f"The votes are counted at the {node['name']}. This is what the fund would pay for:\n" + "\n".join(plan_lines(con, rnd, plan))
                + (f"\n\n{rupees(fund - spent)} of {rupees(fund)} is not used in this plan." if fund > spent else "")
                + f"\n\nDoes your business agree? {rule}")
        sender.buttons(phone, text, [(f"ra:{plan['id']}:approve", "Approve"), (f"ra:{plan['id']}:reject", "Reject")]); return
    eligible = len(core.active_members(con, node["id"]))
    need = -(-node["ratify_pct"] * eligible // 100)
    text = (f"{node['name']}: the winning plan is {RULE_NAMES.get(plan['rule'], plan['rule'])}.\n" + "\n".join(plan_lines(con, rnd, plan))
            + f"\n\nIt is funded only if {need} of {eligible} members ({node['ratify_pct']}%) approve. Not answering counts as not approving.")
    sender.buttons(phone, text, [(f"ra:{plan['id']}:approve", "Approve"), (f"ra:{plan['id']}:reject", "Reject")])


def approve_button(phone: str, m: dict, plan_id: str, verdict: str) -> None:
    rnd = db.row(con.execute("SELECT r.* FROM rounds r JOIN plans p ON p.round_id=r.id WHERE p.id=?", (plan_id,)).fetchone())
    if not rnd or rnd["winner_plan_id"] != plan_id:
        sender.text(phone, "That plan is no longer the one up for approval. Reply APPROVE again."); return
    try:
        core.submit_ratification(con, rnd["id"], m["id"], plan_id, verdict)
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    sender.text(phone, ("Approved." if verdict == "approve" else "Rejected.") + " Reply APPROVE to change your answer until approval closes.")


# --- needs, co-signing, contributions, next ----------------------------------
def need(phone: str, m: dict | None, text: str, node_id: str | None = None) -> None:
    if not m:
        return menu(phone, m)
    if not text:
        mine = db.rows(con.execute("SELECT node_id FROM memberships WHERE member_id=? AND status='active' ORDER BY node_id", (m["id"],)).fetchall())
        if not mine:
            return menu(phone, m)
        set_state(phone, "n_text", {"node_id": mine[0]["node_id"]})
        sender.text(phone, "What is one thing your business needs? A short answer is fine."); return
    if not node_id:
        r = db.row(con.execute("SELECT node_id FROM memberships WHERE member_id=? AND status='active' ORDER BY node_id LIMIT 1", (m["id"],)).fetchone())
        if not r:
            return menu(phone, m)
        node_id = r["node_id"]
    try:
        core.add_need(con, node_id, m["id"], text)
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    sender.text(phone, "Thank you, saved. If other businesses need the same thing, it can become a shared idea for the fund.")
    parent = core.get_node(con, node_id).get("parent_id")
    if parent:
        twin.schedule(parent)


def cosign(phone: str, m: dict | None) -> None:
    if not m:
        return menu(phone, m)
    if _unverified_business(m):
        sender.text(phone, err_text(core.PBError("not_verified"))); return
    opts = cosignable(con, m["id"])
    if not opts:
        sender.text(phone, "Nothing to co-sign right now: either no pool round is taking proposals, or your business has backed everything on the list."); return
    pool, rnd, props, _node = opts[0]
    sender.list(phone, f"{pool['name']}: which of these does your business want? Once {pool.get('cosign_min') or 1} businesses back one, it goes to the vote.", "Pick",
                [(f"cs:{p['id']}", p["title"], ("for you · " if p.get("suggested") else "") + f"ideal {rupees(p['ideal_paise'])}" + ("" if p["lead_id"] else " · no lead yet")) for p in props])


def cosign_pick(phone: str, m: dict, pid: str) -> None:
    try:
        p = core.get_proposal(con, pid)
        rnd = core.get_round(con, p["round_id"])
        via = core.require_in_tree(con, rnd["node_id"], m["id"])
        p = core.cosign_proposal(con, pid, via["id"], m["id"])
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    n = len(db.j(p["cosign_nodes"], []))
    need_n = core.get_node(con, rnd["node_id"]).get("cosign_min") or 0
    sender.text(phone, f"Co-signed. \"{p['title']}\" is backed by {n} business{'es' if n != 1 else ''}" + (f" of the {need_n} it needs" if need_n else "")
                + (", and it's on the ballot." if p["status"] == "eligible" else (". It still needs a lead." if not p["lead_id"] else ".")))


def contribute(phone: str, m: dict | None, amount: str) -> None:
    if not m:
        return menu(phone, m)
    mine = [n for n in coordinated(con, m["id"]) if n.get("parent_id")]
    if not mine:
        sender.text(phone, "Only a business's coordinator records its contribution."); return
    v = parse_rupees(amount)
    if not v:
        sender.text(phone, "Reply CONTRIBUTE and the amount in rupees, e.g. CONTRIBUTE 500."); return
    node = mine[0]
    try:
        core.require_verified_actor(con, node["id"], m["id"])       # a typed amount raises what the vote hands out: not from an unverified business
        core.contribute(con, node["id"], v * 100, member_id=m["id"])
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    rnd = core.current_round(con, node["parent_id"])
    sender.text(phone, f"Recorded: {node['name']} puts {rupees(v * 100)} into this round. The pool can now spend {rupees(core.spendable_budget(con, rnd))}. "
                       "Pay your share to the vendor when the item is bought; the treasurer pays the matched part.")


def _tick_turnout(node: dict, rnd: dict) -> str | None:
    """For a pool's tick vote about to be closed, or its result about to be settled: how many businesses have answered, in
    words. Closing either cannot be undone, and a vote closed on 3 of 15, or an approval closed with no answers, is a
    mistake a person should see before making it. None for any other round or stage."""
    if rnd.get("ballot_kind") != "ticks" or rnd["status"] not in ("ballots", "ratifying"):
        return None
    kids = core.affected_children(con, node["id"])
    if not kids:
        return None
    table = "tick_ballots" if rnd["status"] == "ballots" else "ratifications"
    said = {x["member_id"] for x in db.rows(con.execute(f"SELECT member_id FROM {table} WHERE round_id=?", (rnd["id"],)).fetchall())}
    n = sum(1 for k in kids if said & {x["member_id"] for x in db.rows(con.execute("SELECT member_id FROM memberships WHERE node_id=? AND status='active'", (k["id"],)).fetchall())})
    if rnd["status"] == "ballots":
        return f"{n} of {len(kids)} businesses have voted. Closing the vote counts it now, and it cannot be opened again. Reply NEXT YES to close it."
    return (f"{n} of {len(kids)} businesses have said yes or no to the result. Closing now settles it, and it cannot be opened again"
            + (". With no answers the round fails" if n == 0 else "") + ". Reply NEXT YES to close it.")


def nxt(phone: str, m: dict | None, node_id: str | None = None, confirmed: bool = False) -> None:
    if not m:
        return menu(phone, m)
    opts = [(n, r) for n, r in advanceable(con, m["id"]) if node_id in (None, n["id"])]
    if not opts:
        sender.text(phone, "Nothing to move on right now."); return
    if len(opts) > 1:
        sender.list(phone, "Which round?", "Choose", [(f"nx:{n['id']}", n["name"], NEXT_STEP[r["status"]]) for n, r in opts]); return
    node, rnd = opts[0]
    if not confirmed:
        ask = _tick_turnout(node, rnd)
        if ask:
            sender.text(phone, ask); return
    try:
        step = core.advance(con, rnd["id"])
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    from . import web
    web._announce(node["id"], step)
    rnd = core.get_round(con, rnd["id"])
    sender.text(phone, f"Done: {NEXT_STEP.get(rnd['status'], 'the round is ' + rnd['status'])}." if rnd["status"] in NEXT_STEP else f"Done. The round is {rnd['status']}.")


def open_ticks(phone: str, m: dict | None) -> None:
    if not m:
        return menu(phone, m)
    if not is_treasurer(m):
        sender.text(phone, "Treasurer only."); return
    pools = db.rows(con.execute(
        """SELECT n.* FROM nodes n JOIN memberships ms ON ms.node_id=n.id
           WHERE ms.member_id=? AND ms.role='treasurer' AND ms.status='active'
           ORDER BY (n.kind='pool') DESC, (n.parent_id IS NULL) DESC, n.id""",
        (m["id"],),
    ).fetchall())
    target = None
    for n in pools:
        rnd = core.current_round(con, n["id"])
        if rnd and rnd["status"] == "proposals":
            target = (n, rnd); break
    if not target:
        sender.text(phone, "No round is taking proposals right now."); return
    node, rnd = target
    try:
        props = core.freeze_proposals(con, rnd["id"], ballot_kind="ticks")
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    n_props = len(props)
    sender.text(phone, f"Tick vote open for {node['name']}: {n_props} eligible {'idea' if n_props == 1 else 'ideas'}. Shops can now reply VOTE.")


def receipt(phone: str, m: dict | None) -> None:
    if not m:
        return menu(phone, m)
    seen, found = set(), []
    for x in db.rows(con.execute("SELECT node_id FROM memberships WHERE member_id=? AND status='active' ORDER BY node_id", (m["id"],)).fetchall()):
        node = core.get_node(con, x["node_id"])
        for nid in (node["id"], node.get("parent_id")):
            if not nid or nid in seen:
                continue
            seen.add(nid)
            rnd = core.current_round(con, nid)
            if not rnd or rnd.get("ballot_kind") != "ticks" or rnd["status"] not in ("ratifying", "ratified", "paid"):
                continue
            plan = db.row(con.execute("SELECT * FROM plans WHERE round_id=? AND rule='mes'", (rnd["id"],)).fetchone())
            if plan:
                found.append((core.get_node(con, nid), rnd, plan))
    if not found:
        sender.text(phone, "No tick-vote receipt is ready yet. Reply STATUS to see where each round is."); return
    if len(found) == 1:
        _, rnd, plan = found[0]
        sender.text(phone, tick_ballot.format_rupee_receipt(con, rnd, m["id"], plan["id"])); return
    sender.text(phone, "\n".join(f"{n['name']}: {tick_ballot.format_rupee_receipt(con, r, m['id'], pl['id'])}" for n, r, pl in found))


# --- treasurer --------------------------------------------------------------
def payouts(phone: str, m: dict | None) -> None:
    if not m or not is_treasurer(m):
        sender.text(phone, "Treasurer only."); return
    q = core.payout_queue_for(con, m["id"])
    if not q:
        sender.text(phone, "Nothing to pay."); return
    rows = []
    for x in q[:10]:
        pa = x["payee_upi"] or x["lead_upi"]
        note = f"{x['round_id']} {x['title']}"
        text = f"{x['title']} · {rupees(x['amount_paise'])} · {x['kind']}\nto: {pa or 'no UPI id yet'}\nremark: {note}"
        if pa:
            text += f"\n{core.upi_link(pa, x['amount_paise'], note)}"
        if len(q) == 1:
            sender.buttons(phone, text, [(f"paid:{x['id']}", "Mark paid")]); return
        sender.text(phone, text)
        rows.append((f"paid:{x['id']}", x["title"][:24], f"{rupees(x['amount_paise'])} to {pa or 'no UPI id yet'}"))
    # one list for all of them: where buttons arrive as numbers (Twilio), a "1" under each payout would all mean the last one
    sender.list(phone, "Which one did you pay?" + (f" (the first 10 of {len(q)})" if len(q) > 10 else ""), "Choose", rows)


# ----------------------------------------------------------------------------
# the Commons' questions (intake.py): the first interview, questions to everyone, pressure tests
# ----------------------------------------------------------------------------
def start_intake(phone: str, m: dict | None) -> None:
    if not m:
        return menu(phone, m)
    b = intake.business_of(con, m["id"])
    if not b:
        sender.text(phone, "This is for businesses in the Commons. To join, tap the link we sent you."); return
    node, pool = b
    intake.ensure_script(con, pool["id"])
    pend = _pending(pool["id"], node["id"])
    if not pend:
        if interview.enabled(con) and not interview.done(con, node["id"]):
            return start_talk(phone, m)      # nothing was asked of everyone: the conversation is the questions
        sender.text(phone, "You have answered all the questions. Thank you. I will message you when there is a new one."); return
    sender.text(phone, intake.INTRO)
    put_next(phone, {"pool": pool["id"], "node": node["id"], "skip": []}, pend, "")


def put_next(phone: str, d: dict, pend: list[dict], lead: str) -> None:
    q = pend[0]
    d["q"] = q["id"]
    set_state(phone, "iq", d)
    left = f"({len(pend)} to go) " if len(pend) > 1 else ""
    sender.text(phone, (lead + "\n\n" if lead else "") + left + q["text"])


def intake_reply(phone: str, m: dict, state: str, d: dict, text: str, via: str) -> None:
    low = text.strip().lower().rstrip(".")
    if via == "text" and low == "redo" and d.get("last"):
        q = intake.get_question(con, d["last"])
        d["q"] = q["id"]; set_state(phone, "iq", d)
        sender.text(phone, q["text"]); return
    if state == "iq_end":
        clear_state(phone)
        return menu(phone, m)
    lead = "Passed."
    if via == "text" and low in ("skip", "pass"):
        d.setdefault("skip", []).append(d["q"])
    else:
        try:
            a = intake.record(con, d["q"], d["node"], m["id"], text, via)
        except core.PBError as e:
            clear_state(phone)
            sender.text(phone, err_text(e)); return
        d["last"] = d["q"]
        lead = f'I heard: "{a["text"][:300]}". Reply REDO if that is wrong.' if via == "voice" else "Noted."
        if intake.get_question(con, d["q"])["key"] == "one_thing" and not core.has_need(con, d["node"]):
            try:   # what the business would have the Commons buy is its need, unless it already gave one
                core.add_need(con, d["node"], m["id"], a["text"][:280])
                twin.schedule(d["pool"])
            except core.PBError:
                pass
    pend = _pending(d["pool"], d["node"], skip=d.get("skip") or [])
    if pend:
        return put_next(phone, d, pend, lead)
    set_state(phone, "iq_end", d)
    more = " To tell us what your business wants from the fund, reply TALK." if interview.enabled(con) and not interview.done(con, d["node"]) else ""
    sender.text(phone, lead + "\n\nThat is all for now. Thank you. I will message you when there is a new question. "
                              "To answer a question you skipped, reply QUESTIONS." + more)


def _pool_run_by(m: dict) -> dict | None:
    """The pool this member runs as treasurer or coordinator: a node that has businesses under it."""
    return db.row(con.execute("""SELECT n.* FROM nodes n JOIN memberships ms ON ms.node_id=n.id
                                 WHERE ms.member_id=? AND ms.role IN ('treasurer','coordinator') AND ms.status='active'
                                   AND EXISTS (SELECT 1 FROM nodes k WHERE k.parent_id=n.id) ORDER BY n.id LIMIT 1""", (m["id"],)).fetchone())


def put_question(pool: dict, q: dict) -> int:
    """Send one question to every business's coordinators. Someone inside their 24-hour window with nothing else open
    can answer by simply replying; anyone else gets one line (a template, outside the window) and replies QUESTIONS."""
    reached, seen = 0, set()
    for k in core.children(con, pool["id"]):
        for c in coordinators(k["id"]):
            ph = c.get("wa_phone")
            if not ph or ph in seen or opted_out(c):
                continue
            seen.add(ph)
            inside = bool(c.get("wa_last_in_at") and c["wa_last_in_at"] > db.now() - WINDOW)
            if inside and get_state(ph)[0] in (None, "iq_end"):
                if send(ph, f"A question for every business in {pool['name']}:\n\n{q['text']}\n\nReply here, typed or as a voice note. SKIP to pass."):
                    set_state(ph, "iq", {"pool": pool["id"], "node": k["id"], "q": q["id"], "skip": []})
                    reached += 1
            elif inside or not QUESTION_TEMPLATE:
                reached += send(ph, f"{pool['name']} has a question for {k['name']}: {q['text']} Reply QUESTIONS to answer.")
            else:
                # outside the window, a template of its own: a fixed sentence around the business and the question reads
                # to Meta as what it is, where the catch-all PB_WA_TEMPLATE (one variable for everything) is filed as marketing
                try:
                    sender.template(ph, QUESTION_TEMPLATE, [k["name"], q["text"]])
                    reached += 1
                except Exception as e:
                    log.info("wa question template to %s… skipped: %s", ph[:5], type(e).__name__)
    return reached


def ask_all(phone: str, m: dict | None, text: str) -> None:
    pool = _pool_run_by(m) if m else None
    if not pool:
        sender.text(phone, "Only the Commons' treasurer or coordinator asks everyone a question."); return
    if not text:
        sender.text(phone, "Reply ASKALL and the question, e.g. ASKALL Would you use a shared delivery rider on weekends?"); return
    try:
        q = intake.ask(con, pool["id"], text, m["id"])
    except core.PBError as e:
        sender.text(phone, "A question needs a few words." if e.code == "question_too_short" else err_text(e)); return
    n = put_question(pool, q)
    sender.text(phone, f"Asked. It reached {n} business contact{'s' if n != 1 else ''} on WhatsApp. Answers as they come: {BASE_URL}/app/")


def pressure(phone: str, m: dict | None) -> None:
    pool = _pool_run_by(m) if m else None
    if not pool:
        sender.text(phone, "Only the Commons' treasurer or coordinator opens a pressure test."); return
    rnd = core.current_round(con, pool["id"])
    props = db.rows(con.execute("SELECT * FROM proposals WHERE round_id=? AND status IN ('eligible','draft') ORDER BY created_at", (rnd["id"],)).fetchall()) if rnd else []
    if not props:
        sender.text(phone, "There is no proposal on the table to test."); return
    sender.list(phone, "Which proposal should every business weigh in on? Each is asked what would make it fail for them, and what would fix it.",
                "Pick", [(f"pt:{p['id']}", p["title"], f"ideal {rupees(p['ideal_paise'])}") for p in props[:10]])


def pressure_pick(phone: str, m: dict, pid: str) -> None:
    pool = _pool_run_by(m)
    if not pool:
        return
    try:
        q = intake.pressure_test(con, pool["id"], pid, m["id"])
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    n = put_question(pool, q)
    sender.text(phone, f"Asked. It reached {n} business contact{'s' if n != 1 else ''} on WhatsApp. Answers as they come: {BASE_URL}/app/")


def try_out(phone: str, m: dict | None, what: str) -> None:
    """A rehearsal for whoever runs the pool, on their own number, that touches nobody else and saves nothing: the
    voice path (download, transcription) and the two templates, each reported in plain words."""
    if not (m and _pool_run_by(m)):
        sender.text(phone, "TRY is for the Commons' treasurer or coordinator."); return
    if what.startswith("talk"):
        what = "16 last"                              # the conversation a business would get, as the last to answer
    if what and not what.startswith(("as ", "16", "template")) and what != "as":
        named = [k for k in core.children(con, _pool_run_by(m)["id"]) if what in k["name"].lower()]
        if len(named) == 1:
            what = "as " + what                       # TRY gramiyo is TRY AS gramiyo
    if what.startswith("as"):                         # TRY AS <business>: what that business's owner would see
        if not interview.available():
            sender.text(phone, "This rehearsal needs the AI model's key on the service (ANTHROPIC_API_KEY)."); return
        pool = _pool_run_by(m)
        want = " ".join(what[2:].split())
        kids = sorted(core.children(con, pool["id"]), key=lambda k: k["name"].lower())
        hits = [k for k in kids if want and k["name"].lower() == want] or [k for k in kids if want and want in k["name"].lower()]
        if len(hits) != 1:
            sender.text(phone, ("More than one business matches. " if len(hits) > 1 else "") + "Reply TRY AS and one of these names:\n"
                        + "\n".join(f"- {k['name']}" for k in (hits or kids))); return
        d, say = rehearse.start_as(con, pool["id"], hits[0], TALK_INTRO)
        set_state(phone, "p16", d)
        sender.text(phone, say); return
    if what.startswith("16"):
        if not interview.available():
            sender.text(phone, "This rehearsal needs the AI model's key on the service (ANTHROPIC_API_KEY)."); return
        pos = next((p for p in rehearse.POSITIONS if p in what), "last")
        d, say = rehearse.start(con, _pool_run_by(m)["id"], pos)
        set_state(phone, "p16", d)
        sender.text(phone, say); return
    if what.startswith("template"):
        lines = []
        for label, name, params in (("question", QUESTION_TEMPLATE, ["Test Business", "This is a test of the question template. No answer is needed."]),
                                    ("notice", TEMPLATE, ["This is a test of the notice template. No answer is needed."])):
            if not name:
                lines.append(f"{label}: no template is set"); continue
            try:
                sender.template(phone, name, params)
                lines.append(f"{label} ({name}): sent. It should arrive as its own message")
            except httpx.HTTPStatusError as e:
                lines.append(f"{label} ({name}): refused, {e.response.status_code} {e.response.text[:160]}")
            except Exception as e:
                lines.append(f"{label} ({name}): failed, {type(e).__name__}: {str(e)[:120]}")
        sender.text(phone, "Template test.\n" + "\n".join(lines)); return
    set_state(phone, "try", {})
    sender.text(phone, "Test mode. Send a voice note (under 30 seconds) and I'll show what I heard. Nothing is saved and no business is "
                       "messaged. Reply TRY TEMPLATE to have both templates sent to this number, TRY TALK to rehearse the conversation, "
                       "TRY 16 to rehearse as a sixteenth business (add FIRST, MIDDLE or LAST), TRY AS and a business's name to see what its owner would see, CANCEL to stop.")


# ----------------------------------------------------------------------------
# the first message to every business (invite.py)
# ----------------------------------------------------------------------------
def _invited(m: dict | None) -> bool:
    """A business that was sent the first message, has not had its conversation, and can have it now."""
    if not m or not interview.enabled(con):
        return False
    b = intake.business_of(con, m["id"])
    return bool(b and invite.waiting(con, b[0]["id"]))


def _invite_deliver(phone: str, line: str) -> None:
    if not TEMPLATE:
        raise LookupError("no notice template (PB_WA_TEMPLATE)")
    sender.template(phone, TEMPLATE, [line])


def _invite_scope(words: str) -> tuple[str, list[str]]:
    w = words.strip()
    if w.lower().startswith("verified"):
        return "verified", []
    if w.lower().startswith("only"):
        return "only", [x for x in re.split(r"[,;\n]", w[4:]) if x.strip()]
    return "all", []


def invite_cmd(phone: str, m: dict | None, rest: str) -> None:
    """INVITE: preview. INVITE VERIFIED / INVITE ONLY <names, by comma>: a narrower preview. INVITE TEST: the message to
    this number only. INVITE SEND <code>: send what the last preview showed. INVITE STATUS. INVITE RESOLVE <name> SENT|RETRY."""
    pool = _pool_run_by(m) if m else None
    if not pool:
        sender.text(phone, "INVITE is for the Commons' treasurer or coordinator."); return
    sub, _, more = rest.partition(" ")
    sub = sub.lower()
    if sub == "test":
        line = invite.line_for("Your Business")
        try:
            _invite_deliver(phone, line)
        except httpx.HTTPStatusError as e:
            sender.text(phone, f"Test not sent. WhatsApp refused it: {e.response.status_code} {e.response.text[:160]}"); return
        except Exception as e:
            sender.text(phone, f"Test not sent: {type(e).__name__}: {str(e)[:120]}"); return
        sender.text(phone, "Test sent to this number only. It should arrive as its own message. No business was messaged."); return
    if sub == "status":
        st = invite.status(con, pool["id"])["rows"]
        by: dict[str, list[str]] = {}
        for r in st:
            by.setdefault(r["status"], []).append(r["name"])
        lines = [f"{k} ({len(v)}): " + ", ".join(v) for k, v in by.items()]
        replied = [r["name"] for r in st if r["replied"]]
        talked = [r["name"] for r in st if r["talk"] == "confirmed"]
        started = [r["name"] for r in st if r["talk"] == "open"]
        sender.text(phone, "First message.\n" + "\n".join(lines) + f"\n\nWrote back since ({len(replied)}): " + (", ".join(replied) or "none")
                    + f"\nConversation started ({len(started)}): " + (", ".join(started) or "none")
                    + f"\nConversation finished ({len(talked)}): " + (", ".join(talked) or "none")
                    + ("\n\nSent means WhatsApp accepted it, not that a phone showed it. For not confirmed ones, look at the provider's log, "
                       "then reply INVITE RESOLVE <name> SENT or INVITE RESOLVE <name> RETRY." if by.get("unknown") or by.get("sending") else "")); return
    if sub == "resolve":
        name, _, outcome = more.strip().rpartition(" ")
        try:
            r = invite.resolve(con, pool["id"], m["id"], name, outcome.lower())
        except core.PBError as e:
            sender.text(phone, {"invite_not_found": "I need one business whose send is not confirmed. Reply INVITE STATUS to see them.",
                                "bad_outcome": "Reply INVITE RESOLVE <name> SENT or INVITE RESOLVE <name> RETRY.",
                                "send_in_flight": "That send started less than 2 minutes ago. Wait, then try again."}.get(e.code, err_text(e))); return
        sender.text(phone, f"{r['name']}: marked {'sent' if outcome.lower() == 'sent' else 'to send again'}."); return
    if sub == "send":
        state, d = get_state(phone)
        if state != "invite":
            sender.text(phone, "Reply INVITE first, to see who would get the message and the exact words."); return
        if not interview.enabled(con):
            sender.text(phone, "Not sent. The message says Reply TALK, and the conversation is switched off (PB_TALK). Switch it on first."); return
        try:
            out = invite.send(con, pool["id"], m["id"], more.strip(), d.get("scope", "all"), d.get("names"), _invite_deliver)
        except core.PBError as e:
            sender.text(phone, "Not sent. The code does not match: the wording or the list changed since the preview. Reply INVITE to see it again."
                        if e.code == "invite_changed" else err_text(e)); return
        clear_state(phone)
        say = [f"Sent to {len(out['sent'])}: " + (", ".join(out["sent"]) or "none")]
        if out["failed"]: say.append(f"Refused, nothing went ({len(out['failed'])}): " + ", ".join(out["failed"]) + ". INVITE shows them again.")
        if out["unknown"]: say.append(f"Not confirmed ({len(out['unknown'])}): " + ", ".join(out["unknown"]) + ". These are NOT sent again by themselves. Reply INVITE STATUS.")
        if out["skipped"]: say.append(f"Left alone, another send had them ({len(out['skipped'])}): " + ", ".join(out["skipped"]))
        sender.text(phone, "\n".join(say) + "\n\nSent means WhatsApp accepted it. Reply INVITE STATUS later to see who wrote back."); return
    scope, names = _invite_scope(rest)
    p = invite.plan(con, pool["id"], scope, names)
    if p["unmatched"]:
        sender.text(phone, "No business matches: " + ", ".join(p["unmatched"]) + ". Reply INVITE to see every name."); return
    set_state(phone, "invite", {"scope": scope, "names": names, "code": p["code"]})
    say = [f"First message: {len(p['to'])} business{'es' if len(p['to']) != 1 else ''} would get it. Nothing is sent yet."]
    if p["to"]:
        say.append("To: " + ", ".join(t["name"] + ("" if t["verified"] else " (not verified)") for t in p["to"]))
    if p["skipped"]:
        say.append("Left out: " + ", ".join(f"{x['name']} ({x['why']})" for x in p["skipped"]))
    if p["to"]:
        say.append("Exactly what " + p["to"][0]["name"] + " would read:\n\n" + invite.WRAP.replace("{line}", p["to"][0]["line"]))
    if not TEMPLATE:
        say.append("WARNING: no notice template is set (PB_WA_TEMPLATE). Nothing can be sent.")
    if not interview.enabled(con):
        say.append("WARNING: the conversation is switched off (PB_TALK). INVITE SEND will refuse until it is on.")
    if p["to"]:
        say.append(f"To send to these {len(p['to'])}, reply:\nINVITE SEND {p['code']}\n\nINVITE TEST sends it to your number only. "
                   "INVITE ONLY <names, with commas> or INVITE VERIFIED narrows the list.")
    sender.text(phone, "\n\n".join(say))


LIVE_BROADCAST_TEMPLATES = ("commons_welcome", "commons_swap", "commons_link")

_SEND_ERRORS = {
    "unknown_template": "Unknown template.",
    "unsupported_template": "That template is not enabled for live group broadcasts.",
    "bad_template_params": "Template parameters do not match.",
    "bad_campaign": "Campaign name cannot be empty.",
    "approval_required": "Approval hash is required. Run SEND PREVIEW first.",
    "approval_mismatch": "Approval hash did not match. Run SEND PREVIEW again.",
    "not_coordinator": "Only a pool coordinator or treasurer can send to the group.",
    "broadcast_not_found": "No broadcast record found for that campaign and business.",
    "not_needs_check": "That entry does not need checking.",
    "send_in_flight": "That send is still in flight. Wait 60 seconds before retrying.",
    "bad_outcome": "Outcome must be 'sent' or 'retry'.",
    "not_a_child": "That business is not in this pool.",
}


def _send_err(e: core.PBError) -> str:
    if e.code == "unknown_template" and e.detail:
        return f"Unknown template: {e.detail}."
    if e.code == "unsupported_template" and e.detail:
        return str(e.detail)
    if e.code == "not_needs_check" and e.detail:
        return f"That entry does not need checking (status: {e.detail})."
    if e.code == "bad_template_params" and e.detail:
        return str(e.detail)
    return _SEND_ERRORS.get(e.code, err_text(e))


def _send_pool(m: dict | None) -> dict | None:
    if not m:
        return None
    return _pool_run_by(m) or db.row(con.execute(
        """SELECT n.* FROM nodes n JOIN memberships ms ON ms.node_id=n.id
           WHERE ms.member_id=? AND ms.role IN ('treasurer','coordinator') AND ms.status='active'
             AND n.kind='pool' ORDER BY n.id LIMIT 1""",
        (m["id"],),
    ).fetchone())


def _broadcast_params(pool: dict, tpl: str, for_test: bool = False):
    from . import broadcast
    t_spec, expected = broadcast._template_spec(tpl)
    ex = [str(x) for x in (t_spec.get("example") or [])]
    if for_test:
        if expected == 0:
            return []
        if expected == 1:
            return [pool["name"]]
        if len(ex) == expected:
            return ([pool["name"]] + ex[1:])[:expected]
        return ([pool["name"]] + ex + [pool["name"]] * expected)[:expected]
    if tpl not in LIVE_BROADCAST_TEMPLATES:
        allowed = ", ".join(LIVE_BROADCAST_TEMPLATES)
        raise core.PBError(
            "unsupported_template",
            f"Template {tpl} cannot be broadcast with SEND PREVIEW/CONFIRM (no live recipient parameters). "
            f"Allowed live templates: {allowed}. Use SEND TEST {tpl} to preview on your own phone.",
        )
    if tpl == "commons_swap":
        return lambda r: [r["node"]["name"]]
    if tpl == "commons_link":
        return lambda r: [(r.get("member") or {}).get("display") or r["node"]["name"]]
    rnd = core.current_round(con, pool["id"])
    budget = rupees(core.spendable_budget(con, rnd)).lstrip("₹") if rnd else (ex[3] if len(ex) > 3 else "0")
    return lambda r: [
        (r.get("member") or {}).get("display") or r["node"]["name"],
        r["node"]["name"],
        pool["name"],
        budget,
    ]


def send_cmd(phone: str, m: dict | None, rest: str) -> None:
    """Pool treasurer/coordinator WhatsApp broadcast commands: TEST, PREVIEW, CONFIRM, STATUS, RESOLVE."""
    pool = _send_pool(m)
    if not pool:
        sender.text(phone, "Only a pool coordinator or treasurer can send to the group."); return
    from . import broadcast
    parts = rest.split()
    sub = parts[0].lower() if parts else ""
    args = parts[1:]

    if sub == "test":
        if len(args) != 1:
            sender.text(phone, "Usage: SEND TEST <template>"); return
        tpl = args[0].lower()
        try:
            params = _broadcast_params(pool, tpl, for_test=True)
        except core.PBError as e:
            sender.text(phone, _send_err(e)); return
        res = send_template(phone, tpl, params, member=m)
        if res is True or (isinstance(res, tuple) and res and res[0] == "sent"):
            note = "" if tpl in LIVE_BROADCAST_TEMPLATES else " (test preview only — not enabled for live group SEND)"
            sender.text(phone, f"Test template {tpl} sent to your phone (…{phone[-4:]}). No businesses were messaged.{note}")
        elif isinstance(res, tuple) and res and res[0] == "refused":
            reason = res[1] if len(res) > 1 else "refused"
            sender.text(phone, f"Test template {tpl} refused: {reason}")
        else:
            why = "WhatsApp is not configured" if not configured() else "send failed"
            sender.text(phone, f"Test template {tpl} not sent ({why}).")
        return

    if sub == "preview":
        if len(args) != 2:
            sender.text(phone, "Usage: SEND PREVIEW <campaign> <template>"); return
        campaign, tpl = args[0], args[1].lower()
        try:
            params = _broadcast_params(pool, tpl)
            res = broadcast.run(con, pool["id"], campaign, tpl, params, dry_run=True)
        except core.PBError as e:
            sender.text(phone, _send_err(e)); return
        items = res.get("items") or []
        already_sent = sum(1 for it in items if it.get("status") == "sent")
        nc = res.get("needs_check", 0)
        skipped = sum(1 for it in items if it.get("status") in ("sent", "unknown", "sending"))
        h = res["approval_hash"]
        sample_line = ""
        if items:
            t_spec = templates.get(tpl)
            rendered = " ".join(templates.fill(t_spec["body"], items[0]["params"]).split())
            if len(rendered) > 350:
                rendered = rendered[:347] + "..."
            sample_line = f"\nSample (first recipient): {rendered}"
        sender.text(
            phone,
            f"Preview {res['campaign']} ({tpl}): "
            f"{res['recipients']} recipients, {skipped} skipped "
            f"(already_sent {already_sent}, needs_check {nc}).{sample_line}\n"
            f"approval_hash: {h}\n\n"
            f"To send, reply:\nSEND CONFIRM {res['campaign']} {tpl} {h}",
        )
        return

    if sub == "confirm":
        if len(args) != 3:
            sender.text(phone, "Usage: SEND CONFIRM <campaign> <template> <hash>"); return
        campaign, tpl, h = args[0], args[1].lower(), args[2].lower()
        try:
            params = _broadcast_params(pool, tpl)
            res = broadcast.run(
                con,
                pool["id"],
                campaign,
                tpl,
                params,
                dry_run=False,
                approved_by=m["id"],
                approval_hash=h,
            )
        except core.PBError as e:
            sender.text(phone, _send_err(e)); return
        msg = (
            f"Broadcast {res['campaign']} ({tpl}): "
            f"sent {res['sent']}, failed {res['failed']}, skipped {res['skipped']}, needs_check {res['needs_check']}."
        )
        if res.get("needs_check_rows"):
            msg += "\nNeeds check: " + ", ".join(r["node_id"] for r in res["needs_check_rows"])
        sender.text(phone, msg)
        return

    if sub == "status":
        if len(args) != 1:
            sender.text(phone, "Usage: SEND STATUS <campaign>"); return
        campaign = args[0]
        with broadcast._con_lock(con):
            log_rows = db.rows(con.execute(
                "SELECT b.status, b.node_id FROM broadcast_log b JOIN nodes n ON n.id=b.node_id WHERE n.parent_id=? AND b.campaign=?",
                (pool["id"], campaign),
            ).fetchall())
        nc_rows = broadcast.needs_check(con, pool["id"], campaign)
        sent_n = sum(1 for r in log_rows if r["status"] == "sent")
        failed_n = sum(1 for r in log_rows if r["status"] == "failed")
        msg = f"Status {campaign}: sent {sent_n}, failed {failed_n}, needs_check {len(nc_rows)}."
        if nc_rows:
            msg += "\nNeeds check: " + ", ".join(r["node_id"] for r in nc_rows)
        sender.text(phone, msg)
        return

    if sub == "resolve":
        if len(args) != 3:
            sender.text(phone, "Usage: SEND RESOLVE <campaign> <node_id> <sent|retry>"); return
        campaign, node_id, outcome = args[0], args[1], args[2].lower()
        try:
            row_out = broadcast.resolve_needs_check(
                con,
                pool["id"],
                campaign,
                node_id,
                actor_member_id=m["id"],
                outcome=outcome,
            )
        except core.PBError as e:
            sender.text(phone, _send_err(e)); return
        if outcome == "sent":
            sender.text(phone, f"Resolved {node_id} in {campaign} as sent.")
        else:
            sender.text(
                phone,
                f"Resolved {node_id} in {campaign} for retry (status: {row_out['status']}). "
                f"Run SEND PREVIEW {campaign} <template> and SEND CONFIRM to resend.",
            )
        return

    sender.text(
        phone,
        "Send commands:\n"
        "SEND TEST <template>\n"
        "SEND PREVIEW <campaign> <template>\n"
        "SEND CONFIRM <campaign> <template> <hash>\n"
        "SEND STATUS <campaign>\n"
        "SEND RESOLVE <campaign> <node_id> <sent|retry>",
    )


def _notice_setup(pool: dict, kind: str):
    """For one kind of notice: (campaign, who is left out and why) as things stand, or (None, why it cannot be sent now)."""
    rnd = core.current_round(con, pool["id"])

    def unverified(k):
        return "not verified" if core.is_unverified_child(con, k["id"]) else None

    def members_of(k):
        return [x["member_id"] for x in db.rows(con.execute("SELECT member_id FROM memberships WHERE node_id=? AND status='active'", (k["id"],)).fetchall())]

    if kind == "vote":
        if not rnd or rnd["status"] != "ballots":
            return None, "No vote is open. Open it first (OPEN TICKS), then send this."
        table = "tick_ballots" if rnd.get("ballot_kind") == "ticks" else "ballots"
        voted = {x["member_id"] for x in db.rows(con.execute(f"SELECT member_id FROM {table} WHERE round_id=?", (rnd["id"],)).fetchall())}
        return f"vote:{rnd['id']}", lambda k: unverified(k) or ("has voted" if voted & set(members_of(k)) else None)
    if kind == "result":
        if not rnd or rnd["status"] != "ratifying":
            return None, "No result is waiting for the businesses to agree to."
        said = {x["member_id"] for x in db.rows(con.execute("SELECT member_id FROM ratifications WHERE round_id=?", (rnd["id"],)).fetchall())}
        return f"result:{rnd['id']}", lambda k: unverified(k) or ("has answered" if said & set(members_of(k)) else None)
    if kind == "checkin":
        open_ones = checkins.list_checkins(con, pool["id"], status="open")
        if not open_ones:
            return None, "No check-in is open."
        newest = max(open_ones, key=lambda c: c["created_at"])
        return f"checkin:{newest['id']}", lambda k: unverified(k) or (None if checkins.next_unanswered_checkin(con, pool["id"], k["id"]) else "nothing to answer")
    return None, "Reply NOTICE VOTE, NOTICE RESULT or NOTICE CHECKIN."


def _noticed(m: dict | None) -> str | None:
    """The step a business was last told about and has not taken: 'ballot' or 'approve'. Then any answer starts it."""
    if not m:
        return None
    b = intake.business_of(con, m["id"])
    if not b:
        return None
    node, pool = b
    for kind, act in (("vote", "ballot"), ("result", "approve")):
        campaign, leave_out = _notice_setup(pool, kind)
        if campaign and not leave_out(node) and con.execute(
                "SELECT 1 FROM invite_log WHERE campaign=? AND node_id=? AND status IN ('sent','unknown')", (campaign, node["id"])).fetchone():
            return act
    return None


def notice_cmd(phone: str, m: dict | None, rest: str) -> None:
    """NOTICE VOTE | RESULT | CHECKIN: who would be told and the exact words; nothing is sent. NOTICE SEND <code>: send it.
    The same rules as INVITE: a code from the preview, nobody twice, STOP respected."""
    pool = _pool_run_by(m) if m else None
    if not pool:
        sender.text(phone, "NOTICE is for the Commons' treasurer or coordinator."); return
    sub, _, more = rest.partition(" ")
    sub = sub.lower()
    if sub == "send":
        state, d = get_state(phone)
        if state != "notice":
            sender.text(phone, "Reply NOTICE VOTE, NOTICE RESULT or NOTICE CHECKIN first, to see who would be told and the exact words."); return
        campaign, leave_out = _notice_setup(pool, d["kind"])
        if not campaign or campaign != d.get("campaign"):
            clear_state(phone); sender.text(phone, "Not sent. Things changed since the preview. Reply NOTICE " + d["kind"].upper() + " to see it again."); return
        try:
            out = invite.send(con, pool["id"], m["id"], more.strip(), "all", None, _invite_deliver, campaign=campaign, text=invite.NOTICES[d["kind"]], leave_out=leave_out)
        except core.PBError as e:
            sender.text(phone, "Not sent. The code does not match: the wording or the list changed since the preview. Reply NOTICE " + d["kind"].upper() + " to see it again."
                        if e.code == "invite_changed" else err_text(e)); return
        clear_state(phone)
        say = [f"Sent to {len(out['sent'])}: " + (", ".join(out["sent"]) or "none")]
        if out["failed"]: say.append(f"Refused, nothing went ({len(out['failed'])}): " + ", ".join(out["failed"]))
        if out["unknown"]: say.append(f"Not confirmed ({len(out['unknown'])}): " + ", ".join(out["unknown"]) + ". These are NOT sent again by themselves.")
        sender.text(phone, "\n".join(say) + "\n\nSent means WhatsApp accepted it."); return
    if sub not in invite.NOTICES:
        sender.text(phone, "Reply NOTICE VOTE (the vote is open), NOTICE RESULT (the votes are counted, please agree) or NOTICE CHECKIN (a question about "
                           "something the fund paid for). Each shows who would be told and the exact words, and sends nothing."); return
    campaign, leave_out = _notice_setup(pool, sub)
    if not campaign:
        sender.text(phone, leave_out); return
    p = invite.plan(con, pool["id"], "all", None, campaign, invite.NOTICES[sub], leave_out)
    set_state(phone, "notice", {"kind": sub, "campaign": campaign})
    say = [f"Notice ({sub}): {len(p['to'])} business{'es' if len(p['to']) != 1 else ''} would get it. Nothing is sent yet."]
    if p["to"]:
        say.append("To: " + ", ".join(t["name"] for t in p["to"]))
    if p["skipped"]:
        say.append("Left out: " + ", ".join(f"{x['name']} ({x['why']})" for x in p["skipped"]))
    if p["to"]:
        say.append("Exactly what " + p["to"][0]["name"] + " would read:\n\n" + invite.WRAP.replace("{line}", p["to"][0]["line"]))
        say.append(f"To send to these {len(p['to'])}, reply:\nNOTICE SEND {p['code']}")
    if not TEMPLATE:
        say.append("WARNING: no notice template is set (PB_WA_TEMPLATE). Nothing can be sent.")
    sender.text(phone, "\n\n".join(say))


# ----------------------------------------------------------------------------
# quoting, and the alarm line
# ----------------------------------------------------------------------------
AUDITORS = [p.strip().lstrip("+") for p in os.environ.get("PB_WA_AUDITORS", "").split(",") if p.strip()]


def quotes(phone: str, m: dict | None, allow: bool) -> None:
    """NO QUOTES: the business's words are never quoted, with or without a name, and its own answers are not passed to
    outside researchers. It still counts in the study's results, because the fund is the study. QUOTES undoes it."""
    b = intake.business_of(con, m["id"]) if m else None
    if not b:
        sender.text(phone, "This is for businesses in the Commons. To join, tap the link we sent you."); return
    node, _ = b
    with db.tx(con):
        con.execute("DELETE FROM no_quotes WHERE node_id=?", (node["id"],))
        if not allow:
            con.execute("INSERT INTO no_quotes (node_id,member_id,created_at) VALUES (?,?,?)", (node["id"], m["id"], db.now()))
    sender.text(phone, f"Done. We may quote {node['name']}'s words again, but never with a name. To stop this, reply NO QUOTES." if allow else
                f"Done. We will not quote anything {node['name']} says, and we will not share its answers one by one. Its answers still count in "
                "the results. To change this back, reply QUOTES.")


def alarm(phone: str, m: dict | None, text: str, via: str = "text") -> None:
    """FLAG: any business says something is wrong. It is recorded and goes straight to whoever audits the Commons
    (PB_WA_AUDITORS) and the people who run it, not through whoever is delivering a project."""
    b = intake.business_of(con, m["id"]) if m else None
    if not b:
        sender.text(phone, "This is for businesses in the Commons. To join, tap the link we sent you."); return
    node, pool = b
    text = " ".join(text.split())[:1500]
    if len(text) < 4:
        set_state(phone, "al_text", {})
        sender.text(phone, "Please tell me what is wrong. You can type or send a voice note. Your message goes to the people who check the Commons. Reply CANCEL to stop."); return
    with db.tx(con):
        con.execute("INSERT INTO alarms (id,pool_id,node_id,member_id,text,via,status,created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (db.new_id("al_"), pool["id"], node["id"], m["id"], text, via, "open", db.now()))
    to = {ph for ph in AUDITORS} | {c["wa_phone"] for c in coordinators(pool["id"]) if c.get("wa_phone")}
    to.discard(phone)
    told = sum(1 for ph in sorted(to) if send(ph, f"Flag from {node['name']} in {pool['name']}: {text}"))
    heard = f'I heard: "{text[:300]}"\n\n' if via == "voice" else ""
    sender.text(phone, heard + (f"Recorded, and sent to {told} {'person' if told == 1 else 'people'} who check {pool['name']}."
                                if told else f"Saved, thank you. I could not reach the person who checks {pool['name']} right now. They will see your message and reply to you."))


# ----------------------------------------------------------------------------
# the conversation (interview.py)
# ----------------------------------------------------------------------------
def _pending(pool_id: str, node_id: str, skip: tuple | list = ()) -> list[dict]:
    """Open questions for this business. Where the conversation is available it takes the place of the fixed script, so
    only what was asked of everyone (ASKALL, PRESSURE) is pending."""
    pend = intake.pending(con, pool_id, node_id, skip=skip)
    return [q for q in pend if q["kind"] != "intake"] if interview.enabled(con) else pend


# What the study and the AI do with someone's words is in the privacy policy every business agreed to when it registered.
# It is not repeated here: the first message is about the business, not about us.
# Plain words, short sentences, no idioms: many owners do not have English as a first language.
TALK_INTRO = ("Hello. I am the Commons' AI assistant. I help decide how to spend the Commons fund.\n\n"
              "I will ask you 2 short questions. Then I will show you a few ideas and ask if your business would use them. "
              "You can type or send a voice note, in any language.")


def start_talk(phone: str, m: dict | None) -> None:
    if not m:
        return menu(phone, m)
    b = intake.business_of(con, m["id"])
    if not b and _pool_run_by(m):
        return try_out(phone, m, "talk")       # whoever runs the pool has no business of their own: TALK is their rehearsal
    if not b:
        sender.text(phone, "This is for businesses in the Commons. To join, tap the link we sent you."); return
    if not interview.enabled(con):
        return start_intake(phone, m)
    node, pool = b
    prior = interview.of_node(con, node["id"])
    d, say = rehearse.open_real(con, m["id"], node, pool)
    set_state(phone, "p16", d)
    fresh = not (prior and prior["status"] == "open")
    sender.text(phone, (TALK_INTRO + "\n\n" if fresh else "") + say)


# ----------------------------------------------------------------------------
# 2-agent drafting: shop summary consent, synthesis, lead consent (agent_drafting.py)
# ----------------------------------------------------------------------------
# Sharing the sentence needs its own word. A bare yes or ok is not enough: the question stays open for a day, and a "yes"
# meant for anything else we sent in that time (a question to everyone, the recap just before) must not become consent.
_CONSENT_YES = {"share", "yes share", "share it", "ok share", "yes, share", "share yes"}
_CONSENT_NO = {"private", "skip", "no", "n", "nope", "nahi", "nahin", "na", "nako", "nakko", "नाही", "नहीं", "नको", "keep private", "keep it private"}
_CONSENT_VAGUE = {"yes", "y", "ok", "okay", "ha", "haan", "han", "hoi", "हां", "हाँ", "होय", "sure", "fine"}
_LEAD_YES = {"yes", "y", "ok", "okay", "ha", "haan", "han", "hoi", "हां", "हाँ", "होय"}
_LEAD_NO = {"no", "n", "nope", "nahi", "nahin", "na", "nako", "nakko", "नाही", "नहीं", "नको", "cancel"}
_CONSENT_HOW = "To share the sentence, reply SHARE. To keep it private, reply PRIVATE. To change it, reply EDIT and your own words."


def offer_summary_consent(phone: str, m: dict, iv_id: str, ask_fn=None) -> dict:
    """Generate a 1-sentence anonymous summary via Agent 1, send its consent question, and enter `summary_consent`."""
    s = agent_drafting.propose_public_summary(con, iv_id, ask_fn=ask_fn)
    if s["status"] != "pending_consent":
        return s
    set_state(phone, "summary_consent", {"summary_id": s["id"], "public_summary": s["public_summary"]})
    sender.text(phone, s["consent_question"].strip())
    return s


def summary_consent_reply(phone: str, m: dict, d: dict, text: str) -> None:
    sid = d.get("summary_id") or ""
    raw = " ".join(text.split())
    norm = raw.strip(" \t\r\n.,!?;:'\"।()[]").lower()
    if norm in _CONSENT_YES:
        clear_state(phone)
        try:
            agent_drafting.confirm_public_summary(
                con, sid, m["id"], expected_summary=d.get("public_summary")
            )
        except core.PBError as e:
            sender.text(phone, err_text(e)); return
        sender.text(phone, "Thank you. We will use the sentence, without your name. To take it back later, reply SKIP SUMMARY."); return
    if norm in _CONSENT_NO:
        clear_state(phone)
        try:
            agent_drafting.decline_public_summary(con, sid, m["id"])
        except core.PBError as e:
            sender.text(phone, err_text(e)); return
        sender.text(phone, "Okay. We will keep it private. We will not share the sentence."); return
    em = re.match(r"^edit\b[\s:]*(.*)$", raw, re.I)
    if em:
        edited = em.group(1).strip()
        try:
            s = agent_drafting.confirm_public_summary(con, sid, m["id"], edited_text=edited)
        except core.PBError as e:
            if e.code == "bad_text":
                sender.text(phone, "Please reply EDIT and then the sentence in your own words."); return
            if e.code == "contact_in_summary":
                sender.text(phone, "Other businesses may read this sentence. Please send it again without a phone number, a link or an address."); return
            clear_state(phone)
            sender.text(phone, err_text(e)); return
        clear_state(phone)
        sender.text(phone, f'Thank you. We will use your sentence, without your name:\n\n"{s["public_summary"]}"\n\nTo take it back later, reply SKIP SUMMARY.'); return
    if norm in _CONSENT_VAGUE:
        sender.text(phone, "I want to be sure. " + _CONSENT_HOW); return
    sender.text(phone, _CONSENT_HOW)


def skip_summary(phone: str, m: dict | None, rest: str = "") -> None:
    if not m:
        return menu(phone, m)
    sid = rest.strip()
    st, sd = get_state(phone)
    if sid:
        target_ids = [sid]
    elif st == "summary_consent" and sd.get("summary_id"):
        target_ids = [sd["summary_id"]]
    else:
        b = intake.business_of(con, m["id"])
        target_ids = [
            r["id"] for r in db.rows(con.execute(
                "SELECT id FROM interview_summaries WHERE pool_id=? AND node_id=? AND status != 'declined' ORDER BY created_at, id",
                (b[1]["id"], b[0]["id"]),
            ).fetchall())
        ] if b else []
        if not target_ids:
            sender.text(phone, "There is no shared sentence from your business right now."); return
    for target_id in target_ids:
        try:
            agent_drafting.decline_public_summary(con, target_id, m["id"])
        except core.PBError as e:
            sender.text(phone, err_text(e)); return
    if st == "summary_consent" and sd.get("summary_id") in target_ids:
        clear_state(phone)
    used = [d for t in target_ids for d in agent_drafting.approved_ideas_using(con, t)]
    if used:      # the truth: what is already approved stays on the list, and the people who run the fund are told at once
        titles = ", ".join(f'"{d["title"]}"' for d in used)
        b = intake.business_of(con, m["id"])
        for pool_id in {d["pool_id"] for d in used}:
            for c in coordinators(pool_id):
                if c.get("wa_phone"):
                    send(c["wa_phone"], f"{b[0]['name'] if b else 'A business'} took back the sentence it shared. It was used for: {titles}. These are already approved and stay on the list unless you remove them.")
        sender.text(phone, f"Okay. We will not use your sentence from now on. It was already used for an idea on the list: {titles}. "
                           "That idea stays for now. We have told the people who run the Commons."); return
    sender.text(phone, "Okay. We will not use your sentence from now on.")


def _treasurer_pool(m: dict) -> dict | None:
    return db.row(con.execute(
        """SELECT n.* FROM nodes n JOIN memberships ms ON ms.node_id=n.id
           WHERE ms.member_id=? AND ms.role='treasurer' AND ms.status='active'
             AND (n.kind='pool' OR EXISTS (SELECT 1 FROM nodes k WHERE k.parent_id=n.id))
           ORDER BY EXISTS (SELECT 1 FROM nodes k WHERE k.parent_id=n.id) DESC, n.id LIMIT 1""",
        (m["id"],),
    ).fetchone())


def draft_ideas(phone: str, m: dict | None) -> None:
    if not m or not is_treasurer(m):
        sender.text(phone, "Treasurer only."); return
    pool = _treasurer_pool(m)
    if not pool:
        sender.text(phone, "Treasurer only."); return
    rnd = core.current_round(con, pool["id"])
    if not rnd:
        sender.text(phone, err_text(core.PBError("no_open_round"))); return
    try:
        agent_drafting.synthesize_drafts(con, pool["id"], rnd["id"])
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    pending = agent_drafting.list_drafts(con, rnd["id"], status="pending_approval")
    if not pending:
        sender.text(phone, "No pending drafts yet. Wait for shops to approve their summaries."); return
    lines = [f"Pending drafts for {pool['name']}:"]
    for idx, d in enumerate(pending, 1):
        n_sup = len(db.j(d["supporting_nodes"], []))
        lines.append(f"{idx}. {d['id']} · {d['title']} ({n_sup} shop{'s' if n_sup != 1 else ''})")
    lines.append("\nVerified shops can reply LEAD YES <draft_id> to volunteer as lead.")
    sender.text(phone, "\n".join(lines))


def lead_yes(phone: str, m: dict | None, draft_id: str) -> None:
    if not m:
        return menu(phone, m)
    if not draft_id:
        sender.text(phone, "To lead an idea, please use the message we sent you about it. If you do not have one, reply FLAG and tell us."); return
    try:
        draft = agent_drafting.get_draft(con, draft_id)
        if draft["status"] != "pending_approval":
            raise core.PBError("already_decided")
        agent_drafting._require_verified_in_pool(con, draft["pool_id"], m["id"])
        if draft["lead_consented_by"] and draft["lead_consented_by"] != m["id"]:
            raise core.PBError("already_led")
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    rule = (draft.get("usage_rule") or "").strip() or "Not set yet"
    cost = rupees(draft["cost_paise"])
    set_state(phone, "lead_confirm", {
        "draft_id": draft["id"],
        "title": draft["title"],
        "text": draft["text"],
        "cost_paise": draft["cost_paise"],
        "usage_rule": draft["usage_rule"],
    })
    sender.text(
        phone,
        "This is an idea for the fund. It is not decided yet. We are asking if your business would lead it. "
        "The lead is the business others can ask about the idea.\n\n"
        f"*{agent_drafting.plain(draft['title'])}*\n{agent_drafting.plain(draft['text'])}\n\n"
        f"Cost: {cost}\n"
        f"How it is shared: {agent_drafting.plain(rule)}\n\n"
        "Would your business lead this idea? Reply YES or NO.",
    )


def lead_confirm_reply(phone: str, m: dict, text: str, d: dict) -> None:
    draft_id = d.get("draft_id") or ""
    raw = " ".join(text.split())
    norm = raw.strip(" \t\r\n.,!?;:'\"।()[]").lower()
    if norm in _LEAD_NO:
        clear_state(phone)
        sender.text(phone, "Understood. You were not recorded as lead for this draft."); return
    if norm in _LEAD_YES:
        clear_state(phone)
        try:
            cur = agent_drafting.get_draft(con, draft_id)
        except core.PBError as e:
            sender.text(phone, err_text(e)); return
        if (
            cur["title"],
            cur["text"],
            cur["cost_paise"],
            cur["usage_rule"],
        ) != (
            d.get("title"),
            d.get("text"),
            d.get("cost_paise"),
            d.get("usage_rule"),
        ):
            sender.text(
                phone,
                f"This draft changed since you saw it. Reply LEAD YES {draft_id} to review the new version.",
            ); return
        try:
            res = agent_drafting.record_lead_consent(
                con,
                draft_id,
                m["id"],
                title=d["title"],
                text=d["text"],
                cost_paise=d["cost_paise"],
                usage_rule=d["usage_rule"],
            )
        except core.PBError as e:
            sender.text(phone, err_text(e)); return
        sender.text(
            phone,
            f"Recorded. You're confirmed as lead for \"{res['title']}\" ({res['id']}). The coordinator can now approve it for the ballot.",
        ); return
    sender.text(phone, "Reply YES to lead this draft, or NO to cancel.")


_CHECKIN_KIND_QUESTIONS = {
    "bought": "Did the group buy {title}?",
    "used": "Is your business using {title}?",
    "impact": "Did {title} help your sales or save time?",
}
_CHECKIN_PRIVACY = "Your reply and any note are read only by the pool's coordinators and treasurer (only counts are shared publicly)."


def _norm_ci_code(raw: str) -> str:
    return (raw or "").strip(".,!?;:").lower()


def _checkin_question(ci: dict, title: str) -> str:
    tpl = _CHECKIN_KIND_QUESTIONS.get(ci["kind"], "Did {title} help your sales or save time?")
    return tpl.format(title=title)


def _ci_skip_key(ci_id: str, node_id: str) -> str:
    day = time.strftime("%Y-%m-%d", time.gmtime(db.now()))
    return f"ci_skip:{ci_id}:{node_id}:{day}"


def _mark_checkin_skipped(ci_id: str, node_id: str) -> None:
    key = _ci_skip_key(ci_id, node_id)
    with db.tx(con):
        con.execute("INSERT OR IGNORE INTO idempotency (key,response,created_at) VALUES (?,?,?)", (key, "{}", db.now()))


def _checkin_skipped_today(ci_id: str, node_id: str) -> bool:
    return bool(con.execute("SELECT 1 FROM idempotency WHERE key=?", (_ci_skip_key(ci_id, node_id),)).fetchone())


def _pending_checkin_for(m: dict | None, *, respect_skip: bool = True) -> dict | None:
    if not m:
        return None
    b = intake.business_of(con, m["id"])
    if not b:
        return None
    node, pool = b
    excluded: list[str] = []
    while True:
        ci = checkins.next_unanswered_checkin(con, pool["id"], node["id"], exclude_ids=excluded)
        if not ci:
            return None
        if respect_skip and _checkin_skipped_today(ci["id"], node["id"]):
            excluded.append(ci["id"])
            continue
        return ci


def prompt_checkin(phone: str, m: dict, ci: dict) -> None:
    title = ci.get("proposal_title") or core.get_proposal(con, ci["proposal_id"])["title"]
    q = _checkin_question(ci, title)
    set_state(phone, "checkin", {"checkin_id": ci["id"], "unclear": 0})
    sender.buttons(
        phone,
        f"{q}\n\n{_CHECKIN_PRIVACY}\n\nTap YES or NO, or reply with your answer and an optional note.",
        [(f"ci:{ci['id']}:yes", "YES"), (f"ci:{ci['id']}:no", "NO")],
    )


def checkin_prompt_or_usage(phone: str, m: dict | None) -> None:
    if not m:
        return menu(phone, m)
    ci = _pending_checkin_for(m, respect_skip=False)
    if ci:
        return prompt_checkin(phone, m, ci)
    if _send_pool(m):
        sender.text(phone, "Usage: CHECKIN <proposal_id> <bought|used|impact> or CHECKIN CLOSE <checkin_id>"); return
    b = intake.business_of(con, m["id"])
    if b and core.is_unverified_child(con, b[0]["id"]):
        sender.text(phone, "Only verified businesses can answer check-ins."); return
    sender.text(phone, "There are no open check-ins for your business right now.")


def checkin_create(phone: str, m: dict | None, args: list[str]) -> None:
    if not m:
        return menu(phone, m)
    pool = _send_pool(m)
    if not pool:
        sender.text(phone, "Only a pool coordinator or treasurer can open a check-in."); return
    if len(args) != 2:
        sender.text(phone, "Usage: CHECKIN <proposal_id> <bought|used|impact> or CHECKIN CLOSE <checkin_id>"); return
    proposal_id, kind = args[0], args[1].lower()
    try:
        ci = checkins.create_checkin(con, pool["id"], proposal_id, kind, m["id"])
        prop = core.get_proposal(con, proposal_id)
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    q_text = _checkin_question(ci, prop["title"])
    sender.text(
        phone,
        f"Check-in {ci['id']} opened for \"{prop['title']}\" ({ci['kind']}): {q_text}\n"
        f"{_CHECKIN_PRIVACY}\n"
        f"Verified shops can send CHECKIN to reply, or:\n"
        f"CHECKIN {ci['id']} YES [optional note]\nCHECKIN {ci['id']} NO [optional note]",
    )


def checkin_close(phone: str, m: dict | None, checkin_id: str) -> None:
    if not m:
        return menu(phone, m)
    pool = _send_pool(m)
    if not pool:
        sender.text(phone, "Only a pool coordinator or treasurer can close a check-in."); return
    cid = _norm_ci_code(checkin_id)
    if not cid or not re.fullmatch(r"ci_[0-9a-f]+", cid):
        sender.text(phone, "Usage: CHECKIN CLOSE <checkin_id>"); return
    try:
        ci = checkins.close_checkin(con, cid, m["id"])
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    sender.text(phone, f"Closed check-in {ci['id']} ({ci['kind']}).")


def checkin_state_reply(phone: str, m: dict, d: dict, text: str) -> None:
    ci_id = _norm_ci_code(d.get("checkin_id") or "")
    raw = " ".join(text.split())
    ans = checkins.parse_checkin_answer(raw)
    if ans in ("yes", "no"):
        pending_note = d.get("note")
        note_arg = pending_note if pending_note is not None else None
        try:
            rep = checkins.record_reply(con, ci_id, m["id"], ans, note=note_arg)
        except core.PBError as e:
            clear_state(phone)
            sender.text(phone, err_text(e)); return
        clear_state(phone)
        if pending_note is not None:
            sender.text(phone, f"Recorded {ans.upper()} for check-in {ci_id}. Note saved.")
        else:
            note_kept = " Existing note kept." if (rep.get("note") or "").strip() else ""
            sender.text(phone, f"Recorded {ans.upper()} for check-in {ci_id}.{note_kept}")
        return
    existing_note = d.get("note") or ""
    try:
        clean_part = checkins._clean_note(raw)
        combined = checkins._clean_note(
            f"{existing_note} {clean_part}" if (existing_note and clean_part) else (clean_part or existing_note)
        )
    except core.PBError as e:
        sender.text(
            phone,
            "That note would be longer than the allowed limit. Keep it shorter, or tap YES or NO."
            if existing_note
            else err_text(e),
        )
        return
    nd = dict(d)
    if combined:
        nd["note"] = combined
    nd["unclear"] = 1
    set_state(phone, "checkin", nd)
    sender.buttons(
        phone,
        "Thanks, noted. So is that a yes or a no?",
        [(f"ci:{ci_id}:yes", "YES"), (f"ci:{ci_id}:no", "NO")],
    )


def checkin_reply(phone: str, m: dict | None, checkin_id: str, rest: str) -> None:
    if not m:
        return menu(phone, m)
    cid = _norm_ci_code(checkin_id)
    raw = " ".join(rest.split())
    if not raw:
        sender.text(phone, f"Reply CHECKIN {cid} YES or NO (you can add a short note)."); return
    tok, _, note_part = raw.partition(" ")
    ans = checkins.parse_checkin_answer(tok)
    if ans not in ("yes", "no"):
        sender.text(phone, f"Please reply CHECKIN {cid} YES or NO (you can add a short note)."); return
    note_arg = note_part.strip() or None
    try:
        rep = checkins.record_reply(con, cid, m["id"], ans, note=note_arg)
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    st, sd = get_state(phone)
    if st == "checkin" and _norm_ci_code(sd.get("checkin_id") or "") == cid:
        clear_state(phone)
    if note_arg is not None:
        sender.text(phone, f"Recorded {ans.upper()} for check-in {cid}. Note saved.")
    else:
        note_kept = " Existing note kept." if (rep.get("note") or "").strip() else ""
        sender.text(phone, f"Recorded {ans.upper()} for check-in {cid}.{note_kept}")
