"""
Scoring for the sealed prediction study. The thresholds are the ones in the plan and are not to be changed after a
seal is opened.

A prediction set is {arm: {"tick": n x m array of chances, "vote": n array of chances, "draws": list of n x m 0/1
arrays or None}}. `real` is an n x m 0/1 array with rows of non-voters ignored, and `voted` an n boolean array.
"""
from __future__ import annotations

import numpy as np

MAIN, RIVAL, BLANK, PROFILE = "listened", "own_words", "no_one", "profile"
PASS_LEVEL = 0.90          # interval used for the verdicts
FLAT = 0.75                # below this ratio of spread, with the interval below 1, the simulation is "flattened"
BOOT = 4000


def brier_by_business(p: np.ndarray, real: np.ndarray) -> np.ndarray:
    return ((p - real) ** 2).mean(axis=1)


def _interval(x: np.ndarray, rng) -> tuple[float, float, float]:
    """Mean of per-business values with an interval from resampling businesses."""
    n = len(x)
    means = x[rng.integers(0, n, (BOOT, n))].mean(axis=1)
    lo, hi = np.percentile(means, [100 * (1 - PASS_LEVEL) / 2, 100 * (1 + PASS_LEVEL) / 2])
    return float(x.mean()), float(lo), float(hi)


def spread(B: np.ndarray) -> float:
    """Mean number of ideas on which two different businesses' ballots differ."""
    n = B.shape[0]
    if n < 2:
        return float("nan")
    d = (B[:, None, :] != B[None, :, :]).sum(axis=2)
    return float(d[np.triu_indices(n, 1)].mean())


def verdicts(pred: dict, real: np.ndarray, voted: np.ndarray, seed: int = 20270105) -> dict:
    rng = np.random.default_rng(seed)
    R = real[voted].astype(float)
    out = {"businesses_voting": int(voted.sum()), "ideas": int(real.shape[1]), "brier": {}, "turnout_brier": {}}
    per = {}
    for arm, P in pred.items():
        per[arm] = brier_by_business(P["tick"][voted], R)
        out["brier"][arm] = _interval(per[arm], rng)
        if P.get("vote") is not None:
            out["turnout_brier"][arm] = float(((P["vote"] - voted.astype(float)) ** 2).mean())
    def diff(a, b):
        return _interval(per[a] - per[b], rng) if a in per and b in per else None
    d_rival, d_blank, d_profile = diff(MAIN, RIVAL), diff(MAIN, BLANK), diff(MAIN, PROFILE)
    out["main_minus_own_words"], out["main_minus_no_one"], out["listened_minus_profile"] = d_rival, d_blank, d_profile
    if MAIN in per and d_rival and d_blank:
        if out["brier"][MAIN][0] >= 0.25 or d_rival[1] > 0:
            out["verdict"] = "fails"
        elif d_rival[2] < 0 and d_blank[2] < 0:
            out["verdict"] = "passes"
        else:
            out["verdict"] = "inconclusive"
    if d_profile:
        out["listening_adds"] = "yes" if d_profile[2] < 0 else ("no" if d_profile[1] > 0 else "inconclusive")
    # more alike than real?
    real_spread = spread(R)
    out["real_spread"] = real_spread
    out["real_ticks_sd"] = float(R.sum(axis=1).std())
    for arm, P in pred.items():
        draws = P.get("draws")
        if not draws:
            continue
        ratios, len_ratios = [], []
        for D in draws:                       # each draw is one simulated ballot per business
            Dv = D[voted]
            ratios.append(spread(Dv) / real_spread if real_spread > 0 else np.nan)
            len_ratios.append(Dv.sum(axis=1).std() / out["real_ticks_sd"] if out["real_ticks_sd"] > 0 else np.nan)
        lo, hi = np.nanpercentile(ratios, [5, 95])
        out.setdefault("spread_ratio", {})[arm] = (float(np.nanmean(ratios)), float(lo), float(hi))
        out.setdefault("ticks_sd_ratio", {})[arm] = float(np.nanmean(len_ratios))
        if arm == MAIN:
            out["flattened"] = bool(np.nanmean(ratios) < FLAT and hi < 1.0)
    return out
