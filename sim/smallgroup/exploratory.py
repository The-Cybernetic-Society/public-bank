"""
Added after the freeze; exploratory (DEVIATIONS.md item 4). The pilot plans a second round if money remains, so a
single round understates what pure Equal Shares finally delivers. Here the pilot's rule is rerun on the leftover fund
over the unfunded ideas, with the same ballots and every voter given an equal share of the leftover:

  mes_rounds_2   one extra round
  mes_rounds_all rounds repeated until a round funds nothing

Real second rounds would have new ideas, new ballots and delay; none of that is modelled.

    python -m smallgroup.exploratory        # writes results/exploratory_rounds.csv
"""
from __future__ import annotations

import csv
import os
from multiprocessing import Pool

import numpy as np

from . import ballots as bl, rules, world as wd
from .conditions import params
from .metrics import score
from .report import boot_counts, ci
from .run import build_agendas, RAW

CONDS = ("baseline", "tight_2", "tight_3", "turnout_60", "n_8", "n_30")
KEYS = ("welfare_ratio", "floor", "zero_share", "u_minority", "spent_share", "exclusion", "ejr_viol", "n_funded")


def rounds(costs, T, budget, max_rounds):
    amounts = np.zeros(len(costs)); n = 0
    while n < max_rounds:
        left = budget - amounts.sum()
        open_ = [j for j in range(len(costs)) if amounts[j] == 0]
        if left <= 0 or not open_:
            break
        got = rules.mes_pilot([costs[j] for j in open_], T[:, open_], left)
        if got.sum() == 0:
            break
        for j, a in zip(open_, got):
            amounts[j] = a
        n += 1
    return amounts, n


def one(a):
    name, seed = a
    wp, ap, hp, bp = params(name)
    world = wd.make_world(seed, wp)
    oracle = wd.oracle_best(world)
    voters = bl.who_votes(world, wd.rng_for(wd.BASE_SEED, seed, "turnout"), bp)
    out = []
    for aname, projects in build_agendas(world, wd.BASE_SEED, seed, ap, hp).items():
        if not projects or aname == "human":
            continue
        S = wd.standalone(world, projects)
        T = bl.ticks(world, S, wd.rng_for(wd.BASE_SEED, seed, "ticks" + aname), bp)[voters]
        best = wd.best_sets(world, projects, wp.budget)
        c = [p.shown_cost for p in projects]
        for rname, k in (("mes_pilot", 1), ("mes_rounds_2", 2), ("mes_rounds_all", 99)):
            amounts, used = rounds(c, T, wp.budget, k)
            sc = score(world, projects, amounts, T, voters, oracle, best)
            out.append((name, aname, rname, seed, used, *[sc[x] for x in KEYS]))
        sc = score(world, projects, rules.mes_add1u(c, T, wp.budget), T, voters, oracle, best)
        out.append((name, aname, "mes_add1u", seed, 1, *[sc[x] for x in KEYS]))
    return out


def main():
    rows = []
    with Pool(max(1, (os.cpu_count() or 2) - 6)) as pool:
        for name in CONDS:
            rows += [r for ch in pool.map(one, [(name, s) for s in range(1000)], chunksize=25) for r in ch]
    C = boot_counts(1000)
    with open(os.path.join(os.path.dirname(RAW), "exploratory_rounds.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["condition", "agenda", "rule", "measure", "mean", "ci_lo", "ci_hi"])
        for name in CONDS:
            for ag in ("ai", "both", "oracle"):
                for rule in ("mes_pilot", "mes_rounds_2", "mes_rounds_all", "mes_add1u"):
                    v = sorted((r for r in rows if r[:3] == (name, ag, rule)), key=lambda r: r[3])
                    X = np.full((1000, len(KEYS) + 1), np.nan)
                    for r in v:
                        X[r[3]] = [r[4], *r[5:]]
                    m, lo, hi = ci(X, C)
                    for j, k in enumerate(("rounds_used",) + KEYS):
                        w.writerow([name, ag, rule, k, f"{m[j]:.5g}", f"{lo[j]:.5g}", f"{hi[j]:.5g}"])
    print("rows", len(rows))


if __name__ == "__main__":
    main()
