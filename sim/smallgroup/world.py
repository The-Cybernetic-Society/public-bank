"""
The world model: made-up businesses with hidden needs, and what a funded plan is really worth to each of them.

Nothing here is an LLM. A world is drawn from a seed. Each business holds two to four needs from the catalogue with
intensities that sum to 1, so every business has the same total claim: a business whose needs are all fully met has
utility 1, one that gets nothing has 0. That equal-claim scaling is an assumption (see PREREGISTRATION.md, section 3).

A project covers one or more need types with a quality between 0 and 1. A business's utility from a set of funded
projects is, for each of its needs, the best quality any funded project delivers on that need, weighted by intensity.
So two projects for the same need do not count twice.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import numpy as np

from . import catalogue as cat

BASE_SEED = 20270101          # frozen; see PREREGISTRATION.md
DEV_SEED = 19991231           # used only while writing and debugging the code; never reported
BUDGET = 500_000              # rupees
MAX_BALLOT = 16               # the pilot's limit on a ballot (core.MAX_PROPOSALS)


def rng_for(base: int, world: int, stream: str) -> np.random.Generator:
    """One independent random stream per (world, purpose), so every arm of a comparison sees the same world
    and changing one stage never shifts the random numbers of another."""
    tag = int.from_bytes(stream.encode()[:8].ljust(8, b"\0"), "little")
    return np.random.default_rng(np.random.SeedSequence([base, world, tag]))


@dataclass(frozen=True)
class WorldParams:
    n: int = 15
    group_shares: tuple[float, ...] = (8 / 15, 5 / 15, 2 / 15)   # one large group, one middle, one small
    core_per_group: int = 4          # need types a group's members mostly share
    common_types: int = 1            # of those, how many are shared by every group
    p_core: float = 0.7              # chance each need of a business comes from its group's core
    k_probs: tuple[float, ...] = (0.3, 0.4, 0.3)   # chance of holding 2, 3 or 4 needs
    intensity_decay: float = 0.6
    cost_mult: float = 1.0           # scales every price: 1.0 gives an idea list near the pilot's (asks about 1.3 x fund)
    cost_sigma: float = 0.25
    voice_gap: float = 0.0           # how much quieter the smallest group is (0 = no difference)
    budget: int = BUDGET


@dataclass(frozen=True)
class Project:
    types: tuple[int, ...]           # need types covered
    q: float                         # quality delivered on each covered type
    true_cost: int                   # rupees: what it really costs
    shown_cost: int                  # rupees: what the ballot says it costs
    min_frac: float                  # below this share of the true cost it delivers nothing
    source: str                      # oracle | human | ai
    proposer: int = -1               # business that proposed it (human proposals), else -1
    backers: tuple[int, ...] = ()    # businesses whose stated needs it was built from
    q_own: float = 1.0               # quality for the proposer itself


@dataclass
class World:
    seed: int
    p: WorldParams
    group: np.ndarray                # n, group index (0 = largest)
    voice: np.ndarray                # n, in (0,1): how readily a business speaks up and how clearly
    W: np.ndarray                    # n x K need intensities, rows sum to 1
    true_cost: np.ndarray            # K, rupees
    core: list[list[int]] = field(default_factory=list)

    @property
    def n(self) -> int:
        return self.p.n

    @property
    def minority(self) -> np.ndarray:
        """Members of the smallest group."""
        return self.group == (len(self.p.group_shares) - 1)


def _sizes(n: int, shares: tuple[float, ...]) -> list[int]:
    raw = [n * s for s in shares]
    out = [max(1, int(x)) for x in raw]
    while sum(out) < n:
        i = int(np.argmax([r - o for r, o in zip(raw, out)]))
        out[i] += 1
    while sum(out) > n:
        out[int(np.argmax(out))] -= 1
    return out


def make_world(seed: int, p: WorldParams = WorldParams(), base: int = BASE_SEED) -> World:
    r = rng_for(base, seed, "world")
    K = cat.K
    sizes = _sizes(p.n, p.group_shares)
    group = np.repeat(np.arange(len(sizes)), sizes)
    types = r.permutation(K)
    common = list(types[: p.common_types])
    rest = list(types[p.common_types:])
    own = p.core_per_group - p.common_types
    core, weights = [], []
    for g in range(len(sizes)):
        mine = common + rest[g * own:(g + 1) * own]
        core.append([int(x) for x in mine])
        weights.append(r.dirichlet(np.full(len(mine), 2.0)))
    W = np.zeros((p.n, K))
    for i in range(p.n):
        g = group[i]
        k = 2 + int(r.choice(len(p.k_probs), p=p.k_probs))
        held: list[int] = []
        while len(held) < k:
            t = int(r.choice(core[g], p=weights[g])) if r.random() < p.p_core else int(r.integers(K))
            if t not in held:
                held.append(t)
        raw = np.array([p.intensity_decay ** rank for rank in range(k)]) * r.lognormal(0, 0.3, k)
        W[i, held] = raw / raw.sum()
    voice = r.beta(2, 2, p.n)
    voice[group == len(sizes) - 1] *= (1 - p.voice_gap)
    cost = np.array(cat.COST) * p.cost_mult * r.lognormal(0, p.cost_sigma, K)
    cost = np.maximum(500, np.round(cost / 500) * 500).astype(int)
    return World(seed, p, group, voice, W, cost, core)


# ----------------------------------------------------------------------------
# what a plan is worth
# ----------------------------------------------------------------------------
def quality_matrix(world: World, projects: list[Project]) -> np.ndarray:
    """m x K: quality project j delivers on need type k when fully delivered (general businesses)."""
    Q = np.zeros((len(projects), cat.K))
    for j, pr in enumerate(projects):
        Q[j, list(pr.types)] = pr.q
    return Q


def standalone(world: World, projects: list[Project]) -> np.ndarray:
    """n x m: what each project alone would be worth to each business if fully delivered. This is the signal a
    business answers 'would you use this?' from."""
    S = world.W @ quality_matrix(world, projects).T
    for j, pr in enumerate(projects):
        if pr.proposer >= 0:
            S[pr.proposer, j] = world.W[pr.proposer, list(pr.types)].sum() * pr.q_own
    return S


def delivered(projects: list[Project], amounts: np.ndarray) -> np.ndarray:
    """m: the share of each project's full quality that the money given to it actually delivers. Money below the
    project's minimum useful share of its TRUE cost delivers nothing; money above the true cost adds nothing."""
    d = np.zeros(len(projects))
    for j, pr in enumerate(projects):
        if amounts[j] <= 0:
            continue
        ratio = amounts[j] / pr.true_cost
        if ratio + 1e-9 >= pr.min_frac:
            d[j] = min(1.0, ratio)
    return d


