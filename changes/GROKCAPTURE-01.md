# GROKCAPTURE-01 — Read the Grok CLI's whole-message output

Every Grok CLI cell recorded `status: empty` with `model: null`, zero turns and an empty response, even when the
CLI completed the task. The pinned Grok CLI (1.0.70) with `--output-format streaming-messages-json` emits
whole-message events (`system`, `assistant`, `user`, `result`). `insight/grok.py` read only Anthropic streaming
events (`message_start`, `content_block_delta`, `message_stop` and so on), so it matched nothing. A probe on the
subscription login with the exact argv the cell builds showed neither `message_start` nor `content_block_delta`
in the output.

`lib/python/sew/insight/grok.py` now reads the whole-message form:

- Readiness is a `system`, `assistant` or `message_start` event; output is an `assistant` or `content_block_delta`
  event.
- Each `assistant` event is one turn. The model comes from `message.model`, tokens from the `*_tokens` fields of
  `message.usage`, and tool calls from `tool_use` and `server_tool_use` blocks keyed by block id, with the existing
  name table. The answer is the text of the last `assistant` message whose `stop_reason` is not `tool_use`, with
  the same citation handling as the stream path. `thinking` blocks are left out.
  The cell's model is always `assistant.message.model`; the `result` event's `modelUsage` key for the served model
  (it carries a `-build` suffix) is neither read nor treated as a model mismatch.
- A `result` event that is not `success`, or has `is_error` true, ends the cell `failed` / `harness_failed`. Its
  `usage.server_tool_use` search and fetch counts are merged with the counted calls, `turns` is the larger of the
  counted turns and `num_turns`, and `stop_reason` is taken from it. Its `result` text is the answer only when no
  `assistant` message produced one. Its token usage counts only when no turn supplied any, so tokens are not added
  twice.
- The tools the `system` event lists (`search_tool`, `use_tool`) are not tool calls and do not trip
  `harness_capture_or_isolation`. A call the model actually makes to a tool outside `web_search` and `web_fetch`
  still does.
- The stream-event path is kept. A stream that has both forms is read from the whole messages only, so no turn,
  token or tool call counts twice.

The Grok request (argv, model, tools, budgets) is unchanged, and so are the profiles, the lock file, the other arms
and `insight-run-v6`. The change is recorded under "Amendments during data collection" in
`preregistration-2026-12.md`. No Grok cell had been graded.

Tests (`tests/test_insight_native.py`, synthetic fixtures only): an answer with no tools; a search plus fetch run
with a thinking block, two turns and the answer taken from the final message; a `result` with `is_error` or a
non-success subtype; the `result` text as a fallback answer; listed-but-uncalled tools versus a real call to a
foreign tool; a mixed stream read once; and the readiness and output events. The existing stream-event tests are
unchanged and pass.
