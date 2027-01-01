# Searchlight state machines

Team-mode topic admission requires a kernel. If the desk loses access to the kernel before building the queued expansion unit, it settles the expansion with reason `kernel_unavailable`. A settings read failure during setup records `expansion_failed` and releases the unused reservation. A team expansion that completes collection after its deadline fails with any known usage recorded and no proposal published. When the desk restarts, unfinished topic expansions receive `not_resumable`. The desk preserves standard drafts and existing failure reasons and settles only the interrupted operations. It retries unconfirmed topic cancellations using the kernel selected at admission. Older topics use the configured kernel.

Launch recovery returns the run already admitted for the owner and original attempt. When no run was admitted, recovery retires the unused confirmation under the launch lock so a delayed request cannot admit it.

Standard Desk jobs enter `held` with `model_temporarily_unavailable` when transient model retries run out, or `collection_temporarily_unavailable` when a transient collection failure leaves a cell without usable evidence. The owner can resume from completed checkpoints using the remaining caps and original wall-clock deadline. The admission stays open during the hold. The desk uses the kernel selected at admission. A run retains its unit ID and pending reservation when that kernel is unavailable, local scratch fails during reattachment, or scratch fails while the desk collects an admitted unit’s result, reads it, or cleans up its local files during the initial wait. A missing materialized output from a succeeded unit instead fails the run with `model_call_failed`. The run also holds when transient unit reads exhaust retries during the first wait or reattachment, including a recovery read after an uncertain resubmission. A definitive `unknown_unit` on that recovery read leaves the submission unconfirmed, and the run fails with `kernel_unavailable` and unknown spend. The same failure and settlement apply if recovery reads exhaust retries after an uncertain first submission before admission is confirmed. Live waits, resume and restart settle expired holds as `failed` with `deadline_exceeded`. The desk commits cancellation intent before contacting the kernel and retries unconfirmed job and topic cancellations on a dedicated worker at restart. Shutdown skips queued retries and stops between units. Unacknowledged intent stays saved for the next restart. Restart preserves unexpired provider holds, and private jobs can only recover unfinished operations as `failed` with reason `not_resumable`. Finished private jobs keep their terminal state and receipt.

Private runs skip transient collection outages and can finish when another cell yields usable evidence.

The shared submission poller observes work-unit state and collects results. It backs off and retries `internal_error` and `result_unavailable` without requiring the last observed state to be terminal. After an uncertain submission, the poller preserves a transient recovery-read error so the caller can retry later. The Local kernel reports a filesystem error during output materialization as `result_unavailable`. These errors leave the work unit's lifecycle state to the kernel.

### Grok live run terminal conditions

For `searchlight.run`, Grok checks the provider-call cap against a lower bound
while streaming. At end of stream, it counts a step whose result never arrived
as a search. A final count above the cap records `budget_exhausted` with
`provider_call_budget_exceeded`, even when the process exited normally.

After cancellation and limit checks, an answer with missing served-model
metadata or a served model that differs from the requested model records
`failed` with `harness_reported_error`. Incidental authentication or provider
errors on stderr cannot override that refusal. See the [Grok Build guide](../grok.md)
for the stream and model metadata details.

<!-- smv:state-machines:start -->

### State machine contracts

Generated from `state-machines.json`. Missing enforcement describes existing dead ends;
the listed owners and durations are proposed contracts, not implemented repairs.

#### searchlight.run

