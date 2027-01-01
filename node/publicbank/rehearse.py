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
DONE = ("Thanks! I've saved your answers. They help decide what goes to the vote. Once every business has answered, "
        "everyone votes together. Want to add something later? Reply TALK. If something's wrong, reply FLAG and tell me.")
# Are ideas from the board shown to an owner in this conversation, for a yes or no on each? Off since 1 Jan: the vote will
# show every idea, from a business or written by AI, unlabelled and for the first time, and an owner who has already seen
# some and said yes or no to them would not be voting fresh. With it off the conversation ends after the owner's own idea
# and the recap. PB_TALK_IDEAS=1 turns it back on; nothing else was removed.
SHOW_IDEAS = os.environ.get("PB_TALK_IDEAS", "") == "1"
FIELDS = (("name", "Name"), ("place", "Where"), ("about", "What it does"), ("team", "People"), ("need", "Needs"), ("offer", "Could share"))
OPEN_1 = "What costs your business the most time or money right now?"      # the first question until 1 Jan; kept for records made with it
# The first two questions start from what the owner already told us when registering: what the business needs, and what it
# could share. Asking a general question again ignored those answers. The owner's own words are shown back, clipped if long.
NEED_ASK = 'You told us you need:\n"{words}"\n\nHow do you manage without it today?'
NEED_BLANK = "What would help your business most right now?"
# The form asked what a business could share as tick boxes (equipment, space, staff time, a skill or training, co-marketing,
# contacts), so the answer on file is a kind of thing, not a thing. The second question asks what it actually is and when
# it is free: that is what can be matched with another business's need.
SHARE_ASK = "You said you could share {words}. What exactly, and when is it free?"
SHARE_BLANK = "What does your business have that sits unused part of the week? For example a vehicle, a machine, a room or a skill. When is it free?"


SAID_MAX = 12000      # characters of one answer that are kept: a ten-minute voice note is about 8,000; it was 2,000, about two minutes of speech


def _clip(words: str, n: int = 160) -> str:
    """Someone's own words for quoting back: one line, and cut at a word with … when long (a need may be several joined)."""
    words = " ".join(str(words or "").split())
    if len(words) <= n:
        return words
    return words[:n].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def need_question(profile: dict) -> str:
    words = _clip(profile.get("need"))
    return NEED_ASK.replace("{words}", words) if words else NEED_BLANK


def share_question(profile: dict) -> str:
    parts = [x.strip(" .") for x in re.split(r"[;,\n]+", str(profile.get("offer") or "")) if x.strip(" .")]      # the form stores its ticks joined by commas
    if not parts:
        return SHARE_BLANK
    words = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]      # equipment, space and staff time
    return SHARE_ASK.replace("{words}", _clip(words))
IDEA_ASK = "The fund can pay for one thing that you and other businesses share. What should it be?"
# Asked once, in other words, when an owner passes on the idea question: every business's own idea is wanted for the vote.
# A second pass is taken as the answer, and the record's `idea` is then empty.
IDEA_AGAIN = "No problem. One more try: if the fund could fix one thing for you and a business near you, what would it be? Anything small counts."
FIRST_ASK = "You are the first to answer, so you start the list. " + IDEA_ASK
# Every owner is asked IDEA_ASK, and before any idea from another business is shown: an answer given after seeing others'
# ideas is shaped by them. Only the first to answer used to be asked. `idea_when` in the record says which it was for each
# owner: "before_ideas", or "after_ideas" for an owner who was already being shown ideas when this came in.

PROFILE_SYSTEM = ("Someone describes a small business in Goa, India, in their own words. Pull out only what they said. "
                  'Answer with one JSON object and nothing else, every string in double quotes: {"name": ..., "place": ..., "about": ..., '
                  '"team": ..., "need": ..., "offer": ...}. about is what the business does; team is the number of people as a string; '
                  "need is what it is short of or wants help with; offer is what it could share with other businesses (space, equipment, "
                  "skills, staff time, contacts). Use null for anything they did not say. Never guess. Keep their language and their words.")
