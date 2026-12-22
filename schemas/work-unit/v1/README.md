# work-unit/v1

Bundle file paths and result output paths use slash-separated relative
segments. Empty segments, `.` and `..`, drive prefixes, backslashes, NUL,
carriage returns and newlines are invalid.

Use [Unit](unit.schema.json) at submission, [State](state.schema.json) for
submit, observe and cancel responses, and [Result](result.schema.json) for
collection. The registered runner writes [Runner Result](runner-result.schema.json).
The kernel may include the selected `worker_class` in the published Result.
The Local kernel has no class attribution in its Result.

The schemas describe JSON shape. Hosts also verify app and command policy,
model eligibility, the canonical unit digest, bundle and output paths, and the
runner's exit code and attempt. A checkpoint and its usage have the same call
digests, with exactly one row per digest. Cache reads plus cache writes must be
at most `tokens_in`, treating a null write count as zero. A Result is cumulative
through its own attempt for committed replies. Calls without a committed reply
can incur provider charges and contribute no usage row. After an abrupt runner
exit, the private attempt output's `.progress.json` holds the last atomically
committed `checkpoint` and `usage` pair for recovery. See the [kernel guide](../../../docs/insight-bench/README.md#work-unit-kernels)
and [offline vectors](../../../tests/fixtures/work-unit/v1/README.md).
