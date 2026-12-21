"""
Business 16: a rehearsal of the conversation as it is now meant to go, for whoever runs the pool.

Three moves, in the order a person would take them:

  1. Who you are.   The profile is shown back and corrected, not asked for piece by piece. (A real business's comes
                    from its form; here the rehearser describes the business they are playing, in one message.)
  2. What you need. Two open questions, before anything is suggested, so what is said unprompted is on record.
  3. What you think of these. Up to three proposals from the pool's real board, chosen for this business by the model,
                    each put in the same neutral form and in rupees of the business's own share: "it would use about
                    ₹N of your ₹S share. Would you put that in?" The model chooses WHICH to ask about and never how it
                    is worded. Nothing said here is a vote: it shapes what would go on the ballot.

Then a recap of what is new, and where the share went.

The position says how much of the group is already known when this business answers: FIRST (nobody yet, so there is
nothing to react to and the business is asked what it would propose), MIDDLE (half the board, half the backers) or
LAST (the board as it stands). The numbers at MIDDLE are simulated from the real board and said to be.

Nothing is saved to any business and nobody else is messaged. The state lives in the WhatsApp state for this phone;
model calls are logged and costed like any other (purpose rehearse_*).
"""
from __future__ import annotations

import json
import math
import re

from . import core, interview
from .db import j, rows

POSITIONS = ("first", "middle", "last")
FIELDS = (("name", "Name"), ("place", "Where"), ("about", "What it does"), ("team", "People"), ("need", "Needs"), ("offer", "Could share"))
OPEN_1 = "What is costing your business the most time or money right now?"
FIRST_ASK = ("You are the first business to answer, so there is nothing yet to react to. If the fund could pay for one thing that "
             "you and other businesses would share, what would it be?")

PROFILE_SYSTEM = ("Someone describes a small business in Goa, India, in their own words. Pull out only what they said. "
                  'Answer with one JSON object and nothing else, every string in double quotes: {"name": ..., "place": ..., "about": ..., '
                  '"team": ..., "need": ..., "offer": ...}. about is what the business does; team is the number of people as a string; '
                  "need is what it is short of or wants help with; offer is what it could share with other businesses (space, equipment, "
                  "skills, staff time, contacts). Use null for anything they did not say. Never guess. Keep their language and their words.")
