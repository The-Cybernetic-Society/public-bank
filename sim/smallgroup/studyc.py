"""
Study C: fifteen-voter electorates resampled from real approval ballots (PREREGISTRATION.md section 9).

Data: Pabulib (pabulib.org; Stolicki, Szufa, Talmon 2020), free for non-commercial use with credit. The files are
not in this repository. `results/studyc_selection.json` lists the instances used so anyone can fetch the same ones
from https://pabulib.org/download/<file name>.

    python -I smallgroup/studyc.py <folder of .pb files> <selection.json>     (run from sim/)

The downloaded files are read as plain text by this file's own parser and nothing in them is executed.
For each instance: 200 electorates of 15 ballots drawn with replacement; projects, costs and budget as in the file;
every tick rule; the ballot measures of section 5. Real voters' hidden needs are unknown, so there are no truth
measures here.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from multiprocessing import Pool

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np  # noqa: E402

from smallgroup import rules, world as wd  # noqa: E402
from smallgroup.metrics import ejr_plus_violations, power_inequality  # noqa: E402
from smallgroup.report import boot_counts, ci  # noqa: E402

N_VOTERS, SAMPLES = 15, 200
RULES = ("mes_pilot", "mes_add1", "mes_add1u", "mes_u", "mes_score_u", "greedy_av", "greedy_per_cost", "phragmen", "majority")
KEYS = ("spent_share", "exclusion", "ejr_viol", "power_ineq", "cost_sat", "card_sat", "n_funded")


def read_pb(path: str) -> dict:
    meta, projects, votes, section, header = {}, [], [], None, None
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        for row in csv.reader(f, delimiter=";"):
            if not row:
                continue
            tag = row[0].strip().upper()
            if tag in ("META", "PROJECTS", "VOTES") and len(row) == 1:
                section, header = tag, None
                continue
            if header is None:
                header = [h.strip() for h in row]
                continue
            rec = dict(zip(header, row))
            if section == "META":
                meta[row[0].strip()] = row[1].strip() if len(row) > 1 else ""
            elif section == "PROJECTS":
                projects.append((rec["project_id"].strip(), float(rec["cost"])))
            elif section == "VOTES":
                votes.append([x.strip() for x in rec.get("vote", "").split(",") if x.strip()])
    return {"meta": meta, "projects": projects, "votes": votes}


def one(args):
    idx, path, group = args
    inst = read_pb(path)
    if inst["meta"].get("vote_type") != "approval" or not inst["projects"] or len(inst["votes"]) < N_VOTERS:
        return None
    ids = [p for p, _ in inst["projects"]]
    costs = [max(1, int(round(c))) for _, c in inst["projects"]]
    budget = int(float(inst["meta"]["budget"]))
    pos = {p: j for j, p in enumerate(ids)}
    full = np.zeros((len(inst["votes"]), len(ids)), dtype=bool)
    for i, v in enumerate(inst["votes"]):
        for p in v:
            if p in pos:
                full[i, pos[p]] = True
    r = wd.rng_for(wd.BASE_SEED, idx, "studyc")
    step = max(1, budget // (N_VOTERS * 70))       # about the same share of one voter's slice as Study A's step
    acc = {rule: np.zeros(len(KEYS)) for rule in RULES}
    c = np.array(costs, dtype=float)
    for _ in range(SAMPLES):
        T = full[r.integers(0, full.shape[0], N_VOTERS)]
        for rule in RULES:
            fn = rules.TICK_RULES[rule]
            a = fn(costs, T, budget, step) if rule in ("mes_add1", "mes_add1u") else fn(costs, T, budget)
            funded = a > 0
            got = T & funded[None, :]
            any_tick = T.any(axis=1)
            acc[rule] += [a.sum() / budget, (~got.any(axis=1) & any_tick).sum() / max(1, any_tick.sum()),
                          ejr_plus_violations(c, T, funded, budget), power_inequality(c, T, funded, budget),
                          (got * c[None, :]).sum(axis=1).mean() / budget, got.sum(axis=1).mean(), funded.sum()]
    return {"file": os.path.basename(path), "group": group, "m": len(ids), "voters_in_file": full.shape[0],
            "asks_over_budget": float(sum(costs) / budget), "mean_ticks": float(full.sum(axis=1).mean()),
            **{f"{rule}:{k}": float(acc[rule][j] / SAMPLES) for rule in RULES for j, k in enumerate(KEYS)}}


def main():
    folder, sel_path = sys.argv[1], sys.argv[2]
    sel = json.load(open(sel_path))
    jobs = [(i, os.path.join(folder, f), g) for i, (g, f) in enumerate([("mturk", f) for f in sel["mturk"]] + [("city", f) for f in sel["city_sample"]])]
    with Pool(max(1, (os.cpu_count() or 2) - 2)) as pool:
        rows = [r for r in pool.map(one, jobs, chunksize=2) if r]
    out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "results")
    with open(os.path.join(out, "studyc_instances.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        for r in rows:
            w.writerow({k: (f"{v:.5g}" if isinstance(v, float) else v) for k, v in r.items()})
    with open(os.path.join(out, "studyc_summary.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["group", "instances", "rule", "measure", "mean_over_instances", "ci_lo", "ci_hi"])
        for g in ("mturk", "mturk_10_projects", "city", "all"):
            v = [r for r in rows if g == "all" or r["group"] == g or (g == "mturk_10_projects" and r["group"] == "mturk" and r["m"] <= 16)]
            if not v:
                continue
            C = boot_counts(len(v), 20270104)
            cols = [(rule, k) for rule in RULES for k in KEYS]
            X = np.array([[r[f"{rule}:{k}"] for rule, k in cols] for r in v])
            m, lo, hi = ci(X, C)
            for j, (rule, k) in enumerate(cols):
                w.writerow([g, len(v), rule, k, f"{m[j]:.5g}", f"{lo[j]:.5g}", f"{hi[j]:.5g}"])
            for k in ("m", "asks_over_budget", "mean_ticks", "voters_in_file"):
                w.writerow([g, len(v), "-", k, f"{np.mean([r[k] for r in v]):.5g}", "", ""])
    print("instances used", len(rows), "of", len(jobs))


if __name__ == "__main__":
    main()
