# GROKCAPTURE-03 — Treat the Grok CLI's tool-catalog lookup as harness meta; name foreign tools in failed cells

After GROKCAPTURE-02 the repeated Grok research Q01 smoke cell still recorded `status: failed` /
`harness_capture_or_isolation` despite a full answer. In some runs the model calls the Grok CLI's built-in
tool-catalog lookup, `search_tool`. The CLI always lists it next to the allowed tools; it reads neither the web
nor files. `lib/python/sew/insight/grok.py` mapped any tool name outside `TOOLS` to an isolation failure.

Now:

- A `tool_use` named `search_tool` (case-insensitive) is harness meta. It is not counted in `tool_counts` and does
  not trip isolation. The cell records the count in a new top-level field `harness_meta_calls` (for example
  `{"search_tool": 1}`), written only when above zero.
- A `tool_use` named `use_tool` is classified by the tool it names, read from `input.name`, `input.tool_name` or
  `input.tool`. `web_search`/`web_fetch` (and the `WebSearch` variant) count normally. Any other inner name is a
  foreign tool under that name; an input that cannot be read is a foreign tool named `use_tool`.
- A cell that fails `harness_capture_or_isolation` because of foreign tools writes their names, sorted, to a new
  field `foreign_tools`.

Answers, models, usage, turns, page-read steps, the Grok request (argv, model, tools, budgets), the other arms and
`insight-run-v6` are unchanged. The change is recorded under "Amendments during data collection" in
`docs/insight-bench/preregistration-2026-12.md`.

Tests (`tests/test_insight_native.py`, synthetic fixtures only): a `search_tool` call beside web calls leaves
`tool_counts` unchanged and is recorded as meta; `use_tool` naming `web_fetch`/`WebSearch` is counted; `use_tool`
naming `bash` and direct `bash`/`read` calls fail isolation with `foreign_tools`; an unreadable `use_tool` input is
foreign as `use_tool`.