# The three questions are fixed and the same for everyone, so answers can be compared. What comes back is not: one word,
# several things at once, a question, the rest of a thought as a second message. After each answer the model decides
# whether one more question would learn something the fund can use, and asks it. It is told what the fund is for and what
# is worth knowing. It never words the fixed questions, never suggests anything, and is never shown another business's words.
PURPOSE = (
    "About fifteen small businesses in Goa, India share one fund and decide together how to spend it. The point is to find things they "
    "could do together that none would do alone: a swap (one has what another needs; sometimes three businesses in a ring), lending or "
    "sharing a tool, a vehicle, a room or a skilled person at the hours it is free, training, buying together, or one shared purchase. "
    "What you learn in this conversation is used later to look for those matches across all the businesses and to draft proposals for "
    "them to vote on. So what is most worth knowing is concrete: what this business HAS and exactly when it is free; what it WANTS, how "
    "much and when; what it pays outsiders for; the chore that eats the most time; who its customers are; what it has already tried. "
    "A general answer is not yet useful. If they say labour, ask what kind of work; then the skill it needs; then how many hours or "
    "days and when. Ask about roles and skills, never the names of staff.")
FOLLOW_SYSTEM = (
    "You are helping in a WhatsApp conversation with the owner of one small business.\n\n" + PURPOSE + "\n\n"
    "The system asks each owner three fixed questions, in this order: need (how they manage without the thing they said they need), "
    "share (what exactly they could share and when it is free), idea (one thing the fund could pay for that they and other businesses "
    "would share). You never ask the fixed questions. You get the stage, the question that was just asked, the owner's latest message, "
    "everything the owner has said so far, and how many follow-ups are left.\n\n"
    "Every follow-up costs the owner effort, and you have a small budget of points for the whole conversation (points_left). A "
    "question costs 1 point if it is a yes or no or a choice, 2 if it is a fact they know at once, 3 if they must think or estimate, "
    "4 if they must look something up. Before you ask, think what you want to learn, which possible swap, shared thing or decision "
    "the answer could change, and what it costs. Ask only the question with the most value for its cost. Unused points are not a "
    "target: stop when nothing left is worth its cost. Answering a question the owner asked costs nothing.\n\n"
    "Return these.\n"
    "ask: ONE short follow-up question, or null. Choose the single most useful thing still missing for THIS stage, and ask only for "
    "that. Do not ask for anything the owner has already said anywhere in the conversation, and do not ask what a later fixed question "
    "will ask. Stop (null) when you have what is useful, when the owner seems busy, impatient or done, or when they said skip. Busy "
    "owners owe us nothing: two good follow-ups are better than five. At the idea stage ask only what the thing is, and only if their "
    "answer does not say. One thing only: never join two questions with \"and\". Never suggest an answer, a solution, a purchase or "
    "an idea, and never give examples of what they could say. Never ask about income, health, family, religion, caste or politics. "
    "Never mention another business or what another business said.\n"
    "reply: when the owner asked a simple question about how this works, ONE or TWO short sentences that answer it using only the facts "
    "given. Use the wording of the fact, and only the one or two facts that answer what was asked. If a fact says a thing is not decided yet, say exactly: That's not decided yet. If the facts do not cover it, reply exactly: I don't know that one. Reply FLAG and a person will answer. Otherwise null. "
    "Never comment on, praise or sum up what they said.\n"
    "belongs_to: need, share, idea or other: which fixed question the owner's latest message is really about. Owners often send the "
    "rest of an earlier answer as a new message.\n"
    "private: when the owner asks for something to be kept private or not shared: \"this\" if it is about what is in this message, "
    "\"earlier\" if the message only asks that something said before be kept private, \"all\" if it is about everything. Otherwise null. "
    "Do not ask why, and do not ask about it again. Never say or promise that something will be kept private or secret: the system notes the request and says so.\n"
    "cost: 1, 2, 3 or 4, the cost of your ask (null when ask is null).\n"
    "want: a few words on what you want to learn by asking (never shown to the owner).\n"
    "changes: a few words on which possible swap, shared thing or decision the answer could change (never shown to the owner).\n\n"
    "Use simple, common words and short sentences, with no idioms: many owners do not have English as a first language. Sound like a "
    "friendly person, not a form: short everyday forms such as I'm, it's and don't are fine. Warm, never clever, no slang. Write in "
    "the language the owner writes in.\n"
    'Answer with one JSON object and nothing else: {"ask": null or "the question", "reply": null or "the sentence", "belongs_to": "need", '
    '"cost": 2, "want": "...", "changes": "..."}.')
