MCP pins refreshed for Brave, Exa, Firecrawl, Perplexity and `mcp-remote`, with every arm's
`enabled_tools` unchanged. Tavily stays at `tavily-mcp@0.2.22`. No result, range or cost in any published report
changes; those reports measured the previous pins.

| Server | From | To | To published (UTC) |
|---|---|---|---|
| `@brave/brave-search-mcp-server` | 2.1.4 | 2.2.0 | 2026-11-19 |
| `exa-mcp-server` | 3.4.1 | 3.5.1 | 2026-11-19 |
| `firecrawl-mcp` | 3.26.0 | 3.42.0 | 2026-11-27 |
| `@perplexity-ai/mcp-server` | 1.3.0 | 1.5.0 | 2026-11-25 |
| `mcp-remote` (Parallel's hosted arm) | 0.14.3 | 0.17.4 | 2026-12-03 |

Source for every row: `https://registry.npmjs.org/<package>` (`time` and `versions` fields) and the published tarball
`https://registry.npmjs.org/<package>/-/<name>-<version>.tgz`, read 2026-12-06. Each from and to version exists.
Tool descriptions and registration changes were reviewed in the unpacked tarballs.
The discovery counts below come from the default stdio snapshot captured at runtime.

**Allow-lists.** The manifests retain their pricing entries across the pin changes. Default stdio discovery for
Firecrawl 3.26.0 advertises all 29 listed tools. Firecrawl 3.42.0 no longer advertises `firecrawl_extract`,
`firecrawl_find_tools`, or `firecrawl_research_search_github`, so its relay exposes 26 listed tools. Exa 3.5.1 keeps
the tariff's assumptions of `auto` search type, 10 results, and highlights only. Its opt-in `DYNAMIC_HIGHLIGHTS`
setting is off by default.

**Changed tool descriptions and surfaces.**
- Brave: `brave_summarizer` is now marked "DEPRECATED ... Prefer brave_answers" but remains available. 2.2.0 adds
  `brave_answers`, which is not in the allow-list.
- Perplexity: the effort presets (`fast`, `medium`, `high`) are named in the descriptions of both 1.3.0 and 1.5.0, so
  that part is not new. In 1.5.0 `ask` and `reason` mention "search token budgets" instead of "search context size
  control", and the server instructions note that all tools are read-only. 1.5.0 adds `perplexity_context`
  (fetch pages by URL), not in the allow-list.
- Firecrawl 3.42.0 adds `alexandria_library_search`, `alexandria_library_read`, `people_company_search`,
  `people_company_enrich`, `jobs_search`, plus `firecrawl_gov_search`, `firecrawl_research_lookup_protein` and
  `firecrawl_save_skill`. None is added to `enabled_tools`. The first five measure structured-data lookups, not web
  search, and are billed per capability, so enabling them would break comparability and add unpriced spend. The
  stdio relay enforces the manifest for this pin and rejects `firecrawl_scrape` requests with an `alexandria` argument.
- Exa: the web search tool now reports API notices in its output; defaults are as before.
- `mcp-remote`: `--header-file` and `readHeaderFile` are identical to 0.14.3, so the header-file pattern in the
  runbook holds. The runbook example and the workbench cite 0.17.4.

**Baseline arms.** `baseline_providers` in `config/provider-arm-tools.yaml` keeps `brave@baseline`,
`exa@baseline`, `firecrawl@baseline`, `parallel-web@baseline` and `perplexity@baseline` at the previous pins, with the
same allow-lists. They are not provider ids: to run one, give its server config to the base provider id in a provider
MCP config. They render on the methodology page as "<Vendor> (baseline)" cards. Retire them after one battery.

**Also touched.** README provider table and note; Exa tariff comment and the Brave empty-result line references
(`BraveAPI/index.js:93-96`, `tools/web/index.js:36-43`, re-read at 2.2.0); `site/methodology.html`, regenerated with
`python3 scripts/build_site.py`. Tests: `tests/test_provider_availability.py` (every arm and baseline is an exact pin),
`tests/test_vendor_pricing.py` (pins, baselines, Firecrawl data tools absent, baseline rendering).

`enabled_tools` defines the pricing-parity manifest. Configure Brave, Firecrawl and Perplexity with stdio
`command` and `args` so the relay can scope tool discovery and calls. A recognized `npx` or `npm exec` launch
of the exact manifest baseline keeps the server-defined tool exposure and can run without the relay. The
launcher can use an absolute path or a Windows `.cmd` suffix. Other launch forms, including `bunx`,
`pnpm dlx`, unpinned packages and local executables, require the relay. Provider IDs must match restricted
package or executable names visible in the command or arguments. Opaque wrappers can hide those names.
A missing or invalid arm manifest refuses restricted launches with a diagnostic that names the manifest path.
An absent or unrecognized baseline pin, or a baseline that matches the refreshed arm, requires the relay
for all launches of that provider using the refreshed arm's `enabled_tools`. Provider-ID checks match package or executable tokens in full command
paths and arguments.
Suite live dry runs validate supplied provider configs and pricing parity without checking relay availability
or constructing a live executor. Execution preflight checks relay availability before launching cells.
GAP projections can run without loading the provider MCP config.
The stdio regression tests verify that excluded calls never reach any of the three servers and that ordinary
search and Firecrawl scrape still work.

Refresh the [default stdio discovery snapshot](../fixtures/pricing/mcp-tool-lists.json) with Python, Node and npm
from the repository root. The capture initializes the refreshed and baseline Brave, Firecrawl and Perplexity pins
with placeholder API keys and reads every `tools/list` page.

```sh
python3 bin/capture-mcp-tool-lists > fixtures/pricing/mcp-tool-lists.tmp &&
  mv fixtures/pricing/mcp-tool-lists.tmp fixtures/pricing/mcp-tool-lists.json
```
