"""
How made-up businesses fill in a ballot. Seeded rules, no language model.

A business answers "would you use this?" from what the project alone would be worth to it (`world.standalone`),
with mistakes: it sometimes misses an idea it would use and sometimes says yes to one it would not.
"""
from __future__ import annotations

from dataclasses import dataclass
import numpy as np

from .world import World


@dataclass(frozen=True)
class BallotParams:
    use_threshold: float = 0.10      # a project counts as "would use" when it meets at least this much of the business's needs
    miss: float = 0.10               # chance a would-use project is left unticked
    false_yes: float = 0.05          # chance a project of no use is ticked anyway
    turnout: float = 1.0             # expected share of businesses that vote
    turnout_by_voice: bool = False   # if true, quiet businesses are the ones who stay away
    points_power: float = 1.5        # points ballots: how sharply points concentrate on what matters most
    points_noise: float = 0.30
    strategic: float = 0.0           # share of voters who use the free-riding rule of thumb


def who_votes(world: World, rng: np.random.Generator, bp: BallotParams) -> np.ndarray:
    if bp.turnout >= 1.0:
        return np.ones(world.n, dtype=bool)
    if bp.turnout_by_voice:
        p = np.clip(bp.turnout * world.voice / world.voice.mean(), 0.02, 1.0)
    else:
        p = np.full(world.n, bp.turnout)
    v = rng.random(world.n) < p
    if not v.any():
        v[int(np.argmax(p))] = True
    return v


def ticks(world: World, S: np.ndarray, rng: np.random.Generator, bp: BallotParams) -> np.ndarray:
    """n x m boolean: what each business ticks. `S` is world.standalone(...)."""
    would = S >= bp.use_threshold
    r = rng.random(S.shape)
    T = np.where(would, r >= bp.miss, r < bp.false_yes)
    if bp.strategic > 0:
        T = free_ride(world, S, T, rng, bp)
    return T


def free_ride(world: World, S: np.ndarray, T: np.ndarray, rng: np.random.Generator, bp: BallotParams) -> np.ndarray:
    """A rule of thumb for gaming a share-based rule: do not tick what will plainly win without you, so your share is
    kept for the rest. A strategic business unticks any project (other than its favourite) that more than half of
    the businesses would use. It needs only a rough sense of what is popular, not anyone's ballot."""
    T = T.copy()
    popular = (S >= bp.use_threshold).mean(axis=0) > 0.5
    for i in np.where(rng.random(world.n) < bp.strategic)[0]:
        fav = int(np.argmax(S[i]))
        for j in np.where(popular)[0]:
            if j != fav:
                T[i, j] = False
    return T


def points(world: World, S: np.ndarray, rng: np.random.Generator, bp: BallotParams) -> np.ndarray:
    """n x m integers, each row summing to 100 (or all zero if the business sees nothing it would use): the pilot's
    earlier ballot. Points follow what each project is worth to the business, sharpened and with noise."""
    n, m = S.shape
    P = np.zeros((n, m), dtype=int)
    would = S >= bp.use_threshold
    for i in range(n):
        w = np.where(would[i], S[i] ** bp.points_power * rng.lognormal(0, bp.points_noise, m), 0.0)
        if bp.strategic > 0 and rng.random() < bp.strategic and w.sum() > 0:
            popular = would.mean(axis=0) > 0.5          # same rule of thumb: all points on the best idea that is not a sure thing
            contested = np.where(~popular, w, 0.0)
            if contested.sum() > 0:
                w = np.where(np.arange(m) == int(np.argmax(contested)), 1.0, 0.0)
        if w.sum() <= 0:
            continue
        raw = 100 * w / w.sum()
        base = np.floor(raw).astype(int)
        for j in np.argsort(-(raw - base))[: 100 - base.sum()]:
            base[j] += 1
        P[i] = base
    return P
