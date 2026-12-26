# Codex judge approval handling

Direct and work-unit Codex judges set `approval_policy="never"` in the CLI
arguments and run in the read-only sandbox. Codex rejects requests for approval
within the turn so the judge can continue answering.

If Codex still stops and emits an approval-related `codex exec resume` hint,
grading reports `approval_requested` and skips automatic retries of that call.
Work-unit diagnostics retain the exit code and the bounded, redacted `detail=`
line for approval stops and ordinary process failures.
