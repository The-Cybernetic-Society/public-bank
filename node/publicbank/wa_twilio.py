"""
WhatsApp through Twilio, as a second transport under the same conversations as whatsapp.py.

Set PB_WA_PROVIDER=twilio and whatsapp.py sends through `TwilioSender` instead of Meta's Cloud API. Inbound
messages arrive at POST /wa/twilio (main.py) as a form, are checked against X-Twilio-Signature, and are turned into
the message shape whatsapp.py already handles (`to_message`), so every keyword, button id and state is shared.

  PB_TW_ACCOUNT_SID                     the account (it is part of every API address; not a secret)
  PB_TW_API_KEY_SID, PB_TW_API_KEY_SECRET   an API key to send and to fetch media with. Use a Restricted key that can only
                                        do messaging when the account carries anything else: the auth token opens the whole
                                        account and cannot be scoped, so it does not need to be here at all
  PB_TW_WEBHOOK_SECRET                  a long random string. Give Twilio the webhook as https://twilio:<secret>@host/wa/twilio
                                        and every inbound request must carry it (HTTP Basic). This is how a request is known
                                        to come from Twilio when the auth token is not on the server
  PB_TW_AUTH_TOKEN                      optional. If set it is used for the API when no key is given, and every webhook's
                                        X-Twilio-Signature is checked with it as well
  PB_TW_FROM                            the WhatsApp sender, digits with country code (or whatsapp:+…)
  PB_TW_MESSAGING_SERVICE               optional Messaging Service SID to send through instead of PB_TW_FROM
  PB_TW_CONTENT                         JSON {"template name": "HX… content SID"} for messages outside the 24h window
  PB_TW_WEBHOOK_URL                     the exact URL configured in Twilio, if it is not PB_BASE_URL + /wa/twilio
  PB_TW_KEEP_MEDIA                      1: leave voice notes in the Twilio account after transcribing (default: delete them)

Differences from the Cloud API, and what is done about them:

- No free-form buttons or lists without a registered content template, so `buttons` and `list` go as a numbered
  text ("1. Accept  2. Not now") and the ids are remembered per phone in `wa_choices`; a reply of "2" (or the
  option's own words) is turned back into the second id before the conversation sees it (`choice_for`).
- A template is a Content SID with numbered variables. `template`/`otp` send {{1}}; `template_full` flattens the
  body values and then the link's value into {{1}}, {{2}}, …, so a Twilio content template must number its
  variables in that order. Quick-reply payloads are fixed in the content template itself, not set per message.
- Media (a voice note) is a URL on Twilio's API, fetched with the account's credentials (`fetch_media`).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re

import httpx

from . import db

log = logging.getLogger("publicbank.twilio")
API = os.environ.get("PB_TW_API", "https://api.twilio.com/2010-04-01").rstrip("/")
ACCOUNT_SID = os.environ.get("PB_TW_ACCOUNT_SID", "")
AUTH_TOKEN = os.environ.get("PB_TW_AUTH_TOKEN", "")
API_KEY_SID = os.environ.get("PB_TW_API_KEY_SID", "")
API_KEY_SECRET = os.environ.get("PB_TW_API_KEY_SECRET", "")
WEBHOOK_SECRET = os.environ.get("PB_TW_WEBHOOK_SECRET", "")
WEBHOOK_USER = "twilio"
FROM = re.sub(r"\D", "", os.environ.get("PB_TW_FROM", ""))
MESSAGING_SERVICE = os.environ.get("PB_TW_MESSAGING_SERVICE", "")
WEBHOOK_URL = os.environ.get("PB_TW_WEBHOOK_URL", "") or os.environ.get("PB_BASE_URL", "http://localhost:8000").rstrip("/") + "/wa/twilio"
try:
    CONTENT: dict[str, str] = json.loads(os.environ.get("PB_TW_CONTENT", "") or "{}")
except ValueError:
    CONTENT = {}
KEEP_MEDIA = os.environ.get("PB_TW_KEEP_MEDIA", "") == "1"
BODY_MAX = 1500          # Twilio refuses a WhatsApp body over 1600 characters; long texts go as several messages
CHOICE_TTL = 24 * 3600
MEDIA_HOSTS = ("api.twilio.com", "media.twiliocdn.com", "mcs.us1.twilio.com")


def api_auth() -> tuple[str, str]:
    """What the REST API is called with: the API key when there is one, else the account's own credentials."""
    if API_KEY_SID and API_KEY_SECRET:
        return API_KEY_SID, API_KEY_SECRET
    return ACCOUNT_SID, AUTH_TOKEN


def configured() -> bool:
    return bool(ACCOUNT_SID and all(api_auth()) and (FROM or MESSAGING_SERVICE))


def _wa(phone: str) -> str:
    return "whatsapp:+" + re.sub(r"\D", "", phone)


