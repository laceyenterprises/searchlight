Insight grade, regrade, and rubric accept a Codex broker provider selector.
The grading manifest records the broker identity for each Codex role.
Codex usage and rate limits stop at a resumable checkpoint, and Codex
sign-in failures count toward the grading authentication threshold.
Legacy grade and rubric resumes adopt a confirmed Codex provider when the
saved provider is unknown. Grading stops also preserve partial Codex replies
when the broker provider changes or another stop interrupts the item.
If the broker stops confirming a provider pin mid-run, grade and rubric
pause and retain completed replies for resume. Codex uses stderr to classify
auth failures only when structured events are absent. Grades using a Claude
token pool must restore the original Codex provider to resume.
