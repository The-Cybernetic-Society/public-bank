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

from . import aicost, core
from .db import j, new_id, now, row, rows, tx

log = logging.getLogger("publicbank.interview")
YES = {"yes", "y", "ok", "okay", "right", "correct", "ha", "haan", "han", "hoi", "हां", "हाँ", "होय", "✅", "👍"}


class Unavailable(Exception):
    """The model could not be asked, or declined, or answered something unusable. The conversation stays where it was."""


TURN_MODEL = "claude-opus-5-6"        # chosen on 1 Jan after a test on made-up groups of businesses, where it found more than the larger model
                                      # at the same number of questions. Low effort, because each reply is one someone is waiting for on WhatsApp.
                                      # It always thinks before it answers and the thinking counts against max_tokens, hence ROOM below.
ROOM = 4000                           # tokens a call may use at least: a small limit would be spent on thinking and cut the answer off


def _turn_model() -> str:
    return os.environ.get("PB_TALK_MODEL") or TURN_MODEL


def _call(model_name: str, system: str, messages: list[dict], max_tokens: int) -> str:
    import anthropic
    client = anthropic.Anthropic()
    r = client.beta.messages.create(model=model_name, max_tokens=max(max_tokens, ROOM), betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                                    output_config={"effort": "low"}, system=system, messages=messages)
    global last_usage, last_served
    u = getattr(r, "usage", None)
    last_usage = (getattr(u, "input_tokens", None), getattr(u, "output_tokens", None)) if u else None
    last_served = aicost.served(r)
    if r.stop_reason == "refusal":      # the fallback model declined too: nothing usable, and the conversation goes on without
        raise Unavailable("declined")
    return "".join(b.text for b in r.content if b.type == "text")


model = _call
last_usage: tuple | None = None      # the token counts of the call just made, for the cost log
last_served: tuple | None = None     # (the model that answered, 1 if it was a fallback) for the call just made, for the same log


def available() -> bool:
    """Can the model be asked at all? Enough for the treasurer's rehearsal (TRY TALK)."""
    return model is not _call or bool(os.environ.get("ANTHROPIC_API_KEY"))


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
    global last_usage, last_served
    t0, out, ok, last_usage, last_served = time.time(), "", 0, None, None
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
            aicost.record(con, purpose, ref, model_name, {"system": system, "messages": messages}, out, int((time.time() - t0) * 1000), bool(ok), last_usage, last_served)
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