```mermaid
stateDiagram-v2
    state "budget_exhausted" as s_6275646765745f657868617573746564
    state "cancelled" as s_63616e63656c6c6564
    state "contaminated" as s_636f6e74616d696e61746564
    state "failed" as s_6661696c6564
    state "harness_boot_failed" as s_6861726e6573735f626f6f745f6661696c6564
    state "not_applicable" as s_6e6f745f6170706c696361626c65
    state "provider_unavailable" as s_70726f76696465725f756e617661696c61626c65
    state "succeeded" as s_737563636565646564
    state "timeout" as s_74696d656f7574
    state "unsupported" as s_756e737570706f72746564
    [*] --> s_6275646765745f657868617573746564: searchlight.run.budget_exhausted
    [*] --> s_63616e63656c6c6564: searchlight.run.cancelled
    [*] --> s_636f6e74616d696e61746564: searchlight.run.contaminated
    [*] --> s_6661696c6564: searchlight.run.failed
    [*] --> s_6861726e6573735f626f6f745f6661696c6564: searchlight.run.harness_boot_failed
    [*] --> s_6e6f745f6170706c696361626c65: searchlight.run.not_applicable
    [*] --> s_70726f76696465725f756e617661696c61626c65: searchlight.run.provider_unavailable
    [*] --> s_737563636565646564: searchlight.run.succeeded
    [*] --> s_74696d656f7574: searchlight.run.timeout
    [*] --> s_756e737570706f72746564: searchlight.run.unsupported
    s_6275646765745f657868617573746564 --> [*]: searchlight.run.end.budget_exhausted
    s_63616e63656c6c6564 --> [*]: searchlight.run.end.cancelled
    s_636f6e74616d696e61746564 --> [*]: searchlight.run.end.contaminated
    s_6661696c6564 --> [*]: searchlight.run.end.failed
    s_6861726e6573735f626f6f745f6661696c6564 --> [*]: searchlight.run.end.harness_boot_failed
    s_6e6f745f6170706c696361626c65 --> [*]: searchlight.run.end.not_applicable
    s_70726f76696465725f756e617661696c61626c65 --> [*]: searchlight.run.end.provider_unavailable
    s_737563636565646564 --> [*]: searchlight.run.end.succeeded
    s_74696d656f7574 --> [*]: searchlight.run.end.timeout
    s_756e737570706f72746564 --> [*]: searchlight.run.end.unsupported
    s_6661696c6564 --> s_70726f76696465725f756e617661696c61626c65: searchlight.run.unavailable.failed
    s_6861726e6573735f626f6f745f6661696c6564 --> s_70726f76696465725f756e617661696c61626c65: searchlight.run.unavailable.harness_boot_failed
    s_737563636565646564 --> s_70726f76696465725f756e617661696c61626c65: searchlight.run.unavailable.succeeded
    s_74696d656f7574 --> s_70726f76696465725f756e617661696c61626c65: searchlight.run.unavailable.timeout
    s_6275646765745f657868617573746564 --> s_636f6e74616d696e61746564: searchlight.run.contaminated.budget_exhausted
    s_63616e63656c6c6564 --> s_636f6e74616d696e61746564: searchlight.run.contaminated.cancelled
    s_6661696c6564 --> s_636f6e74616d696e61746564: searchlight.run.contaminated.failed
    s_6861726e6573735f626f6f745f6661696c6564 --> s_636f6e74616d696e61746564: searchlight.run.contaminated.harness_boot_failed
    s_6e6f745f6170706c696361626c65 --> s_636f6e74616d696e61746564: searchlight.run.contaminated.not_applicable
    s_70726f76696465725f756e617661696c61626c65 --> s_636f6e74616d696e61746564: searchlight.run.contaminated.provider_unavailable
    s_737563636565646564 --> s_636f6e74616d696e61746564: searchlight.run.contaminated.succeeded
    s_74696d656f7574 --> s_636f6e74616d696e61746564: searchlight.run.contaminated.timeout
    s_756e737570706f72746564 --> s_636f6e74616d696e61746564: searchlight.run.contaminated.unsupported
    s_737563636565646564 --> s_6275646765745f657868617573746564: searchlight.run.budget
```

#### searchlight.provider-call

