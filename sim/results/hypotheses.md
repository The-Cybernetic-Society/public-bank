# The guesses, checked

Each guess from PREREGISTRATION.md section 6, with the numbers that decide it. Means with 95% intervals.

## H1: pure Equal Shares leaves more than a quarter unspent and loses on total benefit. **Holds.**

- Share of the fund spent by `mes_pilot`, AI idea list, baseline: 0.477 (0.469 to 0.485).
- `welfare_ratio`, pilot minus `mes_add1u`: -0.130 (-0.135 to -0.124); pilot minus `greedy_av`: -0.131 (-0.136 to -0.125).

## H2: the idea list matters more than the rule. **Holds.**

- Gap in mean `welfare_ratio` between the best and worst fund-spending rule on the AI list: 0.007 (mes_add1u 0.633, mes_u 0.636, greedy_av 0.635, greedy_per_cost 0.632, phragmen 0.629).
- Gap between the full-knowledge list and the AI list under the same rule: mes_add1u 0.303, greedy_av 0.292.

## H3: two needs per summary helps more than any change of rule. **Holds.**

- Gain from `ai_capacity_2` over baseline under `mes_add1u`: `welfare_ratio` 0.062 (0.052 to 0.072), `floor` 0.040 (0.031 to 0.049).
- Largest gap between fund-spending rules at baseline: `welfare_ratio` 0.007, `floor` 0.003.

## H4: dropping lone needs hurts the worst-off and the small group more than the total. **Holds.**

- Relative change from `ai_omit_0` to `ai_omit_75` under `mes_add1u`: `welfare_ratio` -23.4%, `floor` -59.7%, `u_minority` -32.7%.

## H5: Equal Shares with completion excludes fewer voters and violates the fairness test less than greedy. **Holds.**

| Condition | Rule | Exclusion | Greedy's | EJR+ violations | Greedy's | Welfare ratio | Greedy's |
| --- | --- | --- | --- | --- | --- | --- | --- |
| baseline | mes_pilot | 0.069 | 0.013 | 0.000 | 0.017 | 0.504 | 0.635 |
| baseline | mes_add1u | 0.010 | 0.013 | 0.000 | 0.017 | 0.633 | 0.635 |
| baseline | mes_u | 0.012 | 0.013 | 0.000 | 0.017 | 0.636 | 0.635 |
| tight_2 | mes_pilot | 0.223 | 0.104 | 0.001 | 0.027 | 0.452 | 0.658 |
| tight_2 | mes_add1u | 0.089 | 0.104 | 0.000 | 0.027 | 0.661 | 0.658 |
| tight_2 | mes_u | 0.095 | 0.104 | 0.000 | 0.027 | 0.664 | 0.658 |
| tight_3 | mes_pilot | 0.389 | 0.196 | 0.001 | 0.041 | 0.384 | 0.661 |
| tight_3 | mes_add1u | 0.176 | 0.196 | 0.000 | 0.041 | 0.661 | 0.661 |
| tight_3 | mes_u | 0.185 | 0.196 | 0.000 | 0.041 | 0.663 | 0.661 |

## H7: points rules with no minimums waste more than any tick rule. **Holds.**

- `waste_share`, AI list, baseline: majority 0.021, mes_pilot 0.106, best_on_agenda 0.128, phragmen 0.183, mes_score_u 0.186, greedy_per_cost 0.186, mes_add1 0.188, mes_add1u 0.190, mes_u 0.192, greedy_av 0.196, points_mes_min 0.197, random_fit 0.201, points_mes 0.214, points_utilitarian 0.214, points_nash 0.222, points_maximin 0.226.

## H6: in most worlds someone can gain by an untruthful ballot under every rule, and dropping ticks works more often under Equal Shares. **Does not hold.**

- Share of worlds where some business can gain (AI list, baseline): mes_pilot 0.585 (0.520 to 0.655), mes_u 0.210 (0.155 to 0.265), greedy_av 0.205 (0.150 to 0.260), greedy_per_cost 0.140 (0.090 to 0.190), phragmen 0.185 (0.130 to 0.240).
- Share where removing ticks alone gains: mes_pilot 0.415 (0.345 to 0.480), mes_u 0.090 (0.055 to 0.135), greedy_av 0.075 (0.040 to 0.115), greedy_per_cost 0.030 (0.010 to 0.055), phragmen 0.105 (0.065 to 0.150).

