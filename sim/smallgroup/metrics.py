"""
The measures. All "truth" measures are computed from the world model and the businesses' hidden needs, never from
a rule's own account of itself. Ballot measures are the ones the participatory budgeting literature reports, which
see only the ballots. Definitions are frozen in PREREGISTRATION.md, section 5.
"""
from __future__ import annotations

import numpy as np

from .world import World, Project, utilities, waste


def gini(x: np.ndarray) -> float:
    x = np.sort(np.asarray(x, dtype=float))
    if x.sum() <= 0:
        return 0.0
    n = len(x)
    return float((2 * np.arange(1, n + 1) - n - 1).dot(x) / (n * x.sum()))


def ejr_plus_violations(costs, T: np.ndarray, funded: np.ndarray, budget: float) -> int:
    """EJR+ up to any project for tick ballots with cost satisfaction (Brill and Peters 2023). An unfunded project p
    is a violation when some group N' of voters who all ticked p has, for every member i,
    cost(funded projects i ticked) + cost(p) <= |N'| * budget / n. Returns the number of such projects.
    For each p it is enough to test the t least-satisfied supporters for every t, so the check is exact."""
    n, m = T.shape
    if n == 0:
        return 0
    costs = np.asarray(costs, dtype=float)
    sat = (T * (costs * (funded > 0))[None, :]).sum(axis=1)
    count = 0
    for p in range(m):
        if funded[p] > 0:
            continue
        s_sorted = np.sort(sat[T[:, p]])
        for t in range(1, len(s_sorted) + 1):
            if s_sorted[t - 1] + costs[p] <= t * budget / n + 1e-9:
                count += 1
                break
    return count


def power_inequality(costs, T: np.ndarray, funded: np.ndarray, budget: float) -> float:
    """Faliszewski et al. 2023: a voter's share is, over funded projects it ticked, cost / number of supporters;
    power inequality is the mean absolute gap between a voter's share and budget/n, in units of budget/n."""
    n = T.shape[0]
    count = np.maximum(1, T.sum(axis=0))
    share = (T * ((np.asarray(costs, dtype=float) * (funded > 0)) / count)[None, :]).sum(axis=1)
    return float(np.abs(share - budget / n).mean() * n / budget)


def score(world: World, projects: list[Project], amounts: np.ndarray, T: np.ndarray | None, voters: np.ndarray,
          oracle: dict, agenda_best: dict) -> dict:
    """One row of measures for one decided plan. `T` is the ticks of the voters (rows in the order of
    np.where(voters)), or None for a points ballot."""
    n = world.n
    amounts = np.asarray(amounts, dtype=float)
    u = utilities(world, projects, amounts)
    kworst = max(1, int(round(n * 0.2)))
    floor = float(np.sort(u)[:kworst].mean())
    budget = world.p.budget
    row = {
        "m": len(projects),
        "n_voters": int(voters.sum()),
        "n_funded": int((amounts > 0).sum()),
        "welfare": float(u.mean()),
        "welfare_ratio": float(u.sum() / oracle["welfare"]) if oracle["welfare"] > 0 else np.nan,
        "agg_eff": float(u.sum() / agenda_best["welfare"]) if agenda_best["welfare"] > 0 else np.nan,
        "agenda_eff": float(agenda_best["welfare"] / oracle["welfare"]) if oracle["welfare"] > 0 else np.nan,
        "floor": floor,
        "floor_ratio": float(floor / oracle["floor"]) if oracle["floor"] > 0 else np.nan,
        "zero_share": float((u < 1e-9).mean()),
        "gini": gini(u),
        "u_minority": float(u[world.minority].mean()),
        "u_majority": float(u[~world.minority].mean()),
        "u_voters": float(u[voters].mean()),
        "u_nonvoters": float(u[~voters].mean()) if (~voters).any() else np.nan,
        "spent_share": float(amounts.sum() / budget),
        "waste_share": float(waste(projects, amounts) / budget),
        "welfare_prop": float(utilities(world, projects, amounts, proportional=True).mean()),
    }
    row["_u"] = u
    if T is not None and T.shape[0] > 0 and len(projects) > 0:
        funded = amounts > 0
        costs = np.array([pr.shown_cost for pr in projects], dtype=float)
        got = (T & funded[None, :])
        ticked_any = T.any(axis=1)
        row["exclusion"] = float((~got.any(axis=1) & ticked_any).sum() / max(1, ticked_any.sum()))
        row["cost_sat"] = float((got * costs[None, :]).sum(axis=1).mean() / budget)
        row["card_sat"] = float(got.sum(axis=1).mean())
        row["ejr_viol"] = ejr_plus_violations(costs, T, funded, budget)
        row["power_ineq"] = power_inequality(costs, T, funded, budget)
    return row
