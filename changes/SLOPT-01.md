Insight grading now accepts common citation formats and keeps unresolved citations
local to individual claims. Extract-v2 puts sources and their published dates first,
records a verbatim quote and match diagnostic per claim, and keeps raw model replies
local. Each raw-reply file records the cell digest and the latest batch of
replies. Search cells default to per-result extraction with limits of 8 claims per
result and 60 per cell. Research answers still use one call, capped at 60 claims.

`sew insight regrade` replays stored cells into a new versioned grading tree without
repeating vendor searches. `--resume` continues an interrupted regrade with its
saved artifacts. `sew insight report --grading NAME` selects a tree.
The grading manifest pins the extraction version and mode. Extract-v1 and extract-v2
scores are not comparable.

Private insight runs can be graded and reported through a symlinked state root.
Topic grading counts the corrective attempt after a non-JSON judge reply and
marks the affected question incomplete if the stance judge still fails.
