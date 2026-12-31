# Deviations from the frozen design

Anything that differs from `PREREGISTRATION.md` as committed in df51030, with the reason. The frozen file is not edited.

1. **Count of conditions (a wording error, not a change).** Section 2 of the frozen file says "41 conditions". The
   frozen list in `smallgroup/conditions.py`, in the same commit, has 42: `both_dedupe` was added before the freeze
   and the sentence was not updated. The run uses the 42 in the code.
2. **Commit time.** The repository's habit is to stamp commits at noon India time. The freeze commit carries its
   true time instead, so that "frozen before the first full run" can be checked against the clock.
