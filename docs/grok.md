# Grok Build search harness

Searchlight supports single-cell native search with Grok Build **1.0.70**.
Install that release on `PATH` or select its executable with `SEW_GROK_BIN`.
`sew doctor` and the live runner check the executable's reported version.
The live runner requires the qualified version before starting the task and
probes it without the account login home. A probe that times out or meets a
transient OS error (I/O errors included) is retried, up to three times, against the same executable.

Use an entitled OAuth account. On an Agent OS host, `hq grok bench-home` sets
`GROK_HOME` to a temporary account login home for the command. If you already
have a prepared account login home, set `GROK_HOME` to its absolute directory
path. Supply an explicit model and use account authentication. `--dry-run` refuses a
plan when `GROK_HOME` is unset, relative, inaccessible to the directory lookup,
or not a directory, as the launch does.

```sh
SEW_HARNESS_LIVE=1 hq grok bench-home --account "$GROK_ACCOUNT_ID" --model grok-4.6 -- \
  sew run-live-harness --harness grok --arm native --model grok-4.6 --harness-auth account
```

The native arm uses Grok's own web search, web fetch, and X search. The CLI runs
with a private scratch `HOME` and `TMPDIR` and the account's `GROK_HOME`.
Its environment is an explicit allowlist (runtime settings, `HOME`, `TMPDIR` and
`GROK_HOME`), applied after the caller's values are merged, so no other key,
inherited or caller-supplied, reaches it. Its provider-call meter counts as the
Grok Insight adapter does: searches and fetches by call id, where a backend
`Web search:` step is a fetch when its result reports `open_page`, each reconciled
with the `server_tool_use` counters that assistant turns and the closing result
report, plus each X search. While the stream runs, the call cap is checked
against a lower bound, since a step whose result has not arrived may be a fetch a
counter already covers; when the stream ends the final count applies, with a step
that never got a result counted as a search. A scored answer requires matching
served-model metadata from its assistant turn or a `message_start` with the same
message ID. A different served model reported anywhere in the stream also
disqualifies the answer.
Searchlight disables the other built-in tools known to 1.0.70 and checks
the init events after the process exits. Provider MCP, no-search, floor,
ceiling, and GAP workspace arms are unavailable. A live suite run records
Grok cells as `not_applicable`. A fixture suite run treats Grok like the other
hosted harnesses: an applicable Grok cell writes the synthetic fixture bundle
and can pass. A fixture pass does not exercise the Grok CLI.

On an entitled fleet host, `sew.harnesses.grok.fleet_cells(opt_in=True)`
delegates native smoke to the shared fleet adapter. Its lock is
[`config/locks/grok.json`](../config/locks/grok.json). Every fleet role/auth cell
requires opt-in. If the adapter or its dependencies cannot be imported,
`fleet_cells()` raises `sew.schema.SchemaError`. Operator provisioning and
MODEL-TURN receipts belong to GRK-16. Hammer remains pending GRK-17. Fleet smoke
does not qualify additional arms or native resume.
