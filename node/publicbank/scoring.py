"""
Scoring forecasts: the arithmetic audit runs, with nothing in it that knows about a database or a model.

A forecast is a row {"source", "question", "proposal", "node", "p"}: who made it (twin, owner, a rule), which yes-or-no
question, about which proposal and which business, and the chance of yes. An outcome is 0 or 1 under the key
(question, proposal, node). Everything here takes those two things and returns plain numbers, so anyone can rerun it on
the revealed forecasts and the published outcomes and get the same table. The plan these functions carry out is
notes/forecast-scoring-plan.md; change neither without the other.

What matters most in a small pilot is in `paired`: outcomes about one purchase move together (if it arrives late,
every business using it answers no), so the unit that is resampled is the proposal, not the answer, and the smallest
p-value a sign test could ever give with that many proposals is reported beside the result.
"""
from __future__ import annotations

import itertools
import math
import random
from collections import defaultdict

LO, HI = 0.02, 0.98      # no forecast is sealed outside these: a 0 or a 1 from fifteen businesses' words is not knowledge


def clip(p: float, lo: float = LO, hi: float = HI) -> float:
    return min(hi, max(lo, float(p)))


def logit(p: float) -> float:
    p = clip(p, 1e-6, 1 - 1e-6)
    return math.log(p / (1 - p))


def expit(x: float) -> float:
    return 1 / (1 + math.exp(-x)) if x >= 0 else math.exp(x) / (1 + math.exp(x))


def aggregate(ps: list[float], how: str = "logodds") -> float:
    """Several runs of one forecast, as one number. `logodds` is the mean in log-odds (the geometric mean of odds), which
    keeps a confident minority from being averaged toward the middle; `mean` and `median` are there to compare."""
    ps = [clip(p) for p in ps]
    if not ps:
        raise ValueError("nothing to aggregate")
    if how == "mean":
        return clip(sum(ps) / len(ps))
    if how == "median":
        s = sorted(ps); m = len(s) // 2
        return clip(s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2)
    if how == "logodds":
        return clip(expit(sum(logit(p) for p in ps) / len(ps)))
    raise ValueError(how)


def brier(p: float, y: int) -> float:
    return (float(p) - y) ** 2


def logscore(p: float, y: int) -> float:
    """The negative log of the chance given to what happened (lower is better; 0.693 for a constant 50%)."""
    p = clip(p)
    return -math.log(p if y else 1 - p)


def _key(f: dict) -> tuple:
    return (f["question"], f["proposal"], f["node"])


def _by_source(forecasts: list[dict], outcomes: dict, questions=None) -> dict[str, dict[tuple, float]]:
    out: dict[str, dict[tuple, float]] = defaultdict(dict)
    for f in forecasts:
        k = _key(f)
        if k in outcomes and (questions is None or f["question"] in questions):
            out[f["source"]][k] = float(f["p"])
    return out


def combine(forecasts: list[dict], a: str, b: str, name: str) -> list[dict]:
    """A derived forecast: the plain mean of two sources wherever both forecast the same thing. Never sealed, because it
    is fixed by the two that are."""
    pa = {_key(f): f for f in forecasts if f["source"] == a}
    return [{"source": name, "question": f["question"], "proposal": f["proposal"], "node": f["node"], "p": (f["p"] + pa[_key(f)]["p"]) / 2}
            for f in forecasts if f["source"] == b and _key(f) in pa]


def table(forecasts: list[dict], outcomes: dict, questions=None) -> list[dict]:
    """One row per source: how many of its forecasts have an outcome, its mean Brier and log score, its mean forecast,
    and how often yes happened on the pairs it covered. Sources cover different pairs (owners forecast only what they
    ticked), so rows are comparable only through `paired`."""
    rows = []
    for src, ps in sorted(_by_source(forecasts, outcomes, questions).items()):
        n = len(ps)
        ys = [outcomes[k] for k in ps]
        rows.append({"source": src, "n": n, "proposals": len({k[1] for k in ps}), "businesses": len({k[2] for k in ps}),
                     "brier": sum(brier(p, outcomes[k]) for k, p in ps.items()) / n,
                     "log": sum(logscore(p, outcomes[k]) for k, p in ps.items()) / n,
                     "mean_forecast": sum(ps.values()) / n, "yes_rate": sum(ys) / n})
    return rows


def min_sign_p(clusters: int) -> float:
    """The smallest two-sided p-value an exact sign-flip test can return with this many clusters: 2 / 2^clusters."""
    return min(1.0, 2 / 2 ** clusters) if clusters else 1.0


