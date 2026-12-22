# PNB-01 — Publish the work-unit contract and kernel interface

Published four `work-unit/v1` schemas and a synthetic app with shared conformance
vectors. Added Local, Host and Command kernels, the bounded submission loop,
and `insight unit run` and `insight unit conformance`. The unit runner commits
replies and usage together and resumes from the committed call digests. Local
uses process-scoped state. A host can persist units independently of the bench.

The offline tests check schema round trips, both recoverable holds, cumulative usage for committed replies, retries, caps, model pins, cancellation and late completion.
The same vectors run against Local and a stateful fake command kernel twice.
An INS fixture compares the Local reply bytes with the direct model-call path.

The runner handles `SIGTERM` and `SIGINT` and preserves committed progress on
adapter failures. Capacity retries back off on zero hints. Command follows the
same absolute directory contract as Local, and Local materializes each output
with an atomic, private write.

Local admits four concurrent Searchlight units by default. Callers can set
`LocalKernel(max_inflight=...)`. It resumes held units at a future provider
reset or after the local backoff, whichever is later. Backoff grows from 30
seconds to 15 minutes across consecutive holds and restarts after new progress.
Scheduler startup failure publishes the declared `queued` to `failed` edge. Each attempt's files
are removed after its result or recoverable progress and outputs are captured.

Command polling honors dated holds with checks at least once a minute at the
default poll interval and backs off for undated holds. Submit, observe and
collect each allow three consecutive retries on internal errors. Terminal
collection also retries a temporarily unavailable result up to three times. Command failures log a
scrubbed stderr tail.

Model routes cap per-call output at the smaller of the remaining token budget
and `WORK_UNIT_MODEL_MAX_OUTPUT_TOKENS` (default 4096). Transient provider or
startup failures produce `provider_unavailable`; callers can explicitly retry
from their checkpoint. A reported model outside the pin produces
`model_pin_mismatch` unless the Unit authorizes a change. Undated OpenAI and
Claude pins can accept dated snapshots of the same model. Route replies already
available at cancellation are committed before the runner stops. A truncated
route reply reports `max_output_tokens_exhausted`. The harness pin check uses
Claude assistant model metadata when present, excluding auxiliary usage keys.
The kernel guide describes importing the atomic progress snapshot after a crash.
The conformance vectors include an exact dated hold in both State and Result.
