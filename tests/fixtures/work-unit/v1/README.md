# Work-unit conformance fixture

Register the app and worker classes in [app.json](app.json). With a host that
clears the environment, install Searchlight in a virtual environment and bind
`fixture-run` using its absolute Python interpreter. If your host passes
`PYTHONPATH` through, you can also put the checkout's `lib/python` on that path.

```sh
/absolute/path/to/venv/bin/python /absolute/path/to/fixture-run.py --controls /absolute/path/to/control-dir
```

The host appends `--bundle <dir> --out <dir>` at execution and supplies
`WORK_UNIT_ATTEMPT`. The runner uses synthetic replies and requires no model
credentials.

The app caps `files/` at 16,384 bytes and has an in-flight cap of one. Both fixture
classes serve `fixture-model`. Allow the exact refs `fixture-v1` and
`fixture-mismatch`. The latter reaches the runner and fails its code-ref check.
Use the same private control directory for `--controls`, the conformance
client's `--fixture-controls`, and any fixture admission the host runs.
Both paths must be absolute. The runner and client fall back to `WORK_UNIT_FIXTURE_CONTROL_DIR` when
their respective flags are omitted. The Local kernel supplies its own fixture
registration and can allocate a temporary control directory automatically.

`sew insight unit conformance` prints its wait budget in the output header.
Each `wait: true` observe, each `wait_signal` step, and settlement after each
vector get that budget. It defaults to 20 seconds for `--kernel local` and
180 seconds for `--kernel host` and `--kernel command`. Pass `--wait-seconds N`
with an integer from 1 to 900 to set a different budget.

The fixture takes two kinds of input. A unit's scenario travels in its submitted
bundle. Control markers are empty files in the control directory.

### Bundle inputs

These are part of the submitted unit's bundle, under `files/`. [vectors.json](vectors.json)
gives them in each lifecycle unit's `files` and `padding_bytes`. The runner reads
`files/scenario.json` from the bundle it is given, and the Local kernel reads it from
the submitted files. Do not put `scenario.json` in the control directory: neither
side reads it there, and the unit runs as if it had no scenario. A unit without
`files/scenario.json` runs both calls and succeeds unless its budget or code ref stops it.
The Local kernel rejects a submit whose `files/scenario.json` is not a JSON object.

| Bundle input | Behavior |
| --- | --- |
| `files/scenario.json` with `pause` set to `queued` or `admission` | Keep attempt 1 queued (`queued`) or held for `window_pacing` (`admission`) until the `admit` marker exists. Admission release starts attempt 1. |
| `files/scenario.json` with `pause` set to `running` | Let attempt 1 start and write `started`. The runner waits for the `finish` marker before producing its Result. If `finish` does not appear within 45 seconds, the runner writes a failed Result with reason `runner_failure` instead. |
| `files/scenario.json` with `first_attempt` set to `provider_quota_exhausted` or `sign_in_required` | The runner commits its first call and returns held while attempting the second call. Keep the hold until attempt 1's `resume` marker exists, then run attempt 2 with the committed checkpoint and usage. |
| `files/scenario.json` with an optional `retry_at` on a held first attempt | Return that RFC 3339 timestamp in State and Result. The same `resume` marker releases the fixture hold. |
| `files/scenario.json` with `first_attempt` set to `failed`, `cancelled` or `deadline` | The runner returns the corresponding stop after one committed call. The deadline scenario uses a synthetic clock. |
| `padding_bytes` in a vector unit | The conformance client materializes that many ASCII `x` bytes as `files/padding.bin` in the submitted bundle. |

### Control markers

Each marker is an empty file at `<control-dir>/<unit_id>/<attempt>/<marker>`,
where `<attempt>` is the attempt it applies to. The conformance client creates
markers with `signal` steps and waits for them with `wait_signal` steps.

| Marker | Written by | Read by | Meaning |
| --- | --- | --- | --- |
| `admit` | Conformance client | Kernel | Releases attempt 1 of a `queued` or `admission` pause. |
| `started` | Runner | Conformance client | The runner has begun the attempt. The runner writes it at the start of every attempt. |
| `finish` | Conformance client, Local kernel (on close) | Runner | Releases attempt 1 of a `running` pause. |
| `resume` | Conformance client | Kernel | Releases the held attempt so the kernel queues the next attempt. |
| `returned` | Runner | Conformance client | The runner has written its runner files and returned. The runner writes it whenever it exits. |
| `publication_checked` | Fixture adapter | Conformance client | The kernel has processed the attempt's publication. |

The runner never reads `admit` or `resume`. The Local kernel checks them itself
before it starts or requeues an attempt, so a host kernel that runs these vectors
has to honor `admit` and `resume` the same way. When the conformance client
abandons a failing vector, it writes `finish` for every attempt it submitted. The
Local kernel also writes `finish` for a running fixture attempt when it closes.
Before starting the next vector, the client observes every submitted unit until
it reads terminal or still held on the attempt whose hold the client cancelled.
A settlement timeout fails the vector and the client continues. If the host
becomes unavailable during a vector, the client attempts cleanup and reports
the host error and any settlement failure before exiting.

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
