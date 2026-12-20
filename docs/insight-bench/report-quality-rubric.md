# Report quality in the insight bench

`report-quality-v1` evaluates the reports a reader receives. The insight grade measures evidence yield under strict cited-page credit. The rubric adds separate measures of coverage, faithfulness, synthesis, calibration, source quality, and directness. It emits no combined score or pass/fail verdict. Its results are exploratory until human agreement has been measured.

## Run the rubric

Finish `sew insight grade` on the run first. The rubric reads the existing `grading/` artifacts and uses captured pages without fetching them again.

```sh
sew insight rubric --run RUN --dry-run
SEW_HARNESS_LIVE=1 sew insight rubric --run RUN --harness-auth account
```

`--questions` and `--arms` take comma-separated question and setup IDs. These filters restrict which reports are compared. Coverage still uses the full graded pool for each selected question. Use `--set-file` for a set outside the installed catalog. Its digest must match the run. `--seed` overrides the grade's saved seed. `--opponents` defaults to six.

The fixed writer defaults to Claude Code with `claude-sonnet-5-5`. The primary judge defaults to Claude Code with `claude-opus-5-5`. The agreement judge defaults to Codex with `gpt-5.6-sol`. `--writer-harness` and `--writer-model` select one writer for the entire invocation. `--judge-harness`, `--judge-model`, `--agreement-judge`, and `--agreement-model` select the judges, which must use separate harness families. `--harness-auth` and `--claude-broker-provider` use the same account and broker settings as the insight grade.

Dry-run lists each writer, coverage batch, claim inventory, and pair in both orders, with scheduled call counts across the judges. Page verification is content-dependent. Once claim inventories exist, the schedule records the captured pages and verification batch counts per question. The counts describe scheduled calls before checkpoint reuse or reply retries and exclude repair turns. A subscription limit stops grading immediately. Repeat the command with the same harness and model pins to resume from completed calls. Changing account or broker routing preserves checkpoint reuse. Each new checkpoint records the routing used for that call.

If the usual attempts fail a claim inventory's quote check, repair can add up to three primary-judge calls per report. The repair request shows the full previous inventory with quotes and citation numbers and marks each rejected claim with its reason. It asks for the full inventory again. If a reply is malformed or the judge hits a retryable transport error, the next available turn repeats the last repair request. The same verbatim quote and citation checks apply on every turn. Accepted replies are saved in the original checkpoint with their `repair_turns` count. Earlier checkpoints count as zero. The verdicts record `repair_turns` per report. The summary gives the number of inventories repaired and the maximum turns used by one inventory, and the method reports these counts when any report needed repair.

Each plan writes a bundle under `RUN/report-rubric/report-quality-v1/<plan-id>/`. Filtered runs have their own plan directories. Plans share matching call checkpoints in the rubric version's `calls/` directory. `reports.json` records the normalized report and word count per cell. `key-facts.json` identifies the facts and their stored snapshots. `schedule.json` records comparison order, method pins, and the model settings supplied for the invocation. `verdicts.json` contains evidence labels, both ordered preferences and reasons, and the reconciled preferences. `summary.json` and `REPORT.md` present the results.

## Reports and evidence

Answer-kind cells use the existing rendered answer. Results-kind cells go through `report-writer-v1` with the question and only the result material available to the extractor for that cell. The bundle records the writer harness, model, and prompt digest. Both kinds use numbered inline markers and a source list numbered by first appearance. Normalization strips presentation wrappers, tool traces, and setup-identifying text. Blinding preserves product names used in the question or reader context and removes full setup IDs. Source URLs use captured final destinations where available, with common tracking parameters removed. Unresolved wrappers and identifying URLs are withheld from judge views. A redirect between ordinary source hosts can still display its final destination. Report wording and subject matter may still suggest an origin.

