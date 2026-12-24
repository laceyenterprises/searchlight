# Work-unit conformance fixture

Install Searchlight in the fixture runner's Python environment, or put the
checkout's `lib/python` on `PYTHONPATH`. Register the app and worker classes in
[app.json](app.json). Bind command `fixture-run` to this prefix so the runner
gets the control directory even when the host clears the environment.

```sh
python3 /absolute/path/to/fixture-run.py --controls /absolute/path/to/control-dir
```

The host appends `--bundle <dir> --out <dir>` at execution and supplies
`WORK_UNIT_ATTEMPT`. The runner uses synthetic replies and requires no model
credentials.

The app caps `files/` at 16,384 bytes and has an in-flight cap of one. Both fixture
classes serve `fixture-model`. Allow the exact refs `fixture-v1` and
`fixture-mismatch`. The latter reaches the runner and fails its code-ref check.
Use the same private control directory for `--controls`, the conformance
client's `--fixture-controls`, and any fixture admission the host runs.
The runner and client fall back to `WORK_UNIT_FIXTURE_CONTROL_DIR` when
their respective flags are omitted. Each control filename below is relative
to `<control-dir>/<unit_id>/<attempt>/`. The Local kernel supplies its own
fixture registration and can allocate a temporary control directory automatically.

| Fixture control | Behavior |
| --- | --- |
| `scenario.json` with `pause` set to `queued` or `admission` | Keep attempt 1 queued or held for `window_pacing` until `admit` exists. Admission release starts attempt 1. |
| `scenario.json` with `pause` set to `running` | Let attempt 1 start and write `started`. The runner waits for `finish` before producing its Result. |
| `scenario.json` with `first_attempt` set to `provider_quota_exhausted` or `sign_in_required` | The runner commits its first call and returns held while attempting the second call. Keep the hold until `resume` exists, then run attempt 2 with the committed checkpoint and usage. |
| `scenario.json` with an optional `retry_at` on a held first attempt | Return that RFC 3339 timestamp in State and Result. The same `resume` control releases the fixture hold. |
| `scenario.json` with `first_attempt` set to `failed`, `cancelled` or `deadline` | The runner returns the corresponding stop after one committed call. The deadline scenario uses a synthetic clock. |
| `padding_bytes` | Materialize that many ASCII `x` bytes as `files/padding.bin`. |

For the late-publication vector, exercise cancellation in the real kernel state
machine. Let the synthetic runner return after cancellation, or replay its
completion through the same publication handler if the kernel stopped the process.
The runner writes `returned` after writing its runner files. A host replaying
completion supplies the same marker once it has those files. The fixture adapter
writes `publication_checked` after the kernel processes the late publication.
The vector then checks both State and Result for the cancelled attempt.

[vectors.json](vectors.json) uses two kinds of vectors. An `identity` vector gives
an entire Unit with a fixed expected digest. In a `lifecycle` vector, each named
unit has its full Unit and UTF-8 `files`, plus optional synthetic padding. Each
run prefixes `job` with a fresh value and recalculates `unit_id`. A `revise`
object replaces the stated Unit fields for that submit, and `retry_after_attempt`
is passed through to the kernel. A step's `expect` fields must match, including
the entire checkpoint and usage when present. `wait` polls for the stated fields.
`signal` creates a marker and `wait_signal` waits for one. `files` on a collection
step gives the expected contents of the materialized JSON artifacts. Every
operation that names a unit resolves it under the vector's `app`.