```mermaid
stateDiagram-v2
    state "failed" as s_6661696c6564
    state "not_applicable" as s_6e6f745f6170706c696361626c65
    state "ok" as s_6f6b
    state "rate_limited" as s_726174655f6c696d69746564
    state "refused" as s_72656675736564
    state "timeout" as s_74696d656f7574
    [*] --> s_6661696c6564: searchlight.provider-call.failed
    [*] --> s_6e6f745f6170706c696361626c65: searchlight.provider-call.not_applicable
    [*] --> s_6f6b: searchlight.provider-call.ok
    [*] --> s_726174655f6c696d69746564: searchlight.provider-call.rate_limited
    [*] --> s_72656675736564: searchlight.provider-call.refused
    [*] --> s_74696d656f7574: searchlight.provider-call.timeout
    s_6661696c6564 --> [*]: searchlight.provider-call.end.failed
    s_6e6f745f6170706c696361626c65 --> [*]: searchlight.provider-call.end.not_applicable
    s_6f6b --> [*]: searchlight.provider-call.end.ok
    s_726174655f6c696d69746564 --> [*]: searchlight.provider-call.end.rate_limited
    s_72656675736564 --> [*]: searchlight.provider-call.end.refused
    s_74696d656f7574 --> [*]: searchlight.provider-call.end.timeout
```

#### searchlight.provider-result

```mermaid
stateDiagram-v2
    state "failed" as s_6661696c6564
    state "not_applicable" as s_6e6f745f6170706c696361626c65
    state "ok" as s_6f6b
    state "rate_limited" as s_726174655f6c696d69746564
    state "refused" as s_72656675736564
    state "timeout" as s_74696d656f7574
    state "unavailable" as s_756e617661696c61626c65
    [*] --> s_6661696c6564: searchlight.provider-result.failed
    [*] --> s_6e6f745f6170706c696361626c65: searchlight.provider-result.not_applicable
    [*] --> s_6f6b: searchlight.provider-result.ok
    [*] --> s_726174655f6c696d69746564: searchlight.provider-result.rate_limited
    [*] --> s_72656675736564: searchlight.provider-result.refused
    [*] --> s_74696d656f7574: searchlight.provider-result.timeout
    [*] --> s_756e617661696c61626c65: searchlight.provider-result.unavailable
    s_6661696c6564 --> [*]: searchlight.provider-result.end.failed
    s_6e6f745f6170706c696361626c65 --> [*]: searchlight.provider-result.end.not_applicable
    s_6f6b --> [*]: searchlight.provider-result.end.ok
    s_726174655f6c696d69746564 --> [*]: searchlight.provider-result.end.rate_limited
    s_72656675736564 --> [*]: searchlight.provider-result.end.refused
    s_74696d656f7574 --> [*]: searchlight.provider-result.end.timeout
    s_756e617661696c61626c65 --> [*]: searchlight.provider-result.end.unavailable
```

#### searchlight.evaluation

```mermaid
stateDiagram-v2
    state "fail" as s_6661696c
    state "not_applicable" as s_6e6f745f6170706c696361626c65
    state "pass" as s_70617373
    [*] --> s_6661696c: searchlight.evaluation.fail
    [*] --> s_6e6f745f6170706c696361626c65: searchlight.evaluation.not_applicable
    [*] --> s_70617373: searchlight.evaluation.pass
    s_6661696c --> [*]: searchlight.evaluation.end.fail
    s_6e6f745f6170706c696361626c65 --> [*]: searchlight.evaluation.end.not_applicable
    s_70617373 --> [*]: searchlight.evaluation.end.pass
```

#### searchlight.index

```mermaid
stateDiagram-v2
    state "deferred" as s_6465666572726564
    state "indexed" as s_696e6465786564
    state "unindexed" as s_756e696e6465786564
    [*] --> s_756e696e6465786564: searchlight.index.create
    s_756e696e6465786564 --> s_696e6465786564: searchlight.index.persist
    s_696e6465786564 --> s_6465666572726564: searchlight.index.defer
    s_756e696e6465786564 --> s_6465666572726564: searchlight.index.defer-unindexed
    s_6465666572726564 --> s_696e6465786564: searchlight.index.resume
    s_696e6465786564 --> s_696e6465786564: searchlight.index.replay
```

