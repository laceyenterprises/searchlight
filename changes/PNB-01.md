# PNB-01 — Publish the work-unit contract and kernel interface

Published four `work-unit/v1` schemas and a synthetic app with shared conformance
vectors. Added Local, Host and Command kernels, the bounded submission loop,
and `insight unit run` and `insight unit conformance`. The unit runner commits
replies and usage together and resumes from the committed call digests. Local
uses process-scoped state. A host can persist units independently of the bench.

The offline tests check schema round trips, both recoverable holds, exact
cumulative usage, retries, caps, model pins, cancellation and late completion.
The same vectors run against Local and a stateful fake command kernel twice.
An INS fixture compares the Local reply bytes with the direct model-call path.

The runner handles `SIGTERM` and `SIGINT` and preserves committed progress on
adapter failures. Capacity retries back off on zero hints. Command follows the
same absolute directory contract as Local, and Local materializes each output
with an atomic, private write.
