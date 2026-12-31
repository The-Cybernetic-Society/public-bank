"""
Study A, part 2: how fragile each tick rule's outcome is at fifteen voters.

  noise     Boehmer et al. 2023: each voter-project pair is redrawn with probability phi (ticked with the voter's own
            tick rate, so ballots keep their expected length). Reported: how often the funded set changes, and how
            much of the originally funded cost stays funded.
  dropout   Fairstein et al. 2023: voters removed at random (15 -> 12 -> 9). Reported: how often the funded set
            changes, and the mean binary entropy of each project's chance of being funded.
  manip     Every voter, every possible ballot (the list is cut to its ten most-ticked projects so this is exact):
            can one business gain true utility by not ticking honestly, how much, and what it costs the others?
            Also the simplest deviation alone: dropping ticks (free-riding).

    python -m smallgroup.robust            # the frozen run: 200 worlds x {baseline, tight_2} x {ai, oracle}
"""
from __future__ import annotations

import argparse
import csv
import gzip
import os
import time
from multiprocessing import Pool

import numpy as np

from . import ballots as bl, rules, world as wd
from .conditions import params
from .run import build_agendas, RAW

N_WORLDS = 200
SAMPLES = 40
CONDS = ("baseline", "tight_2")
AGENDAS = ("ai", "oracle")
STAB_RULES = ("mes_pilot", "mes_add1u", "mes_u", "greedy_av", "greedy_per_cost", "phragmen")
MANIP_RULES = ("mes_pilot", "mes_u", "greedy_av", "greedy_per_cost", "phragmen")   # Add1U is left out: too slow to rerun for every ballot
MANIP_M = 10


def _setup(name, seed, base, aname):
    wp, ap, hp, bp = params(name)
    world = wd.make_world(seed, wp, base)
    projects = build_agendas(world, base, seed, ap, hp)[aname]
    if not projects:
        return None
    S = wd.standalone(world, projects)
    T = bl.ticks(world, S, wd.rng_for(base, seed, "ticks" + aname), bp)
    return world, projects, T


def stability(args):
    name, seed, base, aname = args
    got = _setup(name, seed, base, aname)
    if got is None:
        return []
    world, projects, T = got
    costs = np.array([p.shown_cost for p in projects], dtype=float); B = world.p.budget
    r = wd.rng_for(base, seed, "stab" + aname)
    n, m = T.shape
    rate = T.mean(axis=1, keepdims=True)
    variants: dict[str, list[np.ndarray]] = {}
    for phi in (0.05, 0.10, 0.25):
        variants[f"noise_{int(phi * 100):02d}"] = [np.where(r.random((n, m)) < phi, r.random((n, m)) < rate, T) for _ in range(SAMPLES)]
    for keep in (12, 9):
        k = max(1, round(n * keep / 15))
        variants[f"drop_to_{keep}"] = [T[np.sort(r.choice(n, k, replace=False))] for _ in range(SAMPLES)]
    rows = []
    for rname in STAB_RULES:
        rule = rules.TICK_RULES[rname]
        base_out = rule(list(costs), T, B) > 0
        for vname, Ts in variants.items():
            outs = np.array([rule(list(costs), Tv, B) > 0 for Tv in Ts])
            p = outs.mean(axis=0)
            ent = -(p * np.log2(np.clip(p, 1e-12, 1)) + (1 - p) * np.log2(np.clip(1 - p, 1e-12, 1)))
            kept = (outs & base_out[None, :]) @ costs / max(1.0, float(base_out @ costs))
            rows.append({"condition": name, "world": seed, "agenda": aname, "rule": rname, "variant": vname,
                         "p_change": float((outs != base_out[None, :]).any(axis=1).mean()),
                         "kept_cost": float(kept.mean()), "entropy": float(ent.mean())})
    return rows


def manipulation(args):
    name, seed, base, aname = args
    got = _setup(name, seed, base, aname)
    if got is None:
        return []
    world, projects, T = got
    if len(projects) > MANIP_M:
        keep = sorted(sorted(range(len(projects)), key=lambda j: (-T[:, j].sum(), projects[j].shown_cost, j))[:MANIP_M])
        projects = [projects[j] for j in keep]; T = T[:, keep]
    costs = [p.shown_cost for p in projects]; B = world.p.budget
    n, m = T.shape
    all_ballots = ((np.arange(1 << m)[:, None] >> np.arange(m)) & 1).astype(bool)
    rows = []
    for rname in MANIP_RULES:
        rule = rules.TICK_RULES[rname]
        cache: dict[bytes, np.ndarray] = {}

        def util(Tv):
            key = np.packbits(Tv).tobytes()
            if key not in cache:
                cache[key] = wd.utilities(world, projects, rule(costs, Tv, B))
            return cache[key]

        u0 = util(T)
        gains, drop_gains, harm = np.zeros(n), np.zeros(n), np.zeros(n)
        for i in range(n):
            best, best_others = 0.0, 0.0
            mine = T[i].copy()
            for b in all_ballots:
                if (b == mine).all():
                    continue
                Tv = T.copy(); Tv[i] = b
                u = util(Tv)
                g = u[i] - u0[i]
                if g > best + 1e-9:
                    best, best_others = g, (u.sum() - u[i]) - (u0.sum() - u0[i])
                if g > drop_gains[i] + 1e-9 and not (b & ~mine).any():      # only removes ticks
                    drop_gains[i] = g
            gains[i], harm[i] = best, best_others
        top = int(np.argmax(gains))
        rows.append({"condition": name, "world": seed, "agenda": aname, "rule": rname, "m": m,
                     "any_gain": float(gains.max() > 1e-9), "share_can_gain": float((gains > 1e-9).mean()),
                     "max_gain": float(gains.max()), "mean_gain_all": float(gains.mean()),
                     "any_drop_gain": float(drop_gains.max() > 1e-9), "share_drop_gain": float((drop_gains > 1e-9).mean()),
                     "others_change_top": float(harm[top]) if gains[top] > 1e-9 else 0.0,
                     "honest_welfare": float(u0.mean())})
    return rows


def _write(path, rows):
    if not rows:
        return
    with gzip.open(path, "wt", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        for r in rows:
            w.writerow({k: (f"{v:.6g}" if isinstance(v, float) else v) for k, v in r.items()})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--worlds", type=int, default=N_WORLDS)
    ap.add_argument("--procs", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    ap.add_argument("--dev", action="store_true")
    a = ap.parse_args()
    base = wd.DEV_SEED if a.dev else wd.BASE_SEED
    out = os.path.join(os.path.dirname(RAW), "dev") if a.dev else RAW
    os.makedirs(out, exist_ok=True)
    jobs = [(c, s, base, g) for c in CONDS for g in AGENDAS for s in range(a.worlds)]
    for label, fn in (("stability", stability), ("manipulation", manipulation)):
        t0 = time.time()
        with Pool(a.procs) as pool:
            rows = [r for chunk in pool.map(fn, jobs, chunksize=4) for r in chunk]
        _write(os.path.join(out, f"_{label}.csv.gz"), rows)
        print(f"{label}: {len(rows)} rows, {time.time() - t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
