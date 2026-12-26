"""
What the conversation stands on: asking the AI model, and keeping what was said.

The conversation itself is in `rehearse.py` (three moves: who you are, what you need, what you think of these). This
module holds the two things it needs:

  - The model. `_ask` sends one prompt and returns the JSON object in the answer, retried once; every call is logged and
    costed (`ai_calls`, `aicost`), and nothing is called past the month's budget. `model` is swappable (tests).
    What goes to the model: the business's name, what it does, its stated need and offer, the proposals on the table
    and the conversation. Never a person's name or a phone number.
  - The record. `interviews` is one row per conversation: the sliders as they stood when it began, the running state
    (`reading`, so TALK picks up where it stopped) and the finished record (`confirmed`). `interview_turns` is every
    message on both sides, in full. `dataset` is the study's view of it, by node id.

An earlier version read each owner against five trade-offs and showed them the result. Owners should not be handed
those labels, and ordinary talk about a business did not land on them, so it was removed (20 Dec). The sliders an
owner set at registration stay as they are.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from urllib.parse import urlparse

import httpx

from . import aicost, core
from .db import j, new_id, now, row, rows, tx

log = logging.getLogger("publicbank.interview")
YES = {"yes", "y", "ok", "okay", "right", "correct", "ha", "haan", "han", "hoi", "हां", "हाँ", "होय", "✅", "👍"}


class Unavailable(Exception):
    """The model could not be asked, or declined, or answered something unusable. The conversation stays where it was."""


TURN_MODEL = "claude-sonnet-5-5"      # the questions: each one is a reply someone is waiting for on WhatsApp, so the quicker model


def _provider() -> str:
    return (os.environ.get("PB_AI_PROVIDER") or "").strip().lower() or "anthropic"


def _valid_base_url(url: str) -> bool:
    u = (url or "").strip()
    if not u or any(c.isspace() for c in u):
        return False
    try:
        p = urlparse(u)
    except ValueError:
        return False
    if p.scheme == "https":
        return bool(p.hostname)
    if p.scheme == "http":
        return p.hostname in ("localhost", "127.0.0.1")
    return False


def _openai_compat_config() -> tuple[str, str, str] | None:
    base_url = (os.environ.get("PB_AI_BASE_URL") or "").strip()
    api_key = (os.environ.get("PB_AI_API_KEY") or "").strip()
    talk_model = (os.environ.get("PB_TALK_MODEL") or "").strip()
    privacy_ok = os.environ.get("PB_AI_PRIVACY_NOTICE_UPDATED", "") == "1"
    if not (privacy_ok and _valid_base_url(base_url) and api_key and talk_model):
        return None
    return base_url, api_key, talk_model


def _turn_model() -> str:
    m = (os.environ.get("PB_TALK_MODEL") or "").strip()
    if m:
        return m
    return TURN_MODEL if _provider() == "anthropic" else ""


def _call_anthropic(model_name: str, system: str, messages: list[dict], max_tokens: int) -> str:
    import anthropic
    client = anthropic.Anthropic()
    r = client.beta.messages.create(model=model_name, max_tokens=max_tokens, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                                    output_config={"effort": "low"}, system=system, messages=messages)
    global last_usage
    u = getattr(r, "usage", None)
    last_usage = (getattr(u, "input_tokens", None), getattr(u, "output_tokens", None)) if u else None
    if r.stop_reason == "refusal":
        raise Unavailable("declined")
    return "".join(b.text for b in r.content if b.type == "text")


def _call_openai_compat(model_name: str, system: str, messages: list[dict], max_tokens: int) -> str:
    cfg = _openai_compat_config()
    if not cfg or not (model_name or "").strip():
        raise Unavailable("openai_compat_unconfigured") from None
    base_url, api_key, _ = cfg
    url = f"{base_url.rstrip('/')}/chat/completions"
    try:
        r = httpx.post(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            json={"model": model_name, "max_tokens": max_tokens, "messages": [{"role": "system", "content": system}, *messages]},
            timeout=30.0,
        )
    except httpx.TimeoutException:
        log.warning("interview: openai_compat timeout")
        raise Unavailable("timeout") from None
    except Exception as e:
        log.warning("interview: openai_compat request failed: %s", type(e).__name__)
        raise Unavailable(f"request_failed:{type(e).__name__}") from None
    if r.status_code != 200:
        log.warning("interview: openai_compat status %s", r.status_code)
        raise Unavailable(f"http_{r.status_code}") from None
    try:
        data = r.json()
    except Exception:
        log.warning("interview: openai_compat invalid json")
        raise Unavailable("malformed_response") from None
    if not isinstance(data, dict):
        raise Unavailable("malformed_response") from None
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise Unavailable("empty_choices") from None
    msg = choices[0].get("message")
    if not isinstance(msg, dict):
        raise Unavailable("malformed_response") from None
    content = msg.get("content")
    if not isinstance(content, str) or not content.strip():
        raise Unavailable("empty_content") from None
    global last_usage
    usage = data.get("usage")
    if isinstance(usage, dict):
        pt = aicost._token_count(usage.get("prompt_tokens"))
        ct = aicost._token_count(usage.get("completion_tokens"))
        last_usage = (pt, ct) if pt is not None and ct is not None else None
    else:
        last_usage = None
    return content


def _call(model_name: str, system: str, messages: list[dict], max_tokens: int) -> str:
    prov = _provider()
    if prov == "anthropic":
        return _call_anthropic(model_name, system, messages, max_tokens)
    if prov == "openai_compat":
        return _call_openai_compat(model_name, system, messages, max_tokens)
    raise Unavailable("unsupported_provider") from None


model = _call
last_usage: tuple | None = None      # the token counts of the call just made, for the cost log


def missing_config() -> list[str]:
    """Env vars missing or invalid for the active AI provider."""
    prov = _provider()
    if prov == "anthropic":
        return [] if os.environ.get("ANTHROPIC_API_KEY") else ["ANTHROPIC_API_KEY"]
    if prov == "openai_compat":
        missing = []
        if not _valid_base_url(os.environ.get("PB_AI_BASE_URL") or ""):
            missing.append("PB_AI_BASE_URL")
        if not (os.environ.get("PB_AI_API_KEY") or "").strip():
            missing.append("PB_AI_API_KEY")
        if not (os.environ.get("PB_TALK_MODEL") or "").strip():
            missing.append("PB_TALK_MODEL")
        if os.environ.get("PB_AI_PRIVACY_NOTICE_UPDATED", "") != "1":
            missing.append("PB_AI_PRIVACY_NOTICE_UPDATED")
        return missing
    return ["PB_AI_PROVIDER"]


def available() -> bool:
    """Can the model be asked at all? Enough for the treasurer's rehearsal (TRY TALK)."""
    return model is not _call or not missing_config()


