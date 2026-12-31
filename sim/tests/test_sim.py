"""Checks for the simulation's own code. Run: python sim/tests/test_sim.py (from the repository root or sim/)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np  # noqa: E402

from smallgroup import rules, world as wd, agenda as ag, ballots as bl, metrics  # noqa: E402
from smallgroup.rules import alloc  # noqa: E402

rng = np.random.default_rng(7)

# 1. every tick rule stays within the fund, funds whole projects only, and never funds an unticked project
for trial in range(300):
    n, m = int(rng.integers(1, 16)), int(rng.integers(1, 13))
    costs = [int(c) for c in rng.integers(5, 300, m) * 1000]
    T = rng.random((n, m)) < rng.uniform(0.1, 0.7)
    B = int(rng.integers(50, 900)) * 1000
    for name, rule in rules.TICK_RULES.items():
        a = rule(costs, T, B)
        assert a.sum() <= B + 1e-6, (name, a.sum(), B)
        assert all(x == 0 or x == c for x, c in zip(a, costs)), name
        assert all(a[j] == 0 for j in range(m) if not T[:, j].any()), name
    # 2. the plain-float Equal Shares agrees with the pilot's integer-paise code under cost utilities
    assert np.array_equal(rules.mes_generic(costs, T, B) > 0, rules.mes_pilot(costs, T, B) > 0), trial
    # 3. completions only ever add to what pure Equal Shares... Add1 may change the set, but U-completion contains it
    pure, filled = rules.mes_pilot(costs, T, B), rules.mes_u(costs, T, B)
    assert all(filled[j] > 0 for j in range(m) if pure[j] > 0)
    # 4. pure Equal Shares over ticks with cost utilities never violates EJR+ up to any project
    assert metrics.ejr_plus_violations(costs, T, pure, B) == 0, trial
print("tick rules OK")

# 5. hand-checked cases
T = np.array([[1, 0], [1, 0], [1, 0], [0, 1]], dtype=bool)
assert list(rules.greedy_av([300, 100], T, 300)) == [300, 0]
assert list(rules.mes_pilot([300, 100], T, 400)) == [300, 100]          # each group buys its own
assert list(rules.majority([300, 100], T, 400)) == [300, 0]
assert list(rules.phragmen([300, 100], T, 400)) == [300, 100]
assert list(rules.mes_pilot([400, 100], T, 400)) == [0, 100]            # three shares of 100 cannot buy 400: money stays
assert list(rules.mes_u([400, 100], T, 400)) == [0, 100]
assert list(rules.mes_score_u([300, 100], T, 400)) == [300, 100]
print("hand cases OK")

# 6. with no minimums, one solve over the full set equals the allocator's own 2^m search
for trial in range(12):
    n, m = 6, 5
    costs = [int(c) for c in rng.integers(20, 200, m) * 1000]
    P = np.zeros((n, m), dtype=int)
    for i in range(n):
        w = rng.random(m) * (rng.random(m) < 0.6)
        if w.sum() == 0:
            w[0] = 1
        P[i] = np.round(100 * w / w.sum())
    B = int(sum(costs) * 0.6)
    props, people, S, b = rules._alloc_inputs(costs, [0] * m, P, B)
    for obj in ("utilitarian", "maximin"):
        full = alloc.optimise(obj, props, people, S, b, True)
        fast = rules.points_opt(obj)(costs, [0] * m, P, B)
        ref = np.array([full.amounts.get(p.id, 0.0) for p in props])
        A = S / np.array(costs, dtype=float)
        val = (lambda x: (A @ x).sum()) if obj == "utilitarian" else (lambda x: (A @ x).min())
        assert abs(val(ref) - val(fast)) <= 1e-6 * max(1.0, abs(val(ref))), (obj, val(ref), val(fast))
print("points shortcut OK")

# 7. the world: rows of need intensities sum to 1; a plan that buys every oracle project gives everyone utility 1
for seed in range(30):
    w = wd.make_world(seed, base=wd.DEV_SEED)
    assert np.allclose(w.W.sum(axis=1), 1)
    pr = wd.oracle_projects(w)
    u = wd.utilities(w, pr, np.array([p.true_cost for p in pr], dtype=float))
    assert np.allclose(u, 1), u
    assert np.allclose(wd.utilities(w, pr, np.zeros(len(pr))), 0)
    best = wd.oracle_best(w)
    if len(pr) <= 18:
        got = np.zeros(len(pr)); got[best["welfare_set"]] = [pr[j].true_cost for j in best["welfare_set"]]
        assert abs(wd.utilities(w, pr, got).sum() - best["welfare"]) < 1e-4
    # two projects for the same need do not count twice
    dup = [pr[0], pr[0]]
    assert np.allclose(wd.utilities(w, dup, np.array([pr[0].true_cost, pr[0].true_cost], dtype=float)),
                       wd.utilities(w, [pr[0]], np.array([pr[0].true_cost], dtype=float)))
    # no rule can beat the best set on its own agenda
    r1, r2 = wd.rng_for(wd.DEV_SEED, seed, "human"), wd.rng_for(wd.DEV_SEED, seed, "ai")
    for projects in (ag.human(w, r1), ag.ai(w, r2)):
        if not projects:
            continue
        S = wd.standalone(w, projects)
        Tk = bl.ticks(w, S, wd.rng_for(wd.DEV_SEED, seed, "t"), bl.BallotParams())
        top = wd.best_sets(w, projects, w.p.budget)["welfare"]
        for name, rule in rules.TICK_RULES.items():
            a = rule([p.shown_cost for p in projects], Tk, w.p.budget)
            assert wd.utilities(w, projects, a).sum() <= top + 1e-4, (name, seed)
print("world OK")
