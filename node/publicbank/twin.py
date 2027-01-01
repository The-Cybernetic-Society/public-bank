"""
The twin: turns what businesses said they need into draft proposals for the pool's round.

Needs are one-line texts recorded per node (`needs` table, asked once on WhatsApp after the charter). The twin
groups similar ones across different nodes and writes one draft per group: a title, a text that quotes every
need and names the business behind it, and an ideal amount. A draft is never on a ballot by itself: a member
must lead it and, in a pool with `cosign_min`, enough nodes must co-sign. The twin proposes; people dispose.

Grouping is a plain word-overlap clustering by default, so it runs anywhere. With ANTHROPIC_API_KEY set, the
model does the grouping and estimates amounts; if it declines or fails, the plain path runs. Nothing about
a person is sent: only the need texts and the business names.

    python -m publicbank.twin --pool goa-biz-2026 [--min-nodes 2] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import time
from collections import Counter

from . import aicost, core, db

log = logging.getLogger("publicbank.twin")
DEFAULT_IDEAL_RUPEES = int(os.environ.get("PB_TWIN_IDEAL_RUPEES", "10000"))   # per business in the group, before the model refines it
MODEL = "claude-opus-5-5"
BATCH = int(os.environ.get("PB_TWIN_BATCH", "60"))   # needs per model call; above this the twin drafts in batches
MAX_SHARE = float(os.environ.get("PB_TWIN_MAX_SHARE", "0.5"))   # no single draft may ask for more than this share of the pot
STOP = set("""a an the and or of for to in on at with by from is are be was were we our us i my me it its this that these those
need needs needed want wants wanted some more one two three new up down out over get got have has had also just
like would could should can will do does not no yes very really too so but if then than there here when where
what which who how all any each every many much lot lots per day week month year time""".split())


def words(text: str) -> set[str]:
    """Content words as crude stems (five-letter prefixes), so 'deliver', 'delivery' and 'deliveries' agree."""
    return {w[:5] for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in STOP}


def cluster_plain(needs: list[dict]) -> list[list[dict]]:
    """Greedy grouping. A need joins the first group it shares two stems with, or a third of its own stems. Then a
    need left alone joins a group whose theme (stems shared by two or more of its members) it touches."""
    groups: list[tuple[set[str], list[dict]]] = []
    for n in needs:
        w = words(n["text"])
        for gw, members in groups:
            shared = len(w & gw)
            if shared >= 2 or (w and shared / len(w) >= 0.34):
                gw |= w; members.append(n); break
        else:
            groups.append((set(w), [n]))

    def theme(members: list[dict]) -> set[str]:
        c = Counter(w for m in members for w in words(m["text"]))
        return {w for w, k in c.items() if k >= 2}

    merged = True
    while merged:
        merged = False
        for i, (gw, members) in enumerate(groups):
            if len(members) != 1:
                continue
            for jdx, (hw, others) in enumerate(groups):
                if jdx != i and len(others) >= 2 and words(members[0]["text"]) & theme(others):
                    hw |= gw; others.append(members[0]); groups.pop(i); merged = True; break
            if merged:
                break
    return [m for _, m in groups]


def title_plain(group: list[dict]) -> str:
    """The two stems most members share, each shown as its commonest full word: 'Shared: delivery, customers'."""
    full = Counter(w for n in group for w in re.findall(r"[a-z0-9]+", n["text"].lower()) if len(w) > 2 and w not in STOP)
    by_stem = Counter(w[:5] for n in group for w in set(re.findall(r"[a-z0-9]+", n["text"].lower())) if len(w) > 2 and w not in STOP)
    out = []
    for stem, _ in by_stem.most_common(2):
        word = max((w for w in full if w[:5] == stem), key=lambda w: full[w])
        out.append(word)
    return ("Shared: " + ", ".join(out))[:120] if out else "Shared need"


def describe(group: list[dict]) -> str:
    biz = sorted({n["node_name"] for n in group})
    if len(biz) == 1:
        lines = [f"Suggested from what {biz[0]} said it needs, as something businesses could share. Nobody owns it yet: lead it if you'll organise it, back it if your business wants it too."]
    else:
        lines = [f"Suggested from {len(group)} needs across {len(biz)} businesses. Nobody owns it yet: lead it if you'll organise it, co-sign it if your business wants it."]
    lines += [f"- {n['node_name']}: {n['text']}" for n in group]
    return "\n".join(lines)[:2000]


SOURCE_LINE = re.compile(r"Suggested from what (.+?) said it needs")


def scrub_stale_sources(con) -> int:
    """A twin draft's text names the business whose need it was written from. When that business is no longer in the pool
    (a test registration since removed), the name is a leftover: it becomes "a business". Run at start-up; returns how
    many drafts were mended. Drafts naming a business still in the pool are left alone."""
    mended = 0
    for p in db.rows(con.execute("SELECT p.id, p.text, r.node_id AS pool FROM proposals p JOIN rounds r ON r.id=p.round_id WHERE p.source='twin'").fetchall()):
        if "Suggested from what " not in (p["text"] or ""):
            continue
        names = {k["name"] for k in core.children(con, p["pool"])}
        new = SOURCE_LINE.sub(lambda m: m.group(0) if m.group(1) in names else "Suggested from what a business said it needs", p["text"])
        if new != p["text"]:
            with db.tx(con):
                con.execute("UPDATE proposals SET text=? WHERE id=?", (new, p["id"]))
            mended += 1
    return mended


def _lean(con, node_id: str) -> str:
    """The business's trade-off positions as words for the model: 'earn more (strongly), the long run, things'."""
    vec = business_vector(con, node_id)
    out = []
    for k, left, right, _ in core.VALUE_DIMENSIONS:
        v = vec.get(k, 5)
        if v == 5: continue
        side = left if v < 5 else right
        out.append(side.lower() + (" (strongly)" if v <= 1 or v >= 9 else ""))
    return ", ".join(out) or "no strong lean"