def enabled(con=None) -> bool:
    """Is the conversation open to businesses? Only once PB_TALK=1 says so, after it has been rehearsed; until then
    they get the fixed questions. They get them again once the month's AI budget is spent (aicost.over)."""
    return available() and os.environ.get("PB_TALK", "") == "1" and not (con is not None and aicost.over(con))


def _parse(out: str) -> dict:
    """The JSON object in a model's answer, however it was wrapped: bare, in a code fence, or with words around it."""
    out = re.sub(r'("confidence"\s*:\s*)(low|medium|high|stated)\b', r'\1"\2"', out)      # the commonest slip: a bare word for a string
    tries = [out.strip()]
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", out, re.S)
    if fence:
        tries.append(fence.group(1))
    wide = re.search(r"\{.*\}", out, re.S)
    if wide:
        tries.append(wide.group(0))
    for t in tries:
        try:
            obj = json.loads(t)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    i = out.find("{")
    while i != -1:                       # the first object that parses, ignoring whatever follows it
        try:
            obj, _ = json.JSONDecoder().raw_decode(out[i:])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        i = out.find("{", i + 1)
    raise ValueError("no JSON object in the answer")


def _ask(con, purpose: str, ref: str, model_name: str, system: str, messages: list[dict], max_tokens: int) -> dict:
    """One model call that must answer a JSON object, logged whole whether it worked or not. An answer that cannot be
    read is asked for once more before giving up: the owner is waiting, and a second try usually comes back clean."""
    try:
        return _ask_once(con, purpose, ref, model_name, system, messages, max_tokens)
    except Unavailable as e:
        if str(e) not in ("ValueError", "JSONDecodeError"):
            raise
    return _ask_once(con, purpose, ref, model_name, system, messages, max_tokens)


