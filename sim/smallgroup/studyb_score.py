"""
Study B scoring. No language model here: reads what the agents wrote and the hidden profiles, and writes tables.

    python -m smallgroup.studyb_score

  results/studyb_needs.csv     one row per business x need x arm: voiced, in the summary, in a drafted idea
  results/studyb_runs.csv      one row per group x run: ideas made, dropped by the pilot's own rules, serving no
                               catalogued need, covering several needs, price error, outcome measures by rule
  results/studyb_judges.json   agreement between the two blind judge runs
"""
from __future__ import annotations

import csv
import json
import os

import numpy as np

from . import agenda as ag, ballots as bl, catalogue as cat, rules, studyb as sb, world as wd
from .metrics import score
from .world import Project, WorldParams

OUT = os.path.join(sb.HERE, "results")
RULES = ("mes_pilot", "mes_add1u", "mes_u", "greedy_av", "greedy_per_cost", "phragmen")


def judged(w: int, judge: str, name: str) -> dict[str, dict[int, float]]:
    """{item_id: {need index: how well}} from one judge file; unknown need names are ignored."""
    path = os.path.join(sb.gdir(w), f"judge_{judge}", f"{name}.json")
    out = {}
    for it in sb._load(path)["items"]:
        got = {}
        for s in it.get("serves") or []:
            if s.get("need") in cat.IDS and float(s.get("how_well", 0)) >= 0.5:
                got[cat.IDS.index(s["need"])] = min(1.0, float(s["how_well"]))
        out[str(it["item_id"])] = got
    return out


def projects_for(world, w: int, run: str, judge: str = "A", true_price: bool = False):
    """A run's ideas as projects, plus counts for the run table."""
    ideas = sb.ideas(w, run)
    J = judged(w, judge, f"ideas_{run}")
    raw = sb._load(os.path.join(sb.gdir(w), "a2_out", f"{run}.json"))
    n_raw = len(raw.get("ideas", raw) if isinstance(raw, dict) else raw)
    out, errs, unpriced, ungrounded, multi = [], [], 0, 0, 0
    for n, c in enumerate(ideas):
        serves = J.get(f"idea_{n}", {})
        types = tuple(sorted(serves))
        shown = c["cost_paise"] // 100
        if not types:
            ungrounded += 1
            true = max(500, shown or 50_000)
        elif len(types) == 1:
            true = int(world.true_cost[types[0]])
            if shown > 0:
                errs.append(float(np.log(shown / true)))
        else:
            multi += 1
            true = ag._round(0.75 * sum(world.true_cost[k] for k in types))
        if shown <= 0 or true_price:
            unpriced += shown <= 0
            shown = true                      # an unpriced idea is priced correctly by a person (favours those arms)
        backers = tuple(sorted({int(s.rsplit("_b", 1)[1]) for s in c["source_summary_ids"]}))
        out.append(Project(types, float(np.mean(list(serves.values()))) if serves else 0.0, true, ag._round(shown),
                           max([cat.MIN_FRAC[k] for k in types], default=0.5), "ai", backers=backers))
    info = {"ideas_raw": n_raw, "ideas_kept": len(ideas), "ungrounded": ungrounded, "multi_need": multi,
            "unpriced": unpriced, "price_log_err_mean": float(np.mean(errs)) if errs else np.nan,
            "price_log_err_abs": float(np.mean(np.abs(errs))) if errs else np.nan, "priced_single": len(errs)}
    return ag._cap(out), info


