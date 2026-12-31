"""
Ways of deciding. Tick rules take a boolean ballot matrix (voters x projects); points rules take 100-point ballots.

The pilot's own code is called wherever it exists:
  mes_pilot        publicbank.tick_ballot._pure_equal_shares   (PR 29: pure Equal Shares over ticks, no completion)
  points_*         publicbank.cns_allocate                     (main: the 100-point ballot's four rules)
Everything else is a baseline written here, with tests in sim/tests.

Every tick rule breaks ties the way the pilot does: more supporters first, then cheaper, then list order.
Amounts are rupees. Tick rules fund a project at its shown cost or not at all.
"""
from __future__ import annotations

import os
import sys
import tempfile

import numpy as np

_NODE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "node")
if _NODE not in sys.path:
    sys.path.insert(0, _NODE)
os.environ.setdefault("PB_DB", os.path.join(tempfile.mkdtemp(), "sim.sqlite"))
os.environ.setdefault("PB_TWIN_WARM", "0")

from publicbank import tick_ballot, cns_allocate as alloc  # noqa: E402


# ----------------------------------------------------------------------------
# tick rules
# ----------------------------------------------------------------------------
def _pilot_inputs(costs, T):
    props = [{"id": f"p{j:02d}", "title": f"p{j:02d}", "ideal_paise": int(c) * 100} for j, c in enumerate(costs)]
    ballots = [{"member_id": f"m{i:02d}", "picks": [f"p{j:02d}" for j in np.where(T[i])[0]]} for i in range(T.shape[0])]
    return props, ballots


def mes_pilot(costs, T, budget, with_receipts: bool = False):
    """The pilot's rule, by the pilot's code. Every voter gets an equal share of the fund; a project is bought when
    its supporters can cover it between them; whatever the shares cannot buy stays unspent."""
    m = len(costs)
    if T.shape[0] == 0 or m == 0:
        return (np.zeros(m), {}) if with_receipts else np.zeros(m)
    props, ballots = _pilot_inputs(costs, T)
    amounts, receipts, _unspent, _ = tick_ballot._pure_equal_shares(props, ballots, int(budget) * 100)
    out = np.array([amounts[p["id"]] / 100 for p in props])
    return (out, receipts) if with_receipts else out


def _order(costs, T):
    count = T.sum(axis=0)
    return sorted(range(len(costs)), key=lambda j: (-count[j], costs[j], j)), count


def _fill(costs, T, budget, amounts):
    """Utilitarian completion: add the most-ticked unfunded projects that still fit."""
    order, count = _order(costs, T)
    left = budget - amounts.sum()
    for j in order:
        if amounts[j] == 0 and count[j] > 0 and costs[j] <= left:
            amounts[j] = costs[j]; left -= costs[j]
    return amounts


def mes_add1u(costs, T, budget, step: int = 500, fill: bool = True):
    """Equal Shares with the completion used in practice (Add1U): rerun with every voter's share raised a step at a
    time until the next step would overspend the real fund, then add the most-ticked projects that still fit.
    The published method raises shares by one currency unit; `step` rupees per voter is used here to keep runs short."""
    n, m = T.shape
    if n == 0 or m == 0:
        return np.zeros(m)
    best = mes_pilot(costs, T, budget)
    virtual = budget
    affordable_total = sum(c for j, c in enumerate(costs) if T[:, j].any())
    while best.sum() < min(budget, affordable_total):
        virtual += step * n
        nxt = mes_pilot(costs, T, virtual)
        if nxt.sum() > budget:
            break
        best = nxt
        if virtual > 50 * budget:
            break
    return _fill(costs, T, budget, best.copy()) if fill else best


def mes_add1(costs, T, budget, step: int = 500):
    """Add1 without the final fill: what is left after the share-raising stays unspent."""
    return mes_add1u(costs, T, budget, step, fill=False)


def mes_u(costs, T, budget):
    """Pure Equal Shares, then the most-ticked projects that still fit (utilitarian completion only)."""
    if T.shape[0] == 0 or len(costs) == 0:
        return np.zeros(len(costs))
    return _fill(costs, T, budget, mes_pilot(costs, T, budget).copy())


