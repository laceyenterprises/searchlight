# SLUP-01 — price-table refresh, 2026-12

`config/price-table.yaml` and `config/oss-models.yaml` now carry the vendors'
public prices as read on 2026-12-06. Every row whose figure was re-read that day
has `as_of: 2026-12-06`. Rows that could not be re-read keep their old date and
value. Published bundles keep the price snapshots they were built with; the
report pipeline and the published rankings are untouched.

**Re-priced.** `gpt-5.6-sol` is now $5.00 input, $0.50 cached input and $30.00
output per million tokens. OpenAI prices cache writes by retention at $6.25 for
30 minutes (1.25x input) and $12.50 for 12 hours (2.5x input). Measured usage can
carry `cache_write_30m` and `cache_write_12h` as subsets of `cache_write`.
Reports price each known bucket at its listed rate and mark writes with unknown
retention as a lower-bound estimate at the 30-minute rate. When usage omits the
write count, reports identify the base input rate estimate as a lower bound.
The 272K long-context rule still requires per-request usage above the threshold.

**New model rows.** `gpt-6.2-sol` ($2 / $0.10 / $10, writes $2.50 and $5),
`gpt-6.2-astra` ($8 / $0.40 / $40, writes $10 and $20), `gpt-6.1-terra` ($1 / $0.05 /
$5, writes $1.25 and $2.50), `claude-sonnet-5-5` ($2 / $10, cache hit $0.10, writes $2.50
5m and $4 1h), `claude-fable-5-1` ($10 / $50, hit $0.25, writes $12.50 and
$20), `claude-fable-5-2` ($8 / $40, hit $0.20, writes $10 and $16) and
`claude-haiku-5-5`. Haiku 5.5 is priced in two bands on prompt length, counting
cache reads and writes: up to 100,000 tokens ($0.10 / $0.50, hit $0.01, writes
$0.125 and $0.20) and above it ($0.50 / $2.50, hit $0.05, writes $0.625 and
$1.00). The row prices the short band and carries the long band as
`over_100k_prompt_band`. Aggregate cell usage cannot show which request crossed
the line, so a larger prompt is reported as unknown, as it is for OpenAI's 272K
rule. The two optional insight arms named a model with no row, so
`grok-4.7` ($2 / $0.50 / $6 below a 200K prompt, higher above) and
`gemini-4-argon` ($4 / $0.20 / $20) are added. Google deprecates the Gemini id
on 2026-12-15 and routes it to `gemini-4-carbon` at the same rates.

**Search and agent rates.** Exa `search:lite` $0.004 a request, and Exa Agent
fixed efforts `minimal` $0.012, `low` $0.025, `medium` $0.10, `high` $0.50,
`xhigh` $1.00. Exa `ultra` is metered by usage and has no flat rate, so it is
not listed. Parallel `task:ultra2x` $0.60, `ultra4x` $1.20, `ultra8x` $2.40.
Perplexity `agent:fetch_url` $0.0005 and `context:url` $0.001 (the Context API's
per-URL fee). A new `brave-answers` row holds Answers at $4 per 1,000 queries,
plus $5 per million input and output tokens. The vendor-call path labels the
request fee as a lower bound. The agent report includes both token charges when
usage is available, shows priced calls out of successful calls, and labels
partial totals. xAI `web_search` is $0.005 and Google Search grounding $0.014 a
query (after 5,000 free a month). Parallel's source is now its pricing docs,
which list the per-processor table; the marketing page prints only a starting
price.

**Firecrawl.** The plan rate the reports used ($83 a month billed yearly for
100,000 credits, $0.00083 a credit) is unchanged. A comment notes that
pay-as-you-go top-ups on the Standard plan sell 2,000 credits per $5, or $0.0025
a credit. That figure is arithmetic on the printed offer; the page prints no
per-credit price.

**OSS.** DeepSeek V4.1 Flash on Together has a cached input rate of $0.006 (it
was `null`). The other re-read rows are unchanged in value. GLM-5.2's source is
now Z.ai's pricing page, since the model page prints no prices, and GLM-5.3
Flash's is Baseten's pricing page, since its library page now returns 404. No
OSS model is added.

**Not re-read.** Kimi K3's Moonshot pricing tables rendered empty, so its row
keeps its 2026-10-06 value and date. The self-hosted row is a $0 definition. The
`codex-native` row keeps 2026-09-30, the date of the operator decision that
prices it at Brave's rate; Brave's rate was re-read and is unchanged. Existing
Claude rows gain no cache-write rates, which would change how old token counts
price.

## Sources, read 2026-12-06

- OpenAI: `https://developers.openai.com/api/docs/models/<model>` for
  `gpt-5.6-sol`, `gpt-6.2-sol`, `gpt-6.2-astra`, `gpt-6.1-terra`, `gpt-6-sol`,
  `gpt-6.1-sol`, `gpt-6-astra`, `gpt-6-luna`, `gpt-5.6-terra`, `gpt-5.6-luna`
- Anthropic: `https://platform.claude.com/docs/en/about-claude/pricing`
- Exa: `https://exa.ai/pricing`
- Parallel: `https://docs.parallel.ai/getting-started/pricing`
- Perplexity: `https://docs.perplexity.ai/docs/getting-started/pricing`
- Brave: `https://api-dashboard.search.brave.com/documentation/pricing`
- Firecrawl: `https://www.firecrawl.dev/pricing`
- Tavily: `https://www.tavily.com/pricing`
- xAI: `https://docs.grok.com/developers/pricing`
- Google: `https://aistudio.google.com/docs/pricing`
- OSS: `https://docs.z.ai/guides/overview/pricing`,
  `https://fireworks.ai/models/fireworks/kimi-k3`,
  `https://fireworks.ai/models/fireworks/qwen3p8-max`,
  `https://www.together.ai/models/deepseek-v4-1-flash`,
  `https://www.baseten.co/pricing/`

Tests: the pricing tests assert the new `gpt-5.6-sol` values and cost; the new
model, search and agent rows; the Haiku bands; and the refresh date on every row
except the two noted above. The parity test now also requires a price row for
every model id and vendor tier that a shipped insight profile calls for.
