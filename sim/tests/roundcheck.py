"""Added after the freeze (DEVIATIONS.md item 3): the pilot's paise-floored Equal Shares against exact shares, on the frozen worlds.
Run from sim/:  PYTHONPATH=. python tests/roundcheck.py baseline tight_2 n_30"""
import sys, numpy as np
from multiprocessing import Pool
from smallgroup import rules, world as wd, ballots as bl
from smallgroup.conditions import params
from smallgroup.run import build_agendas

def exact(costs, T, budget):
    n, m = T.shape; amounts = np.zeros(m)
    bal = np.full(n, budget / n); count = T.sum(axis=0)
    left = [j for j in range(m) if count[j] > 0]
    while left:
        best = None
        for j in left:
            sup = np.where(T[:, j] & (bal > 1e-9))[0]
            if bal[sup].sum() < costs[j] - 1e-6: continue
            b = np.sort(bal[sup]); k = len(b); prefix = 0.0
            for t in range(k):
                if costs[j] - prefix <= b[t] * (k - t) + 1e-6:
                    x = (costs[j] - prefix) / (k - t); break
                prefix += b[t]
            key = (round(x / costs[j], 9), -count[j], costs[j], j)
            if best is None or key < best[0]: best = (key, j, x, sup)
        if best is None: break
        _, j, x, sup = best
        bal[sup] -= np.minimum(bal[sup], x); amounts[j] = costs[j]; left.remove(j)
    return amounts

def one(a):
    name, seed = a
    wp, ap, hp, bp = params(name); world = wd.make_world(seed, wp)
    voters = bl.who_votes(world, wd.rng_for(wd.BASE_SEED, seed, "turnout"), bp)
    out = []
    for aname, projects in build_agendas(world, wd.BASE_SEED, seed, ap, hp).items():
        if not projects: continue
        S = wd.standalone(world, projects)
        T = bl.ticks(world, S, wd.rng_for(wd.BASE_SEED, seed, "ticks" + aname), bp)[voters]
        c = [p.shown_cost for p in projects]
        a1, a2 = rules.mes_pilot(c, T, wp.budget), exact(c, T, wp.budget)
        out.append((aname, int(not np.array_equal(a1 > 0, a2 > 0)), a1.sum() / wp.budget, a2.sum() / wp.budget,
                    wd.utilities(world, projects, a1).mean(), wd.utilities(world, projects, a2).mean()))
    return out

if __name__ == "__main__":
    for name in sys.argv[1:]:
        with Pool(4) as p: rows = [r for ch in p.map(one, [(name, s) for s in range(1000)], chunksize=25) for r in ch]
        for ag in ("oracle", "human", "ai", "both"):
            v = [r for r in rows if r[0] == ag]
            print(name, ag, "worlds", len(v), "outcome differs in", sum(r[1] for r in v), "| spent pilot %.4f exact %.4f | mean utility pilot %.4f exact %.4f" % tuple(np.mean([r[i] for r in v]) for i in (2, 3, 4, 5)))
