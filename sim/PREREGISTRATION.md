# Small groups, an AI-made idea list, and a tick vote: a simulation study

Frozen design. This file, the code beside it and the seeds were committed before the first full run.
Anything changed afterwards is listed in `DEVIATIONS.md` with the reason.

**What this is.** An illustration of how the Goa Business Commons mechanism behaves under stated assumptions,
with made-up businesses. It is not evidence that the pilot works. The pilot is the evidence.

**What is new here, as far as a literature check on 31 December 2026 could tell.** Published simulations of
participatory budgeting compare voting rules on city-scale ballots (thousands of voters). None that we found
simulates the whole chain the pilot uses (interview, one-sentence summary, AI-drafted shared ideas, human approval,
tick ballot, Method of Equal Shares), none separates what the drafting step loses from what the voting rule loses,
and none measures voter-side manipulation of Equal Shares in a group as small as fifteen.

## 1. Questions

1. **Rule.** With about fifteen voters and one fund, how do the pilot's rule (pure Equal Shares over ticks) and the
   usual alternatives compare on total benefit, on the worst-off, on money left unspent and on the standard
   fairness measures?
2. **Idea list.** How much of the achievable benefit is lost before anyone votes, because of which ideas reach the
   ballot, compared with how much is lost by the voting rule?
3. **AI step.** Which errors of the AI drafting step matter most: not hearing quiet businesses, squeezing an
   interview into one sentence, dropping needs only one business has, folding needs into generic ideas, or wrong
   prices? And what do the pilot's real drafting prompts actually do on made-up interviews?
4. **Fragility.** How much do outcomes move with low turnout, ballot mistakes and strategic voting at this size?

## 2. The three studies

- **Study A (no language model).** A seeded world model. 41 conditions, 1,000 worlds each, four idea lists, sixteen
  rules. Plus a fragility part (noise, dropout, exhaustive manipulation search) on 200 worlds.
