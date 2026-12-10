Adds `parallel-web-v2`, a second Parallel arm on Parallel's MCP 2.0 server
(`https://mcp.parallel.ai/mcp?tools=web_fetch,web_search`, native HTTP, no
`mcp-remote`). The `parallel-web` arm is the baseline. Its rendered Claude Code and Codex
configuration is compared byte-for-byte against output captured before this
change, and its metering and tariff rules are untouched. One battery can now run
both arms.

- `config/provider-arm-tools.yaml`: the v2 entry. Its `Authorization` header is
  `Bearer ${SEW_PARALLEL_WEB_API_KEY}`, an environment reference. `enabled_tools`
  matches the `tools` query parameter, which selects the baseline's two tools
  at the server.
- `lib/python/sew/arms.py`: a `url` server renders as an HTTP server in both
  harness shapes. Claude Code gets `type: http` and the header reference.
  Codex gets `bearer_token_env_var`. Workspace shell policy removes referenced
  variables from commands while the native MCP client retains access.
  An unset variable refuses the cell. Codex filters tools using `enabled_tools`.
  Claude Code pre-approves the named tools.
  `enabled_tools` entries must be MCP identifiers made of ASCII letters,
  digits, underscores, dots and hyphens before either harness renders them.
  `sew_parallel_web_v2_*` fixture tool names are no longer read as the baseline's.
  `lib/python/sew/runner.py` keeps header references on a `url` server instead of
  resolving them; `lib/python/sew/live_harness.py` scrubs the variable's value.
  `parallel-web-v2` is added to the closed provider list in `schema.py`.
- `lib/python/sew/mcp_meter.py`: for `parallel-web-v2`, a successful call's
  `_meta["parallel/usage"].cost_usd` is recorded as measured spend (a per-SKU list
  or object is summed when all entries are usable and the total is finite).
  Otherwise the tariff in `config/mcp-meter-tariffs.yaml` applies at
  `$1 per 1,000` fast-mode searches and
  `$1 per 1,000` fetched URLs, priced from a new `parallel-web-v2` row in
  `config/price-table.yaml`. The baseline never reads `_meta`.
- The site's methodology page gains a provider card for the new arm
  (`scripts/searchlight_site/`; `site/methodology.html` regenerated).
- `RUNBOOK-gap.md` and the README provider table explain both arms and when to
  retire the baseline.

Known limit: the meter wraps stdio servers only, so a live native-HTTP cell is
reported as `url_transport` and its vendor spend stays unknown; the `_meta` reader
and tariff apply to records that pass through `CallMeter`.

Vendor facts, read 2026-12-06 (no paid call was made):
- Server URL, tool names (`web_search`, `web_fetch` keep their names), the
  `Authorization: Bearer` API-key header on the plain `/mcp` URL, the
  `_meta["parallel/usage"]` field names (`name`, `count`, `cost_usd`), and the
  `fast` default mode: https://docs.parallel.ai/integrations/mcp/quickstart.md
- Fast/turbo search $1 per 1,000 requests, 10 results included, extra results
  $1 per 1,000, Extract $1 per 1,000 URLs (authenticated MCP calls bill at the
  API rates): https://docs.parallel.ai/getting-started/pricing
- API key sent as a Bearer token: https://docs.parallel.ai/integrations/mcp/programmatic-use.md

Claude Code 2.1.282 expanded a synthetic bearer key, discovered both tools and
called `web_search` in the headless search check. Its companion workspace check
requires a host that can start Seatbelt and verifies that Bash has no key in its
environment. The exact JSON shape of a live Parallel usage receipt remains
unverified.