LEARNED_SYSTEM = (
    "You read what the owner of one small business said in a short conversation and write down what was learned, for later use.\n\n"
    + PURPOSE + "\n\n"
    "You get the business's profile and the owner's answers, numbered. Write only what the owner said. Never guess, never add. "
    "Every item names the numbers of the answers it came from, so it can be checked against their words.\n"
    "Answer with one JSON object and nothing else, with these keys, each a list (empty when nothing was said):\n"
    'haves: things, rooms, vehicles, skills or staff time they could share: {"what", "when_free", "from": [numbers]}\n'
    'wants: what they need or would use: {"what", "how_much", "when", "from": [numbers]}\n'
    'pays_outsiders_for: {"what", "how_much", "from": [numbers]}\n'
    'chores: what eats their time: {"what", "how_often", "from": [numbers]}\n'
    'customers: {"who", "from": [numbers]}\n'
    'tried: what they have already tried: {"what", "result", "from": [numbers]}\n'
    'own_idea: {"what", "from": [numbers]}\n'
    'open_questions: what would be most useful to ask this business next time, as plain questions: ["..."]\n'
    "Use null for a part they did not say. Keep their words where you can, in their language.")
STAGES = {"open1": "need", "open2": "share", "idea": "idea"}
MAX_IN_A_ROW = {"need": 3, "share": 3, "idea": 1}      # follow-ups on one fixed question
BUDGET = 10      # points of follow-ups in one conversation, on top of the three fixed questions. A follow-up costs 1 (yes or no, a
                 # choice), 2 (a fact known at once), 3 (must think or estimate) or 4 (must look up). The model proposes the cost; this
                 # code counts it and refuses a question the budget cannot pay for. The owner never sees points.
MOVE_ON = {"skip", "that's all", "thats all", "that is all", "nothing", "nothing else", "no", "next", "done", "enough", "bas", "bas itna hi", "no more",
           "i told you", "already told you", "i already said", "pass", "नहीं", "बस", "नको"}
VOICE_LINE = "You can send a voice note. It's faster."


def _voice() -> str:
    """The line that invites a voice note, only where one can really be taken (a transcription service is set)."""
    from . import stt
    return "\n\n" + VOICE_LINE if (stt.configured() or stt.transcriber is not stt._http) else ""


# What an owner is told at the start about what it says here and the other businesses. Finding a swap means asking a second
# business a question it can answer ("do you have someone who can pack at 5 in the morning?"), so what a business needs or can
# share may be passed on, without its name (among fifteen a business may still be guessed; the line does not say so). What an owner
# asks to keep private is marked on the answer itself (`private`, or `private_all` for the whole conversation), is left out of
# what is kept for finding swaps, and marks every item of `learned` that came from it. Anything built later that passes one
# business's words to another must leave out what is marked, and must never give the name.
# Owners are NOT told they can have something kept private, and the reply to such a request promises nothing: a model reads
# these answers, and what a model will keep back cannot be promised. The mark is still made and still respected in code.
PROMISE = "I may tell other businesses what you need or can share, without your name."
KEPT = "Okay, I've noted that."
# Said when the model cannot be asked: a plain request to keep something private, in the words owners would use.
_PRIVATE = re.compile(r"\b(keep (this|that|it|everything|all)?\s*(just |only )?(private|secret|confidential|between us)|(do not|don'?t|dont|never) (share|tell|pass)"
                      r"|not for (others|other businesses)|kisi ko mat (batana|bolna)|private rakh)", re.I)


def _wants_private(text: str, f: dict) -> str | None:
    """Does the owner ask for something to be kept private, and what: "this" message, what it said "earlier", or "all".
    The model's reading when it gave one; otherwise the plain words above (a short message with nothing else in it is about
    what came before)."""
    if f:
        return f.get("private")
    if not _PRIVATE.search(text):
        return None
    return "all" if re.search(r"\b(everything|all|anything)\b", text, re.I) else "earlier" if len(text.split()) <= 8 else "this"


