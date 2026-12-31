"""
Study A runner.

    python -m smallgroup.run --all                    # every frozen condition, 1000 worlds each (the full run)
    python -m smallgroup.run --condition baseline --worlds 50 --dev      # a debugging run on the dev seed

Writes one gzipped CSV per condition to sim/results/raw/ (not in git; rebuilt from the seeds) with one row per
world x agenda x rule.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import os
import sys
import time
from multiprocessing import Pool

import numpy as np

from . import agenda as ag, ballots as bl, rules, world as wd
from .conditions import CONDITIONS, N_WORLDS, params
from .metrics import score

RAW = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "results", "raw")
AGENDAS = ("oracle", "human", "ai", "both")


def build_agendas(world, base, seed, ap, hp):
    h = ag.human(world, wd.rng_for(base, seed, "human"), hp)
    a = ag.ai(world, wd.rng_for(base, seed, "ai"), ap)
    return {"oracle": ag.oracle(world), "human": h, "ai": a, "both": ag.both(a, h, ap.dedupe)}


def one_world(args) -> list[dict]:
    name, seed, base = args
    wp, ap, hp, bp = params(name)
    world = wd.make_world(seed, wp, base)
    oracle = wd.oracle_best(world)
    voters = bl.who_votes(world, wd.rng_for(base, seed, "turnout"), bp)
    rows = []
    for aname, projects in build_agendas(world, base, seed, ap, hp).items():
        head = {"condition": name, "world": seed, "agenda": aname}
        m = len(projects)
        if m == 0:
            empty = score(world, [], np.zeros(0), None, voters, oracle, {"welfare": 0.0, "floor": 0.0})
            for rname in list(rules.TICK_RULES) + ["random_fit", "best_on_agenda"] + list(rules.POINTS_RULES) + ["points_mes_min"]:
                rows.append({**head, "rule": rname, **empty})
            continue
        S = wd.standalone(world, projects)
        best = wd.best_sets(world, projects, wp.budget)
        costs = [pr.shown_cost for pr in projects]
        T = bl.ticks(world, S, wd.rng_for(base, seed, "ticks" + aname), bp)[voters]
        for rname, rule in rules.TICK_RULES.items():
            amounts = rule(costs, T, wp.budget)
            rows.append({**head, "rule": rname, **score(world, projects, amounts, T, voters, oracle, best)})
        amounts = rules.random_fit(costs, T, wp.budget, wd.rng_for(base, seed, "random" + aname))
        rows.append({**head, "rule": "random_fit", **score(world, projects, amounts, T, voters, oracle, best)})
        amounts = np.zeros(m); amounts[best["welfare_set"]] = np.array(costs, dtype=float)[best["welfare_set"]]
        rows.append({**head, "rule": "best_on_agenda", **score(world, projects, amounts, T, voters, oracle, best)})
        P = bl.points(world, S, wd.rng_for(base, seed, "points" + aname), bp)[voters]
        zero = [0] * m
        for rname, rule in rules.POINTS_RULES.items():
            amounts = rule(costs, zero, P, wp.budget)
            rows.append({**head, "rule": rname, **score(world, projects, amounts, None, voters, oracle, best)})
        mins = [round(pr.min_frac * pr.shown_cost) for pr in projects]
        amounts = rules.points_mes(costs, mins, P, wp.budget)
        rows.append({**head, "rule": "points_mes_min", **score(world, projects, amounts, None, voters, oracle, best)})
    # improvement margin over greedy_av (Faliszewski et al. 2023), on true utilities: the share of businesses
    # strictly better off under the rule minus the share strictly better off under greedy_av, same agenda
    ref = {r["agenda"]: r["_u"] for r in rows if r["rule"] == "greedy_av"}
    for r in rows:
        u = r.pop("_u")
        g = ref.get(r["agenda"])
        r["margin_vs_greedy"] = float(((u > g + 1e-9).mean() - (g > u + 1e-9).mean())) if g is not None and len(u) else float("nan")
    return rows


def run_condition(name: str, worlds: int, base: int, procs: int, out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{name}.csv.gz")
    t0 = time.time()
    with Pool(procs) as pool:
        chunks = pool.map(one_world, [(name, s, base) for s in range(worlds)], chunksize=max(1, worlds // (procs * 8)))
    rows = [r for c in chunks for r in c]
    fields: list[str] = []
    for r in rows:
        for k in r:
            if k not in fields:
                fields.append(k)
    with gzip.open(path, "wt", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: (f"{v:.6g}" if isinstance(v, float) else v) for k, v in r.items()})
    print(f"{name}: {len(rows)} rows, {time.time() - t0:.0f}s -> {path}", flush=True)
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--condition", action="append")
    ap.add_argument("--worlds", type=int, default=N_WORLDS)
    ap.add_argument("--procs", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    ap.add_argument("--dev", action="store_true", help="use the dev seed and write to results/dev (never reported)")
    ap.add_argument("--skip-done", action="store_true")
    a = ap.parse_args()
    names = list(CONDITIONS) if a.all else (a.condition or ["baseline"])
    base = wd.DEV_SEED if a.dev else wd.BASE_SEED
    out = os.path.join(os.path.dirname(RAW), "dev") if a.dev else RAW
    for name in names:
        if a.skip_done and os.path.exists(os.path.join(out, f"{name}.csv.gz")):
            continue
        run_condition(name, a.worlds, base, a.procs, out)


if __name__ == "__main__":
    main()