def _chunks(body: str) -> list[str]:
    """A long text as pieces under the limit, cut at line breaks where it can be."""
    out, cur = [], ""
    for line in body.split("\n"):
        while len(line) > BODY_MAX:
            if cur:
                out.append(cur); cur = ""
            out.append(line[:BODY_MAX]); line = line[BODY_MAX:]
        if len(cur) + len(line) + 1 > BODY_MAX:
            out.append(cur); cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur.strip():
        out.append(cur)
    return out or [""]


# ----------------------------------------------------------------------------
# numbered choices in place of buttons
# ----------------------------------------------------------------------------
def remember_choices(con, phone: str, options: list[tuple[str, str]]) -> None:
    """[(id, title)] in the order shown."""
    with db.tx(con):
        con.execute("""INSERT INTO wa_choices (phone,options,updated_at) VALUES (?,?,?)
                       ON CONFLICT(phone) DO UPDATE SET options=excluded.options, updated_at=excluded.updated_at""",
                    (phone, json.dumps(options), db.now()))


def forget_choices(con, phone: str) -> None:
    with db.tx(con):
        con.execute("DELETE FROM wa_choices WHERE phone=?", (phone,))


def choice_for(con, phone: str, text: str) -> str | None:
    """The button id a reply picks, if the last thing we sent this phone was a numbered list and the reply is one
    of its numbers or its exact words. The list is used once."""
    r = db.row(con.execute("SELECT * FROM wa_choices WHERE phone=?", (phone,)).fetchone())
    if not r or r["updated_at"] < db.now() - CHOICE_TTL:
        return None
    opts = db.j(r["options"], [])
    t = text.strip().rstrip(".").lower()
    pick = None
    if t.isdigit() and 1 <= int(t) <= len(opts):
        pick = opts[int(t) - 1][0]
    else:
        pick = next((i for i, title in opts if title.strip().lower() == t), None)
    if pick:
        with db.tx(con):
            con.execute("DELETE FROM wa_choices WHERE phone=?", (phone,))
    return pick


class TwilioSender:
    """The same five calls as whatsapp.GraphSender, plus `con` for the numbered choices."""

    def __init__(self, con, client: httpx.Client | None = None):
        self.con = con
        self.client = client or httpx.Client(timeout=15)

    def _post(self, to: str, fields: dict) -> dict:
        data = {"To": _wa(to), **fields}
        if MESSAGING_SERVICE:
            data["MessagingServiceSid"] = MESSAGING_SERVICE
        else:
            data["From"] = _wa(FROM)
        r = self.client.post(f"{API}/Accounts/{ACCOUNT_SID}/Messages.json", auth=api_auth(), data=data)
        r.raise_for_status()
        return r.json()

    def _say(self, to: str, body: str) -> dict:
        out = {}
        for part in _chunks(body[:4096]):
            out = self._post(to, {"Body": part})
        return out

    def text(self, to: str, body: str) -> dict:
        """Plain text. Whatever numbered list this phone was last shown is forgotten: the newest message is the one a
        bare "2" answers, and after a plain question a number is an amount, not a choice."""
        forget_choices(self.con, re.sub(r"\D", "", to))
        return self._say(to, body)

    def _numbered(self, to: str, body: str, options: list[tuple[str, str]], details: list[str] | None = None) -> dict:
        lines = [f"{n}. {title}" + (f" — {details[n - 1]}" if details and details[n - 1] else "") for n, (_, title) in enumerate(options, 1)]
        out = self._say(to, f"{body}\n\n" + "\n".join(lines) + "\n\nReply with the number.")
        remember_choices(self.con, re.sub(r"\D", "", to), options)
        return out

    def buttons(self, to: str, body: str, buttons: list[tuple[str, str]]) -> dict:
        return self._numbered(to, body, [(i, t) for i, t in buttons[:3]])

    def list(self, to: str, body: str, button: str, rows: list[tuple[str, str, str]]) -> dict:
        rows = rows[:10]
        return self._numbered(to, body, [(i, t) for i, t, _ in rows], [d for _, _, d in rows])

    def _content(self, to: str, name: str, variables: list[str]) -> dict:
        sid = CONTENT.get(name)
        if not sid:
            raise LookupError(f"no Twilio content SID for template {name}")   # send() reports it as not sent
        return self._post(to, {"ContentSid": sid, "ContentVariables": json.dumps({str(n): v[:1024] for n, v in enumerate(variables, 1)})})

    def template(self, to: str, name: str, params: list[str]) -> dict:
        return self._content(to, name, list(params))

    def template_full(self, to: str, name: str, components: list[dict]) -> dict:
        body = [p.get("text", "") for c in components if c.get("type") == "body" for p in c.get("parameters", [])]
        link = [p.get("text", "") for c in components if c.get("type") == "button" and c.get("sub_type") == "url" for p in c.get("parameters", [])]
        return self._content(to, name, body + link)

    def otp(self, to: str, name: str, code: str) -> dict:
        return self._content(to, name, [code])

    def media(self, msg: dict) -> tuple[bytes, str] | None:
        """The voice note, and then (unless PB_TW_KEEP_MEDIA=1) a request that Twilio delete its stored copy: the
        transcript is what the Commons keeps, so the recording should not sit in the provider's account either."""
        a = msg.get("audio") or {}
        url = a.get("url") or ""
        got = fetch_media(url, a.get("mime_type") or "audio/ogg", self.client)
        if got and not KEEP_MEDIA and (httpx.URL(url).host or "") == "api.twilio.com":
            try:
                self.client.delete(url, auth=api_auth())
            except Exception as e:
                log.info("twilio media delete failed: %s", type(e).__name__)
        return got


