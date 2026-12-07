# TRP-03 — Run frozen research topics with an outbound guard

`sew topic run` plans a frozen set against the topic's arms or four default INS
profiles. Question and cluster filters narrow the run. The dry run reports
estimated spend, the model-call budget, checked cells and pending wire checks
without making calls or writing files. Approved digests bind the exact bytes
used for planning. Live runs require the existing harness gate.

Runs keep their manifest, query cache and spend ledger under `topic/runs` in
the state root. Pass `--run <run-id>` with the same topic file, state root and
extractor model to resume an existing run across UTC dates. Find the ID in the
dry-run output or in `topic/runs`. Without `--run`, the CLI selects today's
UTC-dated ID. A resume keeps the original request-rendering date, reuses
completed cells, and carries forward spend and model-call counts. The manifest
retains the original caps and the union of questions across passes. Explicit
cap flags apply to the current pass against cumulative usage.

A rendered request that matches `never_send` gets one rewrite. If the rewrite
still matches, the cell records `blocked_term` with zero spend. Dry run also
checks the initial request for profiles that can render without a query writer.
All follow-up requests are checked at the transport boundary. If an accepted
asynchronous run has a blocked status, stop or result request, the cell records
the vendor handle and the failed stage. The dry run identifies the affected
cell. Inspect its record and use the vendor's controls to verify whether the
run is still active and stop it if needed.

Private runs require state outside a git work tree, use an owner-only run
directory and owner-only JSON writes, and refuse publication. Avoided domains
are removed from search results and answer citations eligible for credit.
Answer-type profiles still pass the original answer text to the extractor.

Offline tests cover dry runs, filters, cap and digest refusals, resume, the
model-call budget, both guard outcomes, follow-up requests, avoided domains,
credential scrubbing and private paths. The spend ledger reserves each cell's
profile estimate, retains unsettled reservations across interruptions and
reconciles vendor-reported charges. Actual metered charges can exceed the
estimate after a vendor has accepted a request.