# What the model may use to answer an owner's question about how this works, and nothing else. Each line is taken from
# something already public or already agreed, named beside it. A thing not decided is said to be not decided. A question
# these do not cover gets "I don't know that one. Reply FLAG and a person will answer."
FACTS = [
    # is it a loan, do I get money
    ("This is a grant. It is not a loan. Nobody has to pay it back.",
     "the person who runs the fund, in writing, 1 Jan 2027: 'this is a pure grant. It's not a loan.'"),
    ("You do not have to pay anything to take part.",
     "the person who runs the fund, in writing, 1 Jan 2027: 'taking part is free.'"),
    ("The fund doesn't give money to a business. It buys things that several businesses share, and it pays the seller directly.",
     "front page: 'A ₹5 lakh common fund for what Goan businesses buy and run together ... the businesses vote; the fund pays the vendor.'"),
    ("This isn't a bank or a government scheme.",
     "privacy page: 'This is a private, independent pilot, not a bank or a government scheme.'"),
    # who decides
    ("The businesses decide by vote. Each business has one vote.",
     "front page: 'the businesses vote'; privacy page: 'to count one vote per business'"),
    # how the vote will work (said to everyone in the group by the person who runs the fund, 1 Jan 2027)
    # worded so nobody reads it as money owed to a business: it is voting weight, and no business is paid
    ("In the vote, each business has an equal say. Its yes votes steer about ₹33,000 of the fund.",
     "the person who runs the fund, 1 Jan 2027: 'they all have 33,000 rupees essentially each'"),
    ("That ₹33,000 is not money for the business, and no business is owed it. The fund buys what wins and pays the seller.",
     "the person who runs the fund, 1 Jan 2027: no impression of a claim on ₹33,000; front page: 'the fund pays the vendor'"),
    ("In the vote, you say yes to every idea your business would use.",
     "the person who runs the fund, 1 Jan 2027, the message to the group on how the vote works"),
    ("An idea is paid for when enough businesses say yes to cover its cost between them. Your say only counts toward ideas you said yes to.",
     "the person who runs the fund, 1 Jan 2027, the message to the group on how the vote works"),
    ("In the vote, half the ideas come from businesses and half were written by AI. We say which is which after the vote.",
     "the person who runs the fund, 1 Jan 2027: 'half the ideas will be AI written'"),
    ("The AI writes ideas from what businesses need. It never decides anything.",
     "front page: 'An AI drafts proposals from the needs ... It never decides anything.'"),
    ("This chat isn't the vote. The vote comes later.",
     "status document: 'Nothing in the conversation is a vote.'; the video: 'The vote comes after.'"),
    ("The date of the vote isn't decided yet.",
     "status document: 'The vote follows, with no date promised yet.'"),
    ("The answers help decide which ideas go to the vote.",
     "status document: 'Answers are turned into candidate ideas'"),
    ("Every payment is shown on a public board.",
     "status document: 'every payment is shown on a public board'; front page: 'On the public record'"),
    # who sees my answers
    ("The people who run the Commons read your answers, and software does too. We study them to learn how a shared fund works.",
     "privacy page, Research: 'conversations with our assistants, including AI ones, may be read, analysed and summarised, by people and by software'"),
    ("I may tell other businesses what you need or can share, without your name.", "rehearse.PROMISE, said at the start of this conversation"),
    ("If we publish what we learn, we remove the names of people and businesses.",
     "privacy page, Research: 'In any research publication we remove names of people and businesses.'"),
    ("We don't sell what you tell us. We don't use it for advertising.",
     "privacy page: 'We do not sell it or use it for advertising.'"),
    ("The public board never shows a person's name, a phone number or an address.",
     "privacy page: 'They never show a person's name, a phone number, a street address, or a payment id.'"),
    ("We keep the text of a voice note. We don't keep the recording.",
     "privacy page, Voice notes: 'we keep the text, not the recording'"),
    # who runs this, is this a person
    ("The Cybernetic Society runs the Goa Business Commons. It is a private, independent pilot.",
     "privacy page: 'Run by The Cybernetic Society. This is a private, independent pilot'"),
    ("I'm an AI assistant for the Commons. I'm not a person.", "the conversation's own first line"),
    ("To reach a person, reply FLAG and a few words.",
     "status document: 'FLAG and a few words sends a message straight to the person who checks the Commons.'"),
    # how to answer, how to stop
    ("The owner can type or send a voice note, in any language.",
     "status document: 'by typing or by voice note in any language'"),
    ("To stop this chat, reply CANCEL. Your answers so far are kept. To go on later, reply TALK.",
     "status document: 'CANCEL stops. Sending TALK later picks up where the owner left off.'"),
    ("To get no more messages from us, reply STOP.",
     "the approved WhatsApp template: 'Reply STOP if you no longer want these messages.'"),
    ("You can leave at any time. Tell us with FLAG, and we delete what we hold about you and your business.",
     "privacy page: 'You can leave at any time ... we will delete what we hold about you and your business'"),
]


def _facts(b: dict) -> list[str]:
    return [f"The fund is {_rupees(b.get('pot') or 0)}. {b.get('businesses') or 'The'} businesses decide together how it is spent."] + [f for f, _ in FACTS]


def _line(x, n: int = 300) -> str:
    x = " ".join(str(x or "").split())
    return "" if x.lower() in ("", "null", "none") or "http" in x.lower() or "www." in x.lower() else x[:n]


