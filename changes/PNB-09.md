# PNB-09 — Compare grading spend with a reference tier

`insight cost-receipt` prices the recorded grading and rubric tokens at their
own model rates and at a reference tier. It reports billing and amortization
when the records support them, accounts for carried usage once, and shows
unpriced calls and coverage gaps. Both price comparisons exclude collection.

`insight spot-check` samples cells by arm and question, reruns one role through
the selected kernel, and compares the reference verdicts with production and
with production's rerun noise. Results and spending are recorded under the
run's report directory. The production tree and method pins are read-only.

The judge comparison holds clusters and verification fixed and measures
agreement on the existing findings' 0–3 valuations. The extractor comparison
uses normalized claim and citation sets. Cache write estimates use the
shortest priced retention because unit usage lacks a retention breakdown.

Offline fixtures cover receipt arithmetic, unpriced usage, stratification,
Wilson intervals, class validation, mixed production classes, noise and cost
by rerun, missing Local classes, and unchanged grading and replay files.
