Bench model roles can select Agent OS worker classes from ordered per-role
candidates. Insight grade, regrade and rubric can swap the affected role at a
checkpoint after a usage limit, repeated auth failures or a capacity stop.
Grading reuses its model pins and skips auth for roles whose work is current.
An explicitly allowed model change is recorded in grading metadata and report
caveats. Existing harness and account selectors remain available.