FOLLOW_SYSTEM = ("You are talking with the owner of a small business in Goa, India, over WhatsApp, for a fund that businesses across Goa "
                 "decide together how to spend. They have just answered what costs them the most time or money. Ask ONE short follow-up "
                 "about that same thing, concrete and about their own business: how often, how much, or what they have tried. About one "
                 "thing only: never join two questions with \"and\". Never suggest an answer, a solution or a purchase. Never ask about "
                 "health, family, religion, caste, politics or income. Reply in the language they write in. "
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


def board(con, pool_id: str, position: str) -> dict:
    """The pool as this business would find it: its share of the fund, and the proposals it could be asked about."""
    rnd = core.current_round(con, pool_id)
    n = len(core.children(con, pool_id)) + 1                                   # the fifteen, and this one
    pot = int((rnd or {}).get("budget_paise") or 0) // 100
    props = []
    if rnd and position != "first":
        for p in rows(con.execute("SELECT id, title, text, ideal_paise, cosign_nodes, source FROM proposals WHERE round_id=? AND status IN ('draft','eligible') ORDER BY created_at, id", (rnd["id"],)).fetchall()):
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
    back = {0: "No business backs it yet", 1: "1 business backs it so far"}.get(pr["backers"], f"{pr['backers']} businesses back it so far")
    return (f"Proposal {d['i'] + 1} of {len(d['probes'])}\n\n*{pr['title']}*\n{first}\n\nCost: {_rupees(pr['cost'])}. {back}. If you joined, it would use about "
            f"{_rupees(pr['ask'])} of your {_rupees(b['share'])} share.\n\nWould you put that in? Reply YES, NO, or an amount.")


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


def _amount(text: str, ask: int) -> tuple[str, int | None]:
    low = text.lower().strip(" .!")
    if low in interview.YES or low.startswith("yes"):
        return "yes", ask
    if low in ("no", "n", "nope", "nahi", "na", "not now", "0") or low.startswith("no "):
        return "no", 0
    m = re.search(r"(\d[\d,]*)\s*(k|thousand|lakh)?", low)
    if m:
        v = int(m.group(1).replace(",", "")) * {"k": 1000, "thousand": 1000, "lakh": 100000}.get(m.group(2) or "", 1)
        return ("no", 0) if v == 0 else ("amount", v)
    return "unclear", None


def _recap(d: dict, b: dict) -> str:
    lines = [f"Here is what I have for {d['profile'].get('name') or 'your business'}.", _profile_text(d["profile"])]
    said = [f"- {a}" for a in d["open"] if a]
    if said:
        lines.append("In your words:\n" + "\n".join(said))
    if d.get("idea"):
        lines.append("What you would propose:\n- " + d["idea"])
    if d["probes"]:
        spent, rows_ = 0, []
        for pr in d["probes"]:
            amt = pr["amount"] or 0
            spent += amt
            if pr["answer"] == "unclear":
                rows_.append(f"- {pr['title']}: you were not sure (\"{(pr.get('note') or '')[:80]}\")")
            elif amt:
                backers = pr["backers"] + 1
                covered = backers * b["share"] >= pr["cost"]
                rows_.append(f"- {pr['title']}: {_rupees(amt)}. With you it has {backers} backer{'s' if backers != 1 else ''}, who between them "
                             + (f"could cover its {_rupees(pr['cost'])}." if covered else f"could not yet cover its {_rupees(pr['cost'])}."))
            else:
                rows_.append(f"- {pr['title']}: nothing")
        left = b["share"] - spent
        lines.append(f"Your {_rupees(b['share'])} share:\n" + "\n".join(rows_) + "\n"
                     + (f"{_rupees(left)} is not yet spoken for." if left >= 0 else f"That is {_rupees(-left)} more than your share, so something would have to give."))
    lines.append("None of this is a vote. It shapes what goes on the ballot.\n\nIs this right? Reply YES, or tell me what to change.")
    return "\n\n".join(lines)


def reply(con, who: str, d: dict, text: str) -> tuple[dict | None, str]:
    """Take what was said and return (the state to keep, or None when the rehearsal is over; what to say). Raises
    interview.Unavailable when the model was needed and could not be asked; the state is unchanged, so saying it again
    carries on."""
    text = " ".join(text.split())[:2000]
    b = board(con, d["pool"], d["pos"])
    step = d["step"]
    if step in ("describe", "confirm"):
        if step == "confirm" and text.lower().strip(" .!") in interview.YES | {"ok", "okay"}:
            d["step"] = "open1"
            return d, "Question 1 of 2\n\n" + OPEN_1
        said = (d.get("described", "") + "\n" + text).strip()
        out = interview._ask(con, "rehearse_profile", who, interview._turn_model(), PROFILE_SYSTEM, [{"role": "user", "content": said}], 500)
        d["described"], d["step"] = said, "confirm"
        d["profile"] = {k: (" ".join(str(out.get(k)).split())[:300] if out.get(k) not in (None, "", "null") else None) for k, _ in FIELDS}
        return d, "Here is what I have:\n\n" + _profile_text(d["profile"]) + "\n\nAnything wrong or missing? Reply OK, or tell me what to change or add."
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
        return d, (f"Thank you. Now {len(d['probes'])} proposal{'s' if len(d['probes']) != 1 else ''} other businesses have put forward. Your share of the "
                   f"fund is {_rupees(b['share'])}: {_rupees(b['pot'])} between {b['businesses']} businesses.\n\n") + _probe_text(d, b)
    if step == "idea":
        d["idea"], d["step"] = text, "recap"
        return d, _recap(d, b)
    if step == "probe":
        pr = d["probes"][d["i"]]
        kind, amt = _amount(text, pr["ask"])
        if kind == "unclear" and not pr.get("asked_twice"):
            pr["asked_twice"] = 1
            return d, "Was that a YES, a NO, or an amount? If you are not sure, say what would decide it."
        pr["answer"], pr["amount"], pr["note"] = kind, amt, text
        d["i"] += 1
        if d["i"] < len(d["probes"]):
            return d, _probe_text(d, b)
        d["step"] = "recap"
        return d, _recap(d, b)
    if step == "recap":
        if text.lower().strip(" .!") in interview.YES:
            return None, "Rehearsal done. Nothing was saved to any business."
        d.setdefault("changes", []).append(text)
        return None, "Noted. In the real conversation that correction would be applied and shown back to you. Rehearsal done; nothing was saved."
    return None, "Rehearsal done."