def utilities(world: World, projects: list[Project], amounts: np.ndarray, proportional: bool = False) -> np.ndarray:
    """n: each business's realised utility in [0,1]. `proportional=True` is the kindest reading for rules that part-fund
    projects: every rupee delivers its share, with no minimum."""
    if not projects:
        return np.zeros(world.n)
    if proportional:
        d = np.array([min(1.0, a / pr.true_cost) if a > 0 else 0.0 for a, pr in zip(amounts, projects)])
    else:
        d = delivered(projects, amounts)
    Q = quality_matrix(world, projects) * d[:, None]
    u = world.W @ Q.max(axis=0)
    # a proposer's own tailored project may serve it better than it serves others
    for j, pr in enumerate(projects):
        if pr.proposer >= 0 and d[j] > 0 and pr.q_own > pr.q:
            i = pr.proposer
            for k in pr.types:
                best = Q[:, k].max()
                u[i] += world.W[i, k] * max(0.0, pr.q_own * d[j] - best)
    return np.clip(u, 0, 1)


def waste(projects: list[Project], amounts: np.ndarray) -> float:
    """Rupees given to projects that bought nothing: money to a project left below its useful minimum, and money
    above a project's true cost."""
    d = delivered(projects, amounts)
    w = 0.0
    for j, pr in enumerate(projects):
        if amounts[j] > 0:
            w += amounts[j] if d[j] == 0 else max(0.0, amounts[j] - pr.true_cost)
    return w


