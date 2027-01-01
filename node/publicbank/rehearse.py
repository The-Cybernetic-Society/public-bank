"""
The conversation a business has with the Commons, and its rehearsal as "business 16" for whoever runs the pool.

Three moves, in the order a person would take them:

  1. Who you are.   The profile is shown back and corrected, not asked for piece by piece. (A real business's comes
                    from its form; here the rehearser describes the business they are playing, in one message.)
  2. What you need. Two open questions, before anything is suggested, so what is said unprompted is on record.
  3. What you think of these. Up to three proposals from the pool's real board, chosen for this business by the model,
                    each put in the same neutral form: what it is, what it costs, who backs it, "Would your business
                    use this? YES or NO, and why." The model chooses WHICH to ask about and never how it is worded.
                    Nothing said here is a vote: it shapes what would go on the ballot.

Then a recap: the profile, the owner's own words, and a receipt in rupees of the business's share for what it said yes
to. The rupees come after the answers, never in the question.

For a real business (TALK, when the conversation is switched on) it is the same three moves with the profile taken from
the registration form, and everything said is kept in full. See open_real and reply.

The position says how much of the group is already known when this business answers: FIRST (nobody yet, so there is
nothing to react to and the business is asked what it would propose), MIDDLE (half the board, half the backers) or
LAST (the board as it stands). The numbers at MIDDLE are simulated from the real board and said to be.

Nothing is saved to any business and nobody else is messaged. The state lives in the WhatsApp state for this phone;
model calls are logged and costed like any other (purpose rehearse_*).
"""
from __future__ import annotations

import json
import math
import os
import re

from . import core, interview, places
from .db import j, new_id, now, row, rows, tx

POSITIONS = ("first", "middle", "last")
DONE = ("Thank you. I have saved your answers. They help decide what goes to the vote. When all businesses have answered, "
        "everyone votes together. To add something later, reply TALK. If something is wrong, reply FLAG and tell me.")
FIELDS = (("name", "Name"), ("place", "Where"), ("about", "What it does"), ("team", "People"), ("need", "Needs"), ("offer", "Could share"))
OPEN_1 = "What costs your business the most time or money right now?"
FIRST_ASK = ("You are the first to answer, so you start the list. The fund can pay for one thing that you and other businesses "
             "share. What should it be?")

PROFILE_SYSTEM = ("Someone describes a small business in Goa, India, in their own words. Pull out only what they said. "
                  'Answer with one JSON object and nothing else, every string in double quotes: {"name": ..., "place": ..., "about": ..., '
                  '"team": ..., "need": ..., "offer": ...}. about is what the business does; team is the number of people as a string; '
                  "need is what it is short of or wants help with; offer is what it could share with other businesses (space, equipment, "
                  "skills, staff time, contacts). Use null for anything they did not say. Never guess. Keep their language and their words.")
FOLLOW_SYSTEM = ("You are talking with the owner of a small business in Goa, India, over WhatsApp, for a fund that businesses across Goa "
                 "decide together how to spend. They have just answered what costs them the most time or money. Ask ONE short follow-up "
                 "about that same thing, concrete and about their own business: how often, how much, or what they have tried. About one "
                 "thing only: never join two questions with \"and\". Never suggest an answer, a solution or a purchase. Never ask about "
                 "health, family, religion, caste, politics or income. Use simple, common words and one short sentence: many owners do not have English as a first language. Reply in the language they write in. "
                 'Answer with one JSON object and nothing else: {"say": "the question"}.')
CHOOSE_SYSTEM = ("You help a fund shared by small businesses in Goa, India, decide what to ask one business about. You get the business's "
                 "profile, what it said it needs, and the proposals on the table. Choose up to three proposals whose answer from THIS "
                 "business would tell the fund the most: ones it might plausibly use or host, and ones where it is unclear. Do not choose a "
                 "proposal it clearly has no use for. "
                 'Answer with one JSON object and nothing else: {"probes": [{"id": "a proposal id from the list", "why": "one line"}]}.')


