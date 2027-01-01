# How the twin's forecasts will be scored

**Draft 0.1, 1 January 2027. Not yet in force.** This plan takes effect when the first seal of a round carries the
SHA-256 of this file (`forecast.plan_hash`). From then on it is not edited for that round: a change is a new file
version, used from the next round, and anything done differently from what is written here is listed under
"Departures" in the report. The numbers marked *to be confirmed* are the fund's to set before that first seal.

The code that carries this out is `publicbank/forecast.py` (making, sealing, outcomes) and `publicbank/scoring.py`
(the arithmetic). Both are in the public repository, and the arithmetic needs nothing but the revealed forecasts and the
published outcomes.

## 1. What is forecast

A forecast is a chance, from 2% to 98%, that a yes-or-no question will be answered yes. The questions are fixed here.

| id | Question | About | Answered by | When |
|---|---|---|---|---|
| `tick` | When the vote closes, will this business have given this proposal any of its points? | a business and a proposal | the ballots | vote close |
| `bought_1m` | If it is funded: one month after the result, has it been bought and is it working? | a proposal | receipt and photo, checked by the treasurer | 1 month |
| `used_1m` | If it is funded, bought and working: does this business say it used it in the last week? | a business and a proposal | the owner | 1 month |
| `using_3m` | If it is funded, bought and working: does this business say it is still using it? | a business and a proposal | the owner | 3 months |
| `helped_3m` | If it is funded, bought and working: does the owner say it raised sales, cut costs or saved work? | a business and a proposal | the owner | 3 months |
| `again_3m` | If it is funded, bought and working: does the owner say they would spend the fund on this again? | a business and a proposal | the owner | 3 months |

Whether a purchase arrives is one question about the proposal. The four questions about use assume it did. A late
delivery is then one miss for the twin, not one miss for every business that would have used it.

"Any of its points" means any support on the ballot as it is run: a tick on a tick ballot, more than zero points on a
points ballot.

No rupee amounts are forecast in the first round.

## 2. Who forecasts

| Source | What it is | Sealed |
|---|---|---|
| `twin` | The AI model, given what the business said in its conversation and the proposals. Five runs through five fixed lenses, averaged in log-odds. A forecast is kept only if at least three runs were usable. No correction of confidence is applied. | before the vote |
| `rule_fixed` | The same number for every business and proposal: tick 25%, bought 80%, used 60%, still using 50%, helped 50%, again 60%. *To be confirmed.* No sourced rate exists for how often a small shared purchase is still in use at three months, so these are judgements. | before the vote |
| `rule_said` | For `tick` only: 80% if the business backs the proposal or said yes to it in its conversation, 10% if it said no, 25% otherwise. | before the vote |
| `owner` | For `using_3m` only, and only if the fund decides to ask: one tap beside each proposal an owner ticks. Sure = 90%, Probably = 70%, Not sure = 50%. | when the ballot closes |
| `twin_owner_mean` | The plain average of `twin` and `owner` where both exist. Not sealed, because the two it is made from are. | |

The twin is never told a person's name, a phone number, an address, the sliders an owner set, any ballot, any owner's
forecast or any outcome. It does not vote, and nothing it forecasts changes a ballot, a proposal or a plan.

**Owners do not see any forecast before they vote.** *To be confirmed.* If the fund decides to show forecasts, `tick`
is no longer a test of the twin, because the forecast would have helped cause the answer, and this plan must be
reissued before the seal.

## 3. Sealing

1. Before the ballot opens, every forecast is given a random salt and hashed. The hashes make one Merkle root. The
   seal is the root, the count, the hash of this plan, the code revision and the previous seal's hash, hashed together.
2. The seal's hash is published in three places the service cannot rewrite: `/commons/<pool>/seals.json` saved to the
   Internet Archive, a commit in the public repository, and a message to the businesses' group. A seal proves nothing
   until a copy exists outside the service, so the vote does not open before the three are done.