def _learned(con, who: str, d: dict) -> dict | None:
    """What the owner's answers say, as lists a later round can match and ask from: haves, wants, what it pays for, chores,
    customers, what it tried, its own idea, and what is still worth asking. Each item points at the answers it came from.
    None when the model cannot be asked; the answers themselves are kept whole, so this can be made again later."""
    answers = [a for a in d.get("answers", []) if a.get("said")]
    if not answers:
        return None
    try:
        out = interview._ask(con, "rehearse_learned", who, interview._turn_model(), LEARNED_SYSTEM, [{"role": "user", "content": json.dumps(
            {"business": d["profile"], "answers": [{"n": n, "about": a["q"], "asked": a["asked"], "owner": a["said"]} for n, a in enumerate(answers, 1)]},
            ensure_ascii=False)}], 1200)
    except interview.Unavailable:
        return None
    keys = ("haves", "wants", "pays_outsiders_for", "chores", "customers", "tried", "own_idea", "open_questions")
    got = {k: (out.get(k) if isinstance(out.get(k), list) else []) for k in keys}
    hidden = {n for n, a in enumerate(answers, 1) if a.get("private")}
    for k in keys[:-1]:      # an item that came from an answer the owner asked to keep private carries the mark with it
        for item in got[k]:
            if isinstance(item, dict) and (d.get("private_all") or hidden & {x for x in (item.get("from") or []) if isinstance(x, int)}):
                item["private"] = True
    return got | {"by": _by()}


def _by() -> dict | None:
    """Which model wrote the answer just received, and whether it was a fallback for the one asked for. None when the provider did not say."""
    m, fb = interview.last_served or (None, None)
    return {"model": m, "fallback": fb} if m else None


def _follow(con, who: str, d: dict, b: dict, stage: str, asked: str, text: str) -> dict:
    """Ask the model what, if anything, to say after this answer. {} when it cannot be asked: the conversation goes on without."""
    try:
        out = interview._ask(con, "rehearse_follow", who, interview._turn_model(), FOLLOW_SYSTEM, [{"role": "user", "content": json.dumps(
            {"stage": stage, "question_just_asked": asked, "owner_latest_message": text,
             "follow_ups_left_at_this_stage": max(0, MAX_IN_A_ROW[stage] - d.get("fu_n", 0)), "points_left": max(0, BUDGET - d.get("fu_pts", 0)),
             "business": d["profile"], "said_so_far": [{"about": a["q"], "asked": a["asked"], "owner": a["said"]} for a in d.get("answers", [])],
             "facts": _facts(b)}, ensure_ascii=False)}], 400)
    except interview.Unavailable:
        return {}
    try:
        cost = min(4, max(1, int(out.get("cost") or 2)))
    except (TypeError, ValueError):
        cost = 2
    return {"ask": _line(out.get("ask")), "reply": _line(out.get("reply")), "belongs_to": str(out.get("belongs_to") or "").strip().lower(),
            "cost": cost, "want": _line(out.get("want"), 200), "changes": _line(out.get("changes"), 200), "by": _by(),
            "private": out.get("private") if out.get("private") in ("this", "earlier", "all") else None}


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


_NOT_A_DESCRIPTION = re.compile(r"^(suggested from |nobody owns it yet|- )", re.I)


def describe_for_owner(text: str) -> str:
    """The one sentence of an idea's stored text that says what the thing is, for an owner being asked about it; '' when
    there is none. A draft written from needs carries lines that are not a description and must not be shown in its
    place: "Suggested from what <business> said it needs…" (names another business, and gives away that AI wrote it),
    "Nobody owns it yet: lead it…" (an instruction for another page), and "- <business>: <its need>" (another business's
    own words under its name). The stored text is not changed; this is only what the conversation shows."""
    for sent in re.split(r"(?<=[.!?])\s+|\n", (text or "").strip()):
        sent = sent.strip()
        if sent and not _NOT_A_DESCRIPTION.match(sent):
            return sent[:260]
    return ""


def _probe_text(d: dict, b: dict) -> str:
    pr = d["probes"][d["i"]]
    first = describe_for_owner(pr["text"])
    # How many businesses have said yes so far is NOT shown with the question: an owner told "4 businesses have said yes" is
    # swayed by it, and the answer is meant to be about its own business. The count is still kept (`backers_then`), and the
    # record says for each idea whether this owner was shown it before answering (`saw_count`: false from here on).
    pr["saw_count"] = False
    return (f"Idea {d['i'] + 1} of {len(d['probes'])}\n\n*{pr['title']}*\n" + (first + "\n" if first else "") + f"\nCost: {_rupees(pr['cost'])}.\n\n"
            "Would your business use this? Reply YES or NO. If you can, tell me why.")