- **Study B (the pilot's real drafting prompts).** Twelve made-up groups of fifteen. A language model writes each
  owner's interview from a hidden profile; the pilot's own Agent 1 and Agent 2 prompts
  (`publicbank/agent_drafting.py`) turn interviews into summaries and ideas; a blind judge maps ideas back to the
  need catalogue; the same ballots and rules as Study A then run on the result.
- **Study C (real ballots).** Fifteen-voter electorates resampled from real approval ballots in Pabulib. Ballot
  measures only, since real voters' hidden needs are unknown. Runs only if the data may be downloaded.

## 3. World model (Study A and the hidden side of Study B)

Code: `smallgroup/world.py`, `catalogue.py`. All of it is made up; no entry describes a real business.

- 24 kinds of need in six families, each with a reference price and a minimum useful share of that price.
- A group has three sub-groups (by default 8, 5 and 2 of 15). Each sub-group mostly shares four kinds of need, one
  of which every sub-group shares. Each business holds 2 to 4 needs; each need comes from its sub-group's core with
  probability 0.7 and from anywhere otherwise.
- **Equal claim.** A business's need intensities sum to 1. Utility 1 means every need fully met; 0 means nothing.
  This makes businesses comparable by assumption. It ignores that some businesses are larger or needier.
- A project covers one or more kinds of need at a quality between 0 and 1. A business's utility is, need by need,
  the best quality any funded project delivers, weighted by intensity. Two projects for one need do not count twice.
- **Delivery.** A project given less than its minimum useful share of its *true* cost delivers nothing; money above
  the true cost adds nothing. So a wrong price on the ballot has consequences. A second, kinder reading
  (`welfare_prop`: every rupee delivers its share) is reported beside it, because the threshold is an assumption
  that works against rules that part-fund projects.
- Each business has a "voice" between 0 and 1: how readily and clearly it speaks up.
- The fund is ₹5,00,000. At `cost_mult = 1` the asks on a full list come to roughly 1.3 times the fund, like the
  pilot's board on 25 December 2026 (₹6,51,000 asked of ₹5,00,000).

## 4. Arms

**Idea lists** (`smallgroup/agenda.py`):

| Arm | What reaches the ballot |
| --- | --- |
| `oracle` | One well-made project for every need anyone holds, at its true price (at most 16, the pilot's limit) |
| `human` | Only businesses that speak up propose (chance 0.10 + 0.50 × voice), each for its own top need, tailored to itself (quality 0.7 for others), with its own price guess |
| `ai` | A model of the pilot's drafting with dials: what the interview hears, what one sentence carries, lone needs dropped, ideas folded together, price error |
| `both` | The AI's ideas plus the human proposals, duplicates left in as the pilot's board would |

**Rules.** Tick ballots: `mes_pilot` (the pilot's own code, `tick_ballot._pure_equal_shares`, cost utilities, no
completion), `mes_add1`, `mes_add1u`, `mes_u` (completions from Faliszewski et al. 2023), `mes_score_u` (count
utilities), `greedy_av`, `greedy_per_cost`, `phragmen`, `majority`, `random_fit`, and `best_on_agenda` (the best set
for true benefit; a yardstick, not a rule). Points ballots: the pilot's allocator `cns_allocate` as
`core.compute_plans` calls it: `points_mes` (the live default), `points_utilitarian`, `points_maximin`,
`points_nash`, all with no declared minimums (the pilot's default), and `points_mes_min` with honest minimums.
Ties break as in the pilot: more supporters, then cheaper, then list order.

Not included: Equal Shares with Bounded Overspending (Papasotiropoulos et al. 2025); ranking ballots.

**"Our system"** means the pilot as built in PR 29: the `ai` or `both` idea list, a tick ballot, and `mes_pilot`.

**Ballots** (`smallgroup/ballots.py`). A business would use a project that meets at least 0.10 of its needs. It
misses such a project with probability 0.10 and ticks a useless one with probability 0.05. Points follow worth,
sharpened (power 1.5) with noise. These rates are assumptions; `noise_none` and `noise_high` bracket them.

**Conditions.** `smallgroup/conditions.py` is the frozen list: turnout (80, 60, 40 per cent; and with quiet
businesses staying away), ballot noise, a free-riding rule of thumb (20, 50, 100 per cent of voters), group size
(8, 30, 60), tightness (prices × 2, × 3), how the group divides, and each AI dial alone, plus best and worst cases.

## 5. Measures

Code: `smallgroup/metrics.py`. Truth measures use the hidden needs of **all** businesses, voters or not.

| Name | Definition |
| --- | --- |
| `welfare_ratio` (headline) | Total utility ÷ the best total a chooser with full knowledge could buy with the fund |
| `agenda_eff` | Best total reachable from this idea list ÷ the full-knowledge best. What is lost before the vote |
| `agg_eff` | Total utility ÷ best total reachable from this idea list. What the rule loses |
| `floor` | Mean utility of the worst-off fifth of businesses (3 of 15) |
| `zero_share` | Share of businesses with utility 0 |
| `u_minority`, `u_majority` | Mean utility in the smallest sub-group and in the rest |
| `spent_share`, `waste_share` | Share of the fund allocated; share allocated that bought nothing |
| `margin_vs_greedy` | Share of businesses strictly better off than under `greedy_av` minus share strictly worse off |
| `exclusion` | Of voters who ticked anything, the share with no ticked project funded (Faliszewski et al. 2023) |
| `cost_sat`, `card_sat` | Mean cost, as a share of the fund, and mean number of funded projects a voter ticked |
| `ejr_viol` | Number of unfunded projects that violate EJR+ up to any project (Brill and Peters 2023) |
| `power_ineq` | Mean gap between a voter's share of spending and fund ÷ n, in units of fund ÷ n (Faliszewski et al. 2023) |
| Fragility | Chance the funded set changes, cost kept, and entropy of funding, under ballot noise (Boehmer et al. 2023) and voter dropout (Fairstein et al. 2023) |
| Manipulation | Share of worlds where some business gains by an untruthful ballot; share of businesses that can; size of gain; effect on the others; the same for only removing ticks |

## 6. Guesses made before the run

Written down so they can be wrong in public. They are guesses, not claims.

- **H1.** `mes_pilot` leaves more than a quarter of the fund unspent on average at baseline, and so has lower
  `welfare_ratio` than `mes_add1u` and `greedy_av`.
- **H2.** Among rules that spend the fund (`mes_add1u`, `mes_u`, `greedy_av`, `greedy_per_cost`, `phragmen`), the
  gap in mean `welfare_ratio` between the best and worst rule is smaller than the gap between the `ai` and `oracle`
  idea lists. In words: the idea list matters more than the rule.
- **H3.** Letting a summary carry two needs instead of one (`ai_capacity_2`) raises `welfare_ratio` and `floor`
  more than any single change of voting rule among those five.
- **H4.** Dropping lone needs (`ai_omit_75` against `ai_omit_0`) lowers `floor` and `u_minority` proportionally more
  than it lowers `welfare_ratio`.
- **H5.** The Equal Shares family has lower `exclusion` and `ejr_viol` than `greedy_av`, at some cost in
  `welfare_ratio` when prices are tight (`tight_2`, `tight_3`).
- **H6.** In more than half of worlds, at least one business can gain by an untruthful ballot under every rule
  tested; removing ticks alone works more often under Equal Shares than under `greedy_av`.
- **H7.** With no declared minimums, the points rules part-fund projects below their useful minimum, and
  `waste_share` is higher than for any tick rule.
- **H8 (Study B).** The real prompts carry a business's top need into some drafted idea more often when three or
  more businesses share it than when only one holds it; and second needs are mostly lost at the one-sentence stage.

## 7. Seeds and runs

- Base seed `20270101`. Study A: worlds 0 to 999 per condition. Fragility: worlds 0 to 199, conditions `baseline`
  and `tight_2`, idea lists `ai` and `oracle`, 40 samples per world; the manipulation search cuts a list to its ten
  most-ticked projects so that every ballot can be tried. Study B: worlds 5000 to 5011.
- Each world has separate random streams for the world, each idea list and each ballot, so every arm sees the same
  world.
- While writing the code, small runs used a different seed (`19991231`). No number from them is reported.
- Commands: `python -m smallgroup.run --all`, `python -m smallgroup.robust`, `python -m smallgroup.report`.

## 8. Study B procedure

1. For each of 12 worlds (baseline settings), every business gets a made-up trade and a speaking style from its
   voice: terse and vague (lowest third), plain (middle), fluent and detailed (top third).
2. **Interviews.** A language model writes each owner's side of a short conversation that opens with the pilot's
   fixed question ("What costs your business the most time or money right now?") and one follow-up. It is given the
   business's needs in rank order and told to speak in the owner's words, never the catalogue's. It reports which
   needs it actually voiced. One call writes five businesses.
3. **Agent 1.** The pilot's `AGENT1_SYSTEM` prompt, word for word, sees one interview per call and returns a
   one-sentence summary. Every summary is treated as approved by its business, unedited.
4. **Agent 2.** The pilot's `AGENT2_SYSTEM` prompt, word for word, sees the fifteen summaries and returns ideas with
   prices. Three runs per group: the original order and two shuffles.
5. **Arms.** (a) Agents 1 and 2 on the model the pilot is configured for (Sonnet class); (b) the same on the
   strongest model available (Fable class); (c) Agent 1 allowed "up to three short sentences", Sonnet class, to
   test the one-sentence limit; (d) the pilot's no-model fallback, `_deterministic_synthesize`, on the arm (a)
   summaries; (e) no drafting: each summary is its own idea. Arms (d) and (e) carry no prices, so a person is
   assumed to price them correctly; that favours them.
6. **Judge.** A language model that sees only the catalogue and the text (never who holds what) marks, for every
   summary and every idea, which kinds of need it serves and how well (1 fully, 0.5 partly). Two independent judge
   runs; the first is used, agreement between them is reported.
7. **Scoring.** Ideas become projects: the kinds of need judged served, quality as judged, true cost from the world
   (0.75 × the sum when an idea covers several), ballot price as the AI wrote it. Then the Study A ballots and rules.
8. **Reported.** For every need of every business: was it voiced, did it survive the summary, did it reach an idea;
   split by rank of the need, number of holders, sub-group and speaking style. Per group: number of ideas, ideas
   serving no catalogued need, ideas covering several needs, price error, overlap between runs, and the Study A
   measures against `oracle` and `human` on the same worlds.

Limits known in advance: the model calls run inside a coding-agent harness with the pilot's prompt passed as the
task, not through the pilot's API call; the interview writer is itself a language model, so owners are tidier and
more alike than real owners (Wang et al. 2025; Wu et al. 2026); the judge is a language model of the same family as
one drafter; twelve groups is a small sample for group-level measures. Study B measures the drafting step on
plausible text. It does not show how real owners talk.

## 9. Study C procedure

From Pabulib, take approval-ballot instances with at most 16 projects, the 24 small Mechanical Turk instances
first. For each instance draw 200 electorates of 15 ballots with replacement, keep projects, costs and budget, run
every tick rule, and report the ballot measures of section 5. Guess: the ordering of rules on `spent_share`,
`exclusion` and `ejr_viol` matches Study A's baseline.

## 10. Reporting rules

1. Metrics, conditions and seeds are frozen by this commit, before the first full run.
2. Distributions are reported (5th, 25th, 50th, 75th, 95th percentiles), with means and 95% intervals from 2,000
   bootstrap resamples of worlds. Comparisons between arms are paired by world.
3. Every measure on which our system loses to an alternative is shown, in the summary and not only in an appendix.
4. Code, seeds and summary tables are public. Raw rows are rebuilt from the seeds by one command.
5. The write-up says "illustration" and states the assumptions that drive each result.

## 11. Sources for methods

Peters, Pierczyński, Skowron 2021 (arXiv:2008.13276); Faliszewski et al. 2023 (arXiv:2305.11035); Brill and Peters
2023 (arXiv:2302.01989); Boehmer et al. 2023 (arXiv:2305.08125); Fairstein, Benadè, Gal 2023 (arXiv:2302.13316);
Papasotiropoulos et al. 2025 (arXiv:2409.15005); Yang et al. 2024 (arXiv:2402.01766); Majumdar, Elkind, Pournaras
2026 (arXiv:2406.11871); Zhu et al. 2026 (arXiv:2510.05154); Zhang et al. 2024 (arXiv:2311.07884); Wang,
Morgenstern, Dickerson 2025 (arXiv:2402.01908); Wu et al. 2026 (arXiv:2506.19806); Anthis et al. 2025
(arXiv:2504.02234); Stolicki, Szufa, Talmon 2020 (arXiv:2012.06539).