3. All forecasts are sealed together, including the ones that will look bad. A forecast made or changed after the
   seal is never scored.
4. Owner forecasts are sealed in a second seal when the ballot closes, chained to the first.
5. After the vote closes the forecasts are revealed with their salts. Anyone can check them against the seal with
   `python -m publicbank.forecast verify <file>`. The twin's written reasons quote businesses, so only their hash is
   public; audit holds the text.

## 4. Outcomes

- `tick` is read from the ballots. A business that cast no ballot has no answer.
- A proposal that is not funded has no answer to any other question.
- If a proposal is funded but not bought and working at a check-in, `bought_1m` is no, and the use questions at that
  check-in have no answer. The count of these is reported.
- Use questions are asked of every business that ticked or backs the funded proposal. A business that does not answer
  within fourteen days of being asked twice has no answer. The count is reported, and the main table is repeated with
  every such silence counted as no.
- Outcomes are entered by audit, never by the twin or by whoever runs the twin. Every entry is kept; a correction is a
  new entry with a note, and the latest stands.

## 5. The score

Each forecast gets a Brier score: the forecast minus what happened (1 or 0), squared. Lower is better. Saying 50%
every time scores 0.25. The log score and a calibration table (of the things put at about 70%, how many happened) are
reported beside it.

Sources are compared only on the pairs both of them forecast. The difference in mean Brier score is given with a 95%
interval from a bootstrap of 10,000 draws that resamples whole proposals, and again resampling whole businesses,
because answers about one purchase move together and so do answers from one owner. An exact sign-flip test on the
per-cluster sums is reported with the smallest p-value that number of clusters could ever give.

Three comparisons are named in advance. Everything else is exploratory and is labelled so.

1. **Ticks: `twin` against `rule_said`,** resampling businesses. This is the only comparison the first round can
   settle either way: about fifteen businesses and a dozen proposals give up to 180 answers in fifteen clusters.
2. **Use: `twin` against `rule_fixed` on `using_3m`,** resampling proposals.
3. **Use: `twin` against `owner` on `using_3m`,** resampling proposals, if owners were asked.

## 6. What will and will not be claimed

- "The twin did better than X" is written only when the interval for the difference excludes zero under both ways of
  resampling. Otherwise the report says the difference and that the round cannot tell.
- With fewer than six funded proposals the sign test cannot reach p = 0.05 whatever happens (two proposals: 0.5;
  three: 0.25; five: 0.06). For comparisons 2 and 3 the first round is therefore described, not tested.
- The simulation in `experiments/forecasting/power.py` puts numbers on this. With three funded proposals, five
  businesses each and four questions (60 answers), a twin that truly reads the businesses fairly well (skill 0.5 on a
  scale of 0 to 1) looks better than a well-set fixed rule in 78% of simulated pilots and reaches p < 0.05 in none.
  With eight proposals it reaches it in 18%; with twenty, in 43%; with fifty, in 84%.
- No correction of the twin's confidence is fitted in the first round. Published corrections have helped one model
  and hurt the next, and thirty answers cannot tell which. Any correction fitted later is tried only on forecasts it
  was not fitted on, and is reported as exploratory.
- A forecast that an idea would fail cannot be checked if the idea is not funded. The report says how many forecasts
  were never tested for this reason.
- Owners report their own outcomes, and an owner who said Sure may be slow to say it failed. `bought_1m` rests on a
  receipt and a photo and is reported separately.
- The twin's ten worst forecasts are printed with its written reasons beside what happened. This is the most useful
  part of the report, because it shows which evidence the twin lacked.

## 7. What is reported, and when

At vote close: the tick table, comparison 1, calibration, and the count of contradictions among the twin's own
forecasts (`scoring.coherence`). At one month and at three months: the tables for the questions resolved by then,
comparisons 2 and 3, the counts of questions with no answer and why, the worst misses, and departures from this plan.
The revealed forecasts and the outcomes by business code are published with each report so the tables can be rerun.

## Departures

None yet.
