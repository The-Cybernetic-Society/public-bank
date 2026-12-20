"""
The conversation: an AI asks a business what it wants from the fund, then reads the owner back to themselves.

Why it is built this way. A reading of someone that an AI inferred and never showed them is the AI's opinion of them,
and a model left to itself tends to give everyone much the same answer. So here:

  1. The interviewer asks concrete questions about the business's own month, one at a time, and follows up. It is told
     not to suggest answers, offer options, or name the trade-offs.
  2. Neither the interviewer nor the reader is shown the sliders the owner set at registration. The reading rests on
     the owner's words alone, so the two can be compared afterwards (the study's fidelity measure).
  3. The reader places the business on each of the five trade-offs ONLY where the owner's words support it, with a
     quote; otherwise it says "not enough to tell". A quote that is not in the transcript is dropped (`_check_quotes`).
  4. The owner sees the reading in plain words and corrects it in their own words until it is right, or sets it aside.
  5. Only a confirmed reading reaches `value_vectors` (phase `talk`): the confirmed leans over the owner's own slider
     values for whatever the reading could not tell. `core.values_now` then prefers whichever the owner did last.

Beside the five trade-offs the reading carries what the owner said they are short of (`needs`) and any figure they
gave for what something costs them today (`baseline`, kept only with a quote the owner really said: a figure is never
inferred). After YES one more question, asked without the model, records which confirmed point matters most
(`salience`). Each question carries its place ("2 of about 6") and the closing line says where the business and the
Commons stand, so the owner knows how much is left.

Everything is kept for the study: every turn (`interview_turns`), the reading as first made and as confirmed, the
sliders as they stood at the start, how many corrections it took, and every model call with its prompt, output, model
name and duration (`ai_calls`). A rehearsal (the treasurer's TRY TALK) is marked and writes no vector.

What goes to the model: the business's name, what it does, its stated need and offer, the pool's name and fund, and
the conversation. Never a person's name or a phone number. `model` is swappable (tests).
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
MAX_TURNS = int(os.environ.get("PB_TALK_TURNS", "6"))      # owner answers before the reading, at most
MAX_REVISIONS = 3
YES = {"yes", "y", "ok", "okay", "right", "correct", "ha", "haan", "han", "hoi", "हां", "हाँ", "होय", "✅", "👍"}
SET_ASIDE = {"skip", "no thanks", "leave it", "pass"}


class Unavailable(Exception):
    """The model could not be asked, or declined, or answered something unusable. The conversation stays where it was."""


TURN_MODEL = "claude-sonnet-5-5"      # the questions: each one is a reply someone is waiting for on WhatsApp, so the quicker model


def _turn_model() -> str:
    return os.environ.get("PB_TALK_MODEL") or TURN_MODEL


def _read_model() -> str:
    from . import twin
    return os.environ.get("PB_TALK_READ_MODEL") or twin.MODEL


def _call(model_name: str, system: str, messages: list[dict], max_tokens: int) -> str:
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


model = _call
last_usage: tuple | None = None      # the token counts of the call just made, for the cost log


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
def _dimensions() -> str:
    return "\n".join(f"- {k}: {left} (0) versus {right} (10). {hint}" for k, left, right, hint in core.VALUE_DIMENSIONS)


def context(con, node: dict | None, pool: dict | None) -> dict:
    """What the interviewer starts from. No person's name, no number, no address, and no sliders."""
    if not node:
        return {"business": "Test Business", "what_it_does": "a rehearsal by the person who runs the Commons; treat them as the owner of a small café", "fund": None}
    a = core.application_of_node(con, node["id"]) or {}
    rnd = core.current_round(con, pool["id"]) if pool else None
    needs = [n["text"] for n in core.needs_of(con, node["id"], include_children=False, status=None)]
    return {"business": node["name"], "what_it_does": a.get("about") or None, "biggest_challenge_it_named": a.get("challenge") or None,
            "needs_it_already_stated": needs or ([a["need"]] if a.get("need") else []), "what_it_said_it_could_share": a.get("share") or None,
            "team_size": a.get("team_size") or None, "commons": pool["name"] if pool else None,
            "fund_rupees": int(rnd["budget_paise"] // 100) if rnd else None, "businesses_in_the_commons": len(core.children(con, pool["id"])) if pool else None}


def _turn_system(ctx: dict, left: int) -> str:
    return ("You are interviewing the owner of a small business in Goa, India, over WhatsApp, on behalf of a commons: a fund that "
            "businesses across Goa decide together how to spend on things they can share. They are in different towns and villages, "
            "not on one street, so do not assume they are neighbours. Your one job is to understand, from the owner's own "
            "account of their business, what they want the fund to do, well enough that someone could later place this business on "
            "five trade-offs:\n" + _dimensions() + "\n\n"
            "Along the way, also learn two things, in their words: what the business is short of or pays for that other businesses "
            "in the commons may also pay for; and, for any cost, loss or wasted time they bring up, roughly how much and how often it is today.\n\n"
            "What you already know (do not ask for it again):\n" + json.dumps(ctx, ensure_ascii=False) + "\n\n"
            "Rules.\n"
            "- One question per message, about one thing: never join two questions with \"and\". Two short sentences at most, plain "
            "words a busy shop owner reads in five seconds.\n"
            "- Ask about concrete things in their own business: what happened, when, what it cost, how often, what they tried. "
            "Follow up on what they just said before moving to something new.\n"
            "- Never suggest an answer, never offer options to choose between, never name the trade-offs, never say where you think "
            "they stand, and never tell them what other businesses said.\n"
            "- Do not promise funding or say what the fund will buy. Do not give business advice.\n"
            "- Nothing personal: no questions about health, family, religion, caste, politics or anyone's income.\n"
            "- Write in the language and script the owner uses. If they mix languages, mix the same way.\n"
            "- If they ask you something, answer in one sentence when the facts above cover it, say you don't know when they don't, "
            "then return to the interview.\n"
            f"- You have at most {left} more question{'s' if left != 1 else ''}. End sooner once their answers cover most of the trade-offs, "
            "or when they stop adding anything, or if they want to stop.\n\n"
            'Answer with JSON only: {"say": "<your next message>", "done": <true to end the interview, false otherwise>}. '
            "When done is true, say is one short line of thanks with no question in it.")


READ_SYSTEM = ("You read an interview with the owner of a small business in Goa, India, about what they want from a fund that local "
               "businesses share. Place the business on five trade-offs, from the owner's own words and nothing else:\n{dims}\n\n"
               "For each trade-off give:\n"
               "- lean: an integer 0 to 10 (0 = entirely the first pole, 10 = entirely the second, 5 = they spoke to it and lean "
               "neither way), or null when their words do not speak to it. Null is a good answer. Do not infer from the kind of "
               "business, from what is typical, or from what would be sensible.\n"
               "- confidence: the string \"low\", \"medium\" or \"high\".\n"
               "- evidence: one short quote, copied exactly from an owner message, that the lean rests on; null when lean is null.\n"
               "- plain: one short sentence addressed to the owner as \"you\", in the language and script the owner used, saying what you "
               "understood (for example: You would rather cut a cost you already pay than chase new customers). When lean is null, a "
               "sentence saying you could not tell from what they said.\n"
               "Also give wants: up to three short statements of what the owner said they want the fund to do, in their words as far as "
               "possible, in their language.\n"
               "Also give needs: up to three things the owner said the business is short of, or pays for that other businesses may also pay "
               "for; each {{\"text\": a short statement in their language, \"evidence\": an exact quote from an owner message}}.\n"
               "Also give baseline: up to three figures the owner gave for what something costs them today, in money, time or lost "
               "sales; each {{\"what\": the thing, \"amount\": the figure and its period exactly as they said it, \"evidence\": an exact "
               "quote from an owner message containing that figure}}. Only figures the owner stated. Never estimate one. An empty list "
               "is a good answer for needs and for baseline.\n\n"
               "Answer with one JSON object and nothing else: no code fence, no words before or after. It must parse: every string "
               "in double quotes, including confidence. The shape, with example values:\n"
               '{{"dimensions": {{"earn": {{"lean": 8, "confidence": "medium", "evidence": "the bill eats everything", "plain": "You would rather cut a cost than chase new customers."}}, '
               '"horizon": {{"lean": null, "confidence": "low", "evidence": null, "plain": "I could not tell from what you said."}}, '
               '"scope": {{"lean": 5, "confidence": "low", "evidence": "...", "plain": "..."}}, "means": {{"lean": null, "confidence": "low", "evidence": null, "plain": "..."}}, '
               '"risk": {{"lean": 2, "confidence": "high", "evidence": "...", "plain": "..."}}}}, '
               '"wants": ["..."], "needs": [{{"text": "...", "evidence": "..."}}], "baseline": [{{"what": "...", "amount": "...", "evidence": "..."}}]}}')

REVISE_SYSTEM = ("An owner of a small business was shown this reading of what they want from a shared fund, and has corrected it. "
                 "Return the whole reading again, changed only where the correction calls for it. What the owner now states directly "
                 "about a trade-off replaces what was inferred: set that lean from their words (0 to 10 as before, or null if they say "
                 "it does not matter to them), confidence \"stated\", evidence = their words of correction, and rewrite plain to match, "
                 "in their language. If the correction is about wants, needs or a baseline figure, change that, with their words of "
                 "correction as its evidence. Leave everything else exactly as it was.\n\n"
                 "The trade-offs:\n{dims}\n\nAnswer with JSON only, the same shape as the reading.")


# ----------------------------------------------------------------------------
# the record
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
    return bool(iv and iv["status"] in ("confirmed", "set_aside", "salience"))     # at "salience" the vector is already saved


def progress(con, pool_id: str) -> tuple[int, int]:
    """How many of the pool's businesses have had their conversation, and how many there are. Counts only, never names."""
    kids = [k["id"] for k in core.children(con, pool_id)]
    had = sum(1 for k in kids if done(con, k))
    return had, len(kids)


def _numbered(n: int, say: str) -> str:
    """A question with its place, so the owner knows how much is left. The count is not stored with the turn."""
    return f"Question {n} of about {MAX_TURNS}\n\n{say}"


def _messages(ts: list[dict]) -> list[dict]:
    """The transcript as the model's own conversation: its questions are its turns, the owner's answers the user's."""
    msgs = [{"role": "user", "content": "(The owner has opened the chat. Begin.)"}]
    for t in ts:
        role = "assistant" if t["role"] == "ai" else "user"
        text = json.dumps({"say": t["text"], "done": False}, ensure_ascii=False) if role == "assistant" else t["text"]
        if msgs[-1]["role"] == role:
            msgs[-1]["content"] += "\n" + text
        else:
            msgs.append({"role": role, "content": text})
    return msgs


def _owner_turns(ts: list[dict]) -> int:
    return sum(1 for t in ts if t["role"] == "owner")


# ----------------------------------------------------------------------------
# the conversation
# ----------------------------------------------------------------------------
def start(con, member_id: str, node: dict | None, pool: dict | None, rehearsal: bool = False) -> tuple[dict, str]:
    """Open (or pick up) a conversation and return it with the next thing to say. A business has one at a time; a
    confirmed or set-aside one is followed by a fresh one only when asked for again."""
    if rehearsal:      # pick up a rehearsal left unfinished in the last few hours (a model failure, a CANCEL) before starting another
        iv = row(con.execute("SELECT * FROM interviews WHERE member_id=? AND rehearsal=1 AND status IN ('open','closing','reading','salience') AND updated_at>? ORDER BY updated_at DESC, created_at DESC LIMIT 1",
                             (member_id, now() - 6 * 3600)).fetchone())
    else:
        iv = of_node(con, node["id"]) if node else None
    if iv and iv["status"] == "closing":
        return iv, _read(con, iv)          # the reading failed last time; make it now
    if iv and iv["status"] == "reading":
        return iv, show(con, iv)
    if iv and iv["status"] == "salience":
        return iv, _salience_question(iv)
    if not iv or iv["status"] != "open":
        iv_id = new_id("iv_")
        before = (core.values_of(con, node["id"], include_children=False) or [{"vector": None}])[-1]["vector"] if node else None
        with tx(con):
            con.execute("INSERT INTO interviews (id,pool_id,node_id,member_id,status,rehearsal,model,sliders_before,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (iv_id, pool["id"] if pool else None, node["id"] if node else None, member_id, "open", 1 if rehearsal else 0,
                         _turn_model(), json.dumps(before) if before else None, now(), now()))
        iv = get(con, iv_id)
    return iv, _next(con, iv)


def _next(con, iv: dict) -> str:
    """Ask the interviewer for its next message; when it says it is finished, go to the reading."""
    ts = turns(con, iv["id"])
    if ts and ts[-1]["role"] == "ai":
        return _numbered(_owner_turns(ts) + 1, ts[-1]["text"])     # picked up again before answering: the same question stands
    left = MAX_TURNS - _owner_turns(ts)
    if left <= 0:
        _set(con, iv["id"], status="closing")
        return _read(con, iv)
    node = core.get_node(con, iv["node_id"]) if iv["node_id"] else None
    pool = core.get_node(con, iv["pool_id"]) if iv["pool_id"] else None
    out = _ask(con, "interview_turn", iv["id"], _turn_model(), _turn_system(context(con, node, pool), left), _messages(ts), 600)
    say = " ".join(str(out.get("say") or "").split())[:900]
    if out.get("done") and _owner_turns(ts) >= 2:
        if say:
            _add(con, iv["id"], "ai", say)
        _set(con, iv["id"], status="closing")      # if the reading fails now, picking up goes to the reading, not back to a question
        return (say + "\n\n" if say else "") + _read(con, iv)
    if not say:
        raise Unavailable("empty")
    _add(con, iv["id"], "ai", say)
    return _numbered(_owner_turns(ts) + 1, say)


def reply(con, iv_id: str, text: str, via: str = "text") -> dict:
    """The owner's next message. Returns {"say", "stage"}: stage is talk, reading, confirmed or set_aside."""
    iv = get(con, iv_id)
    text = " ".join(str(text).split())[:2000]
    if iv["status"] == "open":
        if not text:
            return {"say": "", "stage": "talk"}
        ts = turns(con, iv_id)
        if not (ts and ts[-1]["role"] == "owner" and ts[-1]["text"] == text):     # a retry after a failed model call does not double the answer
            _add(con, iv_id, "owner", text, via)
        say = _next(con, iv)
        return {"say": say, "stage": "reading" if get(con, iv_id)["status"] == "reading" else "talk"}
    if iv["status"] == "closing":
        return {"say": _read(con, iv), "stage": "reading"}
    if iv["status"] == "reading":
        low = text.lower().strip(" .!")
        if low in YES:
            _confirm(con, iv)
            iv = get(con, iv_id)
            if len(_salience_options(iv)) >= 2:
                _set(con, iv_id, status="salience")
                return {"say": _salience_question(iv), "stage": "salience"}
            _set(con, iv_id, status="confirmed")
            return {"say": _closing(con, iv), "stage": "confirmed"}
        if low in SET_ASIDE:
            _set(con, iv_id, status="set_aside")
            return {"say": "Left as it was. What you set yourself stands, and nothing from this reading is used.", "stage": "set_aside"}
        if iv["revisions"] >= MAX_REVISIONS:
            return {"say": "I've changed it three times and would rather not guess further. Reply YES to keep the reading as it now stands, or SKIP to set it aside and keep what you set yourself.", "stage": "reading"}
        _add(con, iv_id, "owner", text, via)
        cur = j(iv["reading"], {})
        new = _ask(con, "interview_revise", iv_id, _read_model(), REVISE_SYSTEM.format(dims=_dimensions()),
                   [{"role": "user", "content": json.dumps({"reading": cur, "owner_correction": text}, ensure_ascii=False)}], 2500)
        new = _clean(new, turns(con, iv_id), stated_ok=True)
        _set(con, iv_id, reading=json.dumps(new, ensure_ascii=False), revisions=iv["revisions"] + 1)
        return {"say": show(con, get(con, iv_id), again=True), "stage": "reading"}
    if iv["status"] == "salience":
        opts = _salience_options(iv)
        low = text.lower().strip(" .!")
        digits = re.fullmatch(r"\D*(\d{1,2})\D*", low)
        if digits and 1 <= int(digits.group(1)) <= len(opts):
            pick = opts[int(digits.group(1)) - 1][0]
        elif low in ("none", "skip", "no", "all", "all of them", "pass"):
            pick = "none"
        else:
            return {"say": f"Reply with a number from 1 to {len(opts)}, or NONE if no one of them stands out.", "stage": "salience"}
        _set(con, iv_id, salience=pick, status="confirmed")
        return {"say": _closing(con, iv), "stage": "confirmed"}
    return {"say": "", "stage": iv["status"]}


# ----------------------------------------------------------------------------
# the reading
# ----------------------------------------------------------------------------
def _norm(s: str) -> str:
    return re.sub(r"[\W_]+", " ", str(s).lower()).strip()


def _clean(reading: dict, ts: list[dict], stated_ok: bool = False) -> dict:
    """The reading in a known shape: five trade-offs, leans 0..10 or None, and a quote kept only if the owner said it."""
    said = " \n ".join(_norm(t["text"]) for t in ts if t["role"] == "owner")
    dims = reading.get("dimensions") if isinstance(reading.get("dimensions"), dict) else {}
    out = {"dimensions": {}, "wants": [" ".join(str(w).split())[:200] for w in (reading.get("wants") or []) if str(w).strip()][:3]}
    def quoted(q) -> str | None:
        q = " ".join(str(q or "").split())[:240]
        return q if q and _norm(q) and _norm(q) in said else None

    out["needs"] = []
    for n in (reading.get("needs") or [])[:3]:
        n = n if isinstance(n, dict) else {"text": n}
        t = " ".join(str(n.get("text") or "").split())[:200]
        if t:
            out["needs"].append({"text": t, "evidence": quoted(n.get("evidence"))})
    out["baseline"] = []
    for b in (reading.get("baseline") or [])[:3]:
        if not isinstance(b, dict):
            continue
        what, amount, ev = " ".join(str(b.get("what") or "").split())[:120], " ".join(str(b.get("amount") or "").split())[:80], quoted(b.get("evidence"))
        if what and amount and ev:          # a figure stands only on words the owner really said
            out["baseline"].append({"what": what, "amount": amount, "evidence": ev})
    for k, *_ in core.VALUE_DIMENSIONS:
        d = dims.get(k) if isinstance(dims.get(k), dict) else {}
        lean = d.get("lean")
        try:
            lean = None if lean is None else max(0, min(10, int(round(float(lean)))))
        except (TypeError, ValueError):
            lean = None
        ev = " ".join(str(d.get("evidence") or "").split())[:240] or None
        found = bool(ev and _norm(ev) and _norm(ev) in said)
        conf = str(d.get("confidence") or "low").lower()
        if conf not in ("low", "medium", "high", "stated"):
            conf = "low"
        if conf == "stated" and not stated_ok:
            conf = "low"
        out["dimensions"][k] = {"lean": lean, "confidence": conf, "evidence": ev if found else None, "quote_found": found,
                                "plain": " ".join(str(d.get("plain") or "").split())[:300]}
    return out


def _read(con, iv: dict) -> str:
    ts = turns(con, iv["id"])
    said = [{"asked": None, "owner": None}]
    for t in ts:
        if t["role"] == "ai":
            said.append({"asked": t["text"], "owner": None})
        else:
            said[-1]["owner"] = ((said[-1]["owner"] + " ") if said[-1]["owner"] else "") + t["text"]
    transcript = [s for s in said if s["asked"] or s["owner"]]
    reading = _ask(con, "interview_read", iv["id"], _read_model(), READ_SYSTEM.format(dims=_dimensions()),
                   [{"role": "user", "content": json.dumps({"interview": transcript}, ensure_ascii=False)}], 4000)
    reading = _clean(reading, ts)
    _set(con, iv["id"], status="reading", reading=json.dumps(reading, ensure_ascii=False), reading_first=json.dumps(reading, ensure_ascii=False), read_model=_read_model())
    return show(con, get(con, iv["id"]))


def show(con, iv: dict, again: bool = False) -> str:
    """The reading as the owner sees it: their business, each trade-off in a plain sentence, and how to answer."""
    r = j(iv["reading"], {})
    name = core.get_node(con, iv["node_id"])["name"] if iv["node_id"] else "Test Business"
    lines = [("Changed. " if again else "") + f"Here is how I understand {name}. Tell me if I have it wrong."]
    for n, (k, left, right, _) in enumerate(core.VALUE_DIMENSIONS, 1):
        d = r.get("dimensions", {}).get(k, {})
        plain = d.get("plain") or "I could not tell from what you said."
        lines.append(f"{n}. {left} or {right.lower()}: {plain}")
    if r.get("wants"):
        lines.append("What you want from the fund:\n" + "\n".join("- " + w for w in r["wants"]))
    if r.get("needs"):
        lines.append("What you are short of:\n" + "\n".join("- " + n["text"] for n in r["needs"]))
    if r.get("baseline"):
        lines.append("What it costs you today:\n" + "\n".join(f"- {b['what']}: {b['amount']}" for b in r["baseline"]))
    lines.append("Reply YES if this is right. Or tell me what to change, in your own words. Reply SKIP to set this aside and keep what you set yourself.")
    return "\n\n".join(lines)


def _confirm(con, iv: dict) -> None:
    """The owner has said the reading is right. Its leans go over their own slider values; what it could not tell stays
    as they set it (5, "either", where they never set anything)."""
    r = j(iv["reading"], {})
    _set(con, iv["id"], confirmed=json.dumps(r, ensure_ascii=False))
    if iv["rehearsal"] or not iv["node_id"]:
        return
    base = (core.values_of(con, iv["node_id"], include_children=False) or [{"vector": {}}])[-1]["vector"] or {}
    vec = {k: (r["dimensions"][k]["lean"] if r["dimensions"][k]["lean"] is not None else base.get(k, 5)) for k, *_ in core.VALUE_DIMENSIONS}
    core.set_values(con, iv["node_id"], iv["member_id"], vec, phase="talk")


def _salience_options(iv: dict) -> list[tuple[str, str]]:
    """The confirmed points the owner can choose between: (trade-off, the plain sentence they said yes to)."""
    r = j(iv["confirmed"], None) or j(iv["reading"], {})
    return [(k, d["plain"]) for k, *_ in core.VALUE_DIMENSIONS
            for d in [r.get("dimensions", {}).get(k, {})] if d.get("lean") is not None and d.get("plain")]


def _salience_question(iv: dict) -> str:
    opts = _salience_options(iv)
    return ("Saved. One last question, and it is quick. When the fund is spent, which of these matters most to you?\n\n"
            + "\n".join(f"{n}. {plain}" for n, (_, plain) in enumerate(opts, 1))
            + "\n\nReply with a number, or NONE if no one of them stands out.")


def _closing(con, iv: dict) -> str:
    if iv["rehearsal"] or not iv["node_id"]:
        return "Confirmed (rehearsal: nothing was saved to any business)."
    lines = ["Thank you. That is now how the Commons understands your business, and it will shape which proposals you are shown first. "
             "You can change it any time: reply TALK, or move the sliders in the app.",
             "Step 1 of 3 is done: the conversation. Step 2 is the vote. Step 3 is a few short check-ins once the money is spent."]
    if iv["pool_id"]:
        had, total = progress(con, iv["pool_id"])
        goal = int(os.environ.get("PB_TALK_GOAL", "0") or 0)
        line = f"{had} of {total} businesses have had their conversation."
        if goal and had < goal:
            line += f" The proposals open for the vote at {goal}."
        lines.append(line)
    lines.append("If something goes wrong at any point, reply FLAG and say what.")
    return "\n\n".join(lines)


# ----------------------------------------------------------------------------
# for the study
# ----------------------------------------------------------------------------
def dataset(con, pool_id: str) -> list[dict]:
    """One row per real conversation in the pool, by node id (no names). The fund is the study, so every business is
    in it; `quotable` is False for one that said NO QUOTES, whose words must not be quoted or its row passed on: the sliders as they stood, the reading as first
    made and as confirmed, how it ended, how many corrections, and the turns. For analysis, not for a page."""
    out = []
    quiet = {r["node_id"] for r in rows(con.execute("SELECT node_id FROM no_quotes").fetchall())}
    for iv in rows(con.execute("SELECT * FROM interviews WHERE pool_id=? AND rehearsal=0 ORDER BY created_at", (pool_id,)).fetchall()):
        ts = turns(con, iv["id"])
        out.append({"interview": iv["id"], "node": iv["node_id"], "quotable": iv["node_id"] not in quiet, "status": iv["status"], "revisions": iv["revisions"], "turn_model": iv["model"],
                    "read_model": iv["read_model"], "sliders_before": j(iv["sliders_before"], None), "reading_first": j(iv["reading_first"], None),
                    "confirmed": j(iv["confirmed"], None), "salience": iv["salience"], "owner_turns": _owner_turns(ts), "voice_turns": sum(1 for t in ts if t["role"] == "owner" and t["via"] == "voice"),
                    "started": iv["created_at"], "ended": iv["updated_at"], "turns": [{"n": t["n"], "role": t["role"], "via": t["via"], "text": t["text"]} for t in ts]})
    return out