def paired(forecasts: list[dict], outcomes: dict, a: str, b: str, cluster: str = "proposal", questions=None, boot: int = 10000, seed: int = 1) -> dict | None:
    """Source a against source b on exactly the pairs both forecast. `diff` is a's mean Brier minus b's (negative: a was
    better). The interval is a bootstrap that resamples whole clusters (proposals by default, or businesses with
    cluster="node"); the p-value is an exact sign-flip test on the per-cluster sums when there are at most sixteen
    clusters, else a sampled one. With two clusters the p-value cannot be below 0.5 whatever happened; `min_p` says so."""
    by = _by_source(forecasts, outcomes, questions)
    common = sorted(set(by.get(a, {})) & set(by.get(b, {})))
    if not common:
        return None
    idx = 1 if cluster == "proposal" else 2
    per: dict[str, list[float]] = defaultdict(list)
    for k in common:
        per[k[idx]].append(brier(by[a][k], outcomes[k]) - brier(by[b][k], outcomes[k]))
    names = sorted(per)
    n = len(common)
    diff = sum(sum(v) for v in per.values()) / n
    rng = random.Random(seed)
    draws = []
    for _ in range(boot if len(names) > 1 else 0):
        pick = [per[rng.choice(names)] for _ in names]
        m = sum(len(v) for v in pick)
        draws.append(sum(sum(v) for v in pick) / m)
    draws.sort()
    ci = (draws[int(0.025 * len(draws))], draws[min(len(draws) - 1, int(0.975 * len(draws)))]) if draws else (None, None)
    sums = [sum(per[c]) for c in names]
    obs = abs(sum(sums))
    if len(sums) <= 16:
        flips = list(itertools.product((1, -1), repeat=len(sums)))
        p = sum(1 for s in flips if abs(sum(x * y for x, y in zip(s, sums))) >= obs - 1e-12) / len(flips)
    else:
        hits = sum(1 for _ in range(boot) if abs(sum(x * rng.choice((1, -1)) for x in sums)) >= obs - 1e-12)
        p = (hits + 1) / (boot + 1)
    return {"a": a, "b": b, "n": n, "clusters": len(names), "cluster": cluster, "diff": diff, "ci95": ci, "p": p, "min_p": min_sign_p(len(names)),
            "a_brier": sum(brier(by[a][k], outcomes[k]) for k in common) / n, "b_brier": sum(brier(by[b][k], outcomes[k]) for k in common) / n,
            "a_better_in": sum(1 for s in sums if s < 0), "skill": 1 - (sum(brier(by[a][k], outcomes[k]) for k in common) / max(1e-12, sum(brier(by[b][k], outcomes[k]) for k in common)))}


def calibration(forecasts: list[dict], outcomes: dict, source: str, edges=(0.0, 0.2, 0.4, 0.6, 0.8, 1.0001), questions=None) -> list[dict]:
    """Of the things this source put at about 70%, how many happened? One row per band that holds any forecast."""
    ps = _by_source(forecasts, outcomes, questions).get(source, {})
    out = []
    for lo, hi in zip(edges, edges[1:]):
        ks = [k for k, p in ps.items() if lo <= p < hi]
        if ks:
            out.append({"from": lo, "to": min(hi, 1.0), "n": len(ks), "mean_forecast": sum(ps[k] for k in ks) / len(ks), "yes_rate": sum(outcomes[k] for k in ks) / len(ks)})
    return out


def misses(forecasts: list[dict], outcomes: dict, source: str, top: int = 10) -> list[dict]:
    """The source's worst forecasts, worst first: where the written reasons are read against what happened."""
    rows = [dict(f, outcome=outcomes[_key(f)], brier=brier(f["p"], outcomes[_key(f)])) for f in forecasts if f["source"] == source and _key(f) in outcomes]
    return sorted(rows, key=lambda r: -r["brier"])[:top]


# A forecaster can be checked before any outcome exists: some answers cannot both be true. (question that needs, question
# it needs, hard). Hard: a thing not bought and working at one month was not used at one month. Soft: still using at three
# months without having used it at one is possible, so it is only counted when the gap is wide.
IMPLIES = (("used_1m", "bought_1m", True), ("using_3m", "used_1m", False), ("helped_3m", "using_3m", False), ("again_3m", "helped_3m", False))
SOFT_GAP = 0.15