#### searchlight.brief-grade

```mermaid
stateDiagram-v2
    state "judge_unavailable" as s_6a756467655f756e617661696c61626c65
    state "schema_invalid" as s_736368656d615f696e76616c6964
    state "scored" as s_73636f726564
    [*] --> s_6a756467655f756e617661696c61626c65: searchlight.brief-grade.judge_unavailable
    [*] --> s_736368656d615f696e76616c6964: searchlight.brief-grade.schema_invalid
    [*] --> s_73636f726564: searchlight.brief-grade.scored
    s_6a756467655f756e617661696c61626c65 --> [*]: searchlight.brief-grade.end.judge_unavailable
    s_736368656d615f696e76616c6964 --> [*]: searchlight.brief-grade.end.schema_invalid
    s_73636f726564 --> [*]: searchlight.brief-grade.end.scored
```

#### searchlight.work-unit

```mermaid
stateDiagram-v2
    state "queued" as s_717565756564
    state "held" as s_68656c64
    state "running" as s_72756e6e696e67
    state "succeeded" as s_737563636565646564
    state "failed" as s_6661696c6564
    state "cancelled" as s_63616e63656c6c6564
    [*] --> s_717565756564: searchlight.work-unit.submit
    s_717565756564 --> s_72756e6e696e67: searchlight.work-unit.start
    s_717565756564 --> s_68656c64: searchlight.work-unit.pace
    s_717565756564 --> s_6661696c6564: searchlight.work-unit.start-failed
    s_68656c64 --> s_72756e6e696e67: searchlight.work-unit.release
    s_68656c64 --> s_717565756564: searchlight.work-unit.resume
    s_72756e6e696e67 --> s_68656c64: searchlight.work-unit.hold
    s_717565756564 --> s_63616e63656c6c6564: searchlight.work-unit.cancel-queued
    s_68656c64 --> s_63616e63656c6c6564: searchlight.work-unit.cancel-held
    s_6661696c6564 --> s_717565756564: searchlight.work-unit.retry-failed
    s_63616e63656c6c6564 --> s_717565756564: searchlight.work-unit.retry-cancelled
    s_72756e6e696e67 --> s_63616e63656c6c6564: searchlight.work-unit.cancelled
    s_72756e6e696e67 --> s_6661696c6564: searchlight.work-unit.failed
    s_72756e6e696e67 --> s_737563636565646564: searchlight.work-unit.succeeded
```

#### searchlight.rod-topic-draft

```mermaid
stateDiagram-v2
    state "expanding" as s_657870616e64696e67
    state "awaiting_review" as s_6177616974696e675f726576696577
    state "frozen" as s_66726f7a656e
    [*] --> s_657870616e64696e67: searchlight.rod-topic-draft.admit
    s_657870616e64696e67 --> s_6177616974696e675f726576696577: searchlight.rod-topic-draft.propose
    s_6177616974696e675f726576696577 --> s_66726f7a656e: searchlight.rod-topic-draft.freeze
    s_66726f7a656e --> s_66726f7a656e: searchlight.rod-topic-draft.revise
```

#### searchlight.rod-private-run-receipt

```mermaid
stateDiagram-v2
    state "running" as s_72756e6e696e67
    state "succeeded" as s_737563636565646564
    state "failed" as s_6661696c6564
    [*] --> s_72756e6e696e67: searchlight.rod-private-run-receipt.admit
    s_72756e6e696e67 --> s_737563636565646564: searchlight.rod-private-run-receipt.store-report
    s_72756e6e696e67 --> s_6661696c6564: searchlight.rod-private-run-receipt.fail
    s_72756e6e696e67 --> s_6661696c6564: searchlight.rod-private-run-receipt.restart
```