def mes_generic(costs, T, budget, score: bool = False):
    """Equal Shares written out here in plain floats, so the count-utility version the academic literature also
    studies can be run (`score=True`: each supporter values a project at 1, so cheap projects are favoured; the
    pilot and the deployed city versions use cost utilities, which favour by supporter count). With score=False
    this must agree with the pilot's code; sim/tests checks that it does."""
    n, m = T.shape
    amounts = np.zeros(m)
    if n == 0 or m == 0:
        return amounts
    bal = np.full(n, float(int(budget) * 100 // n)) / 100.0
    count = T.sum(axis=0)
    left = [j for j in range(m) if count[j] > 0 and costs[j] > 0]
    while left:
        best = None
        for j in left:
            sup = np.where(T[:, j] & (bal > 1e-9))[0]
            if bal[sup].sum() < costs[j] - 1e-6:
                continue
            b = np.sort(bal[sup]); k = len(b); prefix = 0.0; x = None
            for t in range(k):
                if costs[j] - prefix <= b[t] * (k - t) + 1e-9:
                    x = (costs[j] - prefix) / (k - t); break
                prefix += b[t]
            key = (round(x if score else x / costs[j], 9), -count[j], costs[j], j)
            if best is None or key < best[0]:
                best = (key, j, x, sup)
        if best is None:
            break
        _, j, x, sup = best
        bal[sup] -= np.minimum(bal[sup], x)
        amounts[j] = costs[j]; left.remove(j)
    return amounts


def mes_score_u(costs, T, budget):
    """Count-utility Equal Shares, then filled by ticks per rupee (the matching utilitarian completion)."""
    amounts = mes_generic(costs, T, budget, score=True)
    count = T.sum(axis=0); left = budget - amounts.sum()
    for j in sorted(range(len(costs)), key=lambda j: (-count[j] / costs[j], -count[j], costs[j], j)):
        if amounts[j] == 0 and count[j] > 0 and costs[j] <= left:
            amounts[j] = costs[j]; left -= costs[j]
    return amounts


def greedy_av(costs, T, budget):
    """The usual city rule: most ticks first, skip what no longer fits."""
    amounts = np.zeros(len(costs))
    return _fill(costs, T, budget, amounts)


def greedy_per_cost(costs, T, budget):
    """Most ticks per rupee first, skip what no longer fits."""
    count = T.sum(axis=0)
    order = sorted(range(len(costs)), key=lambda j: (-count[j] / costs[j], -count[j], costs[j], j))
    amounts = np.zeros(len(costs)); left = budget
    for j in order:
        if count[j] > 0 and costs[j] <= left:
            amounts[j] = costs[j]; left -= costs[j]
    return amounts


def majority(costs, T, budget):
    """Only ideas that more than half of the voters ticked, most ticks first, while they fit."""
    order, count = _order(costs, T)
    amounts = np.zeros(len(costs)); left = budget
    for j in order:
        if count[j] * 2 > T.shape[0] and costs[j] <= left:
            amounts[j] = costs[j]; left -= costs[j]
    return amounts


def phragmen(costs, T, budget):
    """Sequential Phragmen: voters earn money at the same steady rate; a project is bought the moment its supporters
    hold its cost between them, and they pay all they hold. Stops when the next project would overspend the fund."""
    n, m = T.shape
    amounts = np.zeros(m); bal = np.zeros(n); spent = 0.0
    count = T.sum(axis=0)
    left = [j for j in range(m) if count[j] > 0]
    while left:
        best = None
        for j in left:
            t = max(0.0, (costs[j] - bal[T[:, j]].sum()) / count[j])
            key = (round(t, 9), -count[j], costs[j], j)
            if best is None or key < best[0]:
                best = (key, j, t)
        _, j, t = best
        if spent + costs[j] > budget + 1e-9:
            break
        bal += t
        bal[T[:, j]] = 0.0
        amounts[j] = costs[j]; spent += costs[j]
        left.remove(j)
    return amounts


def random_fit(costs, T, budget, rng):
    """A floor to compare against: projects in random order, each added if it fits."""
    amounts = np.zeros(len(costs)); left = budget
    for j in rng.permutation(len(costs)):
        if costs[j] <= left:
            amounts[j] = costs[j]; left -= costs[j]
    return amounts


TICK_RULES = {
    "mes_pilot": mes_pilot,
    "mes_add1": mes_add1,
    "mes_add1u": mes_add1u,
    "mes_u": mes_u,
    "mes_score_u": mes_score_u,
    "greedy_av": greedy_av,
    "greedy_per_cost": greedy_per_cost,
    "phragmen": phragmen,
    "majority": majority,
}


# ----------------------------------------------------------------------------
# points rules: the pilot's allocator (publicbank.cns_allocate), as core.compute_plans calls it
# ----------------------------------------------------------------------------
def _alloc_inputs(costs, mins, P, budget):
    props = [alloc.Proposal(f"p{j:02d}", f"p{j:02d}", float(mins[j]), float(costs[j])) for j in range(len(costs))]
    people = [f"m{i:02d}" for i in range(P.shape[0])]
    return props, people, P.astype(float), float(min(budget, sum(costs)))   # core clamps the budget to the sum of ideals


def points_mes(costs, mins, P, budget):
    """The live default: Equal Shares over points with the allocator's completion step (part-funding allowed)."""
    props, people, S, b = _alloc_inputs(costs, mins, P, budget)
    if S.shape[0] == 0 or S.sum() == 0:
        return np.zeros(len(costs))
    plan = alloc.mes(props, people, S, b, True)
    return np.array([plan.amounts[p.id] for p in props])


def points_opt(obj: str):
    def rule(costs, mins, P, budget):
        props, people, S, b = _alloc_inputs(costs, mins, P, budget)
        if S.shape[0] == 0 or S.sum() == 0:
            return np.zeros(len(costs))
        if all(x == 0 for x in mins):
            # With no minimums the full set contains every other set's plans, so one solve gives the allocator's
            # optimum without its 2^m loop (checked against alloc.optimise in sim/tests).
            y = np.ones(len(costs), dtype=bool)
            _, x = alloc._solve_subset(obj, y, np.zeros(len(costs)), np.array(costs, dtype=float), props, S, b)
            return np.zeros(len(costs)) if x is None else np.round(np.asarray(x), 2)
        plan = alloc.optimise(obj, props, people, S, b, True)
        return np.array([plan.amounts.get(p.id, 0.0) for p in props])
    rule.__name__ = f"points_{obj}"
    return rule


POINTS_RULES = {
    "points_mes": points_mes,
    "points_utilitarian": points_opt("utilitarian"),
    "points_maximin": points_opt("maximin"),
    "points_nash": points_opt("nash"),
}