def _ideas_intro(probes: list[dict]) -> str:
    """The line before the ideas. It says where they came from and stays true whatever the mix: some ideas on the list were
    put forward by a business, and some were written by AI from what businesses said they need. It does not say which is
    which: that is kept in the data (`proposals.source`) and out of what an owner reads."""
    n = len(probes)
    head = f"Thank you. Now here {'are' if n != 1 else 'is'} {n} idea{'s' if n != 1 else ''} for the fund."
    ai = [p.get("source") in ("twin", "agent") for p in probes]
    if any(p.get("source") is None for p in probes):
        return head                                            # a list made before the source was carried: say nothing untrue
    if all(ai):
        return head + (" They were written by AI from what businesses said they need." if n != 1 else " It was written by AI from what businesses said they need.")
    if not any(ai):
        return head + (" They came from businesses." if n != 1 else " It came from a business.")
    return head + " Some came from businesses. Some were written by AI from what businesses said they need."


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


def _answer(text: str) -> str:
    """yes, no or unclear, from how the reply begins. Whatever else was said is kept as the reason, in their words."""
    low = text.lower().strip(" .!")
    if low in interview.YES or re.match(r"(yes|yeah|yep|ya|sure|haan|han|ha|hoi|ho)\b", low):
        return "yes"
    if re.match(r"(no|nope|nahi|nahin|na|nako|not now)\b", low):
        return "no"
    return "unclear"


def _recap(d: dict, b: dict) -> str:
    lines = [f"Here's what I wrote down for {d['profile'].get('name') or 'your business'}.", _profile_text(d["profile"])]
    if d.get("answers"):
        # every point the owner made, under the question it was about, whether it came as an answer, after a follow-up, or late
        for key, head in (("need", "About what you need, you said:"), ("share", "About what you could share, you said:"), ("idea", "Your idea:")):
            pts = [f"- {_clip(a['said'], 400)}" for a in d["answers"] if a["q"] == key and a["said"] and a["said"].lower().strip(" .!") not in MOVE_ON]
            if pts:
                lines.append(head + "\n" + "\n".join(pts))
    else:                                                 # a conversation begun before answers were kept one by one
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
    lines.append("This isn't the vote. It helps decide what everyone will vote on.\n\nDid I get that right? Reply YES, or tell me what to change.")
    return "\n\n".join(lines)


