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
  INVITE        pool treasurer or coordinator: the first message to every business (invite.py). INVITE shows who would get
                it and the exact words, and sends nothing; INVITE TEST sends it to their own number; INVITE SEND <code> sends;
                INVITE STATUS says who was sent it, who wrote back and who has had the conversation
  COSTS         pool treasurer or coordinator: what the AI has cost this month, by purpose, against the budget (aicost.py)
  NO QUOTES     the business's words are never quoted and its answers not passed on one by one; QUOTES undoes it
  FLAG <words>  something is wrong: recorded and sent straight to whoever audits the Commons and those who run it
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

from . import aicost, convo, core, db, intake, interview, invite, rehearse, stt, templates, twin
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


def send_template(phone: str, name: str, params: list[str], payloads: dict[str, str] | None = None, member: dict | None = None) -> bool:
    """Start a conversation with one of `templates.TEMPLATES`: the values for its placeholders, the payloads its
    quick-reply buttons send back (`{"use:{pid}:y": "use:p_12:y"}`), and, when the template has a URL button, a fresh
    one-time sign-in token for that member at the end of the link. False when nothing could be sent."""
    t = templates.get(name)
    token = None
    if any(b["type"] == "url" for b in t.get("buttons", [])):
        m = member or member_for(phone)
        token = core.mint_token(con, "login", member_id=m["id"]) if m else ""
    if not TOKEN:
        log.info("wa not configured; template %s to …%s: %s", name, phone[-4:], templates.fill(t["body"], params)[:120])
        return False
    try:
        sender.template_full(phone, name, templates.send_components(t, params, payloads, token))
        return True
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


def _tell_treasurers(note: str, but: str = "") -> None:
    """One line to whoever runs the fund (PB_WA_TREASURERS) about how the conversations are going: a business's name and
    a count, never what it said. Never to a business, and a failure here never touches the owner's own conversation."""
    for ph in sorted(TREASURERS):
        if ph != but:
            try:
                send(ph, note)
            except Exception:
                log.exception("could not tell the treasurer")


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


VOICE_STATES = ("iq", "try", "n_text", "swap_text", "ask_text", "p_text", "al_text", "p16")   # the questions a voice note may answer


def on_audio(phone: str, name: str | None, m: dict | None, msg: dict) -> None:
    """A voice note: transcribed and taken as the answer to the question that is open. The recording is fetched,
    sent for transcription and dropped; only the words are kept, and only if a question was open."""
    if not m:
        return menu(phone, m)
    state, _ = get_state(phone)
    if state not in VOICE_STATES:
        if not state and _invited(m):      # the first answer to the invitation is a voice note: it starts the conversation, as a typed "ok" does
            return start_talk(phone, m)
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
        if stt.too_long:
            sender.text(phone, f"Sorry, I can only listen to about {stt.MAX_SECONDS // 60} minutes at a time. Please send it again in shorter voice notes, one after another."); return
        sender.text(phone, "Sorry, I couldn't understand that voice note. Please send it again, or type your answer."); return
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
    if plain in ("no quotes", "no quote", "noquotes", "quotes"):
        return quotes(phone, m, plain == "quotes")     # works mid-conversation too, and leaves the conversation where it was
    if w == "invite" and m and _pool_run_by(m):
        return invite_cmd(phone, m, rest.strip())      # before anything else: whoever runs the pool may be mid-rehearsal
    if rest.strip() and w != "join" and get_state(phone)[0] in ("iq", "al_text", "p16"):
        return on_reply(phone, name, m, text)   # an answer in sentences, even one that opens with "need" or "stop"
    if w == "join":
        return do_join(phone, name, m, rest.strip())
    if w == "stop":
        clear_state(phone)
        if m:
            with db.tx(con): con.execute("UPDATE members SET wa_opt_in_at=NULL WHERE id=?", (m["id"],))
        sender.text(phone, templates.REPLIES["stop"]); return
    if w == "start" and m and not m.get("wa_opt_in_at"):
        with db.tx(con): con.execute("UPDATE members SET wa_opt_in_at=? WHERE id=?", (db.now(), m["id"]))
        sender.text(phone, "Welcome back. I will message you when there is news for your business."); return
    if w == "cancel":
        st_c, d_c = get_state(phone)
        clear_state(phone)
        if (st_c == "p16" and d_c.get("iv")) or st_c in ("iq", "iq_end"):
            # a real conversation keeps each answer as it is given, so "Nothing was saved" would not be true here
            sender.text(phone, "Okay, I've stopped. Your answers so far are saved. To carry on, reply TALK. If you want them deleted, reply FLAG and tell us."); return
        sender.text(phone, "Okay, I stopped. Nothing was saved. To start again, reply TALK."); return
    if w in ("hi", "hello", "hey", "namaste", "namaskar") and _invited(m) and not get_state(phone)[0]:
        return start_talk(phone, m)                    # a greeting in answer to the first message starts the conversation
    if w in ("hi", "hello", "hey", "namaste", "namaskar", "start") and _reask(phone):
        return                                         # mid-conversation a greeting gets the open question again, not a menu of commands
    if w in ("menu", "help", "hi", "hello", "start", "?"):
        return menu(phone, m)
    if w == "status":
        return status(phone, m)
    if w in ("login", "signin", "sign-in"):
        return login(phone, m)
    if w == "link":
        return staff_link(phone, m)
    if w == "payouts":
        return payouts(phone, m)
    if w == "need":
        return need(phone, m, rest.strip())
    if w == "cosign":
        return cosign(phone, m)
    if w in ("contribute", "pledge"):
        return contribute(phone, m, rest.strip())
    if w == "next":
        return nxt(phone, m)
    if w in ("questions", "question", "intake"):
        return start_intake(phone, m)
    if w in ("talk", "interview", "chat"):
        return start_talk(phone, m)
    if w == "invite":
        return invite_cmd(phone, m, rest.strip())
    if w == "askall":
        return ask_all(phone, m, rest.strip())
    if w == "pressure":
        return pressure(phone, m)
    if w == "try":
        return try_out(phone, m, rest.strip().lower())
    if w in ("costs", "cost"):
        if not (m and _pool_run_by(m)):
            sender.text(phone, "COSTS is for the Commons' treasurer or coordinator."); return
        sender.text(phone, aicost.summary(con)); return
    if w in ("flag", "alarm", "problem"):
        return alarm(phone, m, rest.strip())
    if w in COMMANDS:
        return begin(phone, m, COMMANDS[w])
    on_reply(phone, name, m, text)