def fetch_media(url: str, mime: str, client: httpx.Client | None = None) -> tuple[bytes, str] | None:
    """A voice note's bytes. Only from Twilio's own hosts: the URL comes from a signed webhook, and the account's
    credentials go with the request, so they must not follow a link anywhere else."""
    host = (httpx.URL(url).host or "") if url else ""
    if not url.startswith("https://") or not (host in MEDIA_HOSTS or host.endswith(".twilio.com") or host.endswith(".twiliocdn.com")):
        return None
    c = client or httpx.Client(timeout=30)
    r = c.get(url, auth=api_auth(), follow_redirects=False)
    if r.status_code in (401, 403):
        # a Restricted key with no read permission on Messages: media is readable without credentials unless the account
        # has turned on HTTP Basic for media, so ask again as nobody
        r = c.get(url, follow_redirects=False)
    hops = 0
    while r.status_code in (301, 302, 303, 307, 308) and hops < 3:    # Twilio redirects to its CDN; no credentials go along
        nxt = r.headers.get("location") or ""
        h = httpx.URL(nxt).host or ""
        if not nxt.startswith("https://") or not (h.endswith(".twilio.com") or h.endswith(".twiliocdn.com") or h.endswith(".amazonaws.com")):
            return None
        r = c.get(nxt, follow_redirects=False); hops += 1
    if r.status_code != 200:
        return None
    return r.content, (r.headers.get("content-type") or mime)


# ----------------------------------------------------------------------------
# webhook
# ----------------------------------------------------------------------------
def signature(url: str, params: dict[str, str], token: str | None = None) -> str:
    """Twilio's documented scheme: the full URL, then every POST parameter's name and value in name order with no
    separators, HMAC-SHA1 with the auth token, base64."""
    s = url + "".join(k + params[k] for k in sorted(params))
    return base64.b64encode(hmac.new((token if token is not None else AUTH_TOKEN).encode(), s.encode(), hashlib.sha1).digest()).decode()


def verify_signature(params: dict[str, str], header: str | None, url: str | None = None) -> bool:
    """X-Twilio-Signature against the auth token. False when there is no token here to check with."""
    if not AUTH_TOKEN or not header:
        return False
    return hmac.compare_digest(signature(url or WEBHOOK_URL, params), header)


def verify_secret(authorization: str | None) -> bool:
    """The webhook's own secret, sent by Twilio as HTTP Basic because the URL it was given carries it."""
    if not WEBHOOK_SECRET or not authorization or not authorization.lower().startswith("basic "):
        return False
    try:
        user, _, password = base64.b64decode(authorization[6:].strip()).decode().partition(":")
    except Exception:
        return False
    return hmac.compare_digest(user, WEBHOOK_USER) and hmac.compare_digest(password, WEBHOOK_SECRET)


def verify_request(params: dict[str, str], signature_header: str | None, authorization: str | None, url: str | None = None) -> bool:
    """Is this request Twilio's? Every check that is configured must pass, and at least one must be configured:
    the webhook secret (PB_TW_WEBHOOK_SECRET), the signature (PB_TW_AUTH_TOKEN), or both."""
    if not WEBHOOK_SECRET and not AUTH_TOKEN:
        return False
    if WEBHOOK_SECRET and not verify_secret(authorization):
        return False
    if AUTH_TOKEN and not verify_signature(params, signature_header, url):
        return False
    return True


def to_message(form: dict[str, str]) -> tuple[str, str | None, str, dict] | None:
    """One Twilio webhook form → (phone digits, profile name, message id, message in the Cloud API's shape)."""
    phone = re.sub(r"\D", "", form.get("WaId") or form.get("From") or "")
    mid = form.get("MessageSid") or form.get("SmsMessageSid") or ""
    if not phone or not mid:
        return None
    name = form.get("ProfileName") or None
    try:
        n_media = int(form.get("NumMedia") or 0)
    except ValueError:
        n_media = 0
    if form.get("ButtonPayload"):
        msg = {"type": "button", "button": {"payload": form["ButtonPayload"], "text": form.get("ButtonText") or ""}}
    elif n_media and (form.get("MediaContentType0") or "").lower().startswith("audio/"):
        msg = {"type": "audio", "audio": {"url": form.get("MediaUrl0") or "", "mime_type": form.get("MediaContentType0") or "audio/ogg"}}
    elif n_media:
        msg = {"type": "media"}
    else:
        msg = {"type": "text", "text": {"body": form.get("Body") or ""}}
    msg["id"] = mid
    return phone, name, mid, msg
