# TRP-03 — Run frozen research topics with an outbound guard

`sew topic run` plans a frozen set against the topic's arms or four default INS
profiles. Question and cluster filters narrow the run. The dry run reports
estimated spend, the model-call budget, checked cells and pending wire checks
without making calls or writing files. Approved digests bind the exact bytes
used for planning. Live runs require the existing harness gate.

Runs keep their manifest, query cache and spend ledger under `topic/runs` in
the state root. They reuse completed cells, count query-writer calls across
resumes, and skip avoided domains. A rendered request that matches `never_send`
gets one rewrite. If the rewrite still matches, the cell records `blocked_term`
with zero spend. Follow-up requests are checked at the transport boundary.
Private runs require state outside a git work tree and refuse publication.

Offline tests cover dry runs, filters, cap and digest refusals, resume, the
model-call budget, both guard outcomes, follow-up requests, avoided domains,
credential scrubbing and private paths. The spend ledger reserves each cell's
profile estimate, retains unsettled reservations across interruptions and
reconciles vendor-reported charges. Actual metered charges can exceed the
estimate after a vendor has accepted a request.