def coherence(forecasts: list[dict], source: str) -> dict:
    """Forecasts that contradict each other, with no outcomes needed. `hard` breaks logic; `soft` is a gap wider than
    SOFT_GAP where one answer would normally need the other."""
    by: dict[tuple, dict[str, float]] = defaultdict(dict)
    for f in forecasts:
        if f["source"] == source:
            by[(f["proposal"], f["node"])][f["question"]] = float(f["p"])
    hard, soft, checked = [], [], 0
    for pair, qs in by.items():
        for needs, needed, is_hard in IMPLIES:
            if needs in qs and needed in qs:
                checked += 1
                gap = qs[needs] - qs[needed]
                if is_hard and gap > 1e-9:
                    hard.append({"proposal": pair[0], "node": pair[1], "higher": needs, "than": needed, "gap": gap})
                elif not is_hard and gap > SOFT_GAP:
                    soft.append({"proposal": pair[0], "node": pair[1], "higher": needs, "than": needed, "gap": gap})
    return {"source": source, "checked": checked, "hard": hard, "soft": soft}


def fit_platt(ps: list[float], ys: list[int], steps: int = 400, lr: float = 0.5, ridge: float = 0.05) -> tuple[float, float]:
    """A correction of confidence fitted on resolved forecasts: p' = expit(a * logit(p) + b). a > 1 stretches forecasts
    away from the middle, a < 1 pulls them in. Shrunk toward no correction (a=1, b=0) so thirty results cannot produce a
    wild one. The scoring plan says when this may be used: never on the forecasts it was fitted on."""
    a, b = 1.0, 0.0
    xs = [logit(p) for p in ps]
    n = max(1, len(xs))
    for _ in range(steps):
        ga = gb = 0.0
        for x, y in zip(xs, ys):
            e = expit(a * x + b) - y
            ga += e * x; gb += e
        a -= lr * (ga / n + ridge * (a - 1)); b -= lr * (gb / n + ridge * b)
    return a, b


def apply_platt(p: float, ab: tuple[float, float]) -> float:
    return clip(expit(ab[0] * logit(p) + ab[1]))


def report(forecasts: list[dict], outcomes: dict, twin: str = "twin", against=("rule_fixed", "rule_ticked", "owner", "twin_owner_mean"), questions=None) -> dict:
    """The whole comparison the plan names, in one object."""
    fs = list(forecasts)
    if any(f["source"] == "owner" for f in fs) and not any(f["source"] == "twin_owner_mean" for f in fs):
        fs += combine(fs, twin, "owner", "twin_owner_mean")
    out = {"n_outcomes": len({_key(f) for f in fs if _key(f) in outcomes}), "table": table(fs, outcomes, questions), "pairs": [], "calibration": {},
           "coherence": coherence(fs, twin), "misses": misses(fs, outcomes, twin)}
    for other in against:
        for cl in ("proposal", "node"):
            r = paired(fs, outcomes, twin, other, cl, questions)
            if r:
                out["pairs"].append(r)
    for src in {f["source"] for f in fs}:
        out["calibration"][src] = calibration(fs, outcomes, src, questions=questions)
    return out


def text(rep: dict) -> str:
    """The report as plain lines, for a terminal or a note."""
    lines = [f"{rep['n_outcomes']} forecast-outcome pairs.", "", f"{'source':<18}{'n':>5}{'ideas':>7}{'Brier':>8}{'log':>8}{'mean p':>8}{'yes':>7}"]
    for r in rep["table"]:
        lines.append(f"{r['source']:<18}{r['n']:>5}{r['proposals']:>7}{r['brier']:>8.3f}{r['log']:>8.3f}{r['mean_forecast']:>8.2f}{r['yes_rate']:>7.2f}")
    lines.append("")
    for r in rep["pairs"]:
        ci = "no interval (one cluster)" if r["ci95"][0] is None else f"95% interval {r['ci95'][0]:+.3f} to {r['ci95'][1]:+.3f}"
        lines.append(f"{r['a']} minus {r['b']}: {r['diff']:+.3f} on {r['n']} pairs in {r['clusters']} {r['cluster']} clusters; {ci}; "
                     f"sign test p={r['p']:.3f} (cannot be below {max(r["min_p"], 0.001):.3f} with {r["clusters"]})")
    c = rep["coherence"]
    lines += ["", f"coherence of {c['source']}: {len(c['hard'])} hard and {len(c['soft'])} soft contradictions in {c['checked']} checks"]
    return "\n".join(lines)
