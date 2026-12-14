# PRBJUDGE-01 — Persona grading on a subscription judge

Operator decision, 2026-12-14T00:29Z, asked whether persona grading should keep the pinned paid API model or move to
the subscription judge: "Subscription judge".

`sew persona grade` can now run both of its model roles, the blind judge and grade-time extraction, on a subscription
harness through `HarnessJudgeTransport` (`contract="json"`), as the insight and topic graders already do. With no
harness flag the behavior is unchanged: `JsonModel`, an API key, `MODEL_RATES` and a ledger reservation per call.

- **Flags.** `--extractor-harness`, `--judge-harness`, `--extractor-model`, `--judge-model`, `--harness-auth`,
  `--claude-broker-provider` and `--judge-timeout-seconds`. Either role may use a harness alone.
- **No credential, no reservation.** A harness role needs no OpenAI credential and reserves no dollars. It still obeys
  the frozen set digest, the ledger and cap identity, the observation-date rules and resume pinning.
- **Pinning.** `grading/inputs.json` records a harness role as `{"harness", "model"}` and keeps `extractor` for the
  run's pinned extractor. A harness grading extractor is recorded as `grading_extractor`, and need not equal the run's
  extractor. A resume with a different judge or grading extractor is refused. Inputs pinned without harness flags keep
  their shape.
- **Blinding unchanged.** The payload goes through the same `_blind` and carries the same framing sentence the API
  model gets. A non-JSON or invalid reply fails that call as a bad API reply does, and the transport's reason text
  is not kept.
- **Cost reporting.** `grading.json` gains `grading`: the basis (`subscription`, `api` or `mixed`) and, per role, the
  harness, model, recorded attempts, accepted answers and dollars. Each new attempt is recorded before dispatch, so
  it remains visible after an invalid reply or a resume. `summary.json` carries the same under an optional `grading`
  key, and `REPORT.md` and `methodology.md` name the judge and state the basis. Dollar totals include only API calls.
  `config/persona/summary.schema.json` gains the optional `grading` and `step_failures` keys; summaries without them
  stay valid.
- **Reproduction and auth.** `reproduce.md` carries the recorded judge model and any grading harness pins.
  Persona harnesses use subscription credentials, exclude API keys and endpoint overrides from the child, and require
  a finite, positive deadline.
- **Step diagnostics.** `collect_steps` records `no_usable_evidence` for successful steps with no projected rows.
  Execution failures keep their own codes from `sew.persona.run.STEP_REASONS` and provider HTTP codes. Earlier
  failures without a saved reason count as `not_recorded`. The summary and `REPORT.md` count diagnostics by arm and reason.

Not changed: the run-stage writer and extractor, `MODEL_RATES`, the insight and topic graders, CI and dependencies,
and published reports.

Tests: `tests/test_persona_grade.py` grades a synthetic study on a stub harness with no OpenAI credential and no
reservation, and covers the pins, the refused resume, the blind payload, role independence, invalid replies, the
unchanged API path and the CLI flags. `tests/test_persona_run.py` covers the saved reason codes and
`tests/test_persona_report.py` covers failure counts, old cells without a reason and the grading basis text.

The state-machine source inventory in `state-machines.json` was refreshed for `persona/run.py` and `persona/report.py`; no state or transition changed.

The review repair checks the UTC observation date at model launch after authentication. Claude Code account
checks retry transient launch failures and timeouts within the harness deadline. Grading records fixed login
diagnostics and publishes the selected authentication mode and any explicit Claude broker provider for reproduction.
The JSON transport uses the payload instructions for output requirements when there is no response contract.
Paid call files link attempt IDs to the spend ledger for reconciliation, and a failed pre-dispatch attempt write
settles its unused reservation at zero.

Model launches retry temporary process pressure within the existing deadline and recheck the observation date
before each launch. Paid grading records pending dispatch alongside the reservation, reclaims unused pending
bounds on resume, and rechecks the date before HTTP dispatch. Grading reuses batched ledger balances for cached
calls and totals. Resume pins the selected auth mode and explicit Claude provider, which applies only to Claude
Code roles in a mixed-harness grade.