def _rupees(n: float) -> str:
    n = int(round(n)); s = str(abs(n))
    if len(s) > 3:                                   # Indian grouping: 1,00,000
        head, tail = s[:-3], s[-3:]
        head = re.sub(r"(?<=\d)(?=(\d\d)+$)", ",", head)
        s = head + "," + tail
    return ("-" if n < 0 else "") + "₹" + s


def board(con, pool_id: str, position: str, me: str | None = None) -> dict:
    """The pool as this business would find it: its share of the fund, and the proposals it could be asked about."""
    rnd = core.current_round(con, pool_id)
    n = len(core.children(con, pool_id)) + (0 if me else 1)                    # the fifteen, and in a rehearsal this one
    pot = int((rnd or {}).get("budget_paise") or 0) // 100
    props = []
    if rnd and position != "first":
        for p in rows(con.execute("SELECT id, title, text, ideal_paise, cosign_nodes, source FROM proposals WHERE round_id=? AND status IN ('draft','eligible') ORDER BY created_at, id", (rnd["id"],)).fetchall()):
            if me and me in (j(p["cosign_nodes"], []) or []):
                continue                             # one it already backs: nothing to learn by asking
            props.append({"id": p["id"], "title": p["title"], "text": p["text"] or "", "cost": int(p["ideal_paise"] or 0) // 100,
                          "backers": len(j(p["cosign_nodes"], []) or []), "source": p["source"]})
        if position == "middle":                     # half the board, half the backing: a group partway through
            props = [dict(p, backers=p["backers"] // 2) for p in props[: max(1, (len(props) + 1) // 2)]]
    answered = {"first": 0, "middle": (n - 1) // 2, "last": n - 1}[position]
    return {"share": pot // n if n else 0, "pot": pot, "businesses": n, "answered": answered, "proposals": props}


def start(con, pool_id: str, position: str) -> tuple[dict, str]:
    b = board(con, pool_id, position)
    d = {"pos": position, "step": "describe", "pool": pool_id, "profile": {}, "open": [], "probes": [], "i": 0}
    where = {"first": "you are the first to answer", "middle": f"{b['answered']} of the other {b['businesses'] - 1} have answered (simulated from the real board)",
             "last": f"all {b['answered']} others have answered"}[position]
    return d, (f"Rehearsal as business {b['businesses']}: {where}. Nothing is saved and nobody is messaged. CANCEL to stop.\n\n"
               "First, describe the business you are playing, in one message, typed or as a voice note: its name, where it is, what it does, "
               "how many people, what it needs, and what it could share with others.")


def _profile_text(p: dict) -> str:
    return "\n".join(f"{label}: {p.get(k) or 'not said'}" for k, label in FIELDS)


def _probe_text(d: dict, b: dict) -> str:
    pr = d["probes"][d["i"]]
    first = re.split(r"(?<=[.!?])\s+|\n", pr["text"].strip())[0][:260]
    back = {0: "No business has said yes yet", 1: "1 business has said yes"}.get(pr["backers"], f"{pr['backers']} businesses have said yes")
    return (f"Idea {d['i'] + 1} of {len(d['probes'])}\n\n*{pr['title']}*\n{first}\n\nCost: {_rupees(pr['cost'])}. {back}.\n\n"
            "Would your business use this? Reply YES or NO. If you can, tell me why.")


def _choose(con, who: str, d: dict, b: dict) -> list[dict]:
    """Which proposals to ask this business about. The model picks; if it cannot, the most backed are asked."""
    props = b["proposals"]
    if not props:
        return []
    picked: list[str] = []
    try:
        out = interview._ask(con, "rehearse_choose", who, interview._turn_model(), CHOOSE_SYSTEM,
                             [{"role": "user", "content": json.dumps({"business": d["profile"], "said": d["open"], "proposals": [
                                 {"id": p["id"], "title": p["title"], "text": p["text"][:300], "cost_rupees": p["cost"], "backers": p["backers"]} for p in props]}, ensure_ascii=False)}], 500)
        d["why"] = {str(x.get("id")): str(x.get("why") or "")[:200] for x in (out.get("probes") or []) if isinstance(x, dict)}
        picked = [i for i in d["why"] if any(p["id"] == i for p in props)][:3]
    except interview.Unavailable:
        pass
    if not picked:
        picked = [p["id"] for p in sorted(props, key=lambda p: -p["backers"])[:3]]
    by = {p["id"]: p for p in props}
    return [dict(by[i], ask=min(b["share"], math.ceil(by[i]["cost"] / (by[i]["backers"] + 1))), answer=None, amount=None) for i in picked]


_PUNCT_STRIP = " \t\r\n.,!?;:'\"।-()[]"
_YES_1WORD = interview.YES | {"yep", "yeah", "ya", "sure", "ok", "okay", "zaroor", "bilkul", "हो"}
_NO_1WORD = {"no", "n", "nope", "nah", "nahi", "nahin", "na", "nako", "nakko", "naa",
             "नको", "नक्को", "नाही", "नहीं", "ना", "न", "❌", "👎"}
_UNCLEAR_1WORD = {"maybe", "unsure", "depends", "shayed", "shayad", "idk"}
_YES_IDIOMS_RE = re.compile(
    r"^(?:(?:yes|yeah|yep|sure|ok|okay|haan|han|ha|hoi)\s*[,!]?\s*(?:no problem|no issue|no issues|no worries|no doubt|no objections?|koi baat nahi|koi baat nahin)"
    r"|(?:haan|han|ha)\s+na(?:\s*[,!]?\s*why not)?"
    r"|(?:no|nahi)\s*[,!]?\s*why not"
    r"|nahi\s*[,!]?\s*nahi\s*[,!]?\s*zaroor"
    r"|(?:no problem|no issue|no issues|no worries|no doubt|no objections?|koi baat nahi|koi baat nahin|why not))(?=$|[\s,!?.।])",
    re.I,
)
_HEDGE_RE = re.compile(
    r"(?:^|[\s,!?.।])(?:ho sakta hai|dekhte hain|dekhte hai|sochte hain|sochte hai|pata nahi|maybe|not sure|depends|can'?t say|cannot say|shayad|shayed|let'?s see|we'?ll see|lekin|magar|par|लेकिन|मगर|पर)(?=$|[\s,!?.।])",
    re.I,
)
_YES_TOK_RE = re.compile(r"(?:^|[\s,!?.।])(yes|yeah|yep|ya|sure|ok|okay|ha|haan|han|hoi|हां|हाँ|होय)(?=$|[\s,!?.।])", re.I)
_NO_TOK_RE = re.compile(r"(?:^|[\s,!?.।])(no|not|nope|nah|nahi|nahin|na|nako|nakko|don'?t|won'?t|नको|नक्को|नाही|नहीं|ना)(?=$|[\s,!?.।])", re.I)
_COND_TOK_RE = re.compile(r"(?:^|[\s,!?.।])(if|agar|provided|unless|depending|only if)(?=$|[\s,!?.।])", re.I)
_EARLY_NO_RE = re.compile(
    r"^(?:bilkul nahi|ji nahi|बिल्कुल नहीं|जी नहीं|नको|नक्को|नाही|नहीं|nahi ji|na re|not now)(?=$|[\s,!?.।])"
    r"|^(?:no|nope|nahi|nahin|na|nako|nakko)(?=$|[,!?.।])",
    re.I,
)
_EARLY_YES_RE = re.compile(r"^(?:yes|yeah|yep|ya|sure|haan|han|ha|hoi|हां|हाँ|होय)(?=$|[\s,!?.।])", re.I)
ANSWER_SYSTEM = ("Classify a business owner's WhatsApp reply to a yes/no proposal question in English, Hindi, Hinglish or Konkani. "
                 'Answer with one JSON object and nothing else: {"answer": "yes" | "no" | "unclear"}. '
                 'Use "unclear" for hedges, conditions, contradictions, or "maybe".')


def _answer(text: str, con=None, who: str = "probe", allow_conditional_yes: bool = False) -> str:
    """yes, no or unclear, from fast-path idioms, hedges, optional AI classifier, and safe early-no fallback.
    Whatever else was said is kept as the reason, in their words."""
    clean = " ".join(str(text or "").split())
    if not clean:
        return "unclear"
    tok = clean.strip(_PUNCT_STRIP).lower()
    if tok and not any(ch.isspace() for ch in tok):
        if tok in _YES_1WORD:
            return "yes"
        if tok in _NO_1WORD:
            return "no"
        if tok in _UNCLEAR_1WORD:
            return "unclear"
    low = clean.lower().strip(" .!")
    if _YES_IDIOMS_RE.match(low) and not _HEDGE_RE.search(low) and not re.search(r"(?:^|[\s,!?.।])(but not|not now|don'?t|won'?t|नको|नाही|नहीं)(?=$|[\s,!?.।])", low):
        return "yes"
    if _HEDGE_RE.search(low):
        return "unclear"
    has_yes, has_no = bool(_YES_TOK_RE.search(low)), bool(_NO_TOK_RE.search(low))
    if has_yes and has_no:
        return "unclear"
    if has_yes and _COND_TOK_RE.search(low):
        return "yes" if allow_conditional_yes else "unclear"
    if _EARLY_NO_RE.match(low):
        return "no"
    if _EARLY_YES_RE.match(low):
        return "yes"
    if con is not None and interview.available():
        try:
            out = interview._ask(con, "rehearse_answer", who, interview._turn_model(), ANSWER_SYSTEM, [{"role": "user", "content": clean[:500]}], 60)
            ans = str(out.get("answer") or "").strip().lower()
            if ans in ("yes", "no", "unclear"):
                return ans
            if ans == "conditional_yes":
                return "yes" if allow_conditional_yes else "unclear"
        except interview.Unavailable:
            pass
    return "unclear"


def _recap(d: dict, b: dict) -> str:
    lines = [f"Here is what I wrote for {d['profile'].get('name') or 'your business'}.", _profile_text(d["profile"])]
    said = [f"- {a}" for a in d["open"] if a]
    if said:
        lines.append("You said:\n" + "\n".join(said))
    if d.get("idea"):
        lines.append("Your idea:\n- " + d["idea"])
    if d["probes"]:
        spent, rows_ = 0, []
        for pr in d["probes"]:
            why = (pr.get("note") or "").strip()
            said = f' Your reason: "{why[:140]}"' if len(why.split()) > 1 else ""
            if pr["answer"] == "yes":
                spent += pr["ask"]
                backers = pr["backers"] + 1
                covered = backers * b["share"] >= pr["cost"]
                rows_.append(f"- {pr['title']}: yes. This uses about {_rupees(pr['ask'])} of your share. With you, {backers} business{'es' if backers != 1 else ''} said yes. "
                             + (f"Together that is enough to pay the {_rupees(pr['cost'])}." if covered else f"Together that is not yet enough to pay the {_rupees(pr['cost'])}.") + said)
            elif pr["answer"] == "no":
                rows_.append(f"- {pr['title']}: no." + said)
            else:
                rows_.append(f"- {pr['title']}: not sure." + said)
        left = b["share"] - spent
        lines.append(f"Your share of the fund is {_rupees(b['share'])}. Here is how your answers would use it:\n" + "\n".join(rows_) + "\n"
                     + (f"{_rupees(left)} of your share is not used yet." if left >= 0 else f"That is {_rupees(-left)} more than your share. You may need to choose between them."))
    lines.append("This is not the vote. It helps decide what everyone will vote on.\n\nIs this correct? Reply YES, or tell me what to change.")
    return "\n\n".join(lines)


def _step(con, who: str, d: dict, text: str) -> tuple[dict | None, str]:
    """Take what was said and return (the state to keep, or None when the rehearsal is over; what to say). Raises
    interview.Unavailable when the model was needed and could not be asked; the state is unchanged, so saying it again
    carries on."""
    text = " ".join(text.split())[:2000]
    b = board(con, d["pool"], d["pos"], d.get("node"))
    step = d["step"]
    if step in ("describe", "confirm"):
        if step == "confirm" and text.lower().strip(" .!") in interview.YES | {"ok", "okay"}:
            d["step"] = "open1"
            return d, "Question 1 of 2\n\n" + OPEN_1
        said = (d.get("described", "") + "\n" + text).strip()
        out = interview._ask(con, "rehearse_profile", who, interview._turn_model(), PROFILE_SYSTEM, [{"role": "user", "content": said}], 500)
        d["described"], d["step"] = said, "confirm"
        d["profile"] = {k: (" ".join(str(out.get(k)).split())[:300] if out.get(k) not in (None, "", "null") else None) for k, _ in FIELDS}
        return d, "Here is what I wrote:\n\n" + _profile_text(d["profile"]) + "\n\nIs this correct? Reply OK, or tell me what to change."
    if step == "open1":
        d["open"].append(text)
        out = interview._ask(con, "rehearse_follow", who, interview._turn_model(), FOLLOW_SYSTEM,
                             [{"role": "user", "content": json.dumps({"business": d["profile"], "they_said": text}, ensure_ascii=False)}], 300)
        d["step"], d["q2"] = "open2", " ".join(str(out.get("say") or "").split())[:500] or "How often does that happen?"
        return d, "Question 2 of 2\n\n" + d["q2"]
    if step == "open2":
        d["open"].append(text)
        if d["pos"] == "first":
            d["step"] = "idea"
            return d, FIRST_ASK
        d["probes"], d["i"] = _choose(con, who, d, b), 0
        if not d["probes"]:
            d["step"] = "recap"
            return d, _recap(d, b)
        d["step"] = "probe"
        return d, f"Thank you. Now here {'are' if len(d['probes']) != 1 else 'is'} {len(d['probes'])} idea{'s' if len(d['probes']) != 1 else ''} from other businesses.\n\n" + _probe_text(d, b)
    if step == "idea":
        d["idea"], d["step"] = text, "recap"
        return d, _recap(d, b)
    if step == "probe":
        pr = d["probes"][d["i"]]
        kind = _answer(text, con=con, who=who, allow_conditional_yes=bool(pr.get("asked_twice")))
        if kind == "unclear" and not pr.get("asked_twice"):
            pr["asked_twice"], pr["first"] = 1, text
            return d, "Is that a yes or a no for now? It is fine to say \"not sure\". What would help you decide?"
        pr["answer"], pr["note"] = kind, (pr.get("first", "") + " / " + text if pr.get("first") else text)
        d["i"] += 1
        if d["i"] < len(d["probes"]):
            return d, _probe_text(d, b)
        d["step"] = "recap"
        return d, _recap(d, b)
    if step == "recap":
        ok = text.lower().strip(" .!") in interview.YES
        if text.lower().strip(" .!") in {"no", "n", "nahi", "nahin", "na", "nako", "nope", "wrong", "नहीं", "नाही", "नको"}:
            return d, "Sorry. What should I change? Tell me in your own words."      # a bare no is not a correction: ask for one
        if not ok:
            d.setdefault("changes", []).append(text)
        if d.get("iv"):
            return None, ("" if ok else "Thank you. I added that in your words.\n\n") + DONE
        if ok:
            return None, "Rehearsal done. Nothing was saved to any business."
        return None, "Noted. In the real conversation that correction would be applied and shown back to you. Rehearsal done; nothing was saved."
    return None, "Rehearsal done."


# --- the same conversation for a real business: the profile comes from its form, and everything is kept ---------------

def profile_of(con, node: dict) -> dict:
    """What the business already told the Commons, in the six lines of the profile. Never the applicant, phone or address."""
    a = row(con.execute("SELECT * FROM applications WHERE node_id=? ORDER BY created_at DESC LIMIT 1", (node["id"],)).fetchone()) or {}
    pid = node.get("place_id") or a.get("place_id")
    needs = [n["text"] for n in core.needs_of(con, node["id"], include_children=False, status=None)]
    need = "; ".join(dict.fromkeys(x for x in [a.get("challenge"), a.get("need"), *needs] if x))
    return {"name": node["name"], "place": (places.get(pid) or {}).get("name") if pid else None, "about": a.get("about") or None,
            "team": str(a["team_size"]) if a.get("team_size") else None, "need": need[:300] or None, "offer": a.get("share") or None}


def open_real(con, member_id: str, node: dict, pool: dict) -> tuple[dict, str]:
    """Open a business's conversation, or pick it up where it stopped. Returns the state to keep and what to say."""
    iv = interview.of_node(con, node["id"])
    d = j(iv["reading"], None) if iv and iv["status"] == "open" else None
    if isinstance(d, dict) and d.get("step") and d.get("last"):
        return d, d["last"]
    iv_id = new_id("iv_")
    before = (core.values_of(con, node["id"], include_children=False) or [{"vector": None}])[-1]["vector"]
    prof = profile_of(con, node)
    d = {"pos": "last", "step": "confirm", "pool": pool["id"], "node": node["id"], "iv": iv_id, "profile": prof, "described": _profile_text(prof),
         "open": [], "probes": [], "i": 0}
    d["last"] = ("First, this is what you told us when you registered:\n\n" + _profile_text(prof)
                 + "\n\nIs this correct? Reply OK, or tell me what to change.")
    with tx(con):
        con.execute("INSERT INTO interviews (id,pool_id,node_id,member_id,status,rehearsal,model,sliders_before,reading,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (iv_id, pool["id"], node["id"], member_id, "open", 0, interview._turn_model(), json.dumps(before) if before else None,
                     json.dumps(d, ensure_ascii=False), now(), now()))
    interview._add(con, iv_id, "ai", d["last"])
    return d, d["last"]


def start_as(con, pool_id: str, node: dict, intro: str) -> tuple[dict, str]:
    """Rehearse as one of the pool's real businesses: exactly what its owner would see, from its own profile and the
    proposals it does not already back. Nothing is saved (no `iv`) and nobody is messaged."""
    prof = profile_of(con, node)
    d = {"pos": "last", "step": "confirm", "pool": pool_id, "node": node["id"], "profile": prof, "described": _profile_text(prof), "open": [], "probes": [], "i": 0}
    return d, (f"Rehearsal as {node['name']}. This is what its owner would see. Nothing is saved and nobody is messaged. CANCEL to stop.\n\n— — —\n\n"
               + intro + "\n\nFirst, this is what you told us when you registered:\n\n" + _profile_text(prof)
               + "\n\nIs this correct? Reply OK, or tell me what to change.")


def record(d: dict) -> dict:
    """What a finished conversation leaves behind: the profile as corrected, what was said unprompted, and a yes or no with
    the owner's reason for each proposal asked about. No five trade-offs: those stay as the sliders the owner set."""
    return {"kind": "three_moves", "profile": d["profile"], "open": d["open"], "follow_up": d.get("q2"), "idea": d.get("idea"), "changes": d.get("changes", []),
            "probes": [{"proposal": p["id"], "title": p["title"], "answer": p["answer"], "said": p.get("note"), "share_rupees": p["ask"],
                        "backers_then": p["backers"], "chosen_because": (d.get("why") or {}).get(p["id"])} for p in d["probes"]]}


def reply(con, who: str, d: dict, text: str, via: str = "text") -> tuple[dict | None, str]:
    """One step. In a rehearsal nothing is kept. For a real business both sides of every turn are kept in full, the state
    after each step (so TALK picks up where it stopped), and at the end the record. Raises interview.Unavailable with
    nothing changed when the model could not be asked."""
    iv = d.get("iv")
    nd, say = _step(con, who, d, text)
    if not iv:
        return nd, say
    interview._add(con, iv, "owner", " ".join(text.split())[:2000], via)
    if nd is None:
        interview._set(con, iv, status="confirmed", confirmed=json.dumps(record(d), ensure_ascii=False), reading=None)
        had, total = interview.progress(con, d["pool"])
        goal = int(os.environ.get("PB_TALK_GOAL", "0") or 0)
        say += f"\n\n{had} of {total} businesses have had their conversation." + (f" The vote opens at {goal}." if goal and had < goal else "")
    else:
        nd["last"] = say
        interview._set(con, iv, reading=json.dumps(nd, ensure_ascii=False))
    interview._add(con, iv, "ai", say)
    return nd, say
