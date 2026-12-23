Bench model roles can select Agent OS worker classes from ordered per-role
candidates. Insight grade, regrade and rubric can swap the affected role at a
checkpoint after a usage limit, repeated auth failures or a capacity stop.
Grading reuses its model pins and skips auth for roles whose work is current.
An explicitly allowed model change is recorded in grading metadata and report
caveats. Existing harness and account selectors remain available.

Role environment variables apply to every subcommand that accepts the
corresponding role flag. The CLI names the variable when it supplies the
selection. Persona and topic dry runs use registry facts without consuming
capacity or requesting a credential. They preview the first compatible class
in candidate order. Persona approval still pins the previewed class, harness
and model, so review a new preview if the live selection changes. Persona run
requires a Claude Code extractor class. Topic grade uses the run's saved
extractor model when the worker class has no explicit model pin. Topic brief
uses the same pin for live selection and preview.

GAP keeps its Claude Code primary and Codex second or agreement judge.
Insight rubric skips classes that match the other judge's harness on initial
selection and keeps each judge on its initial harness across swaps.
Grading records credential provider rotation within
a class while preserving its harness and model pins.
The local kernel preserves an existing provider hold if a later fallback class
cannot be resolved. It logs the unresolved class and tries any remaining classes.

Insight run pauses when its extractor class reaches a limit. The run keeps
completed writer caches and saves a completed first search round as partial
if its follow-up gap check stopped. Resume with the same command to continue
pending cells. A cell with a billed search POST retains its partial evidence
under the existing protection against replaying paid searches.

Those retained partial cells remain ungraded and are excluded from rubric
scoring. To recover a question after the extractor is available, run that
question and arm again under a new run ID with a budget for the first round.