#### searchlight.rod-job

```mermaid
stateDiagram-v2
    state "planned" as s_706c616e6e6564
    state "queued" as s_717565756564
    state "collecting" as s_636f6c6c656374696e67
    state "grading" as s_67726164696e67
    state "writing" as s_77726974696e67
    state "held" as s_68656c64
    state "succeeded" as s_737563636565646564
    state "failed" as s_6661696c6564
    state "cancelled" as s_63616e63656c6c6564
    [*] --> s_706c616e6e6564: searchlight.rod-job.plan
    s_706c616e6e6564 --> s_717565756564: searchlight.rod-job.admit
    s_717565756564 --> s_636f6c6c656374696e67: searchlight.rod-job.start
    s_636f6c6c656374696e67 --> s_67726164696e67: searchlight.rod-job.grade
    s_636f6c6c656374696e67 --> s_77726974696e67: searchlight.rod-job.write-quick
    s_67726164696e67 --> s_77726974696e67: searchlight.rod-job.write
    s_77726974696e67 --> s_67726164696e67: searchlight.rod-job.rubric
    s_77726974696e67 --> s_737563636565646564: searchlight.rod-job.complete
    s_68656c64 --> s_717565756564: searchlight.rod-job.resume
    s_636f6c6c656374696e67 --> s_68656c64: searchlight.rod-job.hold-collecting
    s_67726164696e67 --> s_68656c64: searchlight.rod-job.hold-grading
    s_77726974696e67 --> s_68656c64: searchlight.rod-job.hold-writing
    s_68656c64 --> s_636f6c6c656374696e67: searchlight.rod-job.release-collecting
    s_68656c64 --> s_67726164696e67: searchlight.rod-job.release-grading
    s_68656c64 --> s_77726974696e67: searchlight.rod-job.release-writing
    s_717565756564 --> s_63616e63656c6c6564: searchlight.rod-job.cancel-queued
    s_68656c64 --> s_63616e63656c6c6564: searchlight.rod-job.cancel-held
    s_636f6c6c656374696e67 --> s_63616e63656c6c6564: searchlight.rod-job.cancel-collecting
    s_67726164696e67 --> s_63616e63656c6c6564: searchlight.rod-job.cancel-grading
    s_77726974696e67 --> s_63616e63656c6c6564: searchlight.rod-job.cancel-writing
    s_717565756564 --> s_6661696c6564: searchlight.rod-job.fail-queued
    s_68656c64 --> s_6661696c6564: searchlight.rod-job.fail-held
    s_636f6c6c656374696e67 --> s_6661696c6564: searchlight.rod-job.fail-collecting
    s_67726164696e67 --> s_6661696c6564: searchlight.rod-job.fail-grading
    s_77726974696e67 --> s_6661696c6564: searchlight.rod-job.fail-writing
    s_717565756564 --> s_717565756564: searchlight.rod-job.recover-queued
    s_68656c64 --> s_717565756564: searchlight.rod-job.recover-held
    s_636f6c6c656374696e67 --> s_717565756564: searchlight.rod-job.recover-collecting
    s_67726164696e67 --> s_717565756564: searchlight.rod-job.recover-grading
    s_77726974696e67 --> s_717565756564: searchlight.rod-job.recover-writing
    s_717565756564 --> s_68656c64: searchlight.rod-job.recover-keys-queued
    s_68656c64 --> s_68656c64: searchlight.rod-job.recover-keys-held
    s_636f6c6c656374696e67 --> s_68656c64: searchlight.rod-job.hold-collection-unavailable
    s_68656c64 --> s_6661696c6564: searchlight.rod-job.expire-held-live
    s_68656c64 --> s_6661696c6564: searchlight.rod-job.expire-held
    s_636f6c6c656374696e67 --> s_68656c64: searchlight.rod-job.hold-model-unavailable-collecting
    s_67726164696e67 --> s_68656c64: searchlight.rod-job.hold-model-unavailable-grading
    s_77726974696e67 --> s_68656c64: searchlight.rod-job.hold-model-unavailable-writing
    s_636f6c6c656374696e67 --> s_68656c64: searchlight.rod-job.recover-keys-collecting
    s_67726164696e67 --> s_68656c64: searchlight.rod-job.recover-keys-grading
    s_77726974696e67 --> s_68656c64: searchlight.rod-job.recover-keys-writing
    s_636f6c6c656374696e67 --> s_6661696c6564: searchlight.rod-job.recover-lost-collecting
    s_67726164696e67 --> s_6661696c6564: searchlight.rod-job.recover-lost-grading
    s_68656c64 --> s_6661696c6564: searchlight.rod-job.recover-lost-held
    s_717565756564 --> s_6661696c6564: searchlight.rod-job.recover-lost-queued
    s_77726974696e67 --> s_6661696c6564: searchlight.rod-job.recover-lost-writing
```

