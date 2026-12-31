# sim: a simulation study of the Commons mechanism in small groups

Made-up businesses, the pilot's real voting code. An illustration of the mechanism under stated assumptions,
not evidence that the pilot works.

- `PREREGISTRATION.md`: the design, measures, guesses and seeds, frozen before the first full run.
- `DEVIATIONS.md`: anything changed after the freeze, and why (created when there is something to list).
- `smallgroup/`: the code. `world.py` (businesses, needs, what a plan is worth), `agenda.py` (how an idea list
  gets made), `ballots.py`, `rules.py` (the pilot's rules and the baselines), `metrics.py`, `conditions.py`,
  `run.py` (Study A), `robust.py` (noise, dropout, manipulation).
- `tests/test_sim.py`: checks of the simulation's own code.
- `results/`: summary tables and figures. Raw rows are not in git; one command rebuilds them from the seeds.

Run from this folder with the node's Python environment (numpy and scipy are the only needs):

    python tests/test_sim.py
    python -m smallgroup.run --all          # about an hour on ten cores
    python -m smallgroup.robust             # about an hour
