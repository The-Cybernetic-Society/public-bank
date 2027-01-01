"""
Study B: the pilot's real drafting prompts on made-up interviews. See PREREGISTRATION.md, section 8.

The language-model calls are made outside this file (by agents that read an input file and write an output file).
This file prepares their inputs and scores their outputs:

    python -m smallgroup.studyb prepare      # profiles and interview-writer tasks for worlds 5000..5011
    python -m smallgroup.studyb a1           # after interviews exist: one Agent 1 payload per business
    python -m smallgroup.studyb a2           # after summaries exist: Agent 2 inputs (three orders), fallback and no-draft arms
    python -m smallgroup.studyb judge        # after ideas exist: blind judge inputs
    python -m smallgroup.studyb score        # after judgements exist: tables in results/

`tasks` printed by each step is the list of {in, out, ...} the agents are given.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import numpy as np

from . import catalogue as cat, world as wd
from .world import WorldParams

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(HERE, "studyb", "data")
WORLDS = list(range(5000, 5012))
STYLES = ("terse", "plain", "fluent")
RANK = ("main", "second", "minor", "minor")
OPENING = "What costs your business the most time or money right now?"
ARMS = {"sonnet": "a1_sonnet", "fable": "a1_fable", "sonnet3": "a1_sonnet3"}   # arm -> folder of Agent 1 outputs
# Arms added later through the pilot's own API call (studyb_api.py) are listed in studyb/data/extra_arms.json.
_EXTRA = os.path.join(DATA, "extra_arms.json")
if os.path.exists(_EXTRA):
    with open(_EXTRA) as _f:
        ARMS.update(json.load(_f))


def gdir(w: int) -> str:
    return os.path.join(DATA, f"g{w}")


def _dump(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def _load(path: str):
    with open(path) as f:
        return json.load(f)


def profiles(w: int) -> list[dict]:
    """The hidden side of one group: who needs what. Rebuilt from the seed; never shown to Agent 1, Agent 2 or the judge."""
    world = wd.make_world(w, WorldParams())
    r = wd.rng_for(wd.BASE_SEED, w, "studyb")
    trades = r.permutation(len(cat.TRADES))[: world.n]
    order = np.argsort(np.argsort(world.voice))
    out = []
    for i in range(world.n):
        ks = [int(k) for k in np.argsort(-world.W[i]) if world.W[i, k] > 0]
        out.append({"biz": f"b{i:02d}", "trade": cat.TRADES[int(trades[i])], "team": int(r.integers(1, 9)),
                    "style": STYLES[min(2, int(order[i] * 3 / world.n))], "group": int(world.group[i]),
                    "needs": [{"label": f"N{rank + 1}", "need": cat.IDS[k], "strength": RANK[rank],
                               "intensity": round(float(world.W[i, k]), 3)} for rank, k in enumerate(ks)]})
    return out


def prepare() -> list[dict]:
    tasks = []
    for w in WORLDS:
        prof = profiles(w)
        _dump(os.path.join(gdir(w), "hidden_profiles.json"), prof)
        for part in range(3):
            chunk = prof[part * 5:(part + 1) * 5]
            brief = [{"biz": p["biz"], "trade": p["trade"], "team_size": p["team"], "speaking_style": p["style"],
                      "problems": [{"label": n["label"], "strength": n["strength"],
                                    "what_it_is": cat.VOICE[cat.IDS.index(n["need"])]} for n in p["needs"]]}
                     for p in chunk]
            path = os.path.join(gdir(w), "writer", f"in_{part}.json")
            _dump(path, {"opening_question": OPENING, "businesses": brief})
            tasks.append({"in": path, "out": os.path.join(gdir(w), "writer", f"out_{part}.json")})
    return tasks


def interviews(w: int) -> dict[str, dict]:
    out = {}
    for part in range(3):
        for t in _load(os.path.join(gdir(w), "writer", f"out_{part}.json"))["interviews"]:
            out[t["biz"]] = t
    return out


def a1() -> list[dict]:
    """One payload per business, in the shape `agent_drafting.propose_public_summary` sends to the model."""
    tasks = []
    for w in WORLDS:
        prof = {p["biz"]: p for p in profiles(w)}
        for biz, t in sorted(interviews(w).items()):
            turns = [{"n": n, "role": x["role"], "text": x["text"], "via": "text"} for n, x in enumerate(t["turns"])]
            owner = [x["text"] for x in t["turns"] if x["role"] == "owner"]
            payload = {"interview_id": f"iv_g{w}_{biz}", "pool_id": f"pool_g{w}", "node_id": f"node_g{w}_{biz}",
                       "confirmed": {"kind": "three_moves", "profile": {"trade": prof[biz]["trade"], "team": prof[biz]["team"]},
                                     "answers": owner, "probes": []},
                       "turns": turns}
            path = os.path.join(gdir(w), "a1_in", f"{biz}.json")
            _dump(path, payload)
            for arm, folder in ARMS.items():
                tasks.append({"in": path, "out": os.path.join(gdir(w), folder, f"{biz}.json"), "arm": arm})
    return tasks


def summaries(w: int, arm: str) -> list[dict]:
    out = []
    for i in range(15):
        biz = f"b{i:02d}"
        s = _load(os.path.join(gdir(w), ARMS[arm], f"{biz}.json"))
        out.append({"summary_id": f"is_{w}_{biz}", "biz": biz, "public_summary": " ".join(str(s["public_summary"]).split())})
    return out


def a2() -> list[dict]:
    """Agent 2 inputs: exactly the list `synthesize_drafts` sends (summary_id and public_summary only), in the
    original order and two seeded shuffles. Also writes the two arms that use no model."""
    from .rules import _NODE  # noqa: F401  (puts the pilot's package on the path)
    from publicbank import agent_drafting
    tasks = []
    for w in WORLDS:
        for arm in ARMS:
            S = summaries(w, arm)
            r = wd.rng_for(wd.BASE_SEED, w, "order" + arm)
            for run in range(3):
                order = list(range(len(S))) if run == 0 else [int(x) for x in r.permutation(len(S))]
                path = os.path.join(gdir(w), "a2_in", f"{arm}_{run}.json")
                _dump(path, [{"summary_id": S[i]["summary_id"], "public_summary": S[i]["public_summary"]} for i in order])
                tasks.append({"in": path, "out": os.path.join(gdir(w), "a2_out", f"{arm}_{run}.json"), "arm": arm})
        S = summaries(w, "sonnet")
        approved = [{"id": s["summary_id"], "public_summary": s["public_summary"], "node_id": s["biz"]} for s in S]
        fallback = agent_drafting._deterministic_synthesize(approved)
        _dump(os.path.join(gdir(w), "a2_out", "fallback_0.json"),
              {"ideas": [{"title": d["title"], "plain_description": d["plain_description"],
                          "supporting_summary_ids": d["supporting_summary_ids"], "suggested_usage_rule": "", "cost_rupees": 0}
                         for d in fallback]})
        _dump(os.path.join(gdir(w), "a2_out", "nodraft_0.json"),
              {"ideas": [{"title": s["public_summary"][:120], "plain_description": s["public_summary"],
                          "supporting_summary_ids": [s["summary_id"]], "suggested_usage_rule": "", "cost_rupees": 0} for s in S]})
    return tasks


RUNS = [f"{arm}_{run}" for arm in ARMS for run in range(3)] + ["fallback_0", "nodraft_0"]


def ideas(w: int, run: str) -> list[dict]:
    """A run's ideas after the pilot's own clean-up (`_normalize_ideas`), and its rule that an idea with no source
    summary is dropped (`synthesize_drafts`). Returns the kept ideas; `dropped` counts are in the score step."""
    from .rules import _NODE  # noqa: F401
    from publicbank import agent_drafting
    arm = run.rsplit("_", 1)[0]
    S = summaries(w, arm if arm in ARMS else "sonnet")
    approved = [{"id": s["summary_id"], "node_id": s["biz"], "public_summary": s["public_summary"]} for s in S]
    raw = _load(os.path.join(gdir(w), "a2_out", f"{run}.json"))
    out, seen = [], set()
    for c in agent_drafting._normalize_ideas(raw, approved):
        nt = agent_drafting._norm_title(c["title"])
        if not nt or nt in seen or not c["source_summary_ids"]:
            continue
        seen.add(nt)
        out.append(c)
    return out


def judge() -> list[dict]:
    """Blind judge inputs: the catalogue and texts only. Summaries and ideas of one run are judged in one call.
    Each input is judged twice (judge A and judge B)."""
    catalogue = [{"need": cat.IDS[k], "what_it_is": cat.VOICE[k], "a_purchase_that_meets_it": cat.TITLE[k]} for k in range(cat.K)]
    tasks = []
    for w in WORLDS:
        for arm in ARMS:
            path = os.path.join(gdir(w), "judge_in", f"summaries_{arm}.json")
            _dump(path, {"catalogue": catalogue, "items": [{"item_id": s["summary_id"], "text": s["public_summary"]} for s in summaries(w, arm)]})
            for j in "AB":
                tasks.append({"in": path, "out": os.path.join(gdir(w), f"judge_{j}", f"summaries_{arm}.json")})
        for run in RUNS:
            items = [{"item_id": f"idea_{n}", "text": f"{c['title']}. {c['text']}" + (f" How it is shared: {c['usage_rule']}" if c["usage_rule"] else "")}
                     for n, c in enumerate(ideas(w, run))]
            path = os.path.join(gdir(w), "judge_in", f"ideas_{run}.json")
            _dump(path, {"catalogue": catalogue, "items": items})
            for j in "AB":
                tasks.append({"in": path, "out": os.path.join(gdir(w), f"judge_{j}", f"ideas_{run}.json")})
    return tasks


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["prepare", "a1", "a2", "judge"])
    ap.add_argument("--todo", action="store_true", help="list only tasks whose output file does not exist yet")
    a = ap.parse_args()
    tasks = {"prepare": prepare, "a1": a1, "a2": a2, "judge": judge}[a.step]()
    if a.todo:
        tasks = [t for t in tasks if not os.path.exists(t["out"])]
    for t in tasks:
        os.makedirs(os.path.dirname(t["out"]), exist_ok=True)
    # Task lists are scratch for whoever runs the agents: paths relative to sim/, and never committed (.gitignore),
    # so no machine's folder names reach the public repository.
    rel = [{**t, "in": os.path.relpath(t["in"], HERE), "out": os.path.relpath(t["out"], HERE)} for t in tasks]
    out = os.path.join(DATA, f"_tasks_{a.step}.json")
    _dump(out, rel)
    print(len(rel), "tasks ->", os.path.relpath(out, HERE))


if __name__ == "__main__":
    main()
