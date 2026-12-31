"""
Study A tables. Reads results/raw/*.csv.gz and writes to results/:

  summary.csv.gz     every condition x idea list x rule x measure: mean, 95% bootstrap interval, percentiles
  paired.csv         the pilot's configuration against each alternative, paired by world, with intervals
  loses.md           every measure on which the pilot's configuration loses, baseline first
  hypotheses.md      the eight guesses of PREREGISTRATION.md section 6, each with the numbers that decide it
  fragility.csv      noise, dropout and manipulation summaries
  headline.json      the numbers the write-up quotes, so the text can be checked against the tables

    python -m smallgroup.report
"""
from __future__ import annotations

import csv
import glob
import gzip
import json
import os

import numpy as np

from .run import RAW

OUT = os.path.dirname(RAW)
HIGHER = ("welfare_ratio", "agg_eff", "agenda_eff", "floor", "u_minority", "u_majority", "u_voters", "u_nonvoters",
          "spent_share", "cost_sat", "card_sat", "margin_vs_greedy", "welfare", "welfare_prop", "n_funded")
LOWER = ("zero_share", "gini", "waste_share", "exclusion", "ejr_viol", "power_ineq")
MEASURES = HIGHER + LOWER + ("m", "n_voters", "floor_ratio")
TICK = ("mes_pilot", "mes_add1", "mes_add1u", "mes_u", "mes_score_u", "greedy_av", "greedy_per_cost", "phragmen", "majority")
SPENDERS = ("mes_add1u", "mes_u", "greedy_av", "greedy_per_cost", "phragmen")
B = 2000


def load(path: str) -> dict:
    """{(agenda, rule): {measure: array indexed by world}}"""
    with gzip.open(path, "rt") as f:
        rows = list(csv.DictReader(f))
    n = 1 + max(int(r["world"]) for r in rows)
    out: dict = {}
    for r in rows:
        cell = out.setdefault((r["agenda"], r["rule"]), {k: np.full(n, np.nan) for k in MEASURES})
        w = int(r["world"])
        for k in MEASURES:
            v = r.get(k, "")
            if v not in ("", "nan", None):
                cell[k][w] = float(v)
    return out


def boot_counts(n: int, seed: int = 20270102) -> np.ndarray:
    """B x n matrix of how many times each world is drawn in each bootstrap resample."""
    r = np.random.default_rng(seed)
    C = np.zeros((B, n), dtype=np.float32)
    idx = r.integers(0, n, (B, n))
    for b in range(B):
        C[b] = np.bincount(idx[b], minlength=n)
    return C