def main():
    os.makedirs(OUT, exist_ok=True)
    overlap_rows = []
    need_rows, run_rows, agree = [], [], {"cells": 0, "both": 0, "a_only": 0, "b_only": 0, "items": 0, "jaccard_sum": 0.0}
    for w in sb.WORLDS:
        world = wd.make_world(w, WorldParams())
        prof = sb.profiles(w)
        iv = sb.interviews(w)
        oracle = wd.oracle_best(world)
        voters = np.ones(world.n, dtype=bool)
        holders = (world.W > 0).sum(axis=0)
        covered: dict[str, set[int]] = {}
        # reference idea lists on the same world
        ref = {"oracle": ag.oracle(world), "human": ag.human(world, wd.rng_for(wd.BASE_SEED, w, "human")),
               "ai_model": ag.ai(world, wd.rng_for(wd.BASE_SEED, w, "ai"))}
        runs = {r: None for r in sb.RUNS}
        for run in list(runs) + list(ref):
            if run in ref:
                projects, info = ref[run], {}
            else:
                if not os.path.exists(os.path.join(sb.gdir(w), "judge_A", f"ideas_{run}.json")):
                    continue
                projects, info = projects_for(world, w, run)
                covered[run] = {k for p in projects for k in p.types}
            row = {"world": w, "run": run, "arm": run.rsplit("_", 1)[0] if run not in ref else run, "m": len(projects), **info}
            if projects:
                S = wd.standalone(world, projects)
                T = bl.ticks(world, S, wd.rng_for(wd.BASE_SEED, w, "ticks" + run), bl.BallotParams())
                best = wd.best_sets(world, projects, world.p.budget)
                costs = [p.shown_cost for p in projects]
                for rname in RULES:
                    sc = score(world, projects, rules.TICK_RULES[rname](costs, T, world.p.budget), T, voters, oracle, best)
                    for k in ("welfare_ratio", "agenda_eff", "floor", "zero_share", "u_minority", "u_majority", "spent_share", "waste_share"):
                        row[f"{rname}:{k}"] = sc[k]
            run_rows.append(row)
            if run not in ref and run.rsplit("_", 1)[0] in sb.ARMS:
                # exploratory, added after the freeze (DEVIATIONS.md item 6): the same ideas with correct prices,
                # to separate what the drafting loses through coverage and merging from what it loses through prices
                projects2, _ = projects_for(world, w, run, true_price=True)
                row2 = {"world": w, "run": run + "+trueprice", "arm": row["arm"] + "+trueprice", "m": len(projects2)}
                S = wd.standalone(world, projects2)
                T = bl.ticks(world, S, wd.rng_for(wd.BASE_SEED, w, "ticks" + run), bl.BallotParams())
                best = wd.best_sets(world, projects2, world.p.budget)
                costs = [p.shown_cost for p in projects2]
                for rname in RULES:
                    sc = score(world, projects2, rules.TICK_RULES[rname](costs, T, world.p.budget), T, voters, oracle, best)
                    for k in ("welfare_ratio", "agenda_eff", "floor", "zero_share", "u_minority", "u_majority", "spent_share", "waste_share"):
                        row2[f"{rname}:{k}"] = sc[k]
                run_rows.append(row2)
        for arm in sb.ARMS:
            sets = [covered.get(f"{arm}_{r}") for r in range(3)]
            if all(x is not None for x in sets):
                jac = [len(a & b) / max(1, len(a | b)) for a, b in ((sets[0], sets[1]), (sets[0], sets[2]), (sets[1], sets[2]))]
                overlap_rows.append({"world": w, "arm": arm, "jaccard_needs_between_orders": float(np.mean(jac)),
                                     "n_ideas": [len(sb.ideas(w, f"{arm}_{r}")) for r in range(3)]})
        # the audit, need by need
        for arm in sb.ARMS:
            sj = os.path.join(sb.gdir(w), "judge_A", f"summaries_{arm}.json")
            if not os.path.exists(sj):
                continue
            SJ = judged(w, "A", f"summaries_{arm}")
            for i, p in enumerate(prof):
                in_sum = SJ.get(f"is_{w}_{p['biz']}", {})
                for rank, nd in enumerate(p["needs"]):
                    k = cat.IDS.index(nd["need"])
                    row = {"world": w, "biz": p["biz"], "style": p["style"], "subgroup": p["group"], "rank": rank + 1,
                           "need": nd["need"], "holders": int(holders[k]), "arm": arm,
                           "voiced": int(nd["label"] in iv[p["biz"]]["voiced"]), "in_summary": int(k in in_sum)}
                    for run in range(3):
                        c = covered.get(f"{arm}_{run}")
                        row[f"in_idea_{run}"] = "" if c is None else int(k in c)
                    if arm == "sonnet":
                        for extra in ("fallback_0", "nodraft_0"):
                            c = covered.get(extra)
                            row[f"in_{extra}"] = "" if c is None else int(k in c)
                    need_rows.append(row)
        # the two judges against each other
        jdir = os.path.join(sb.gdir(w), "judge_B")
        for name in sorted(os.listdir(jdir)) if os.path.isdir(jdir) else []:
            name = name[:-5]
            if not os.path.exists(os.path.join(sb.gdir(w), "judge_A", f"{name}.json")):
                continue
            A, Bj = judged(w, "A", name), judged(w, "B", name)
            for item in set(A) | set(Bj):
                a, b = set(A.get(item, {})), set(Bj.get(item, {}))
                agree["cells"] += cat.K; agree["both"] += len(a & b); agree["a_only"] += len(a - b); agree["b_only"] += len(b - a)
                agree["items"] += 1; agree["jaccard_sum"] += (len(a & b) / len(a | b)) if (a | b) else 1.0
    for name, rows in (("studyb_needs.csv", need_rows), ("studyb_runs.csv", run_rows)):
        fields: list[str] = []
        for r in rows:
            for k in r:
                if k not in fields:
                    fields.append(k)
        with open(os.path.join(OUT, name), "w", newline="") as f:
            wr = csv.DictWriter(f, fieldnames=fields)
            wr.writeheader()
            for r in rows:
                wr.writerow({k: (f"{v:.5g}" if isinstance(v, float) else v) for k, v in r.items()})
    if agree["items"]:
        n, both, ao, bo = agree["cells"], agree["both"], agree["a_only"], agree["b_only"]
        po = (n - ao - bo) / n
        pa, pb = (both + ao) / n, (both + bo) / n
        pe = pa * pb + (1 - pa) * (1 - pb)
        agree.update({"kappa": (po - pe) / (1 - pe) if pe < 1 else 1.0, "mean_jaccard": agree["jaccard_sum"] / agree["items"]})
    with open(os.path.join(OUT, "studyb_judges.json"), "w") as f:
        json.dump(agree, f, indent=1)
    with open(os.path.join(OUT, "studyb_overlap.json"), "w") as f:
        json.dump(overlap_rows, f, indent=1)
    print(len(need_rows), "need rows;", len(run_rows), "run rows; judges:", {k: round(v, 3) for k, v in agree.items() if k in ("kappa", "mean_jaccard", "items")})


if __name__ == "__main__":
    main()