def _ask_once(con, purpose: str, ref: str, model_name: str, system: str, messages: list[dict], max_tokens: int) -> dict:
    global last_usage
    t0, out, ok, last_usage = time.time(), "", 0, None
    if aicost.over(con):
        raise Unavailable("budget")
    try:
        out = model(model_name, system, messages, max_tokens)
        obj = _parse(out)
        ok = 1
        return obj
    except Unavailable:
        out = out or "(declined)"
        raise
    except Exception as e:
        log.warning("interview: %s failed: %s: %s", purpose, type(e).__name__, str(e)[:200])
        out = out or f"({type(e).__name__}: {str(e)[:300]})"
        raise Unavailable(type(e).__name__) from e
    finally:
        try:
            aicost.record(con, purpose, ref, model_name, {"system": system, "messages": messages}, out, int((time.time() - t0) * 1000), bool(ok), last_usage)
        except Exception:
            log.exception("interview: could not log the call")


# ----------------------------------------------------------------------------
# what the model is told
# ----------------------------------------------------------------------------
def get(con, iv_id: str) -> dict:
    iv = row(con.execute("SELECT * FROM interviews WHERE id=?", (iv_id,)).fetchone())
    if not iv:
        raise core.PBError("interview_not_found")
    return iv


def turns(con, iv_id: str) -> list[dict]:
    return rows(con.execute("SELECT * FROM interview_turns WHERE interview_id=? ORDER BY n", (iv_id,)).fetchall())


def _add(con, iv_id: str, role: str, text: str, via: str = "text") -> None:
    n = con.execute("SELECT COUNT(*) AS c FROM interview_turns WHERE interview_id=?", (iv_id,)).fetchone()["c"]
    with tx(con):
        con.execute("INSERT INTO interview_turns (id,interview_id,n,role,text,via,created_at) VALUES (?,?,?,?,?,?,?)",
                    (new_id("it_"), iv_id, n, role, text, via, now()))
        con.execute("UPDATE interviews SET updated_at=? WHERE id=?", (now(), iv_id))


def _set(con, iv_id: str, **cols) -> None:
    cols["updated_at"] = now()
    with tx(con):
        con.execute(f"UPDATE interviews SET {', '.join(k + '=?' for k in cols)} WHERE id=?", [*cols.values(), iv_id])


def of_node(con, node_id: str) -> dict | None:
    """The business's latest conversation that is not a rehearsal."""
    return row(con.execute("SELECT * FROM interviews WHERE node_id=? AND rehearsal=0 ORDER BY created_at DESC, updated_at DESC LIMIT 1", (node_id,)).fetchone())


def done(con, node_id: str) -> bool:
    iv = of_node(con, node_id)
    return bool(iv and iv["status"] == "confirmed")


def progress(con, pool_id: str) -> tuple[int, int]:
    """How many of the pool's businesses have had their conversation, and how many there are. Counts only, never names."""
    kids = [k["id"] for k in core.children(con, pool_id)]
    had = sum(1 for k in kids if done(con, k))
    return had, len(kids)


def dataset(con, pool_id: str) -> list[dict]:
    """One row per real conversation in the pool, by node id (no names): the sliders as they stood, the finished record,
    and every turn. The fund is the study, so every business is in it; `quotable` is False for one that said NO QUOTES,
    whose words must not be quoted or its row passed on. For analysis, not for a page."""
    out = []
    quiet = {r["node_id"] for r in rows(con.execute("SELECT node_id FROM no_quotes").fetchall())}
    for iv in rows(con.execute("SELECT * FROM interviews WHERE pool_id=? AND rehearsal=0 ORDER BY created_at", (pool_id,)).fetchall()):
        ts = turns(con, iv["id"])
        mine = [t for t in ts if t["role"] == "owner"]
        out.append({"interview": iv["id"], "node": iv["node_id"], "quotable": iv["node_id"] not in quiet, "status": iv["status"], "model": iv["model"],
                    "sliders_before": j(iv["sliders_before"], None), "record": j(iv["confirmed"], None), "owner_turns": len(mine),
                    "voice_turns": sum(1 for t in mine if t["via"] == "voice"), "started": iv["created_at"], "ended": iv["updated_at"],
                    "turns": [{"n": t["n"], "role": t["role"], "via": t["via"], "text": t["text"]} for t in ts]})
    return out