# ----------------------------------------------------------------------------
# benchmarks: the best any chooser could do with full knowledge
# ----------------------------------------------------------------------------
def best_sets(world: World, projects: list[Project], budget: int, costs: np.ndarray | None = None) -> dict:
    """Exhaustive search over every affordable set of projects (up to 18 of them), each funded at `costs` (default:
    the shown cost) and valued at what it would really deliver. Returns the best total utility and the best floor
    (mean utility of the worst-off fifth), with the sets that reach them."""
    m = len(projects)
    if m == 0:
        return {"welfare": 0.0, "floor": 0.0, "welfare_set": [], "floor_set": []}
    if m > 18:
        raise ValueError("too many projects for exhaustive search")
    c = np.array([pr.shown_cost for pr in projects], dtype=float) if costs is None else np.asarray(costs, dtype=float)
    d = delivered(projects, c)
    Q = quality_matrix(world, projects) * d[:, None]
    size = 1 << m
    cost = np.zeros(size)
    cover = np.zeros((size, cat.K), dtype=np.float32)
    for j in range(m):
        lo, hi = 1 << j, 1 << (j + 1)
        cost[lo:hi] = cost[:lo] + c[j]
        cover[lo:hi] = np.maximum(cover[:lo], Q[j].astype(np.float32))
    ok = cost <= budget + 1e-6
    U = cover @ world.W.T.astype(np.float32)            # size x n
    idx = np.arange(size)
    for j, pr in enumerate(projects):                   # a proposer's own tailored project serves it at q_own
        if pr.proposer >= 0 and d[j] > 0 and pr.q_own > pr.q:
            has = (idx >> j & 1).astype(bool)
            for k in pr.types:
                U[has, pr.proposer] += world.W[pr.proposer, k] * np.maximum(0.0, pr.q_own * d[j] - cover[has, k])
    total = np.where(ok, U.sum(axis=1), -1.0)
    kworst = max(1, int(round(world.n * 0.2)))
    floor = np.where(ok, np.sort(U, axis=1)[:, :kworst].mean(axis=1), -1.0)
    # best floor, ties broken by total
    fbest = float(floor.max())
    cand = np.where(floor >= fbest - 1e-9)[0]
    fset = int(cand[np.argmax(total[cand])])
    wset = int(np.argmax(total))
    bits = lambda s: [j for j in range(m) if s >> j & 1]
    return {"welfare": float(total[wset]), "floor": fbest, "welfare_set": bits(wset), "floor_set": bits(fset),
            "floor_at_welfare": float(floor[wset]), "welfare_at_floor": float(total[fset])}


def oracle_projects(world: World) -> list[Project]:
    """One well-made project for every need type any business holds, at its true price."""
    held = np.where(world.W.sum(axis=0) > 0)[0]
    return [Project((int(k),), 1.0, int(world.true_cost[k]), int(world.true_cost[k]), cat.MIN_FRAC[k], "oracle",
                    backers=tuple(int(i) for i in np.where(world.W[:, k] > 0)[0])) for k in held]


def oracle_best(world: World) -> dict:
    """The best plan a chooser with full knowledge could buy: the yardstick every arm is measured against."""
    projs = oracle_projects(world)
    if len(projs) > 18:   # keep the search exact for the types that matter most; larger groups hold more types
        order = np.argsort([-world.W[:, pr.types[0]].sum() / pr.true_cost for pr in projs])[:18]
        projs = [projs[i] for i in sorted(order)]
    return best_sets(world, projs, world.p.budget)