#### searchlight.rod-budget-reservation

```mermaid
stateDiagram-v2
    state "open" as s_6f70656e
    state "settled" as s_736574746c6564
    [*] --> s_6f70656e: searchlight.rod-budget-reservation.admit
    s_6f70656e --> s_6f70656e: searchlight.rod-budget-reservation.interrupt
    s_6f70656e --> s_736574746c6564: searchlight.rod-budget-reservation.settle
```

### Exit owners and known dead ends

| Object | Non-terminal states | Proposed exit owner | Proposed maximum | Recipient | Enforcement |
|---|---|---|---|---|---|
| searchlight.index | `deferred` | searchlight maintainer/caller | 180s | searchlight maintainer | missing |
| searchlight.index | `indexed` | searchlight maintainer/caller | 180s | searchlight maintainer | missing |
| searchlight.index | `unindexed` | searchlight maintainer/caller | 180s | searchlight maintainer | missing |
| searchlight.work-unit | `queued` | Local kernel admission | unbounded | none | missing |
| searchlight.work-unit | `held` | Local kernel recovery or the submitting caller | unbounded | none | missing |
| searchlight.work-unit | `running` | Local unit runner | unbounded | none | present |
| searchlight.rod-topic-draft | `expanding` | Topic expansion adapter | unbounded | none | missing |
| searchlight.rod-topic-draft | `awaiting_review` | Draft owner | unbounded | none | missing |
| searchlight.rod-topic-draft | `frozen` | Draft owner | unbounded | none | missing |
| searchlight.rod-private-run-receipt | `running` | Private run adapter | unbounded | none | missing |
| searchlight.rod-job | `planned` | Confirmation owner | 3600s | Research desk | present |
| searchlight.rod-job | `queued` | Desk workers | unbounded | none | missing |
| searchlight.rod-job | `collecting` | Desk pipeline | unbounded | none | missing |
| searchlight.rod-job | `grading` | Desk pipeline | unbounded | none | missing |
| searchlight.rod-job | `writing` | Desk pipeline | unbounded | none | missing |
| searchlight.rod-job | `held` | Run owner or SDK kernel | unbounded | none | missing |
| searchlight.rod-budget-reservation | `open` | Desk completion and recovery, or run owner on hold | unbounded | none | missing |

Each missing row has source evidence in its definition. No general overdue enforcer is added here.
Proposed lifetime/expiry bounds above are not repairs. See each state deadEndEvidence selector.

### Ownership dispositions