def _step(con, who: str, d: dict, text: str) -> tuple[dict | None, str]:
    """Take what was said and return (the state to keep, or None when the rehearsal is over; what to say). Raises
    interview.Unavailable when the model was needed and could not be asked; the state is unchanged, so saying it again
    carries on."""
    text = " ".join(text.split())[:SAID_MAX]
    b = board(con, d["pool"], d["pos"], d.get("node"))
    step = d["step"]
    if step in ("describe", "confirm"):
        if step == "confirm" and text.lower().strip(" .!") in interview.YES | {"ok", "okay"}:
            d["step"], d["q1"] = "open1", need_question(d["profile"])
            return d, "Question 1 of 3\n\n" + d["q1"] + _voice()
        said = (d.get("described", "") + "\n" + text).strip()
        out = interview._ask(con, "rehearse_profile", who, interview._turn_model(), PROFILE_SYSTEM, [{"role": "user", "content": said}], 500)
        d["described"], d["step"] = said, "confirm"
        d["profile"] = {k: (" ".join(str(out.get(k)).split())[:300] if out.get(k) not in (None, "", "null") else None) for k, _ in FIELDS}
        return d, "Here's what I wrote down:\n\n" + _profile_text(d["profile"]) + "\n\nDid I get that right? Reply OK, or tell me what to change."
    lead = ""
    if step in STAGES:
        # one answer to a fixed question, or to a follow-up on it: keep it whole, then see whether anything is still missing
        stage, was_follow_up = STAGES[step], bool(d.get("fu_q"))
        main_q = {"open1": d.get("q1") or OPEN_1, "open2": d.get("q2") or "", "idea": IDEA_ASK}[step]
        asked = d.get("fu_q") or main_q
        if "answers" not in d:       # a conversation begun before answers were kept one by one: carry over what it already holds
            d["answers"] = [{"q": ("need", "share")[k] if k < 2 else "share", "kind": "main", "asked": (d.get("q1") or OPEN_1, d.get("q2") or "")[min(k, 1)], "said": x}
                            for k, x in enumerate(d.get("open") or [])]
        answers = d["answers"]
        moving_on = text.lower().strip(" .!") in MOVE_ON
        f = {} if moving_on and not text.rstrip().endswith("?") else _follow(con, who, d, b, stage, asked, text)
        private = _wants_private(text, f)
        if private == "all":
            d["private_all"] = True
            for a in answers:
                a["private"] = True
        elif private == "earlier" and answers:
            # only a request about what was said before: mark that, do not take this message as an answer, ask again what was open
            answers[-1]["private"] = True
            return d, KEPT + "\n\n" + asked
        order = ["need", "share", "idea"]
        late = (not was_follow_up and f.get("belongs_to") in order and order.index(f["belongs_to"]) < order.index(stage)
                and not d.get("late_" + step))
        if late:
            # the rest of an earlier answer, sent as its own message after the next question had gone out: file it where it
            # belongs and ask the question again, once
            d["late_" + step] = 1
            answers.append({"q": f["belongs_to"], "kind": "late", "asked": main_q, "said": text})
            return d, "Thanks, I've added that.\n\n" + (f["reply"] + "\n\n" if f.get("reply") else "") + main_q
        if step == "idea" and not was_follow_up and moving_on and not d.get("idea_again"):
            d["idea_again"] = 1
            answers.append({"q": "idea", "kind": "main", "asked": asked, "said": text, "skipped": True})
            return d, IDEA_AGAIN
        if d.get("idea_again") == 1 and step == "idea" and not was_follow_up:
            asked, d["idea_again"] = IDEA_AGAIN, 2
        ans = {"q": stage, "kind": "follow_up" if was_follow_up else "main", "asked": asked, "said": text}
        if was_follow_up:      # what the question cost, why it was asked, and how the owner took it: to fit the costs to real owners later
            meta = d.get("fu_meta") or {}
            ans.update({"cost": meta.get("cost"), "want": meta.get("want"), "changes": meta.get("changes"), "asked_by": meta.get("by"), "reply_seconds": max(0, now() - int(meta.get("at") or now())),
                        "reply_words": len(text.split()), "skipped": bool(moving_on)})
        if private in ("this", "all") or d.get("private_all"):
            ans["private"] = True
        answers.append(ans)
        if not was_follow_up:
            if step == "idea":
                d["idea"] = None if moving_on else text
            else:
                d["open"].append(text)
        lead = (KEPT + "\n\n" if private in ("this", "all") else "") + (f["reply"] + "\n\n" if f.get("reply") else "")
        if f.get("ask") and not moving_on and d.get("fu_n", 0) < MAX_IN_A_ROW[stage] and d.get("fu_pts", 0) + f["cost"] <= BUDGET:
            d["fu_q"], d["fu_n"], d["fu_pts"] = f["ask"], d.get("fu_n", 0) + 1, d.get("fu_pts", 0) + f["cost"]
            d["fu_meta"] = {"cost": f["cost"], "want": f.get("want"), "changes": f.get("changes"), "at": now(), "by": f.get("by")}
            return d, lead + f["ask"]
        d["fu_q"], d["fu_n"], d["fu_meta"] = None, 0, None
    if step == "open1":
        d["step"], d["q2"], d["q2_kind"] = "open2", share_question(d["profile"]), "share"
        return d, lead + "Question 2 of 3\n\n" + d["q2"] + _voice()
    if step == "open2":
        d["step"], d["idea_when"] = "idea", "before_ideas"
        return d, lead + "Question 3 of 3\n\n" + (FIRST_ASK if d["pos"] == "first" else IDEA_ASK) + _voice()
    if step == "idea":
        d["learned"] = _learned(con, who, d)            # the questions are over: what was learned, written down once, before any idea is shown
        if not SHOW_IDEAS or d["pos"] == "first" or d.get("idea_when") == "after_ideas":
            d["step"] = "recap"
            return d, lead + _recap(d, b)
        d["probes"], d["i"] = _choose(con, who, d, b), 0
        if not d["probes"]:
            d["step"] = "recap"
            return d, lead + _recap(d, b)
        d["step"] = "probe"
        return d, lead + _ideas_intro(d["probes"]) + "\n\n" + _probe_text(d, b)
    if step == "probe":
        pr = d["probes"][d["i"]]
        kind = _answer(text)
        if kind == "unclear" and not pr.get("asked_twice"):
            pr["asked_twice"], pr["first"] = 1, text
            return d, "Is that a yes or a no for now? It is fine to say \"not sure\". What would help you decide?"
        pr["answer"], pr["note"] = kind, (pr.get("first", "") + " / " + text if pr.get("first") else text)
        d["i"] += 1
        if d["i"] < len(d["probes"]):
            return d, _probe_text(d, b)
        if not d.get("idea_when"):       # was already being shown ideas when the question came in for everyone: asked now, and marked so
            d["step"], d["idea_when"] = "idea", "after_ideas"
            return d, "One more question.\n\n" + IDEA_ASK
        d["step"] = "recap"
        return d, _recap(d, b)
    if step == "recap":
        ok = text.lower().strip(" .!") in interview.YES
        if text.lower().strip(" .!") in {"no", "n", "nahi", "nahin", "na", "nako", "nope", "wrong", "नहीं", "नाही", "नको"}:
            return d, "Sorry about that. What should I change? Tell me in your own words."      # a bare no is not a correction: ask for one
        if not ok:
            d.setdefault("changes", []).append(text)
        if d.get("iv"):
            return None, ("" if ok else "Thanks. I've added that in your words.\n\n") + DONE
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
    d["last"] = ("First, here's what you told us when you signed up:\n\n" + _profile_text(prof)
                 + "\n\nDid I get that right? Reply OK, or tell me what to change.")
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
               + intro + "\n\nFirst, here's what you told us when you signed up:\n\n" + _profile_text(prof)
               + "\n\nDid I get that right? Reply OK, or tell me what to change.")


