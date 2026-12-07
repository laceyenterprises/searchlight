# PRB-07 — Publish persona scores and an executable recipe

`sew persona report --run-dir DIR` renders a graded study into six files under
`DIR/report/`. `sew persona publish --run-dir DIR --to REPORT_DIR` writes the
same bundle for sharing. In a Searchlight checkout, publishing under `reports/`
adds the study to the reports index and rebuilds the site. The report and
phone-first dashboard show five task-family rankings, 95% ranges, costs and
named traps. Metrics show first-party, public-page and consensus truth separately.

The recipe includes a union of tied discovery arms and ordered fallbacks for
other ties. When the benchmark hybrid is selected, its concrete steps come
from the run manifest's pinned recipe. The output includes the selecting study,
observation date and source recipe digests for carried steps. Imported arms
participate in the rankings. Selection uses registered executors and carries
forward the input for any family without a graded executable choice.

The public bundle projects aggregate grades and verified discovery follower
counts. Below-floor and unknown-size profiles use pseudonyms. A new opt-out
removes identifying rows when the bundle is refreshed with `--replace`.
The original aggregate grades remain a record of the study at grading time.

Offline tests cover a golden report, schema-based site discovery and publication
checks, redaction, an outright hybrid win, a deduplicated discovery tie and
refusal of cyclic and unresolved recipes.

Published summaries retain the eligible recipe steps for independent historical
validation. Report writes stage the bundle before updating existing files.