- **Coverage** uses value-three clusters found by at least two setups, with a supported representative from the insight grade. The pool orders facts by descending value and setup count, then ascending cluster ID, and keeps up to 40 per question. The qualified and dropped counts are saved. Each judge labels `fact_i` as present or absent using the report and the captured source. The recall calculation is mechanical and weights each fact by its value. Source text is shared within a batch and oversized pages use the insight verifier’s bounded excerpt with the complete snapshot retained for audit. Coverage is relative. The same retrieval setups help define the pool and are evaluated against it, so facts no setup found receive no weight.
- **Faithfulness** starts from a shared inventory of cited atomic claims and the inline citations attached to each. Both judges use the existing strict page-verification prompt against the cited captures. At least one of the claim's own pages must support the complete claim. A claim with an unavailable citation and no supporting page has a `null` verdict. It stays in the score denominator and is excluded from judge agreement. The summary totals the unavailable cited URLs per setup, counting a URL once per report. Uncited assertions are outside the denominator, and a report with no cited claims has no faithfulness estimate. The metric depends on the inventory identifying the report's claims and citations accurately.
- **Synthesis, calibration, source quality, and directness** use the pairwise anchors in `report-quality-v1`. Each judge sees the question, the set context, the anchors, and both reports as A and B. A seeded balanced incomplete schedule gives each available report up to the requested number of opponents, limited by the other reports on the question. If the number of reports and the requested degree are both odd, one seeded report has one fewer opponent. Both orders are judged. A preference counts as a win only when it follows the same report after swapping. Other outcomes count as a tie.

Pairwise results are published by dimension and judge as Bradley–Terry log strengths, with ties counted as half wins and a fixed unit ridge penalty to make the fit finite under separation. The 95% percentile intervals refit the model after resampling whole questions. The summary counts non-converging bootstrap fits and omits them from the intervals. If the pooled fit fails, that judge and dimension have no strength estimates. Setups without comparisons have no estimate. Compare strengths within connected components. The length restriction can disconnect the comparison graph. Agreement uses exact agreement and Cohen’s kappa, with undefined kappa shown as missing.

The fixed writer and primary judge can share a model family. A judge might prefer its family's style, so the two judges' results are reported individually alongside their agreement. Judges are instructed that length is not quality. Word counts exclude citation markers and the source list. The full pairwise results and the subset within a factor of 1.5 in length are both reported. The subset changes which reports are compared and does not identify the causal effect of writing more.

## Human calibration

Add `--calibration-export N` to a rubric invocation to draw up to `N` pairs without replacement using the rubric seed. The bundle's `calibration/pairs.json` contains the blinded reports, anchors, and randomized A/B assignments. Give annotators that file and a copy of `calibration/labels.json`. The matching key is for the grader. Annotators fill each dimension with `A`, `B`, or `tie`. Leave unreviewed dimensions as `null` and preserve the plan, export, and pair IDs.

Re-exporting the same sample preserves the existing label sheet. Export stops before replacing any calibration files if the existing label sheet cannot be read or its labels or pair judgments are not JSON objects. To draw a different sample after filling in labels, save the entire calibration bundle elsewhere and move the filled `calibration/labels.json` out of the export directory first. Keep each completed label sheet with its matching pairs and key.

```sh
sew insight rubric --run RUN --calibration-import LABELS.json
```

Import runs offline and reports each judge's agreement with the human labels per dimension. The export ID binds the sheet to its original assignments and completed judge results.

## Draft analysis plan for the next study

This is a draft for preregistration. Before collection, freeze the question and setup list, assignment rules, evidence-grade inputs, writer and judge pins, seed, opponent count, and human calibration sample. Classify setups in advance as native research endpoints or search APIs with the fixed writer. Compare the groups on shared questions, with equal weight per question and equal weight per setup within each group. The primary outcomes are pooled-fact coverage and synthesis. For coverage, compare per-question weighted recall and resample questions for the group contrast. For synthesis, use the difference in mean group log strengths within connected comparisons and refit on each question resample. Present both judges and the length-matched synthesis sensitivity analysis. Report the remaining dimensions as secondary outcomes. Record unavailable estimates, denominator changes, judge and human agreement, and the pooled-fact and model-family caveats alongside the comparisons.
