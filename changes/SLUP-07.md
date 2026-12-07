The insight profiles are now dated sets. `config/insight/profiles@2026-11/` is the
previous set, frozen byte for byte, so the comparable key of the 2026-11-11 report
still resolves; a test pins every file's hash. `config/insight/profiles/` is the
2026-12 set. The default arm set is unchanged: every new profile is opt-in, so a
default run measures the same arms as before.

2026-12 profile changes, each read from the vendor's public documentation on
2026-12-06:

- `gemini-grounding.research` records `gemini-4-argon` at $4.00 input and $20.00
  output per 1M tokens (standard tier, thinking tokens included), plus $14 per 1,000
  grounding queries. The models page lists Argon as deprecated, and the pricing page
  says API requests auto-route to `gemini-4-carbon` at Carbon rates from 2026-12-15.
  The model id is kept; a run after that date may be served and billed as Carbon.
- `exa.search.lite` is a new opt-in variant. It differs from `exa.search.std` only in
  `type: lite` ($4 per 1,000 requests against $7 for `auto`). The Exa changelog calls
  `fast`, `instant` and `deep-reasoning` legacy and says to use `lite` instead of
  `instant`, and for `fast` unless a parameter `lite` lacks is needed. It does not
  say "replaced" or give a removal date. No public page says whether `lite` accepts
  `highlights.dynamic`, so the variant sends `highlights: true`.
- `perplexity.research`: `high` is unchanged (`openai/gpt-6.1-terra`). `xhigh` is
  `openai/gpt-6.2-sol` since `xhigh@2026-11-18.0`, priced at $2.00 and $10.00 per 1M
  tokens up to 272k context. Two things stay unverified: the Models page does not list
  `gpt-6.1-terra`, so its token price is still unread; and the Web Search page lists
  `fast`, `low`, `medium` and `xhigh` as defaulting to Fast Search but not `high`, so
  "`high` uses Fast Search" is carried over from the 2026-11-11 read, not re-confirmed.
- `brave.answers` is a new opt-in single-search profile with `enable_citations: true`
  and `enable_research: false`. `brave.research` earned zero cited-claim credit in
  the 2026-11-11 report. The Answers reference says combining `enable_citations`
  with `enable_research` returns HTTP 422. The Brave skills guide describes inline
  citations in the research `<answer>` tag, and their usability for scoring remains
  unverified. The `est_cost_usd_per_question` of 0.02 is a reservation assumption, not
  a vendor figure; the per-search and per-token prices are documented.
- `parallel.research.responses` is a new opt-in variant on `POST /v1/responses`, next
  to the Task API arm. Parallel documents no `web_research` model: `web_research` is
  the name of its MCP tool, which calls this API. The API has one model id,
  `parallel`, and `reasoning.effort` picks the tier; the profile uses `high`
  ($250 per 1,000 requests). The API is synchronous only and has no `after_date`, so
  recency is steered in the input text. Auth appears as both `x-api-key` and
  `Authorization: Bearer` in the docs; the rate limit is not published.

Perplexity's agent lane sends `effort` instead of `preset`; the vendor calls the
rename "a naming change only" and still accepts `preset` as a deprecated alias.
The tier table uses `effort`, and the helper still accepts `preset` in existing
configurations. No live call has been made with the new field name.
`PerplexityProvider` drops the legacy `search_context_size` option and sends the
per-page budget whenever one is given.

Sources, all accessed 2026-12-06:

- https://aistudio.google.com/docs/pricing
- https://aistudio.google.com/docs/models
- https://aistudio.google.com/docs/changelog
- https://aistudio.google.com/docs/google-search
- https://docs.exa.ai/changelog
- https://docs.exa.ai/reference/search
- https://exa.ai/pricing
- https://exa.ai/blog/exa-3
- https://exa.ai/docs/search/best-practices.md
- https://docs.perplexity.ai/changelog
- https://docs.perplexity.ai/docs/agent-api/effort.md
- https://docs.perplexity.ai/docs/agent-api/models.md
- https://docs.perplexity.ai/docs/agent-api/tools/web-search.md
- https://docs.perplexity.ai/docs/getting-started/pricing.md
- https://docs.perplexity.ai/api-reference/agent-post.md
- https://docs.perplexity.ai/api-reference/search-post.md
- https://api-dashboard.search.brave.com/documentation/services/answers
- https://api-dashboard.search.brave.com/api-reference/summarizer/answers
- https://raw.githubusercontent.com/brave/brave-search-skills/main/skills/answers/SKILL.md
- https://docs.parallel.ai/responses-api/responses-quickstart.md
- https://docs.parallel.ai/responses-api/openai-compatibility.md
- https://docs.parallel.ai/api-reference/responses-api/create-response.md
- https://docs.parallel.ai/responses-api/features/citations.md
- https://docs.parallel.ai/resources/source-policy.md
- https://docs.parallel.ai/getting-started/pricing.md
- https://docs.parallel.ai/integrations/mcp/quickstart.md
