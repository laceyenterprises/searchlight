# TRP-06 — Refresh stale topic evidence and compare briefs

`sew topic refresh --run R` selects questions whose oldest dated, verified
source is older than the frozen freshness window. It records the previous
run and looks back through partial refreshes for questions skipped in later
runs. When a shared `--out` directory has been overwritten by a later run,
refresh can use the original run's local brief or verified grading.
Use `--all` to run the whole current frozen set, including questions
without dated evidence. Refresh uses the pinned extractor and the previous
spend and model-call bounds, with a lower topic spend cap taking precedence.
Use `--dry-run` to preview the selection. A private run requires a private
topic for refresh and uses the existing run and outbound guards.

`sew topic diff --run A --run B` writes `diff.json` and `DIFF.md` beside the
newer brief, including briefs written with `--out` after this change.
For same-day runs without distinct creation timestamps, diff uses refresh
lineage to determine the order and reports an error if that is ambiguous.
The reports show strength, source and conflict changes, and whether the
answer wording changed. Questions present in only one brief have no evidence
comparison. An answer's citation markers can change independently of its
wording. New briefs identify conflicts by verified claim text. For older
briefs, the comparison uses the cited source pair and the recorded reason.
A private diff requires a private destination brief outside Git work trees.
New private brief output directories are created with owner-only permissions.

Offline tests cover the freshness boundary, verified grading without a
brief, `--all` after re-freezing, the live-gated CLI with a stub writer, shared
brief output across partial refreshes, same-day diff ordering, each diff
change, and the private brief, refresh and diff write rules.
