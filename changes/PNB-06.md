# PNB-06 — Run grading stages as resumable units

Grade and regrade can submit extraction, clustering, verification and valuation
through Host or Command. They share the bounded submission loop, retain the
existing grading artifacts. Ordinary failures and cancellations retry under
the same unit ID while the code ref matches. A checkout change, an unusable
grading reply, or a changed call timeout for a failed unit starts a new unit
with fresh replies. The old unit's usage stays in its receipt. Successful
units can still be recollected across checkout changes. The default Local CLI
path uses the in-process grader and supports mixing worker classes with legacy
harness selectors across roles.
A finite call allowance serializes unit submission so runners cannot spend the
same call slot. The runner counts already committed calls against its allocation
when a held unit resumes. An explicit retry adds its new allowance to the saved
usage. A failed unit with a potentially uncommitted call leaves the rest of
that invocation's allowance unspent.

`units.json` holds one cumulative snapshot per unit. It records the ordered
class candidates, actual class when reported by the kernel, usage and optional
cost. The published Result accepts optional `worker_class` attribution. A
Host or Command implementation must supply it for receipts to attribute work
to an actual class. The runner leaves attribution to the kernel.

## Private replay

From the deployed bench checkout, run the following command after a completed
Host grade. Replace `<host-state-root>` with the grade's state root and
`<checkpoint>` with its private directory of latest unit snapshots at
`<host-state-root>/insight/runs/<run-id>/.grade-units/<grading-tree>/replay`.
Use a fresh `<replay-state-root>` for the replay output.

```sh
./bin/hq-sew insight unit replay-grade \
  --run '<run-id>' \
  --host-state-root '<host-state-root>' \
  --checkpoint '<checkpoint>' \
  --replay-state-root '<replay-state-root>'
```

Add `--grading '<grading-tree>'` for a named regrade tree. The replay reads the
host run's stored cells, captures and private `replay-units.json` index. It
uses LocalKernel with replies keyed by call digest from the units that
produced the final artifacts. A sweep or replacement can leave earlier
snapshots in the checkpoint directory. Replay rejects missing or unused
replies from the selected tasks. Keep the workspace,
captures and checkpoints private. Replay uses the stored inputs and replies
for one completed tree whose grading model calls all ran through Host.
Page captures are replayed without retry delays. If a page's final verdicts
combine multiple verification batches, replay reports incremental verification
as unsupported before creating the destination.

The comparison requires every grading file to match byte for byte except for
`units.json` and `grading.json`. The JSON comparison checks every key of
`grading.json` except `created_at`, `updated_at` and `grading_cost`.

Offline tests cover direct and LocalKernel equivalence with a Command kernel,
capacity refusals, a sign-in hold, checkpoint reuse after a transient failure,
call caps, the method guard, and replay with missing and unused reply checks.
The comparison also rejects changes to verdict files and to the grading seed.
