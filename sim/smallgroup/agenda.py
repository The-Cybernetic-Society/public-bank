"""
Ways an idea list (the agenda) gets made before anyone votes.

  oracle   every need any business holds, as one well-made project at its true price (capped at the ballot limit)
  human    only businesses that speak up propose, each for its own top need, tailored to itself
  ai       a parametric model of the pilot's drafting step: interview -> one-sentence summary -> ideas grouped by an AI
  both     the AI's ideas plus the human proposals

The `ai` arm here is a model with dials (how much is heard, how much a summary holds, how often a lone need is
dropped, how wrong prices are). Study B replaces the dials with the pilot's real prompts run by a language model.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import numpy as np

from . import catalogue as cat
from .world import World, Project, MAX_BALLOT, oracle_projects


@dataclass(frozen=True)
class HumanParams:
    p_base: float = 0.10             # chance a business with no voice at all proposes
    p_voice: float = 0.50            # added chance at full voice (so about a third propose at the mean)
    tailor_q: float = 0.7            # how well a proposal written for one business serves the others who share the need
    cost_sigma: float = 0.30         # owners' price guesses


@dataclass(frozen=True)
class AIParams:
    recall: float = 0.90             # chance the interview hears a business's top need, at full voice
    voice_beta: float = 0.30         # how much hearing drops for the least articulate (0 = not at all)
    rank_decay: float = 0.80         # each lower-ranked need is heard this much less often
    capacity: int = 1                # needs one summary sentence carries (the pilot asks for ONE sentence)
    omit_single: float = 0.25        # chance a need only one summary mentions is dropped when ideas are grouped
    merge: float = 0.15              # chance an idea is folded into another in the same family
    q_merge: float = 0.70            # quality of a folded, more generic idea on each need it covers
    cost_sigma: float = 0.35         # spread of the AI's price guesses (log scale)
    cost_bias: float = 0.0           # mean of the AI's price error (log scale; negative = prices too low)
    gate: float = 0.0                # chance the human approver corrects a price that is off by more than 30%
    consent_decline: float = 0.0     # chance a business declines to share its summary
    dedupe: bool = False             # the approver merges an AI idea and a human proposal for the same need


def _round(x: float) -> int:
    return int(max(500, round(x / 500) * 500))


def _cap(projects: list[Project]) -> list[Project]:
    """The pilot refuses more than 16 ideas on a ballot. Keep those built from the most businesses (ties: cheaper)."""
    if len(projects) <= MAX_BALLOT:
        return projects
    order = sorted(range(len(projects)), key=lambda j: (-len(projects[j].backers), projects[j].shown_cost, j))
    return [projects[j] for j in sorted(order[:MAX_BALLOT])]


def oracle(world: World, rng=None) -> list[Project]:
    return _cap(oracle_projects(world))


def human(world: World, rng: np.random.Generator, hp: HumanParams = HumanParams()) -> list[Project]:
    by_type: dict[int, Project] = {}
    best_voice: dict[int, float] = {}
    for i in range(world.n):
        if rng.random() >= hp.p_base + hp.p_voice * world.voice[i]:
            continue
        k = int(np.argmax(world.W[i]))
        shown = _round(world.true_cost[k] * rng.lognormal(0, hp.cost_sigma))
        if k in by_type:
            old = by_type[k]
            if world.voice[i] > best_voice[k]:
                by_type[k] = replace(old, proposer=i, shown_cost=shown, backers=old.backers + (i,))
                best_voice[k] = world.voice[i]
            else:
                by_type[k] = replace(old, backers=old.backers + (i,))
        else:
            by_type[k] = Project((k,), hp.tailor_q, int(world.true_cost[k]), shown, cat.MIN_FRAC[k], "human",
                                 proposer=i, backers=(i,))
            best_voice[k] = world.voice[i]
    return _cap([by_type[k] for k in sorted(by_type)])


def heard(world: World, rng: np.random.Generator, ap: AIParams) -> list[list[int]]:
    """What reaches the grouping step from each business: the need types its approved one-sentence summary carries."""
    out = []
    for i in range(world.n):
        if rng.random() < ap.consent_decline:
            out.append([]); continue
        order = [int(k) for k in np.argsort(-world.W[i]) if world.W[i, k] > 0]
        got = []
        for rank, k in enumerate(order):
            p = ap.recall * (1 - ap.voice_beta * (1 - world.voice[i])) * ap.rank_decay ** rank
            if rng.random() < p:
                got.append(k)
        out.append(got[: ap.capacity])
    return out


def ai(world: World, rng: np.random.Generator, ap: AIParams = AIParams()) -> list[Project]:
    mentions: dict[int, list[int]] = {}
    for i, ks in enumerate(heard(world, rng, ap)):
        for k in ks:
            mentions.setdefault(k, []).append(i)
    kept = {k: who for k, who in mentions.items() if len(who) >= 2 or rng.random() >= ap.omit_single}
    # fold some ideas into another idea of the same family: a broader, more generic idea
    groups: list[list[int]] = []
    used: set[int] = set()
    for k in sorted(kept, key=lambda k: (-len(kept[k]), k)):
        if k in used:
            continue
        g = [k]; used.add(k)
        if rng.random() < ap.merge:
            same = [x for x in kept if x not in used and cat.FAMILY[x] == cat.FAMILY[k]]
            if same:
                x = same[int(rng.integers(len(same)))]
                g.append(x); used.add(x)
        groups.append(g)
    out = []
    for g in groups:
        if len(g) == 1:
            true = int(world.true_cost[g[0]]); q = 1.0
        else:
            true = _round(0.75 * sum(world.true_cost[k] for k in g)); q = ap.q_merge
        shown = _round(true * rng.lognormal(ap.cost_bias, ap.cost_sigma))
        if ap.gate and abs(np.log(shown / true)) > np.log(1.3) and rng.random() < ap.gate:
            shown = _round(true * rng.lognormal(0, 0.1))
        backers = tuple(sorted({i for k in g for i in kept[k]}))
        out.append(Project(tuple(sorted(g)), q, true, shown, max(cat.MIN_FRAC[k] for k in g), "ai", backers=backers))
    return _cap(out)


def both(ai_projects: list[Project], human_projects: list[Project], dedupe: bool = False) -> list[Project]:
    """The union, human proposals first, as the pilot's board lists them. By default an AI idea and a human proposal
    for the same need both stay on the list, as they would on the pilot's board when their titles differ (the code
    removes only identical titles). With `dedupe`, the approver spots the pair and keeps the AI's broader version."""
    if dedupe:
        ai_types = {pr.types for pr in ai_projects}
        human_projects = [pr for pr in human_projects if pr.types not in ai_types]
    return _cap(list(human_projects) + list(ai_projects))