def ci(X: np.ndarray, C: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Mean and 95% bootstrap interval for each column of X (worlds x cells), ignoring missing values."""
    ok = ~np.isnan(X)
    Z = np.where(ok, X, 0.0).astype(np.float32)
    num, den = C @ Z, C @ ok.astype(np.float32)
    with np.errstate(invalid="ignore", divide="ignore"):
        means = num / den
        mean = Z.sum(axis=0) / ok.sum(axis=0)
    lo, hi = np.nanpercentile(means, [2.5, 97.5], axis=0)
    return mean, lo, hi


def summarise():
    files = sorted(p for p in glob.glob(os.path.join(RAW, "*.csv.gz")) if not os.path.basename(p).startswith("_"))
    data, summary, paired = {}, [], []
    C = None
    for path in files:
        cond = os.path.basename(path)[:-7]
        d = load(path); data[cond] = d
        n = len(next(iter(d.values()))["welfare"])
        if C is None or C.shape[1] != n:
            C = boot_counts(n)
        keys = [(a, r, k) for (a, r) in d for k in MEASURES]
        X = np.column_stack([d[(a, r)][k] for a, r, k in keys])
        mean, lo, hi = ci(X, C)
        with np.errstate(invalid="ignore"):
            pct = np.nanpercentile(X, [5, 25, 50, 75, 95], axis=0)
        for j, (a, r, k) in enumerate(keys):
            if np.isnan(mean[j]):
                continue
            summary.append([cond, a, r, k, mean[j], lo[j], hi[j], *pct[:, j], int((~np.isnan(X[:, j])).sum())])
        # paired by world: the pilot's rule against every other rule on the same idea list, and the AI idea list
        # against the others under the same rule
        pairs = []
        for a in ("ai", "both", "oracle", "human"):
            for r in d_rules(d):
                if r != "mes_pilot":
                    pairs.append((f"{a}:mes_pilot - {a}:{r}", (a, "mes_pilot"), (a, r)))
        for r in ("mes_pilot", "mes_add1u", "greedy_av"):
            for a in ("oracle", "human", "both"):
                pairs.append((f"ai:{r} - {a}:{r}", ("ai", r), (a, r)))
        pk = [(name, x, y, k) for name, x, y in pairs for k in HIGHER + LOWER if x in d and y in d]
        D = np.column_stack([d[x][k] - d[y][k] for _, x, y, k in pk])
        mean, lo, hi = ci(D, C)
        for j, (name, x, y, k) in enumerate(pk):
            if not np.isnan(mean[j]):
                paired.append([cond, name, k, mean[j], lo[j], hi[j]])
    with gzip.open(os.path.join(OUT, "summary.csv.gz"), "wt", newline="") as f:
        w = csv.writer(f)
        w.writerow(["condition", "agenda", "rule", "measure", "mean", "ci_lo", "ci_hi", "p05", "p25", "p50", "p75", "p95", "n"])
        w.writerows([[*row[:4], *[f"{v:.5g}" for v in row[4:12]], row[12]] for row in summary])
    with open(os.path.join(OUT, "paired.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["condition", "comparison", "measure", "mean_diff", "ci_lo", "ci_hi"])
        w.writerows([[*row[:3], *[f"{v:.5g}" for v in row[3:]]] for row in paired])
    return data, summary, paired


def d_rules(d: dict) -> list[str]:
    seen = []
    for _, r in d:
        if r not in seen:
            seen.append(r)
    return seen


def loses(paired: list) -> None:
    """Every measure where the pilot's rule is worse than an alternative on the same idea list, with the paired
    interval clear of zero. Yardsticks (`best_on_agenda`) are left out: they are not rules anyone can run."""
    lines = ["# Where the pilot's configuration loses", "",
             "The pilot's rule (`mes_pilot`) against each alternative rule on the same idea list, paired by world.",
             "A row is listed when the 95% interval of the difference is clear of zero in the losing direction.",
             "Difference = pilot minus alternative. Baseline first, then every other condition.", ""]
    by: dict = {}
    for cond, name, k, mean, lo, hi in paired:
        left, right = name.split(" - ")
        if not left.endswith(":mes_pilot") or right.endswith(":best_on_agenda") or left.split(":")[0] != right.split(":")[0]:
            continue
        worse = (hi < 0) if k in HIGHER else (lo > 0)
        if worse:
            by.setdefault(cond, []).append((left.split(":")[0], right.split(":")[1], k, mean, lo, hi))
    for cond in ["baseline"] + sorted(c for c in by if c != "baseline"):
        rows = by.get(cond, [])
        lines += [f"## {cond}", "", f"{len(rows)} losing comparisons.", ""]
        if cond == "baseline" or len(rows) <= 60:
            lines += ["| Idea list | Alternative rule | Measure | Pilot minus alternative | 95% interval |", "| --- | --- | --- | --- | --- |"]
            lines += [f"| {a} | {r} | {k} | {m:+.3f} | {lo:+.3f} to {hi:+.3f} |" for a, r, k, m, lo, hi in sorted(rows)]
            lines.append("")
    with open(os.path.join(OUT, "loses.md"), "w") as f:
        f.write("\n".join(lines) + "\n")


def cell(summary, cond, a, r, k):
    for row in summary:
        if row[0] == cond and row[1] == a and row[2] == r and row[3] == k:
            return row[4], row[5], row[6]
    return (float("nan"),) * 3


def pair(paired, cond, name, k):
    for row in paired:
        if row[0] == cond and row[1] == name and row[2] == k:
            return row[3], row[4], row[5]
    return (float("nan"),) * 3


def fmt(t):
    return f"{t[0]:.3f} ({t[1]:.3f} to {t[2]:.3f})"


def hypotheses(data, summary, paired) -> dict:
    H, L = {}, ["# The guesses, checked", "", "Each guess from PREREGISTRATION.md section 6, with the numbers that decide it. Means with 95% intervals.", ""]
    s = lambda c, a, r, k: cell(summary, c, a, r, k)
    # H1
    spent = s("baseline", "ai", "mes_pilot", "spent_share")
    d1, d2 = pair(paired, "baseline", "ai:mes_pilot - ai:mes_add1u", "welfare_ratio"), pair(paired, "baseline", "ai:mes_pilot - ai:greedy_av", "welfare_ratio")
    ok = (1 - spent[0] > 0.25) and d1[2] < 0 and d2[2] < 0
    H["H1"] = {"holds": bool(ok), "unspent": 1 - spent[0], "diff_vs_add1u": d1, "diff_vs_greedy": d2}
    L += [f"## H1: pure Equal Shares leaves more than a quarter unspent and loses on total benefit. **{'Holds' if ok else 'Does not hold'}.**", "",
          f"- Share of the fund spent by `mes_pilot`, AI idea list, baseline: {fmt(spent)}.",
          f"- `welfare_ratio`, pilot minus `mes_add1u`: {fmt(d1)}; pilot minus `greedy_av`: {fmt(d2)}.", ""]
    # H2
    wr = {r: s("baseline", "ai", r, "welfare_ratio")[0] for r in SPENDERS}
    rule_gap = max(wr.values()) - min(wr.values())
    ag = {r: -pair(paired, "baseline", f"ai:{r} - oracle:{r}", "welfare_ratio")[0] for r in ("mes_add1u", "greedy_av")}
    ok = rule_gap < min(ag.values())
    H["H2"] = {"holds": bool(ok), "rule_gap": rule_gap, "agenda_gap": ag, "by_rule": wr}
    L += [f"## H2: the idea list matters more than the rule. **{'Holds' if ok else 'Does not hold'}.**", "",
          f"- Gap in mean `welfare_ratio` between the best and worst fund-spending rule on the AI list: {rule_gap:.3f} ({', '.join(f'{r} {v:.3f}' for r, v in wr.items())}).",
          f"- Gap between the full-knowledge list and the AI list under the same rule: " + ", ".join(f"{r} {v:.3f}" for r, v in ag.items()) + ".", ""]
    # H3: capacity 2 vs baseline, same worlds (unpaired files but same seeds => paired by world)
    def across(c1, c0, a, r, k):
        x, y = data[c1][(a, r)][k], data[c0][(a, r)][k]
        m, lo, hi = ci((x - y)[:, None], boot_counts(len(x)))
        return float(m[0]), float(lo[0]), float(hi[0])
    cap_w, cap_f = across("ai_capacity_2", "baseline", "ai", "mes_add1u", "welfare_ratio"), across("ai_capacity_2", "baseline", "ai", "mes_add1u", "floor")
    fl = {r: s("baseline", "ai", r, "floor")[0] for r in SPENDERS}
    floor_gap = max(fl.values()) - min(fl.values())
    ok = cap_w[0] > rule_gap and cap_f[0] > floor_gap
    H["H3"] = {"holds": bool(ok), "capacity_gain_welfare": cap_w, "capacity_gain_floor": cap_f, "rule_gap_welfare": rule_gap, "rule_gap_floor": floor_gap}
    L += [f"## H3: two needs per summary helps more than any change of rule. **{'Holds' if ok else 'Does not hold'}.**", "",
          f"- Gain from `ai_capacity_2` over baseline under `mes_add1u`: `welfare_ratio` {fmt(cap_w)}, `floor` {fmt(cap_f)}.",
          f"- Largest gap between fund-spending rules at baseline: `welfare_ratio` {rule_gap:.3f}, `floor` {floor_gap:.3f}.", ""]
    # H4
    rel = {}
    for k in ("welfare_ratio", "floor", "u_minority"):
        hi_, lo_ = s("ai_omit_0", "ai", "mes_add1u", k)[0], s("ai_omit_75", "ai", "mes_add1u", k)[0]
        rel[k] = (lo_ - hi_) / hi_
    ok = rel["floor"] < rel["welfare_ratio"] and rel["u_minority"] < rel["welfare_ratio"]
    H["H4"] = {"holds": bool(ok), "relative_change": rel}
    L += [f"## H4: dropping lone needs hurts the worst-off and the small group more than the total. **{'Holds' if ok else 'Does not hold'}.**", "",
          "- Relative change from `ai_omit_0` to `ai_omit_75` under `mes_add1u`: " + ", ".join(f"`{k}` {v:+.1%}" for k, v in rel.items()) + ".", ""]
    # H5
    rows5 = []
    okx = True
    for c in ("baseline", "tight_2", "tight_3"):
        for r in ("mes_pilot", "mes_add1u", "mes_u"):
            ex = pair(paired, c, f"ai:mes_pilot - ai:greedy_av", "exclusion") if r == "mes_pilot" else None
            e, g = s(c, "ai", r, "exclusion"), s(c, "ai", "greedy_av", "exclusion")
            v, gv = s(c, "ai", r, "ejr_viol"), s(c, "ai", "greedy_av", "ejr_viol")
            w, gw = s(c, "ai", r, "welfare_ratio"), s(c, "ai", "greedy_av", "welfare_ratio")
            rows5.append((c, r, e[0], g[0], v[0], gv[0], w[0], gw[0]))
            if r != "mes_pilot" and not (e[0] < g[0] and v[0] <= gv[0]):
                okx = False
    H["H5"] = {"holds": bool(okx), "rows": rows5}
    L += [f"## H5: Equal Shares with completion excludes fewer voters and violates the fairness test less than greedy. **{'Holds' if okx else 'Does not hold'}.**", "",
          "| Condition | Rule | Exclusion | Greedy's | EJR+ violations | Greedy's | Welfare ratio | Greedy's |", "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    L += [f"| {c} | {r} | {e:.3f} | {g:.3f} | {v:.3f} | {gv:.3f} | {w:.3f} | {gw:.3f} |" for c, r, e, g, v, gv, w, gw in rows5] + [""]
    # H7
    waste = {r: s("baseline", "ai", r, "waste_share")[0] for r in d_rules(data["baseline"])}
    tick_max = max(waste[r] for r in TICK)
    pts = {r: v for r, v in waste.items() if r.startswith("points_") and r != "points_mes_min"}
    ok = min(pts.values()) > tick_max
    H["H7"] = {"holds": bool(ok), "waste": waste}
    L += [f"## H7: points rules with no minimums waste more than any tick rule. **{'Holds' if ok else 'Does not hold'}.**", "",
          "- `waste_share`, AI list, baseline: " + ", ".join(f"{r} {v:.3f}" for r, v in sorted(waste.items(), key=lambda kv: kv[1])) + ".", ""]
    with open(os.path.join(OUT, "hypotheses.md"), "w") as f:
        f.write("\n".join(L) + "\n")
    return H


def fragility() -> dict:
    out, rows_out = {}, []
    for label, keys, by in (("_stability", ("p_change", "kept_cost", "entropy"), ("condition", "agenda", "rule", "variant")),
                            ("_manipulation", ("any_gain", "share_can_gain", "max_gain", "mean_gain_all", "any_drop_gain", "share_drop_gain", "others_change_top", "m"), ("condition", "agenda", "rule"))):
        path = os.path.join(RAW, f"{label}.csv.gz")
        if not os.path.exists(path):
            continue
        with gzip.open(path, "rt") as f:
            rows = list(csv.DictReader(f))
        groups: dict = {}
        for r in rows:
            groups.setdefault(tuple(r[b] for b in by), []).append(r)
        for g, v in sorted(groups.items()):
            n = len(v)
            C = boot_counts(n, 20270103)
            X = np.array([[float(r[k]) for k in keys] for r in v])
            mean, lo, hi = ci(X, C)
            for j, k in enumerate(keys):
                rows_out.append([label[1:], *g, *([""] * (4 - len(g))), k, f"{mean[j]:.5g}", f"{lo[j]:.5g}", f"{hi[j]:.5g}", n])
                out["|".join((label[1:],) + g + (k,))] = [float(mean[j]), float(lo[j]), float(hi[j])]
    with open(os.path.join(OUT, "fragility.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["part", "condition", "agenda", "rule", "variant", "measure", "mean", "ci_lo", "ci_hi", "n"])
        w.writerows(rows_out)
    return out


def main():
    global RAW, OUT
    import sys
    if "--dev" in sys.argv:          # a check of this script on the dev-seed rows; nothing from it is reported
        RAW = OUT = os.path.join(os.path.dirname(RAW), "dev")
    data, summary, paired = summarise()
    loses(paired)
    H = hypotheses(data, summary, paired)
    F = fragility()
    # H6 needs the manipulation table
    key = lambda c, a, r, k: F.get(f"manipulation|{c}|{a}|{r}|{k}", [float("nan")] * 3)
    if F:
        rules6 = ("mes_pilot", "mes_u", "greedy_av", "greedy_per_cost", "phragmen")
        any_gain = {r: key("baseline", "ai", r, "any_gain") for r in rules6}
        drop = {r: key("baseline", "ai", r, "any_drop_gain") for r in rules6}
        ok = all(v[0] > 0.5 for v in any_gain.values()) and drop["mes_pilot"][0] > drop["greedy_av"][0] and drop["mes_u"][0] > drop["greedy_av"][0]
        H["H6"] = {"holds": bool(ok), "any_gain": any_gain, "any_drop_gain": drop}
        with open(os.path.join(OUT, "hypotheses.md"), "a") as f:
            f.write("\n".join([f"## H6: in most worlds someone can gain by an untruthful ballot under every rule, and dropping ticks works more often under Equal Shares. **{'Holds' if ok else 'Does not hold'}.**", "",
                               "- Share of worlds where some business can gain (AI list, baseline): " + ", ".join(f"{r} {fmt(v)}" for r, v in any_gain.items()) + ".",
                               "- Share where removing ticks alone gains: " + ", ".join(f"{r} {fmt(v)}" for r, v in drop.items()) + ".", ""]) + "\n")
    with open(os.path.join(OUT, "headline.json"), "w") as f:
        json.dump({"hypotheses": H, "fragility": F}, f, indent=1, default=float)
    print("conditions:", len(data), "summary rows:", len(summary), "paired rows:", len(paired))
    for h, v in H.items():
        print(h, "holds" if v["holds"] else "does not hold")


if __name__ == "__main__":
    main()
