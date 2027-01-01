# Deviations from the frozen design

Anything that differs from `PREREGISTRATION.md` as committed in df51030, with the reason. The frozen file is not edited.

1. **Count of conditions (a wording error, not a change).** Section 2 of the frozen file says "41 conditions". The
   frozen list in `smallgroup/conditions.py`, in the same commit, has 42: `both_dedupe` was added before the freeze
   and the sentence was not updated. The run uses the 42 in the code.
2. **Commit time.** The repository's habit is to stamp commits at noon India time. The freeze commit carries its
   true time instead, so that "frozen before the first full run" can be checked against the clock.
3. **A rounding defect in the pilot's Equal Shares code, found by another test after the freeze.**
   `tick_ballot._pure_equal_shares` (PR 29) floors each voter's share to whole paise, so a project its supporters
   can afford exactly is refused (with 15 voters, each share is ₹33,333.33; three untouched shares fall one paisa
   short of ₹1,00,000). The frozen results keep the code as frozen, because that is the pilot as built. A check
   added after the freeze reran `mes_pilot` with exact shares on the frozen worlds: the funded set differed in
   0 to 3 of 1,000 worlds per idea list (conditions `baseline`, `tight_2`, `n_30`), and mean spending and mean
   utility moved in the fourth decimal place. The defect is real and should be fixed in the pilot, but it does not
   change any result here. The check is `tests/roundcheck.py`.
4. **An exploratory arm added after the freeze: more than one round.** The pilot plans a second round if money
   remains, so one round understates what pure Equal Shares finally delivers. `smallgroup/exploratory.py` reruns the
   pilot's rule on the leftover fund (one extra round, and rounds until nothing more is funded), with the same
   ballots. It was added after seeing how much the rule leaves unspent on the dev seed and in the rounding check,
   before the main tables were read. It is reported as exploratory, apart from the frozen results.
5. **Study B details the frozen text left open.** Judge A runs on the Fable-class model and judge B on the
   Opus-class model, so their agreement is across two models and not two runs of one. Model calls ran at low
   reasoning effort for the two drafting agents and medium for the judges. A usage limit stopped the Agent 1 calls
   part-way; they were restarted and the 149 finished calls were kept.
6. **Study B, exploratory additions after seeing its first tables.** (a) Every language-model arm is also scored
   with correct prices (`+trueprice` rows), to separate what drafting loses through which ideas it makes from
   what it loses through the prices it writes. (b) "In an idea" in the need audit means some idea on the list
   serves that kind of need, whoever voiced it; the frozen text did not say which. (c) The prices a model writes are
   compared with the made-up catalogue's prices, which the model cannot know, so a gap between them is not a model
   error by itself. What is informative is how far two models, or two runs, disagree with each other.
7. **Study C sampling.** Pabulib holds 629 city approval instances with 5 to 16 projects that are not fully
   funded. To keep the download small, a seeded random sample of 100 was used (seed 20270101; the list is in
   `results/studyc_selection.json`), plus all twelve Mechanical Turk approval instances. Six of those twelve have
   20 projects, above the frozen limit of 16; they are reported, and the six with 10 projects are also reported
   apart. Intervals are from resampling instances. The ballot files are not in this repository: Pabulib's terms
   are non-commercial use with credit, so they are fetched from pabulib.org by name.