def record(d: dict) -> dict:
    """What a finished conversation leaves behind: the profile as corrected, what was said unprompted, and a yes or no with
    the owner's reason for each proposal asked about. No five trade-offs: those stay as the sliders the owner set."""
    return {"kind": "three_moves", "profile": d["profile"], "open": d["open"], "follow_up": d.get("q2"),
            # what the two questions were (q1 is absent for a conversation begun with the earlier first question, OPEN_1), and the
            # answer about sharing by itself, for finding swaps; None when the second question was the earlier AI follow-up
            "questions": [d.get("q1") or OPEN_1, d.get("q2")], "share_answer": (" / ".join(a["said"] for a in d["answers"] if a["q"] == "share" and not a.get("private") and a["said"].lower().strip(" .!") not in MOVE_ON) or None) if d.get("answers")
                            else (d["open"][1] if d.get("q2_kind") == "share" and len(d["open"]) > 1 else None),
            # every answer in order: which fixed question it was about, whether it answered that question (main), a follow-up
            # written by the AI (follow_up), or came late as its own message (late), the exact question, and the owner's words
            "answers": d.get("answers", []),
            # what those answers say, as lists to match and to ask from next time (None when the model could not be asked)
            "learned": d.get("learned"), "private_all": bool(d.get("private_all")), "follow_up_points": d.get("fu_pts", 0), "ideas_shown": bool(d.get("probes")), "idea": d.get("idea"), "idea_when": d.get("idea_when"), "changes": d.get("changes", []),
            "probes": [{"proposal": p["id"], "title": p["title"], "answer": p["answer"], "said": p.get("note"), "share_rupees": p["ask"],
                        "backers_then": p["backers"], "saw_count": p.get("saw_count", True), "source": p.get("source"),
                        "chosen_because": (d.get("why") or {}).get(p["id"])} for p in d["probes"]]}


def reply(con, who: str, d: dict, text: str, via: str = "text") -> tuple[dict | None, str]:
    """One step. In a rehearsal nothing is kept. For a real business both sides of every turn are kept in full, the state
    after each step (so TALK picks up where it stopped), and at the end the record. Raises interview.Unavailable with
    nothing changed when the model could not be asked."""
    iv = d.get("iv")
    nd, say = _step(con, who, d, text)
    if not iv:
        return nd, say
    interview._add(con, iv, "owner", " ".join(text.split())[:SAID_MAX], via)
    if nd is None:
        rec = record(d)
        interview._set(con, iv, status="confirmed", confirmed=json.dumps(rec, ensure_ascii=False), reading=None)
        if rec.get("share_answer") and d.get("node"):
            try:      # the same place the "what could you share" answers already go (twin_answers; kind share, so an earlier swap answer is not replaced)
                core.record_twin_answer(con, who, d["node"], "share", d["node"], rec["share_answer"])
            except Exception:
                pass
        had, total = interview.progress(con, d["pool"])
        goal = int(os.environ.get("PB_TALK_GOAL", "0") or 0)
        say += f"\n\n{had} of {total} businesses have had their conversation." + (f" The vote opens at {goal}." if goal and had < goal else "")
    else:
        nd["last"] = say
        interview._set(con, iv, reading=json.dumps(nd, ensure_ascii=False))
    interview._add(con, iv, "ai", say)
    return nd, say