def on_reply(phone: str, name: str | None, m: dict | None, text: str, via: str = "text") -> None:
    """Free text (typed, or a voice note's transcript) as the answer to whatever question is open."""
    state, d = get_state(phone)
    if not state:
        if _invited(m):
            return start_talk(phone, m)                # "ok", "yes", a sentence: any answer to the first message starts the conversation
        return menu(phone, m)
    if state == "j_name":
        return finish_self_join(phone, name, m, text)
    if not m:
        return menu(phone, m)
    if state in ("iq", "iq_end"):
        return intake_reply(phone, m, state, d, text, via)
    if state == "al_text":
        clear_state(phone)
        return alarm(phone, m, text, via)
    if state == "p16":
        heard = f'I heard: "{rehearse._clip(text, 900)}"\n\n' if via == "voice" else ""      # a long note is shown by its start; all of it is kept
        try:
            nd, say = rehearse.reply(con, m["id"], d, text, via)
        except interview.Unavailable as e:
            log.warning("rehearse: %s", e)
            sender.text(phone, heard + "Sorry, I did not get that. Please send it again."); return
        clear_state(phone) if nd is None else set_state(phone, "p16", nd)
        sender.text(phone, heard + say)
        if nd is None and d.get("iv"):      # a real business finished its conversation: whoever runs the fund is told, with the count
            had, total = interview.progress(con, d["pool"])
            _tell_treasurers(f"{(d.get('profile') or {}).get('name') or 'A business'} finished the chat. {had} of {total} done.", phone)
        return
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
        core.mark_paid(con, d["payout_id"], text)
        sender.text(phone, "Recorded. It's on the ledger.")
    elif state.startswith("p_") and state not in ("p_lead", "p_confirm"):
        propose_text(phone, m, state, d, text)
    elif state == "b_points":
        ballot_text(phone, m, d, text)
    else:
        sender.text(phone, "Use the buttons above, or reply CANCEL.")


