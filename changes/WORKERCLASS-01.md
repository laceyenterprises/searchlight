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
and model, so review a new preview if the live selection changes.

GAP keeps its Claude Code primary and Codex second or agreement judge.
Insight rubric skips classes that match the other judge's harness on initial
selection and keeps each judge on its initial harness across swaps.
Grading records credential provider rotation within
a class while preserving its harness and model pins.
