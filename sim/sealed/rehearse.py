"""
Rehearsal without any language model: does the scoring behave, and how large a difference can 15 businesses show?

    python -m sealed.rehearse

Made-up groups from Study B stand in for the real one. The "real" ballots are the made-up businesses' modelled
ticks. Stand-in predictors of known skill take the place of the simulated owners: a stand-in of skill s gives each
tick the chance  s x (the true chance) + (1 - s) x (the base rate).  Skill 0 knows nothing; skill 1 knows each
business's true chance. The question answered is: how skilled would a simulated owner have to be before the plan's
test says "passes", and how often would the test say "passes" or "fails" by luck?
This says nothing about how skilled a real simulated owner is.
"""
from __future__ import annotations

import json
import os
import tempfile

import numpy as np

from smallgroup import ballots as bl, studyb as sb, world as wd
from smallgroup.studyb_score import projects_for
from smallgroup.world import WorldParams
from . import score as sc, seal

OWN_HI = 0.85            # Own words: chance given to an idea built from the business's own summary
SKILLS = (0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.5, 1.0)
TRIALS = 300


def base_rate(m: int) -> float:
    return float(np.clip(3.5 / m, 0.05, 0.6))      # about three to five ticks a ballot, as on real ballots elsewhere


def setup(w: int, run: str = "sonnet_0"):
    world = wd.make_world(w, WorldParams())
    projects, _ = projects_for(world, w, run)
    S = wd.standalone(world, projects)
    bp = bl.BallotParams()
    truth = np.where(S >= bp.use_threshold, 1 - bp.miss, bp.false_yes)
    own = np.zeros_like(truth, dtype=bool)
    for j, p in enumerate(projects):
        own[list(p.backers), j] = True
    return world, truth, own


def predictors(truth, own, skill: float, rng) -> dict:
    n, m = truth.shape
    b = base_rate(m)
    listened = skill * truth + (1 - skill) * b
    draws = [(rng.random((n, m)) < listened).astype(int) for _ in range(20)]
    return {"coin": {"tick": np.full((n, m), 0.5)}, "base_rate": {"tick": np.full((n, m), b)}, "no_one": {"tick": np.full((n, m), b)},
            "own_words": {"tick": np.where(own, OWN_HI, b)}, "profile": {"tick": 0.5 * skill * truth + (1 - 0.5 * skill) * b},
            "listened": {"tick": listened, "draws": draws}}


def main():
    rng = np.random.default_rng(20270106)
    setups = [setup(w) for w in sb.WORLDS]
    print(f"{'skill':>6} {'Brier listened':>15} {'own words':>10} {'base':>6} | {'passes':>7} {'fails':>6} {'inconcl.':>9} | listening adds: yes")
    table = []
    for skill in SKILLS:
        counts = {"passes": 0, "fails": 0, "inconclusive": 0}
        adds, bl_, bo, bb = 0, [], [], []
        for t in range(TRIALS):
            world, truth, own = setups[t % len(setups)]
            real = (rng.random(truth.shape) < truth).astype(int)
            voted = rng.random(world.n) < 0.8
            if voted.sum() < 5:
                voted[:] = True
            v = sc.verdicts(predictors(truth, own, skill, rng), real, voted, seed=int(rng.integers(1 << 30)))
            counts[v["verdict"]] += 1
            adds += v["listening_adds"] == "yes"
            bl_.append(v["brier"]["listened"][0]); bo.append(v["brier"]["own_words"][0]); bb.append(v["brier"]["base_rate"][0])
        row = {"skill": skill, "brier_listened": float(np.mean(bl_)), "brier_own_words": float(np.mean(bo)), "brier_base": float(np.mean(bb)),
               **{k: c / TRIALS for k, c in counts.items()}, "listening_adds_yes": adds / TRIALS}
        table.append(row)
        print(f"{skill:6.2f} {row['brier_listened']:15.3f} {row['brier_own_words']:10.3f} {row['brier_base']:6.3f} | {row['passes']:7.2f} {row['fails']:6.2f} {row['inconclusive']:9.2f} | {row['listening_adds_yes']:.2f}")
    out = os.path.join(sb.HERE, "results", "sealed_rehearsal_power.json")
    with open(out, "w") as f:
        json.dump({"note": "stand-in predictors of known skill on made-up businesses; no language model", "trials": TRIALS, "turnout": 0.8, "table": table}, f, indent=1)
    # the seal, end to end, on a throwaway file
    d = tempfile.mkdtemp()
    p = os.path.join(d, "pred.json")
    json.dump({"example": [[0.1, 0.9]]}, open(p, "w"))
    rec = seal.seal(p, os.path.join(d, "s"))
    seal.open_seal(os.path.join(d, "s", "sealed.enc"), os.path.join(d, "s", "KEY"), os.path.join(d, "s", "SEAL.json"), os.path.join(d, "opened.json"))
    assert json.load(open(os.path.join(d, "opened.json"))) == {"example": [[0.1, 0.9]]}
    with open(os.path.join(d, "s", "sealed.enc"), "ab") as f:
        f.write(b"x")
    try:
        seal.open_seal(os.path.join(d, "s", "sealed.enc"), os.path.join(d, "s", "KEY"), os.path.join(d, "s", "SEAL.json"), os.path.join(d, "o2.json"))
        raise AssertionError("a changed file was accepted")
    except SystemExit as e:
        print("changed file refused:", str(e)[:60])
    print("seal round trip OK; fingerprint", rec["fingerprint_sha256"][:16], "...")


if __name__ == "__main__":
    main()
