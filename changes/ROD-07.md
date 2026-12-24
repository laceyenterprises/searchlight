# ROD-07 — Research reports with grade cards and cost receipts

The desk renders each kit's section order, intake fields and notices as Markdown, standalone print HTML and `rod-report/v1` JSON. The grade card records observed diligence, claim and rubric results, provider retention basis and evidence status. Standard publication-grade runs include captured pages and a pinned manifest with digests. Legal reports repeat the jurisdiction, as-of date and notice when printed.

The cost receipt shows collection fees, model usage at list rates, reported provider bills and recorded host pool spend. It lists calls with incomplete pricing. A provider's combined bill stays at the call level when it supplies no separate charge for tokens and tools. Token counts keep reasoning out of output. The run list omits per-call receipt rows; the run and report routes keep them.

Offline fixtures cover all kits, hostile HTML input, the legal print header, schema validation, receipt arithmetic, evidence digests, and repeated owner downloads through discard or expiry. They also exercise proxy access checks, checkpoint reuse and publication grading with fake providers.

The state-machine source inventory in `state-machines.json` was refreshed for `rod/pipeline.py`, `rod/report.py` and `rod/report_cost.py`; no state or transition changed.
