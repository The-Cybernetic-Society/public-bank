# Forecasting experiments

Three checks on `publicbank/forecast.py` and `publicbank/scoring.py`, run on 1 January 2027. No real business appears in any of them.

| Script | What it does | What it can say |
|---|---|---|
| `power.py` | Simulates the pilot's first round many times with a twin of known skill. No model. | How often the plan's comparison comes out right, and how often it reaches p < 0.05, for 2 to 50 funded proposals. |
| `madeup.py` | Two invented towns of fifteen businesses and eight proposals, run through the real pipeline: prompts, three runs, rules, two chained seals, outcomes, score. | That the pipeline works end to end, how much the runs disagree, whether the forecasts contradict each other, and whether they move with the evidence. Not how good the twin is: the "truth" is a formula in the script. |
| `forecastbench.py` | 516 prediction-market questions from ForecastBench sets of 2 August to 27 September 2026, resolved since, scored four ways (model, crowd, fixed rule, model and crowd averaged). | How the same runs-and-averaging machinery does on real outcomes from after the model's training ended. None of the questions is about a small business. |

`results/` holds the numbers, and the model's answers so the scores can be rerun (`madeup.py score`, `forecastbench.py score`, after
copying the answers into `OUT/answers/`). The ForecastBench questions themselves are downloaded, not kept here (CC BY-SA 4.0,
Forecasting Research Institute).

How the model was asked: the service calls the API one forecast at a time. Here, to stay off the paid API, each run was answered by
a separate Claude session reading a file of prompts: sixteen businesses, or sixty questions, per session. `results/served-models.json`
is the tally from the sessions' own transcripts: all 27 ForecastBench runs and all 8 made-up runs that answered were served by
`claude-fable-5-2` on every reply, and each called only the file-read and file-write tools, so none searched the web. The other 4
made-up runs never reached a model: the session quota ran out, which is why one town lacks its `nobase` condition and one of its
three `full` runs. Answering in batches is not the same as answering alone, so run-to-run spread here is probably understated.
`api_run.py` repeats either experiment through the API, one forecast per call, with the serving model logged per call.
