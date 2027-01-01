"""
Study B's drafting rerun through the pilot's own kind of API call, on the model the pilot's service uses.

    python -m smallgroup.studyb_api --dry-run          # counts the calls and estimates the cost; calls nothing
    python -m smallgroup.studyb_api                    # PAID: needs ANTHROPIC_API_KEY and the owner's yes
    python -m smallgroup.studyb_api --model claude-opus-5-5 --arm opus_api

Each call is made the way `publicbank.interview._call` makes it (same beta flag, server-side fallback and low
effort), with the pilot's Agent 1 and Agent 2 system prompts word for word and the same token limits as
`agent_drafting`. Because the pilot allows server-side fallback, the model that answers can differ from the one
asked for: the served model, token counts and cost of every call are written to studyb/data/api_log_<arm>.jsonl.

Stages, each skipping what is already done: Agent 1 (180 calls), Agent 2 (36), the blind judge (48).
Afterwards `python -m smallgroup.studyb_score` includes the new arm.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from . import studyb as sb, world as wd
from .rules import _NODE  # noqa: F401  (puts the pilot's package on the path)
from publicbank import agent_drafting, aicost, interview  # noqa: E402

JUDGE_SYSTEM = """You are a careful annotator in a research study. Everything is fictional.
The user message is a JSON object with:
- "catalogue": 24 kinds of need a small business can have. Each has an id ("need"), the need in an owner's words ("what_it_is"), and one example of a purchase that would meet it.
- "items": short texts. Each is either a one-line summary of what one business needs, or a shared spending idea for a group of businesses.
For every item, decide which catalogue needs it serves. Judge by this test: "If a business had this need, and this item were delivered as described, how much of that need would be met?"
- how_well 1: the item squarely addresses that need (the business's problem would be largely solved).
- how_well 0.5: the item addresses part of the need, or addresses it indirectly or in a weaker, more generic form.
- Do not list a need that the item only touches in passing or that would not really be met. An item may serve no catalogue need at all: then give an empty list. Most items serve one need; some serve two or three; list a need only when the text supports it.
- Judge each item on its own text only. Do not guess what the author meant beyond the text.
Return ONLY one valid JSON object, one entry per input item, same item_id values, same order:
{"items": [{"item_id": "...", "serves": [{"need": "<catalogue need id>", "how_well": 1}]}]}"""

_lock = threading.Lock()


def price(model: str) -> tuple[float, float]:
    """Dollars per million input and output tokens, from the pilot's own table (its dearest row if the model is not listed)."""
    for k, v in aicost.PRICES.items():
        if model.startswith(k):
            return v
    return max(aicost.PRICES.values())


def call(model: str, system: str, user: str, max_tokens: int) -> dict:
    """One call, made as interview._call makes it, but keeping what the pilot's helper throws away: who answered."""
    import anthropic
    r = anthropic.Anthropic().beta.messages.create(
        model=model, max_tokens=max_tokens, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        output_config={"effort": "low"}, system=system, messages=[{"role": "user", "content": user}])
    u = r.usage
    return {"text": "".join(b.text for b in r.content if b.type == "text"), "served_model": r.model,
            "stop_reason": r.stop_reason, "input_tokens": u.input_tokens, "output_tokens": u.output_tokens}


def run(tasks: list[dict], log_path: str, threads: int) -> None:
    def one(t):
        if os.path.exists(t["out"]):
            return
        user = json.dumps(sb._load(t["in"]), ensure_ascii=False)
        for attempt in (1, 2):                     # an unreadable answer is asked for once more, as the pilot does
            r = call(t["model"], t["system"], user, t["max_tokens"])
            pin, pout = price(r["served_model"])
            rec = {"stage": t["stage"], "in": os.path.relpath(t["in"], sb.HERE), "asked_model": t["model"], "attempt": attempt,
                   **{k: r[k] for k in ("served_model", "stop_reason", "input_tokens", "output_tokens")},
                   "cost_usd": round((r["input_tokens"] * pin + r["output_tokens"] * pout) / 1e6, 6)}
            try:
                obj = interview._parse(r["text"])
                rec["ok"] = True
            except ValueError:
                obj, rec["ok"] = None, False
            with _lock, open(log_path, "a") as f:
                f.write(json.dumps(rec) + "\n")
            if obj is not None:
                sb._dump(t["out"], obj)
                return
    with ThreadPoolExecutor(threads) as ex:
        list(ex.map(one, tasks))


def tasks_for(arm: str, model: str, judge_model: str, three: bool) -> dict[str, list[dict]]:
    sys1 = agent_drafting.AGENT1_SYSTEM
    if three:
        sys1 = sys1.replace("ONE short, plain-English sentence describing ONLY the shared business need",
                            "up to THREE short, plain-English sentences describing ONLY the shared business needs, most important first")
    a1, a2, jd = [], [], []
    for w in sb.WORLDS:
        g = sb.gdir(w)
        for i in range(15):
            a1.append({"stage": "agent1", "in": os.path.join(g, "a1_in", f"b{i:02d}.json"), "out": os.path.join(g, f"a1_{arm}", f"b{i:02d}.json"),
                       "model": model, "system": sys1, "max_tokens": 500})
        for run_ in range(3):
            a2.append({"stage": "agent2", "in": os.path.join(g, "a2_in", f"{arm}_{run_}.json"), "out": os.path.join(g, "a2_out", f"{arm}_{run_}.json"),
                       "model": model, "system": agent_drafting.AGENT2_SYSTEM, "max_tokens": 1500})
        for name in [f"summaries_{arm}"] + [f"ideas_{arm}_{r}" for r in range(3)]:
            jd.append({"stage": "judge", "in": os.path.join(g, "judge_in", f"{name}.json"), "out": os.path.join(g, "judge_A", f"{name}.json"),
                       "model": judge_model, "system": JUDGE_SYSTEM, "max_tokens": 3000})
    return {"agent1": a1, "agent2": a2, "judge": jd}


def write_a2_inputs(arm: str) -> None:
    for w in sb.WORLDS:
        S = sb.summaries(w, arm)
        r = wd.rng_for(wd.BASE_SEED, w, "order" + arm)
        for run_ in range(3):
            order = list(range(len(S))) if run_ == 0 else [int(x) for x in r.permutation(len(S))]
            sb._dump(os.path.join(sb.gdir(w), "a2_in", f"{arm}_{run_}.json"),
                     [{"summary_id": S[i]["summary_id"], "public_summary": S[i]["public_summary"]} for i in order])


def write_judge_inputs(arm: str) -> None:
    from . import catalogue as cat
    catalogue = [{"need": cat.IDS[k], "what_it_is": cat.VOICE[k], "a_purchase_that_meets_it": cat.TITLE[k]} for k in range(cat.K)]
    for w in sb.WORLDS:
        sb._dump(os.path.join(sb.gdir(w), "judge_in", f"summaries_{arm}.json"),
                 {"catalogue": catalogue, "items": [{"item_id": s["summary_id"], "text": s["public_summary"]} for s in sb.summaries(w, arm)]})
        for run_ in range(3):
            items = [{"item_id": f"idea_{n}", "text": f"{c['title']}. {c['text']}" + (f" How it is shared: {c['usage_rule']}" if c["usage_rule"] else "")}
                     for n, c in enumerate(sb.ideas(w, f"{arm}_{run_}"))]
            sb._dump(os.path.join(sb.gdir(w), "judge_in", f"ideas_{arm}_{run_}.json"), {"catalogue": catalogue, "items": items})


def estimate(arm: str, model: str, judge_model: str, three: bool) -> None:
    """No calls. Token counts are guessed from text length (about 3.5 characters a token) and from what the agent
    runs of the same prompts produced; prices are the pilot's own table."""
    T = tasks_for(arm, model, judge_model, three)
    tok = lambda s: len(s) / 3.5
    a1_in = sum(tok(T["agent1"][0]["system"]) + tok(json.dumps(sb._load(t["in"]), ensure_ascii=False)) for t in T["agent1"])
    ref = "sonnet3" if three else "sonnet"
    a1_out = sum(tok(json.dumps(sb._load(os.path.join(sb.gdir(w), sb.ARMS[ref], f"b{i:02d}.json")))) for w in sb.WORLDS for i in range(15))
    a2_in = sum(tok(agent_drafting.AGENT2_SYSTEM) + tok(json.dumps(sb._load(os.path.join(sb.gdir(w), "a2_in", f"{ref}_{r}.json")))) for w in sb.WORLDS for r in range(3))
    a2_out = sum(tok(json.dumps(sb._load(os.path.join(sb.gdir(w), "a2_out", f"{ref}_{r}.json")))) for w in sb.WORLDS for r in range(3))
    names = [f"summaries_{ref}"] + [f"ideas_{ref}_{r}" for r in range(3)]
    j_in = sum(tok(JUDGE_SYSTEM) + tok(json.dumps(sb._load(os.path.join(sb.gdir(w), "judge_in", f"{n}.json")))) for w in sb.WORLDS for n in names)
    j_out = sum(tok(json.dumps(sb._load(os.path.join(sb.gdir(w), "judge_A", f"{n}.json")))) for w in sb.WORLDS for n in names)
    total = 0.0
    for label, n, tin, tout, m in (("Agent 1", len(T["agent1"]), a1_in, a1_out, model), ("Agent 2", len(T["agent2"]), a2_in, a2_out, model),
                                   ("Judge", len(T["judge"]), j_in, j_out, judge_model)):
        pin, pout = price(m)
        cost = (tin * pin + tout * pout) / 1e6
        total += cost
        print(f"{label:8} {n:4d} calls on {m}: about {tin / 1000:.0f}k tokens in, {tout / 1000:.0f}k out, ${cost:.2f}")
    print(f"Estimated total ${total:.2f}; allowing for retries and the rough token guess, under ${max(1.0, 2 * total):.0f}.")
    print("Prices are the pilot's table of 20 Dec 2026 (its dearest row for a model not listed). Check the current price page before relying on them.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=interview._turn_model(), help="default: the model the pilot's service asks for")
    ap.add_argument("--judge-model", default="claude-opus-5-5")
    ap.add_argument("--arm", default="api", help="name of the new arm (folder a1_<arm>)")
    ap.add_argument("--three", action="store_true", help="allow Agent 1 up to three sentences")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.dry_run:
        return estimate(a.arm, a.model, a.judge_model, a.three)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY is not set. This run is paid API use and needs the owner's yes.")
    extra = sb._load(sb._EXTRA) if os.path.exists(sb._EXTRA) else {}
    extra[a.arm] = f"a1_{a.arm}"
    sb._dump(sb._EXTRA, extra)
    sb.ARMS[a.arm] = f"a1_{a.arm}"
    log = os.path.join(sb.DATA, f"api_log_{a.arm}.jsonl")
    T = tasks_for(a.arm, a.model, a.judge_model, a.three)
    run(T["agent1"], log, a.threads)
    write_a2_inputs(a.arm)
    run(T["agent2"], log, a.threads)
    write_judge_inputs(a.arm)
    run(T["judge"], log, a.threads)
    rows = [json.loads(x) for x in open(log)]
    served = {}
    for r in rows:
        served[(r["stage"], r["served_model"])] = served.get((r["stage"], r["served_model"]), 0) + 1
    print("calls by stage and served model:", served)
    print(f"cost by the pilot's price table: ${sum(r['cost_usd'] for r in rows):.2f}; unreadable answers: {sum(1 for r in rows if not r['ok'])}")
    print("now run: python -m smallgroup.studyb_score")


if __name__ == "__main__":
    main()