def _cost(con, purpose: str, ref: str | None, system: str, r, t0: float) -> None:
    """One model call into the cost log (aicost.py). The prompt is kept short here: these calls carry no study record."""
    try:
        u = getattr(r, "usage", None)
        text = "".join(b.text for b in r.content if b.type == "text")
        aicost.record(con, purpose, ref, MODEL, {"system": system[:400]}, text[:2000], int((time.time() - t0) * 1000), r.stop_reason != "refusal",
                      (u.input_tokens, u.output_tokens) if u else None, aicost.served(r))
    except Exception:
        log.exception("twin: could not log the call")


def cluster_llm(con, needs: list[dict], drafts: list[dict], min_nodes: int, rnd: dict | None = None) -> dict | None:
    """Ask the model to attach needs to existing drafts or write new ones, with titles and rupee estimates.
    Returns {"attach": [(draft_id, need_id)], "groups": [...]} or None when no key, a refusal, or any failure."""
    if not os.environ.get("ANTHROPIC_API_KEY") or aicost.over(con):
        return None
    try:
        import anthropic
        client = anthropic.Anthropic()
        t0 = time.time()
        items = [{"id": n["id"], "business": n["node_name"], "need": n["text"], "leans_towards": _lean(con, n["node_id"])} for n in needs]
        existing = [{"draft_id": d["id"], "title": d["title"], "text": d["text"][:300]} for d in drafts]
        pot = int(rnd["budget_paise"] // 100) if rnd else 0
        n_biz = len(core.children(con, rnd["node_id"])) if rnd else len({n["node_id"] for n in needs})
        money = (f" The whole fund is ₹{pot:,} for about {max(n_biz, 1)} businesses, so one proposal should rarely ask for more than a "
                 f"tenth of it and never more than ₹{int(pot * MAX_SHARE):,}. Give ideal_rupees only; minimums are not used. Price what one shared item actually costs in Goa: a second-hand "
                 "delivery scooter ₹40,000–60,000, a billing software licence ₹5,000–15,000 a year, a commercial fridge ₹30,000–80,000, "
                 "a trainer for two days ₹10,000–25,000, bins and signage for a lane ₹10,000–30,000.") if pot else ""
        system = ("You turn the stated needs of small businesses in Goa, India into draft proposals for a shared fund: things "
                  "businesses could buy or run together, such as a delivery scooter shared along a lane, one software licence for "
                  "several shops, a shared cold store, a paid trainer. A need that stands alone still becomes a draft, written as the "
                  "shared version of it (one shop's scooter becomes a scooter shared by the shops on its lane). Group needs that one "
                  "shared purchase or service would meet. When an existing draft already covers a need, attach the need to it instead "
                  "of writing a new one. Each business says what it leans towards on five trade-offs (earn more or spend less; this "
                  "season or the long run; my business or the whole lane; things or people; proven or new): let that shape the draft, "
                  "for example a cheaper, proven option for a business leaning spend less and proven. Prices in rupees, realistic for "
                  "Goa in 2026." + money + " Answer with JSON only: an object with keys attach (list of {draft_id, need_id}) and groups (list of "
                  "{title (short, plain), text (one or two sentences on what is bought and how it is shared), ideal_rupees (integer), "
                  "min_rupees (integer, the least that still makes sense, 0 if any amount helps), need_ids (list)}).")
        r = client.beta.messages.create(
            model=MODEL, max_tokens=16000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": "medium"}, system=system,
            messages=[{"role": "user", "content": json.dumps({"needs": items, "existing_drafts": existing}, ensure_ascii=False)}])
        _cost(con, "draft", rnd["node_id"] if rnd else None, system, r, t0)
        if r.stop_reason == "refusal":
            log.warning("twin: model declined (%s), falling back to plain clustering", getattr(getattr(r, "stop_details", None), "category", None)); return None
        text = "".join(b.text for b in r.content if b.type == "text")
        m = re.search(r"\{.*\}", text, re.S)
        out = json.loads(m.group(0) if m else text)
        known = {n["id"] for n in needs}
        known_drafts = {d["id"] for d in drafts}
        attach = [(a.get("draft_id"), a.get("need_id")) for a in out.get("attach", []) if a.get("draft_id") in known_drafts and a.get("need_id") in known]
        taken = {nid for _, nid in attach}
        groups = []
        for g in out.get("groups", []):
            ids = [i for i in g.get("need_ids", []) if i in known and i not in taken]
            if not ids: continue
            groups.append({"title": str(g.get("title", ""))[:120], "text": str(g.get("text", ""))[:1500],
                           "ideal": max(1, int(g.get("ideal_rupees", 0) or 0)), "min": max(0, int(g.get("min_rupees", 0) or 0)), "need_ids": ids})
        return {"attach": attach, "groups": groups}
    except Exception as e:  # network, key, parse: the plain path is always there
        log.warning("twin: model path failed, falling back to plain clustering: %s: %s", type(e).__name__, str(e)[:200])
        return None


def existing_drafts(con, round_id: str) -> list[dict]:
    return db.rows(con.execute("SELECT * FROM proposals WHERE round_id=? AND source='twin' AND status IN ('draft','eligible') ORDER BY created_at", (round_id,)).fetchall())


def draft_from_needs(con, pool_id: str, min_nodes: int = 1, dry_run: bool = False) -> list[dict]:
    """Turn the pool's open needs into draft proposals in its round. A need that reads like an existing twin draft
    is attached to it; the rest are grouped and written, one draft per group. One need is enough for a draft, so
    the first business to register sees something on the table; `min_nodes=2` restores the old behaviour."""
    rnd = core.current_round(con, pool_id)
    if not rnd or rnd["status"] != "proposals":
        raise core.PBError("proposals_closed")
    needs = core.needs_of(con, pool_id, include_children=True, status="open")
    if not needs:
        return []
    by_id = {n["id"]: n for n in needs}
    drafts: list[dict] = []
    if len(needs) > BATCH and not dry_run:
        # a thousand needs do not fit one prompt: draft in batches, each seeing the drafts made so far so later
        # needs attach to them instead of duplicating
        for i in range(0, len(needs), BATCH):
            drafts += _draft_batch(con, rnd, needs[i:i + BATCH], min_nodes)
        return drafts
    return _draft_batch(con, rnd, needs, min_nodes, dry_run)


def _draft_batch(con, rnd: dict, needs: list[dict], min_nodes: int, dry_run: bool = False) -> list[dict]:
    by_id = {n["id"]: n for n in needs}
    current = existing_drafts(con, rnd["id"])
    drafts: list[dict] = []
    res = cluster_llm(con, needs, current, min_nodes, rnd)
    if res is None:
        # plain: a need joins a draft it shares two stems with (title + text); the rest cluster as before
        attach = []
        for n in needs:
            w = words(n["text"])
            for d in current:
                if len(w & words(d["title"] + " " + d["text"])) >= 2:
                    attach.append((d["id"], n["id"])); break
        taken = {nid for _, nid in attach}
        rest = [n for n in needs if n["id"] not in taken]
        groups = []
        for g in cluster_plain(rest):
            groups.append({"title": title_plain(g), "text": describe(g), "ideal": DEFAULT_IDEAL_RUPEES * len({n["node_id"] for n in g}),
                           "min": 0, "need_ids": [n["id"] for n in g]})
        res = {"attach": attach, "groups": groups}
    for did, nid in res["attach"]:
        if dry_run:
            drafts.append({"attach_to": did, "need_id": nid}); continue
        try:
            drafts.append(core.attach_need_to_draft(con, did, nid))
        except core.PBError:
            pass
    for g in res["groups"]:
        members = [by_id[i] for i in g["need_ids"] if i in by_id]
        if len({n["node_id"] for n in members}) < min_nodes:
            continue
        text = g["text"] if g["text"] and g["text"].startswith("Suggested") else (g["text"] + "\n\n" + describe(members)).strip()
        cap = max(1, int(rnd["budget_paise"] // 100 * MAX_SHARE))   # a hard ceiling whatever the model or the default said
        ideal = min(max(1, int(g["ideal"])), cap); mn = 0   # twin drafts carry no minimum: any amount helps, the lead decides later
        if dry_run:
            drafts.append({"title": g["title"], "text": text, "ideal_paise": ideal * 100, "min_paise": mn * 100, "needs": len(members)})
            continue
        drafts.append(core.add_twin_draft(con, rnd["id"], title=g["title"], text=text, ideal_paise=ideal * 100, min_paise=mn * 100,
                                          need_ids=[n["id"] for n in members]))
    return drafts


def schedule(pool_id: str) -> None:
    """Draft from the pool's open needs without holding up a request: a thread with its own connection. Harmless
    when there is nothing to group (fewer than two businesses with needs, or no round at proposals). Inline when
    PB_TWIN_INLINE is set (tests)."""
    import os
    import threading

    def run():
        try:
            con = db.connect()
            try:
                draft_from_needs(con, pool_id)
            finally:
                try: con.close()
                except Exception: pass
        except core.PBError:
            pass
        except Exception as e:  # never surface to a user; the next trigger tries again
            log.info("twin: background draft skipped: %s", type(e).__name__)

    if os.environ.get("PB_TWIN_INLINE"):
        run()
    else:
        threading.Thread(target=run, name="twin", daemon=True).start()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", required=True)
    ap.add_argument("--min-nodes", type=int, default=2)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    con = db.connect()
    for d in draft_from_needs(con, a.pool, a.min_nodes, a.dry_run):
        print(f"{d['title']:50s} ideal ₹{d['ideal_paise'] // 100:,}  {d.get('needs', '')}")



# ----------------------------------------------------------------------------
# what a draft is about, and which drafts a business should see first
# ----------------------------------------------------------------------------
TAG_WORDS = {   # per axis: (stems pulling to the left pole, stems pulling to the right pole); five-letter stems like words()
    "earn": (["custo", "order", "deliv", "sale", "sell", "marke", "promo", "reach", "onlin", "insta", "websi", "touri", "book", "incom", "reven", "footf"],
             ["billi", "invoi", "gst", "accou", "stock", "inven", "softw", "licen", "payme", "paper", "cost", "save", "cheap", "time", "admin", "elect", "solar", "rent"]),
    "horizon": (["seaso", "peak", "decem", "chris", "this", "now", "month", "week", "event", "festi", "diwal", "summe"],
                ["fridg", "cold", "store", "scoot", "van", "machi", "equip", "build", "roof", "solar", "year", "asset", "perma", "invest", "websi"]),
    "scope": (["my", "our", "shop", "own", "licen", "billi", "accou", "fridg", "sign", "stock"],
              ["lane", "beach", "road", "villa", "all", "every", "share", "commo", "clean", "waste", "plast", "green", "traff", "parki", "water", "commu", "touri", "goa", "mandr", "ashve", "morji", "aramb"]),
    "means": (["scoot", "fridg", "cold", "machi", "equip", "softw", "licen", "bins", "kit", "van", "oven", "print", "solar", "sign", "websi", "phone", "table", "chair", "tent"],
              ["train", "trainer", "cours", "teach", "staff", "hire", "worke", "cook", "chef", "guide", "assis", "skill", "learn", "coach", "consu", "perso", "someo", "rider"]),
    "risk": (["billi", "gst", "fridg", "scoot", "cold", "stock", "sign", "bins", "clean", "tally", "van", "oven", "print"],
             ["ai", "chatg", "app", "onlin", "insta", "digit", "new", "exper", "try", "pilot", "autom", "robot", "websi", "drone", "qr", "crypt"]),
}


def tags_for(text: str) -> dict[str, float]:
    """Where a text sits on each axis, -1 (left pole) .. +1 (right pole); 0 when it says nothing on that axis.
    Also returns `_conf`: which axes it spoke to, so the fit can ignore the silent ones."""
    w = words(text)
    low = text.lower()
    out, conf = {}, {}
    for axis, (left, right) in TAG_WORDS.items():
        def hits(stems):
            return sum(1 for st in stems if (len(st) >= 4 and any(x.startswith(st) or st.startswith(x) for x in w)) or (len(st) < 4 and re.search(r"\b" + re.escape(st) + r"\b", low)))
        l, r = hits(left), hits(right)
        out[axis] = round((r - l) / (r + l), 3) if (r + l) else 0.0
        conf[axis] = 1 if (r + l) else 0
    out["_conf"] = conf
    return out


def position(v: int | float) -> float:
    """A slider value 0..10 as -1..+1, 5 being the centre."""
    return (float(v) - 5) / 5


def business_vector(con, node_id: str) -> dict[str, int]:
    return core.values_now(con, node_id) or {k: 5 for k, *_ in core.VALUE_DIMENSIONS}


def rank_for(con, node_id: str, proposals: list[dict], limit: int = 10) -> list[dict]:
    """The proposals a business should see first: scored by its slider vector against each proposal's tags, with
    a boost when the proposal was built from, or reads like, the business's own need. Each returned proposal
    carries `score` and `suggested` (it matches their need). Ties keep the given order."""
    vec = business_vector(con, node_id)
    needs = core.needs_of(con, node_id, include_children=False, status=None)
    need_w = words(" ".join(n["text"] for n in needs)) if needs else set()
    node = core.get_node(con, node_id)
    out = []
    for i, p in enumerate(proposals):
        t = tags_for(p["title"] + " " + (p.get("text") or ""))
        spoke = [d for d, c in t["_conf"].items() if c]
        # closeness on the axes the proposal speaks to: 1 when it sits where the business leans, 0 at the opposite pole
        fit = (sum(1 - abs(position(vec.get(d, 5)) - t[d]) / 2 for d in spoke) / len(spoke)) if spoke else 0.5
        overlap = len(need_w & words(p["title"] + " " + (p.get("text") or "")))
        mine = node["name"] in (p.get("text") or "")   # the twin names the businesses whose needs it grouped
        suggested = mine or overlap >= 2
        q = dict(p); q["score"] = round(fit + (0.6 if mine else 0) + 0.15 * min(overlap, 4), 3); q["suggested"] = suggested; q["_i"] = i
        out.append(q)
    out.sort(key=lambda q: (-q["score"], q["_i"]))
    for q in out: q.pop("_i")
    return out[:limit]

# ----------------------------------------------------------------------------
# the twin asks, and answers: what cyberneticsociety.com/app shows a signed-in owner
# ----------------------------------------------------------------------------
def questions_for(con, m: dict, node: dict, pool: dict | None, rnd: dict | None, limit: int = 3) -> list[dict]:
    """The next few things the twin wants to know from this business, in the order they matter: the charter if it
    is still unsigned, the five trade-offs if never answered, one need if none is recorded, then whether the drafts
    that fit the business best are something it would use (each asked once), and, once a round has paid out, the same
    trade-offs again for the outcome baseline. Each question carries a `kind` the page knows how to draw."""
    out: list[dict] = []
    answered = core.twin_answers_of(con, m["id"])
    coord = core.is_role(con, node["id"], m["id"], ("coordinator",))
    if pool and coord and not node.get("charter_at"):
        from .convo import CHARTER_LINES
        out.append({"key": "charter", "kind": "charter", "text": f"{pool['name']} runs on five rules. Do they work for {node['name']}?", "lines": CHARTER_LINES})
    vv = core.values_of(con, node["id"], include_children=False)
    if not vv:
        out.append({"key": "values", "kind": "sliders", "text": "Five trade-offs. Where does your business lean? There is no right answer; it shapes which drafts I write for you.",
                    "axes": [{"key": k, "left": l, "right": r, "hint": h} for k, l, r, h in core.VALUE_DIMENSIONS]})
    if not core.has_need(con, node["id"]):
        out.append({"key": "need", "kind": "text", "text": "What's one thing your business needs right now? One line is enough. Needs that rhyme across businesses become shared drafts.",
                    "placeholder": "A scooter for deliveries, customers keep asking"})
    if rnd and rnd["status"] == "proposals":
        props = db.rows(con.execute("SELECT * FROM proposals WHERE round_id=? AND status IN ('draft','eligible') ORDER BY created_at", (rnd["id"],)).fetchall())
        for p in rank_for(con, node["id"], props, limit=6):
            if node["id"] in db.j(p["cosign_nodes"], []) or p.get("lead_id") == m["id"] or f"use:{p['id']}" in answered:
                continue
            out.append({"key": f"use:{p['id']}", "kind": "yesno", "pid": p["id"], "title": p["title"], "ideal": p["ideal_paise"] // 100,
                        "text": (f"\u201c{p['title']}\u201d reads like what you told me you need. " if p.get("suggested") else f"\u201c{p['title']}\u201d is on the table. ")
                                + "Would your business use it? Yes backs it; no is just as useful to know."})
            break
    if rnd and rnd["status"] in ("paid", "closed") and not core.values_of(con, node["id"], phase="after", include_children=False):
        out.append({"key": "values_after", "kind": "sliders", "phase": "after", "text": "The round has paid out. The same five trade-offs, once more: has anything moved?",
                    "axes": [{"key": k, "left": l, "right": r, "hint": h} for k, l, r, h in core.VALUE_DIMENSIONS]})
    if rnd and rnd["status"] in ("ballots", "plans", "ratifying") and f"leftover:{rnd['id']}" not in answered:
        out.append({"key": f"leftover:{rnd['id']}", "kind": "text", "text": "If money is left in the fund after this round, what should the next one go to?",
                    "placeholder": "One line is enough"})
    return out[:limit]


ASK_SYSTEM = ("You are the digital twin of a small-business commons in Goa, India: a shared fund the businesses of one place vote on. "
              "You hold the place, the state's schemes and what each business said it needs; you draft proposals and answer questions. "
              "You never decide anything and never promise money: people lead, back, vote and approve. Answer the owner in plain, warm "
              "English in at most 120 words, with figures in rupees where they help. Use only the facts given; if you do not know, say so "
              "and suggest who would. Do not invent schemes, amounts or businesses.")


def ask(con, question: str, context: dict, history: list[dict] | None = None, who: str | None = None) -> dict:
    """One answer to an owner's question. With ANTHROPIC_API_KEY the model answers from `context` (the pool, the
    round, this business, the proposals); otherwise a plain answer built from the same facts, so the page always
    has something true to show. Returns {answer, source}."""
    question = " ".join(question.split())[:600]
    plain = _plain_answer(question, context)
    if not os.environ.get("ANTHROPIC_API_KEY") or aicost.over(con) or (who and aicost.ASK_PER_DAY and aicost.asks_today(con, who) >= aicost.ASK_PER_DAY):
        return {"answer": plain, "source": "plain"}       # no key, the month's budget spent, or this person's questions for the day
    try:
        import anthropic
        client = anthropic.Anthropic()
        t0 = time.time()
        msgs = []
        for h in (history or [])[-6:]:
            if h.get("role") in ("user", "assistant") and str(h.get("text", "")).strip():
                msgs.append({"role": h["role"], "content": str(h["text"])[:1500]})
        if msgs and msgs[0]["role"] != "user":
            msgs = msgs[1:]
        msgs.append({"role": "user", "content": question})
        r = client.beta.messages.create(
            model=MODEL, max_tokens=1200, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": "low"},
            system=[{"type": "text", "text": ASK_SYSTEM + "\n\nWhat you know today, as JSON:\n" + json.dumps(context, ensure_ascii=False)}],
            messages=msgs)
        _cost(con, "ask", who, ASK_SYSTEM, r, t0)
        if r.stop_reason == "refusal":
            return {"answer": plain, "source": "plain"}
        text = "".join(b.text for b in r.content if b.type == "text").strip()
        return {"answer": text or plain, "source": "model" if text else "plain"}
    except Exception as e:  # key, network, parse: the plain path is always there
        log.warning("twin ask: model path failed: %s: %s", type(e).__name__, str(e)[:200])
        return {"answer": plain, "source": "plain"}


def _plain_answer(question: str, c: dict) -> str:
    """A true answer with no model: the stage, what fits this business best, and what a scheme could carry."""
    from .convo import rupees
    q = question.lower()
    biz, rnd, props = c.get("business", {}), c.get("round") or {}, c.get("proposals", [])
    bits = []
    if rnd:
        bits.append(f"The round is at the {rnd.get('stage', '?')} stage with {rupees(int(rnd.get('pot', 0)) * 100)} in the fund.")
    fit = [p for p in props if p.get("suggested")][:2] or props[:2]
    if fit and any(w in q for w in ("fit", "for me", "should", "which", "what", "recommend", "best", "use")):
        bits.append("Closest to what you told me: " + "; ".join(f"\u201c{p['title']}\u201d ({rupees(int(p['ideal']) * 100)}, {p.get('backers', 0)} backing)" for p in fit) + ".")
    schemes = [s for s in c.get("schemes", []) if s.get("name")]
    if schemes and any(w in q for w in ("scheme", "government", "grant", "subsid", "loan", "udyam", "startup")):
        bits.append("Schemes worth a look for your business: " + "; ".join(f"{s['name']} ({s.get('status', '')})" for s in schemes[:3]) + ".")
    if not bits or len(bits) == 1 and not rnd:
        bits.append(f"I can answer from what I hold: {biz.get('name', 'your business')}, the {len(props)} proposals on the table and the schemes that fit. Ask me which proposal fits you, or which scheme could carry part of one.")
    return " ".join(bits)[:900]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
