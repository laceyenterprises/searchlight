# PRBFIX-02 — every failed or unavailable persona step explains itself

A persona smoke rerun on a subscription writer and extractor graded end to end. Five
defects remained. None of them measured a provider.

- **Query writer reasons.** The silent `except ... pass` and the filter branch that set
  `written = None` are replaced by recorded reasons on each step that needed the writer's
  queries: `query_writer_invalid_reply` (with content-free `reply_shapes`),
  `query_writer_unsafe_output` (with `filter`, `secret` or `unsafe_text`, never the text)
  and `query_writer_error` (with `error_class`). `query_writer_unavailable` now means only
  that no writer was configured. `persona research` records the same reasons. If the
  shared writer hits the spend cap, its dependent steps record `call_blocked` without
  retrying the writer. A search arm with no key records `missing_credential` before
  considering writer output. A signed-out subscription stops the run immediately.
- **Failure detail.** A failed step saves `error_class` and `stage` (`search`, `post_step`,
  `extract`, `poll`, `timeout`), plus `timeout_seconds` when a client request limit or the
  overall Parallel poll deadline elapses. Structured HTTP error responses save
  `ProviderError` with the request stage and carry no client timeout limit.
  A reply that breaks the JSON contract is now a `ModelReplyInvalid`, so a contract
  failure and a transport failure are no longer the same `PersonaError`. No message,
  URL, query or reply is saved.
- **`perplexity.sonar` retired.** Its profile is `default_arm: false`, so the persona bench
  omits it for new studies (50 cells, not 55, for the synthetic study). Same-day resumes
  retain the original manifest and record a billing block for missing Sonar cells.
- **Plan-time block list.** `persona run --dry-run` adds `known_blocked_cells` and
  `known_blocked`: each (task, arm) already certain to block, with its reason code. It reports
  and never refuses. Configured vault references can remain unresolved at plan time.
  Governed leases block the corresponding arm until persona supports governed dispatch.
- **Unreconciled spend.** `summary.json` gains `spend_by_arm`. `REPORT.md` shows each arm's
  spent and unreconciled dollars from durable reservations. A resumed cell includes any
  linked prior attempts. The report shows spend outside saved cell costs separately.
  Historical ledgers without grading links remain readable for report and publish.
- **Same-day truth resume.** A completed transient page failure can be retried on resume.
  Permanent results and checkpoints interrupted before a result are reused.
- **Broker recovery.** Each credential worker gets at most 30 seconds and at most half the
  remaining judge budget, leaving time to retry a stalled worker within the call deadline.

Persona schema versions do not change: every new field and code is additive, and a summary
saved without `spend_by_arm` still validates and renders as before.

## Probe result for the writer (item 1)

Reproduced: a reply that follows the shared writer prompt (it says to skip "contact details" and
"personal-life topics") trips the `unsafe_text` filter when the model echoes those words, because
the filter rejects `contact`, `personal` and `private`. Not reproduced: any envelope failure that
depends on the task. A prose-wrapped or fenced reply is retried once by the existing writer, and
the retry succeeds. No fixed reply breaks discovery, content and communities but not metrics and
org_signals. So the writer's behavior is unchanged in this ticket; the cause stays unproven until
the new reasons say which path a real run takes.