def on_button(phone: str, name: str | None, m: dict | None, bid: str) -> None:
    key, _, val = bid.partition(":")
    if key == "cmd":
        if val in ("done", "later", "ask", "swap"):
            return template_cmd(phone, m, val)
        return on_text(phone, name, m, val)
    if not m:
        return menu(phone, m)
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
        if not is_treasurer(m): return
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
    if cmd == "ballot" and found and not any(core.can_ballot(con, r, m["id"]) for _, r in found):
        sender.text(phone, err_text(core.PBError("node_votes_by_coordinator"))); return
    found = [(n, r) for n, r in found if cmd != "ballot" or core.can_ballot(con, r, m["id"])]
    if not found:
        sender.text(phone, f"Nothing to {verb} right now. Reply STATUS to see where each round is."); return
    if len(found) > 1:
        sender.list(phone, "Which one?", "Choose", [(f"go:{cmd}:{n['id']}", n["name"], "") for n, _ in found]); return
    node, rnd = found[0]
    {"propose": start_propose, "ballot": start_ballot, "rank": start_rank, "approve": start_approve}[cmd](phone, m, node, rnd)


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
    cur = db.j((db.row(con.execute("SELECT points FROM ballots WHERE round_id=? AND member_id=?", (rnd["id"], m["id"])).fetchone()) or {}).get("points"), {})
    text, ids, titles = ballot_prompt(con, node, rnd, cur)
    set_state(phone, "b_points", {"round_id": rnd["id"], "ids": ids, "titles": titles})
    sender.text(phone, text + f"\n\nOr do it on the page: {login_url(m, node['id'])}")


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
        core.contribute(con, node["id"], v * 100, member_id=m["id"])
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    rnd = core.current_round(con, node["parent_id"])
    sender.text(phone, f"Recorded: {node['name']} puts {rupees(v * 100)} into this round. The pool can now spend {rupees(core.spendable_budget(con, rnd))}. "
                       "Pay your share to the vendor when the item is bought; the treasurer pays the matched part.")


def nxt(phone: str, m: dict | None, node_id: str | None = None) -> None:
    if not m:
        return menu(phone, m)
    opts = [(n, r) for n, r in advanceable(con, m["id"]) if node_id in (None, n["id"])]
    if not opts:
        sender.text(phone, "Nothing to move on right now."); return
    if len(opts) > 1:
        sender.list(phone, "Which round?", "Choose", [(f"nx:{n['id']}", n["name"], NEXT_STEP[r["status"]]) for n, r in opts]); return
    node, rnd = opts[0]
    try:
        step = core.advance(con, rnd["id"])
    except core.PBError as e:
        sender.text(phone, err_text(e)); return
    from . import web
    web._announce(node["id"], step)
    rnd = core.get_round(con, rnd["id"])
    sender.text(phone, f"Done: {NEXT_STEP.get(rnd['status'], 'the round is ' + rnd['status'])}." if rnd["status"] in NEXT_STEP else f"Done. The round is {rnd['status']}.")


# --- treasurer --------------------------------------------------------------
def payouts(phone: str, m: dict | None) -> None:
    if not m or not is_treasurer(m):
        sender.text(phone, "Treasurer only."); return
    q = core.payout_queue(con)
    if not q:
        sender.text(phone, "Nothing to pay."); return
    for x in q:
        pa = x["payee_upi"] or x["lead_upi"]
        note = f"{x['round_id']} {x['title']}"
        text = f"{x['title']} · {rupees(x['amount_paise'])} · {x['kind']}\nto: {pa or 'no UPI id yet'}\nremark: {note}"
        if pa:
            text += f"\n{core.upi_link(pa, x['amount_paise'], note)}"
        sender.buttons(phone, text, [(f"paid:{x['id']}", "Mark paid")])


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
        d, say = rehearse.start_as(con, pool["id"], hits[0], talk_intro())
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
    sender.text(phone, "Test mode. Send a voice note (up to 10 minutes) and I'll show what I heard. Nothing is saved and no business is "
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
# The languages named are ones the transcription model lists (Saaras: 22 Indian languages and English, the language found
# by itself, mixed speech such as Hindi with English handled) and the ones most spoken by owners in Goa. A typed answer in any
# language is read by the AI, which writes its follow-up in the owner's language. The three main questions are in English.
LANGUAGES = "You can answer in Konkani, Hindi, Marathi, English or most other Indian languages."
def talk_intro() -> str:
    """The first message of the conversation. It promises a look at other ideas only when the conversation shows them."""
    return ("Hi! I'm the AI assistant for the Goa Business Commons. I help work out how to spend the fund.\n\n"
            "I've got 3 short questions for you. " + ("After that I'll show you a few ideas and ask if your business would use them. " if rehearse.SHOW_IDEAS else "")
            + "You can type or send a voice note. " + LANGUAGES + "\n\n" + rehearse.PROMISE)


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
    sender.text(phone, (talk_intro() + "\n\n" if fresh else "") + say)
    if fresh:
        _tell_treasurers(f"{node['name']} started the chat.", phone)