| Field | Owner | Disposition | Evidence |
|---|---|---|---|
| `RUN_STATUSES / harness STATUS_* and TERMINAL_* / run.json` | tools/searchlight | owned | Run bundles are terminal snapshots, including GAP contamination/provider/budget reclassification; terminal markers are harness observations, independently inventoried. |
| `runner-state.json index/deferred_unavailable; gap/runner.py entries/deferred/attempts` | tools/searchlight | owned | Durable membership and resumable attempts; status snapshots reference searchlight.run. Cancelled GAP cells and deferred cells may be retried. No mandatory resume actor or retention sweeper; enforcement=missing. Proposed owner audit within 180s. |
| `PROVIDER_CALL_STATUSES / SCHEMA_STATUS_BY_RESULT_STATUS; retrieval_lane/agent_lane cells` | tools/searchlight | owned/derived | Provider result and normalized call records are mapped separately. Retrieval/agent cells project results; async pending/completed IDs belong to external providers, not a Searchlight job engine. |
| `insight/run.py COMPLETE; insight cell status` | tools/searchlight | owned/derived | Insight cells are stored result snapshots. Resume skips completed cells and makes receipts with error_class interrupted_submission or interrupted_before_submission eligible for collection again when cost.basis is subscription and cost.usd is zero. It saves the old receipt in cell-history before removing it from the active cells. The next attempt writes its own result snapshot. An initial governed HTTP request refused before child launch records pre_send_error, releases its unused reservation, and remains eligible for collection on resume. Collection continues with other cells. A pending reservation or unreconciled paid submission blocks other runs of the same set in the same runs directory. Recover the original reservation before resuming and record verified spend for ambiguous paid submissions. November comparisons admit new cells only on the saved UTC study date. Empty and refused cells count against coverage. A staged response body that lost its receipt is recovered as a status=error cell with error_class recovered_staged_response and an uncertain submission, never as interrupted_submission; it reuses the existing error status and adds no state. Topic recovery uses the ledger's pending reservation to finish a staged receipt and settle its hold before checking the spend cap or releasing a confirmed unbilled hold. Legacy stages for arms outside the current plan are retained with a warning. A held collection unit retains its reservation and publishes no cell. A resumed caller reconnects to an admitted unit, even after the UTC study date. An unadmitted reservation is released and can start a fresh unit only on the study date for November comparisons. A settled cell that remains eligible for collection starts a new unit. Metered quota and auth refusals with billable activity produce a failed cell receipt for settlement. A failed or cancelled metered unit without a receipt enters spend reconciliation, including when the caller first observes the terminal status on resume. A metered unit that disappears after recorded admission also enters spend reconciliation. The caller does not resubmit these units. |
| `EVALUATION_OUTCOMES; gap/brief_grade.py status; agreement measured/not_measured; verify JUnit statuses` | tools/searchlight | owned/derived | Immutable outcome/brief result snapshots are mapped. Agreement, source coverage, benchmark/report/index aggregates and capture statuses are derived observations; missing judgment is never success. |
| `schema config enums; catalog/model profiles; token accounting; provider availability; live auth/egress/containment probes; insight terms_gate and manifest not_run` | tools/searchlight | configuration/reference | Configuration and diagnostics are not extra durable status lifecycles. Pure hash/parser/render helpers own no state machine. Existing live/host probes remain explicitly manual; fixture smoke cannot certify paid execution or platform containment. |

The Python AST inventory independently reads actual enums, status writers and mutation guards.
The normal runner suite rejects changed state names, changed index edges and missing contract fields.
Snapshots/observations do not transfer ownership from the referenced runtime. Synthetic smoke evidence does not prove live dispatch or provider behavior.

<!-- smv:state-machines:end -->

## Research desk recovery

A standard run holds if a fresh required call finds its provider disabled. Replay can still collect an existing unit for that provider. If the kernel reports a saved unit missing, the desk checks the saved vendor before submission and preserves the reservation when the provider is disabled. The desk observes the original unit before preparing a submission bundle. When the deadline expires during bundle preparation, the desk tracks that unit for cancellation.

## Work unit fallback

After a provider hold, Local preserves the hold and its retry time if a later
fallback class cannot resolve or its credential lookup or execution reports
that the provider is unavailable.
