"""
What a pilot of fifteen businesses can and cannot show about the twin's forecasts: a simulation, with no model in it.

The pilot's first round will fund a few proposals, each used by a few businesses, and ask each of those businesses four
yes-or-no questions about use. This draws that situation many times with a twin of known skill and asks how often the
scoring plan's comparison (twin against the fixed rule) comes out the right way, and how often it reaches the usual bar
for evidence.

The world: whether a business uses a purchase depends on a quality of the pairing that the twin can partly see (z), on
something about the purchase that hits every user alike and nobody can see beforehand (u: it arrived late, it is kept
in the wrong lane), and on chance. `skill` is the correlation between what the twin sees and z: 0 is a twin that knows
nothing about the businesses, 1 one that knows everything knowable. Both the twin and the rule are perfectly calibrated
here, which flatters both; `--rule-off` gives the rule the wrong base rate instead, as a rule picked by judgement may be.

    python experiments/forecasting/power.py            # the table in the scoring plan
"""
from __future__ import annotations

import argparse
import itertools
import math
import random

B = 1.2          # how much the pairing matters (in standard deviations of chance)
SHARED = 0.8     # how much a purchase's own luck matters to all of its users together
QUESTIONS = 4    # used at 1 month, using at 3, helped, would fund again: asked of the same business about the same purchase


def phi(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def one(rng, proposals: int, users: int, skill: float, base: float, rule_p: float | None) -> tuple[float, list[float]]:
    """One pilot. Returns the twin's mean Brier minus the rule's, and the per-proposal sums of that difference."""
    total = math.sqrt(1 + B * B + SHARED * SHARED)
    a = base * total                                       # so that the yes-rate is phi(base)
    rule = rule_p if rule_p is not None else phi(a / total)
    sums, n = [], 0
    for _ in range(proposals):
        u = rng.gauss(0, SHARED)
        s_c = 0.0
        for _ in range(users):
            z = rng.gauss(0, 1)
            seen = skill * z + math.sqrt(1 - skill * skill) * rng.gauss(0, 1)      # what the twin makes of the business
            twin = phi((a + B * skill * seen) / math.sqrt(1 + B * B * (1 - skill * skill) + SHARED * SHARED))
            for _ in range(QUESTIONS):
                y = 1 if a + B * z + u + rng.gauss(0, 1) > 0 else 0
                s_c += (twin - y) ** 2 - (rule - y) ** 2; n += 1
        sums.append(s_c)
    return sum(sums) / n, sums


def sign_p(sums: list[float]) -> float:
    obs = abs(sum(sums))
    if len(sums) > 12:                                     # normal approximation of the sign-flip distribution for many clusters
        sd = math.sqrt(sum(x * x for x in sums))
        return 2 * (1 - phi(obs / sd)) if sd else 1.0
    flips = itertools.product((1, -1), repeat=len(sums))
    hits = total = 0
    for f in flips:
        total += 1; hits += abs(sum(x * y for x, y in zip(f, sums))) >= obs - 1e-12
    return hits / total


def cell(proposals: int, users: int, skill: float, base: float, rule_p: float | None, sims: int, seed: int) -> dict:
    rng = random.Random(seed)
    diffs, better, sig = [], 0, 0
    for _ in range(sims):
        d, sums = one(rng, proposals, users, skill, base, rule_p)
        diffs.append(d); better += d < 0; sig += (d < 0 and sign_p(sums) <= 0.05)
    m = sum(diffs) / sims
    sd = math.sqrt(sum((d - m) ** 2 for d in diffs) / (sims - 1))
    return {"proposals": proposals, "users": users, "answers": proposals * users * QUESTIONS, "skill": skill, "true_diff": m, "sd": sd,
            "twin_looks_better": better / sims, "reaches_p05": sig / sims}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sims", type=int, default=4000); ap.add_argument("--users", type=int, default=5)
    ap.add_argument("--base", type=float, default=0.25, help="the yes-rate as a normal quantile: 0.25 is about 60 per cent")
    ap.add_argument("--rule-off", type=float, default=None, help="give the rule this fixed number instead of the true yes-rate")
    a = ap.parse_args()
    print(f"{a.users} businesses use each funded proposal, {QUESTIONS} questions each; yes-rate {phi(a.base):.0%}; rule says "
          f"{'the true rate' if a.rule_off is None else format(a.rule_off, '.0%')}; {a.sims} simulated pilots per row\n")
    print(f"{'funded':>7}{'answers':>9}{'twin skill':>12}{'true gap':>10}{'luck (sd)':>11}{'twin looks better':>19}{'reaches p<0.05':>16}")
    for proposals in (2, 3, 5, 8, 20, 50):
        for skill in (0.0, 0.3, 0.5, 0.8):
            c = cell(proposals, a.users, skill, a.base, a.rule_off, a.sims if proposals <= 20 else a.sims // 4, 1000 * proposals + int(skill * 10))
            print(f"{c['proposals']:>7}{c['answers']:>9}{c['skill']:>12.1f}{c['true_diff']:>+10.3f}{c['sd']:>11.3f}{c['twin_looks_better']:>19.0%}{c['reaches_p05']:>16.0%}")
        print()


if __name__ == "__main__":
    main()
