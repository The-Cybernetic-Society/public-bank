"""
The frozen list of conditions for Study A. One thing changes at a time around `baseline`.
Each entry overrides fields of the four parameter sets: world (w), AI drafting (a), human proposing (h), ballots (b).
"""
from __future__ import annotations

from dataclasses import replace

from .world import WorldParams
from .agenda import AIParams, HumanParams
from .ballots import BallotParams

CONDITIONS: dict[str, dict] = {
    "baseline": {},
    # who votes
    "turnout_80": {"b": {"turnout": 0.8}},
    "turnout_60": {"b": {"turnout": 0.6}},
    "turnout_40": {"b": {"turnout": 0.4}},
    "turnout_60_quiet": {"b": {"turnout": 0.6, "turnout_by_voice": True}, "w": {"voice_gap": 0.5}},
    "turnout_40_quiet": {"b": {"turnout": 0.4, "turnout_by_voice": True}, "w": {"voice_gap": 0.5}},
    # ballot mistakes
    "noise_none": {"b": {"miss": 0.0, "false_yes": 0.0}},
    "noise_high": {"b": {"miss": 0.25, "false_yes": 0.15}},
    # strategic voting by rule of thumb
    "strategic_20": {"b": {"strategic": 0.2}},
    "strategic_50": {"b": {"strategic": 0.5}},
    "strategic_100": {"b": {"strategic": 1.0}},
    # size of the group (the fund stays at 5 lakh)
    "n_8": {"w": {"n": 8}},
    "n_30": {"w": {"n": 30}},
    "n_60": {"w": {"n": 60}},
    # how far the asks exceed the fund
    "tight_2": {"w": {"cost_mult": 2.0}},
    "tight_3": {"w": {"cost_mult": 3.0}},
    # how the group divides
    "groups_equal": {"w": {"group_shares": (1 / 3, 1 / 3, 1 / 3)}},
    "groups_skewed": {"w": {"group_shares": (11 / 15, 2 / 15, 2 / 15)}},
    "polar_high": {"w": {"p_core": 0.9, "common_types": 0}},
    "polar_low": {"w": {"p_core": 0.5}},
    "quiet_minority": {"w": {"voice_gap": 0.5}},
    # the AI drafting step, one dial at a time
    "ai_capacity_2": {"a": {"capacity": 2}},
    "ai_capacity_all": {"a": {"capacity": 9}},
    "ai_omit_0": {"a": {"omit_single": 0.0}},
    "ai_omit_50": {"a": {"omit_single": 0.5}},
    "ai_omit_75": {"a": {"omit_single": 0.75}},
    "ai_merge_0": {"a": {"merge": 0.0}},
    "ai_merge_40": {"a": {"merge": 0.4}},
    "ai_cost_exact": {"a": {"cost_sigma": 0.0}},
    "ai_cost_wild": {"a": {"cost_sigma": 0.6}},
    "ai_cost_low": {"a": {"cost_bias": -0.35}},
    "ai_cost_high": {"a": {"cost_bias": 0.35}},
    "ai_cost_wild_gate": {"a": {"cost_sigma": 0.6, "gate": 0.8}},
    "ai_hears_all_alike": {"a": {"voice_beta": 0.0}},
    "ai_hears_quiet_less": {"a": {"voice_beta": 0.7}, "w": {"voice_gap": 0.5}},
    "ai_recall_70": {"a": {"recall": 0.7}},
    "ai_decline_20": {"a": {"consent_decline": 0.2}},
    "both_dedupe": {"a": {"dedupe": True}},
    "ai_best": {"a": {"recall": 1.0, "voice_beta": 0.0, "rank_decay": 1.0, "capacity": 9, "omit_single": 0.0,
                      "merge": 0.0, "cost_sigma": 0.1}},
    "ai_worst": {"a": {"recall": 0.7, "voice_beta": 0.7, "capacity": 1, "omit_single": 0.75, "merge": 0.4,
                       "cost_sigma": 0.6, "cost_bias": -0.35}, "w": {"voice_gap": 0.5}},
    # how readily people propose on their own
    "human_quiet": {"h": {"p_base": 0.05, "p_voice": 0.25}},
    "human_loud": {"h": {"p_base": 0.30, "p_voice": 0.60}},
}

N_WORLDS = 1000          # worlds per condition, seeds 0..999 under world.BASE_SEED
N_WORLDS_POINTS = 1000   # the points arms run on the same worlds


def params(name: str):
    o = CONDITIONS[name]
    return (replace(WorldParams(), **o.get("w", {})), replace(AIParams(), **o.get("a", {})),
            replace(HumanParams(), **o.get("h", {})), replace(BallotParams(), **o.get("b", {})))
