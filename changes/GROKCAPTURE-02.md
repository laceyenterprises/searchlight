# GROKCAPTURE-02 — Count the Grok search backend's page reads as fetches; take turns from `num_turns`

After GROKCAPTURE-01 the repeated Grok Q01 smoke cell recorded `status: failed` /
`harness_capture_or_isolation` despite a full answer. Two causes in `lib/python/sew/insight/grok.py`:

- The Grok CLI sometimes reports pages its search backend opens as `tool_use` blocks shown as `"Web search:"`
  (`input.variant` of `"WebSearch"`). The display name casefolded to `web search:`, which is not in `TOOLS`, so
  the isolation check failed the cell.
- The CLI emits several `assistant` events inside one turn, so counting `assistant` events overstated turns.

Now:

- A `tool_use` named `Web search:` with `variant: WebSearch` and `backend: true` is a step of the web search tool. It is classified from its `tool_result`
  (a later `user` event with the same `tool_use_id`, whose content is a JSON string): `action.type` of
  `open_page` counts as `web_fetch`; any other or missing action, a result that is not JSON, or no result counts
  as `web_search`. The display name is never used as a tool name. Any other tool outside `web_search` and
  `web_fetch` still trips `harness_capture_or_isolation`.
- The last nonnegative integer `num_turns` from a `result` event sets the turn count. Invalid values are ignored.
  If no valid value appears, the count comes from the parsed messages.
- Answers, models, usage and failure from `result` are read as in GROKCAPTURE-01.

The Grok request (argv, model, tools, budgets), the other arms and `insight-run-v6` are unchanged. The change is
recorded under "Amendments during data collection" in `preregistration-2026-12.md`, which also corrects the
GROKCAPTURE-01 entry: the rerun rule keeps empty and failed cells, so invalid Grok smoke cells are moved out of
the run directory before re-collection and listed in the report. No Grok cell had been graded.

Tests (`tests/test_insight_native.py`, synthetic fixtures only): search-backend page reads counted as fetches
beside real searches; a search step with a non-`open_page`, missing, non-JSON or absent result counted as a
search; turns from `num_turns` despite more `assistant` events; the `assistant`-event fallback with no usable
`num_turns`; and a `bash` call beside search steps still failing isolation.
