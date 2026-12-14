# SLREL-01 — Make the benches reliable when the host is under load

Insight page capture, the persona page reader, the judge transport and the grade commands no longer lose work to a
busy host, and they say why when a page stays unreadable.

- **Typed capture outcomes.** A capture child returns `tls_error`, `connection_failed`, `blocked_address`,
  `source_too_large` or `fetch_timeout` as a result and exits 0. An unexpected exception exits non-zero and is recorded
  as `capture_worker_failed` with the exception class and the last stderr line, with URL query strings and userinfo
  removed and the line capped at 200 characters. A spawn failure is `capture_worker_failed` with the errno name.
  `sew.page_capture` holds the shared child protocol, classifier, scrubber and retry loop.
- **Separate deadlines.** The child writes a ready line after its imports. The 30-second fetch deadline starts then;
  start-up has its own 30-second bound (`capture_worker_timeout`). A timed-out child is killed and reaped.
- **Retries.** Transient reasons (`capture_worker_failed`, `capture_worker_timeout`, `connection_failed`,
  `fetch_timeout`, `http_429`, `http_5xx`) are retried up to twice more after about 2 s and 8 s. Start-up, fetching and
  retry delays share a 120-second page budget. Optional host-load waits are outside that budget.
  Page records keep `attempts` and `attempt_reasons`. Permanent reasons are reused on resume; legacy `fetch_failed`
  records and transient ones are fetched again. Persona stops dispatching reads at UTC midnight and caps active reads
  at the observation boundary.
- **Judge calls.** The transport retries `ENOMEM` on spawn, a boot timeout with no model events (twice at most) and a
  transient broker-token failure, all inside the call's deadline. Insight and topic `_ask` give a harness
  `timed_out` or `process_failed` one more attempt. A paid API call is never retried. Persona attempt counts include a
  relaunched attempt; no dollars are reserved for harness roles. Topic's cumulative cap includes these relaunches.
  Each broker-backed launch acquires credentials after the load wait.
- **Backpressure.** `--max-load L` and `--load-wait-seconds S` (default 900) on insight `run`, `grade` and `regrade`,
  topic `grade` and persona `run` and `grade`. Workers wait in 15-second steps while the 1-minute load average is above
  `L`, then go ahead. Unset, `os.getloadavg` is never called.
- **Sweep.** Insight `grade`/`regrade` and persona `grade` try each page and question that ended transient once more
  before writing the result, and print a capture summary (counts by reason, transient apart from permanent). The
  summary is not part of any pin or digest. Persona also sweeps transient subscription login checks and reuses paid
  answers when available. A paid step already dispatched without a usable reply stays ungraded during the sweep.

Unchanged: the capture user agent, the fetch, parser and limits (captured text and digests are byte-identical),
`VERIFY_VERSION`, the render, report and persona grading versions, and the gap module's own capture.
