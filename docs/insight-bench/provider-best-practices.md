# Search API best practices for the unique-insight bake-off

The November requests and shared prompts are in `config/insight/profiles@2026-11/`. The live profiles
and their shared prompts are in `config/insight/profiles/`. The December audit records the vendor-document
read dates for the updated settings. Any field we could not confirm from the docs carries an
`unverified_fields` entry in its profile.

**Workload.** Natural-language research questions of 154 to 328 characters and 19 to 44 words
(`catalogs/insight/software-factories-2026-11.json`). Most are multi-part. One (Q24) carries `freshness_days: 60`. Every
question fits every vendor's query limit verbatim. The tightest limits are Firecrawl (500 chars) and Brave LLM
Context (400 characters, 50 words).

**Two operations per vendor:**
- **search**: the vendor's retrieval, plus any page-fetch step its docs prescribe. Our fixed extractor model then
  reads the returned text.
- **research**: the vendor's own answer or research agent, given the shared research brief.

---

## 1. Exa

### Products and endpoints
| Product | Endpoint | Status 2026-11-11 |
|---|---|---|
| Search | `POST https://api.exa.ai/search` | Recommended types are `lite`, `auto` and `deep`. Also `deep-lite`. `fast`, `instant` and `deep-reasoning` are legacy. |
| Contents | `POST /contents` | Up to 100 URLs. Text, highlights and summary are each billed per page. |
| Answer | `POST /answer` | Models `exa`, `exa-pro`, `exa-research` and `exa-fast`. $5 per 1k. Not deprecated. |
| Agent | `POST /agent/runs`, `GET /agent/runs/{id}`, `/cancel`, `/stop`, `/events` | Efforts: `minimal`, `low`, `medium`, `high`, `xhigh`, `auto` (the default) and `ultra`. |
| findSimilar | `POST /findSimilar` | **Deprecated.** The spec says to "prefer `/search` with a query describing the source". |
| Research (`/research/v1`) | retired | Retired April 1, 2026. Use Agent or Deep Search. |
| Websets, Monitors, Batches | `/v0/websets/*`, `/monitors`, `/batches` (beta) | Not relevant to this workload. |

### Recommended parameters
**search** (`exa.search.json`): `type: "auto"`, `numResults: 10` and `contents.highlights: {dynamic: true}`, sent with
the header `Exa-Beta: dynamic-highlights-2026-08-28`. The live request also includes `contents.text` for
all ten results. Verify stacked content billing with `costDollars.total`. [Contents](https://exa.ai/docs/contents/quickstart.md)
- `auto` is the type for "ranked pages from a well-formed query" when the application does its own reasoning.
  Use `deep` for synthesis or structured outputs, and `lite` only when cost or latency matters most. Exa's advice
  is to change the search mode last, because "a different mode can't fix an underspecified query".
  [Search Best Practices](https://exa.ai/docs/search/best-practices.md)
- Use Dynamic Highlights "when several results feed the same agent or context window"
  ([Highlights](https://exa.ai/docs/search/highlights.md)). It is also the configuration Exa submitted to the
  Artificial Analysis index ([Exa 3.0](https://exa.ai/blog/exa-3)). See section 1a.
- Search with highlights first, then call the Contents API for the URLs that need more context.
  [Search Best Practices](https://exa.ai/docs/search/best-practices.md)

**research** (`exa.research.json`): `POST /agent/runs` with `{query: RESEARCH_BRIEF, effort: "high"}`. There is no
`outputSchema`; read `output.text` plus `output.grounding`. Poll `GET /agent/runs/{id}` until the run is
`completed`, `failed` or `cancelled`, and call `/stop` on timeout, which keeps partial results.
- Treat `query` as a task specification: the entity, the scope, the evidence bar and the fields to return. "If a
  prose answer is enough, omit [outputSchema]." Tighten the query before raising effort.
  [Agent Best Practices](https://exa.ai/docs/agent/best-practices.md)
- `high` ($0.50) is the most thorough fixed-price effort below `xhigh` ($1.00). `auto` and `ultra` are metered at
  $0.10 per ACU plus $0.005 per search, with $5 and $20 caps, so they must carry a `budget.maxCostDollars`.
  [Agent quickstart](https://exa.ai/docs/agent/quickstart.md), [Pricing](https://exa.ai/pricing)

### Query writing
- Use natural language: "Describe the pages you want rather than listing keywords. Include the subject, source
  type, and time period." Put domain limits in `includeDomains`, never `site:`.
- `objective` (up to 4,096 chars) is optional on `/search`. It says "which documents should rank first, which
  should be excluded, and what specific facts or figures to pull". The `exa.search.deep` variant adds the shared objective and keyword queries.
- `additionalQueries` (up to 5 in the published SDK) works only with the deep types, and Exa warns against "minor rephrasings".
  [Deep Search](https://exa.ai/docs/search/deep-search.md)

### Freshness and content controls
- **Recency:** use `startPublishedDate`/`endPublishedDate`. Don't use `maxAgeHours` for recency; it controls cache
  age (`0` = live, `-1` = cache only). `lite` rejects `maxAgeHours`. `livecrawl` is deprecated, so never send it
  together with `maxAgeHours`.
- **Content:** highlights are relevance-sized. On SimpleQA, 500 characters of standard per-page highlights matched the accuracy of the first
  8,000 characters of text. `text` is positional, reading from the top of the page (`maxCharacters` 1 to 1M;
  `verbosity` compact, standard or full). Use `/contents` for depth.

### Rate limits, pricing and pitfalls
- Rate limits depend on plan and search tier. Check the Search, Deep and Agent limits against the account
  before choosing request pace.
  [Billing and Rate Limits](https://exa.ai/docs/admin/billing.md)
- Prices per 1k: lite $4; auto and fast $7; deep-lite and deep $12; deep-reasoning $15 (legacy). Each result
  beyond 10 adds $1. Contents cost $1 per 1k pages per content type. Answer costs $5.
- Budget **$0.017** for the live search while confirming stacked views. The fixed Agent Medium effort is **$0.10**.
- Pitfalls: remove deprecated fields (`numSentences`, `highlightsPerUrl`, `livecrawl`, `startCrawlDate`,
  `includeText`, `useAutoprompt`). Log `warnings` but never pass them to a model; pass `notices` to the model.
  `resolvedSearchType` is deprecated and may be empty. `highlights.maxCharacters` is incompatible with
  `dynamic`. HTTP 402 means out of credits or over budget.

### What changed since 2026-09
See section 1a. In short: the type enum was reshuffled (`lite` is new; `fast`, `instant` and `deep-reasoning` are
legacy), Agent gained `ultra` and `/stop`, findSimilar was deprecated, Dynamic Highlights shipped, and responses
gained `warnings` and `notices`.

### 1a. What Exa 3.0 changes for the bench

**What 3.0 is.** Exa launched 3.0 on 2026-10-19 ([launch post](https://exa.ai/blog/exa-3); changelog entry of the same
day, ["Lite search, recommended search types, and warnings"](https://docs.exa.ai/changelog)). It brings:
- a larger embedding model ("more compute and data than any previous model"), applied to all search types;
- billions of new documents, with Exa claiming 2T+ URLs tracked and 100B pages served;
- **Exa Lite**, a new type at $4 per 1k on the same index as Auto ($7) with less compute per query;
- **Dynamic Highlights available as a research preview**;
- recommended types `lite`/`auto`/`deep`, with `fast`/`instant`/`deep-reasoning` kept as legacy at their old prices
  (suggested moves: `instant` to `lite`, `fast` to `lite` or `auto`, `deep-reasoning` to `deep` or Exa Agent);
- new `warnings` and `notices` arrays on responses.

Exa's own benchmarks (vs. Perplexity, Brave and Parallel) are self-run, and the setup is not described.

**Does it change the arm structure?** No.
- 3.0 is a retrieval upgrade. It adds no new answer or research product.
- The research arm stays the Exa Agent, which predates 3.0 (June 2026), with `ultra` and `/stop` added on
  2026-09-24.
- Deep Search (`type: "deep"` with `systemPrompt`, `outputSchema` and `additionalQueries`) sits between search and
  research. The December matrix includes it as `exa.search.deep`. It returns `output.content` and `output.grounding`
  and is synchronous, at $12 per 1k.

**Does it change the search profile?** Yes, in two ways:
1. The content view moves from `highlights: true` to `highlights: {dynamic: true}`, with the beta header.
2. `auto` is now the 3.0-recommended default rather than one of six peers.

The 2026-09 harness used `type: auto` with `highlights: true`. That stays on file as variant EXA-S-STD.

**Docs conflict.** The 3.0 post says Dynamic Highlights is GA. The API reference read on 2026-11-11 still marks it
`x-exa-lifecycle: beta` and rejects `dynamic` without the `Exa-Beta: dynamic-highlights-2026-08-28` header. We send
the header. If Exa retires the header, a request could fail; the profile flags this.

**Dynamic Highlights verbosity.** The saved REST reference evidence for `/search` and `/contents`
identifies `dynamic` on `highlights` and the `compact`, `standard` and `full` presets on `text`.
Exa's help page describes `low`, `medium` and `high` for Dynamic Highlights. The current published
REST pages could not be retrieved for this check. Support for `contents.highlights.verbosity`
therefore remains unverified and the profiles omit it.
[Search reference](https://docs.exa.ai/reference/search),
[Contents reference](https://exa.ai/docs/reference/get-contents.md),
[Dynamic Highlights help](https://tpc-search.exa.ai/getting-short-excerpts-from-exa-within-a-token-budget)

**Does it change the cost model?**
- Auto is still $7 per 1k, and Dynamic Highlights carries "no additional charge".
- The post also says Auto's price covers "candidate generation, highlights, and ranking". That suggests highlights
  on `/search` may not bill per page, but pricing guidance differs for stacked views. The search profile declares a provisional estimate.
- `price-table.yaml` needs `search:lite: 0.004`, and `instant`, `fast` and `deep-reasoning` relabelled as legacy.
- Agent pricing is unchanged by 3.0: fixed efforts plus metered `auto`/`ultra`.

**Does it change async polling?** Not because of 3.0. The Agent lifecycle is the same as in our Stage C harness
(`POST /agent/runs`, then poll `GET /agent/runs/{id}`). Since 2026-09-24 there is `POST /agent/runs/{id}/stop`,
which keeps partial results, and it should replace `/cancel` in the timeout path. `/search`, including `deep`,
stays synchronous (`stream: true` works only with `outputSchema`).

**Changes the Searchlight `ExaProvider` adapter needs** (`lib/python/sew/providers.py`, verified 2026-09-19):
1. **Type enum comment and peers.** `DEFAULT_SEARCH_TYPE = "auto"` is still right. The comment listing
   `auto | fast | instant | deep-lite | deep | deep-reasoning` should list `lite | auto | deep-lite | deep` plus the
   legacy types. The note "`fast` is the latency-matched peer of Parallel's `fast`" is stale: Exa now points `fast`
   users to `lite` or `auto`.
2. **`lite` is strict.** Lite accepts only `query`, `objective`, `userIdentifier`, `metadata`, `category`,
   `numResults`, `contents.highlights`, `contents.text`, `contents.snapshotAsOf`, `userLocation`, the domain
   filters, the date filters, `moderation` and `compliance`. It rejects anything else with a 400 and rejects
   `maxAgeHours`. `body.update(options)` can forward a stray option into a 400.
3. **Dynamic Highlights view.** `content_view` knows only `highlights` and `text`. It needs a `dynamic` view that
   sends `contents.highlights = {"dynamic": true}`, adds the `Exa-Beta` header (`_headers` currently returns only
   `x-api-key`), and refuses `max_chars_per_result`, since `maxCharacters` is incompatible with `dynamic`.
4. **`warnings` and `notices`.** These are new response arrays. Record `warnings` in call metadata and never pass
   them to the model. Pass `notices` to the extractor with the results; Exa asks for this, for example when a
   `site:` match was dropped.
5. **`resolvedSearchType` is deprecated** and "may be empty". `_cost_metadata` records it as a unit, so stop
   treating it as meaningful.
6. **`costDollars` shape.** It is `total` plus optional `search.{neural,keyword}`, `summary` and
   `contents.{text,highlights,summary}`, and "some search types report their cost only in `total`". The adapter
   copies the dict whole, which is fine, but any table must read `total`.
7. **Categories.** `publication` replaced `research paper` (2026-07-23). `pdf`, `github` and `tweet` are deprecated.
   The adapter already omits `github`; `pdf` and `tweet` should also be absent from any suite.
8. **findSimilar is deprecated.** The SP set (2026-09) used it. Re-encode SP as `/search` with a query that
   describes the source.
9. **Agent.** It is not in the adapter, only in `stage_c/harness_research.py`. Widen the effort enum to `minimal`,
   `low`, `medium`, `high`, `xhigh`, `auto` and `ultra`; add `budget.maxCostDollars` for `auto` and `ultra`; use
   `/stop` instead of `/cancel` on timeout.
10. **Auth.** Exa accepts both `x-api-key` and `Authorization: Bearer`. No change is needed.

---

## 2. Parallel

### Products and endpoints
| Product | Endpoint | Notes |
|---|---|---|
| Search | `POST https://api.parallel.ai/v1/search` | Modes: `turbo` (~200 ms), `fast` (~700 ms, added 2026-08-19), `basic` (~1 s), `advanced` (~3 s, the default). |
| Extract | `POST /v1/extract` | Up to 20 URLs. Excerpts by default; `advanced_settings.full_content`. |
| Task | `POST /v1/tasks/runs` (async) | Processors from `lite` to `ultra8x`; `output_schema` json, text or auto. |
| Responses | `POST /v1/responses` (OpenAI-compatible, model `parallel`) | `reasoning.effort` low, medium or high; 5 to 60 s; synchronous only. |
| FindAll | `POST /v1beta/findall/runs` | Entity lists. Not used for this workload. |
| Decisions | `POST /v1/decisions` (added 2026-10-26) | Closed-ended questions. Not used. |
| Chat | `POST /v1beta/chat/completions` | Superseded by Responses for new work. |

### Recommended parameters
**search** (`parallel.search.json`): `objective` plus 2 to 3 `search_queries`, `mode: "advanced"`, `client_model`,
`session_id`, top-level `max_chars_total: 50000` and `advanced_settings.max_results: 10`. A post-step calls `/v1/extract` on the top 3 with the same
objective, queries and `session_id`, and `advanced_settings.full_content: true`.
- `advanced` is for "multi-hop background agents that can tolerate extra latency", with deep research as an
  example. [Modes](https://docs.parallel.ai/search/modes.md)
- `client_model` lets Search size excerpts for the model that consumes them. Reuse one `session_id` across the
  Search and Extract calls for a task. [Search Best Practices](https://docs.parallel.ai/search/best-practices.md),
  [API reference](https://docs.parallel.ai/api-reference/search/search.md)

**research** (`parallel.research.json`): `processor: "ultra"` with `task_spec.output_schema: {"type": "auto"}`.
Poll the run, then fetch `/result`.
- `ultra` covers "multi-source deep research" in 3 to 25 minutes (p50 4 min, p90 10 min). `pro` covers
  "exploratory web research" in 2 to 10 minutes.
  [Processors](https://docs.parallel.ai/task-api/guides/choose-a-processor.md)
- The auto schema produces Deep Research-style output, with nested FieldBasis citations, only on `pro` and above.
  [Task Spec](https://docs.parallel.ai/task-api/guides/specify-a-task.md)
- The Responses API at `high` ($0.25) is the documented synchronous alternative, pre-registered as variant
  `parallel.research.responses`. Medium and Auto are documented. The usage field can be null.

### Query writing
- `objective`: a natural-language goal of up to 5,000 chars that includes context and source or freshness needs.
- `search_queries`: 1 to 5 keyword queries (2 to 3 recommended), each 3 to 6 words and at most 200 chars. Don't
  use sentences or `site:`, and put the key entity in every query.
- The top pitfall: "Don't send the raw question as both `objective` and the only search query."
- Our shared query-writer produces both inputs once per question (see `_shared.json`), so the vendor-prescribed
  rewrite is not hand-tuned.

### Freshness and content controls
- Recency: `advanced_settings.source_policy.after_date` (YYYY-MM-DD). `include_domains` and `exclude_domains`
  together allow at most 200 entries.
- Task accepts a date floor with enforcement undocumented. Responses documents domain filters.
- Cache: `fetch_policy.max_age_seconds` (minimum 600), `timeout_seconds` and `disable_cache_fallback`. Live
  fetching "noticeably increases latency", so leave it unset.
- Content: excerpts are on by default. `max_chars_total` is top-level and sized dynamically by default.
  The generic Search adapter translates the old per-result budget into a total based on the requested
  result count. Extract `full_content` returns the whole page as Markdown. The focused Extract profile
  uses the same objective, query list and session as Search, with 20,000 excerpt characters across
  up to ten distinct URLs. Search and Extract settings are separate.
  [Extract best practices](https://docs.parallel.ai/extract/best-practices.md)

### Rate limits, pricing and pitfalls
- Search and Extract allow 600 per minute each; Task runs 2,000 per minute; FindAll 300 per hour; Chat 300 per
  minute. GET requests are free. [Rate limits](https://docs.parallel.ai/getting-started/rate-limits.md)
- Prices per 1k: turbo and fast $1; basic and advanced $5 (10 results included, +$1 per 1k extra results).
  Extract $1 per 1k URLs. Task: lite $5, base $10, core $25, core2x $50, pro $100, ultra $300, ultra2x $600,
  ultra4x $1,200, ultra8x $2,400. Responses: low $10, medium $50, high $250.
  [Pricing](https://docs.parallel.ai/getting-started/pricing.md)
- Per question: **$0.008** for search and **$0.30** for research.
- Pitfalls:
  - `/v1` and `/v1beta` shapes don't mix, and mixing them returns a 422.
  - `max_results`, `source_policy` and `fetch_policy` must sit inside `advanced_settings`.
  - `search_queries` is required; sending only `objective` returns a 422.
  - Queries past the fifth are dropped with a warning.
  - `max_results` above 20 is clamped to 20.
  - `turbo` handles English and Japanese only.

### What changed since 2026-09
- `fast` mode was added (2026-08-19, $1 per 1k).
- `client_model`, `session_id` and a top-level `max_chars_total` are now documented, and the response gains
  `usage[]` SKU counts and `warnings`.
- The Responses API launched (2026-07-16) and gained domain filters and `data_sources` in September.
- Per-element basis reached GA on 2026-08-21. The newer connector tools default to Fast. Lookback
  supports as-of search. Parallel also documents vertical search APIs, task follow-ups and usage.
  [Changelog](https://docs.parallel.ai/resources/changelog.md)
- Prices are unchanged versus `price-table.yaml`, which still lacks the Responses API row.
- Adapter: `ParallelWebProvider.DEFAULT_MODE = "fast"`, so the bake-off must pin `advanced`. The adapter sends
  neither `client_model` nor `session_id`.
- Stage C used `pro`; this bench uses `ultra`, with `pro` kept as a variant.

---

## 3. Tavily

### Products and endpoints
| Product | Endpoint | Notes |
|---|---|---|
| Search | `POST https://api.tavily.com/search` | Depths: `ultra-fast`, `fast`, `basic` (the default) and `advanced`. |
| Extract | `POST /extract` | 1 to 20 URLs; `basic` or `advanced`. |
| Research | `POST /research`, then `GET /research/{request_id}` | Models `mini`, `pro` and `auto` (the default). |
| Crawl and Map | `POST /crawl`, `POST /map` | Site-level. Not used. |

### Recommended parameters
**search**: `search_depth: "advanced"`, `chunks_per_source: 3`, `max_results: 10`, `topic: "general"`,
`include_answer: false`, `include_raw_content: false`, `auto_parameters: false`, `include_usage: true`,
`include_published_date: true` and the `X-Session-Id` header. The live profile calls query-focused Basic
Extract on up to ten retained URLs with the same session header. `tavily.search.raw` requests Markdown in Search.
- `advanced` gives the highest relevance and fits "niche topics, very recent pages, multi-faceted questions, or
  long, detailed queries".
- Search accepts 0–20 results, defaults to 10, and allows up to three chunks of about 800 characters
  each in Advanced. Extract supports up to five chunks.
- "For thorough extraction, search first, then pass the URLs to the Extract API."
- `auto_parameters` "can silently raise your cost by selecting `advanced`".
- Sources: [Search Best Practices](https://docs.tavily.com/documentation/best-practices/best-practices-search),
  [Search reference](https://docs.tavily.com/documentation/api-reference/endpoint/search)

**research**: `model: "pro"`, `citation_format: "numbered"`, `output_length: "long"`, then poll.
- `pro` is "multi-agent research for complex, multi-domain topics" and suits "maximum accuracy".
  [Research Best Practices](https://docs.tavily.com/documentation/best-practices/best-practices-research)
- The December matrix uses `tavily.research.mini`. Research supports schemas, file inputs and hard domain
  exclusions. Output length is a target with uncertain credit impact. Polling includes usage. Map charges per
  ten pages and Crawl adds extraction charges.

### Query writing
- Keep queries **under 1,500 chars** and write them as short search queries, not prompts.
- For multi-topic questions, send separate focused searches. Ours are multi-facet questions about one subject,
  which the docs map to `advanced`. `tavily.search.split` sends up to three shared facets and merges
  to ten retained results.
- Use `exact_match` only for phrases that must appear verbatim.
- For research prompts: state a clear goal, the known context, any baseline assumptions and the output format;
  avoid contradictory constraints; end with "Include citations."

### Freshness and content controls
- **Recency:** use `start_date`/`end_date` (publish date) or `time_range`. `filter_by_published_date` strictly
  drops undated results. `topic: "news"` adds dates.
- **Cache:** `max_age_hours` (added October 2026) accepts `0` for live, `-1` for never live, or 1 to 720. Leave it
  unset for stable content. On non-paying plans it can return a 434 error under load.
- **Content:**
  - `basic` and `advanced` return reranked chunks joined by `[...]`; basic has been chunked since July.
  - `include_raw_content` (markdown or text) returns the full page.
  - Extract with a `query` reranks the chunks and caps them by `chunks_per_source` (1 to 5); without a query it
    returns the whole page.

### Rate limits, pricing and pitfalls
- 1,000 RPM on paid plans, 1,500 on Growth and Scale, 100 on free. `/research` allows 20 RPM; `/crawl` and `/map`
  100 RPM. Since November 2026 the limits are shared per organisation across all keys.
  [Rate limits](https://docs.tavily.com/documentation/rate-limits)
- Credits:
  - Search: basic, fast and ultra-fast cost 1; advanced costs 2.
  - Extract: basic costs 1 and advanced 2 per 5 successful URLs.
  - Research: mini costs 4 to 110 and pro 15 to 250.
  - Dollars: PAYG $0.008 per credit; plans run $0.005 to $0.0075.
  - [Credits](https://docs.tavily.com/documentation/api-credits)
- Per question: **$0.020 to $0.032** for search (up to 4 credits) and **$0.075 to $2.00** for research (about $1
  assumed).
- Pitfalls:
  - The live profile pins `max_results: 10`.
  - You can get fewer results than `max_results` under strict filters.
  - `include_domains_mode` requires `include_domains`.
  - Tavily documents `X-Session-Id` for related calls. [Session headers](https://docs.tavily.com/changelog)

### What changed since 2026-09
- July: basic search returns chunks, and `chunks_per_source` applies to basic.
- August: `include_domains_mode` (prefer or restrict), `language` and `filter_by_language`, and `safe_search` on all
  plans.
- October: `max_age_hours`, and CLI multi-query.
- November: per-organisation rate limits.
- The `fast` and `ultra-fast` depths are documented, and research gained `output_length`, `files` and
  `include_domains`/`exclude_domains` (max 20 each).
- Adapter: `TavilyProvider` maps `mode: fast` to `basic`. The new `fast` depth is a different thing; don't conflate
  them.

---

## 4. Brave

### Products and endpoints
| Product | Endpoint | Notes |
|---|---|---|
| Web Search | `GET`/`POST https://api.search.brave.com/res/v1/web/search` | Results for human consumption: `count` up to 20, `extra_snippets` (up to 5 per result). |
| **LLM Context** | `GET`/`POST /res/v1/llm/context` | Built for agents. Uses the current content pipeline. The old pipeline and its version pin are retired. |
| Answers (AI Grounding) | `POST /res/v1/chat/completions` (OpenAI-compatible, default model `brave-pro`) | `enable_research` (multi-search) or single-search with `enable_citations`. |
| Summarizer (`summary=1`) | | Deprecated in favor of Answers. |

### Recommended parameters
**search**: LLM Context with `q`, `count: 20`, `maximum_number_of_urls: 10`, `maximum_number_of_tokens: 16384`,
`country: us` and `search_lang: en`. The live profile disables spellcheck and operators.
- Brave says: "For agents or chatbots, use the LLM Context endpoint"; Web Search results "are intended for human
  consumption". [Web Search](https://api-dashboard.search.brave.com/documentation/services/web-search)
- Its Context Size Guidelines: 2,048 tokens for simple facts, 8,192 standard and **16,384 for complex research**.
  "Keep the defaults for most queries; size the context with `maximum_number_of_tokens` only."
  [LLM Context](https://api-dashboard.search.brave.com/documentation/services/llm-context)
- Brave has no fetch endpoint, so there is no post-step. Per-URL text is capped by
  `maximum_number_of_tokens_per_url` (default 4,096, range 512 to 8,192).

**research**: Answers with `enable_research: true` and `stream: true`, one user message, and the vendor's
`research_*` defaults. Set a client timeout of at least 300 s.
- Brave: enable research "only when thoroughness matters more than speed, such as background tasks". Research mode
  requires streaming and cannot be combined with `enable_citations`.
  [Answers](https://api-dashboard.search.brave.com/documentation/services/answers),
  [brave-search-skills answers SKILL.md](https://raw.githubusercontent.com/brave/brave-search-skills/main/skills/answers/SKILL.md)
- Defaults:
  - `research_maximum_number_of_queries` defaults to 20 (range 1 to 50).
  - Results per query default to 30 per the official reference (changelog 2026-08-21); the skill file still says
    60, a docs conflict.
  - Iterations default to 4 and seconds to 180 (SKILL.md only).
  - `research_allow_thinking` defaults to true.

### Query writing
Use the stricter LLM Context limit of 400 characters and 50 words.
[Brave LLM Context skill](https://raw.githubusercontent.com/brave/brave-search-skills/main/skills/llm-context/SKILL.md)

### Freshness and content controls
- `freshness`: `pd`, `pw`, `pm`, `py`, or a range `YYYY-MM-DDtoYYYY-MM-DD`.
- `context_threshold_mode` (strict, balanced, lenient or disabled): use `strict` "when precision matters more
  than recall". The default is `lenient`. The old snippet-count fields are accepted and ignored.
- `goggles` re-rank by domain; not used, as that would be hand-tuning.
- Handle an empty `grounding.generic` gracefully, since it means no relevant content was found.

### Rate limits, pricing and pitfalls
- Search plan: $5 per 1k requests and 50 QPS, with $5 of free credit per month; it covers LLM Context.
- Answers plan: $4 per 1k searches plus $5 per million input and output tokens, at 2 QPS.
- Source: [brave.com/search/api](https://brave.com/search/api/). The dashboard pricing page rendered empty on
  2026-11-11.
- Per question: **$0.005** for search and **about $0.10 to $1+** for research (token volume is undocumented, so
  read the `<usage>` tag).
- Pitfalls:
  - Research runs can take minutes; the SimpleQA p99 was 53 queries, 1,000 pages and about 300 s.
  - Answers requires a separate plan key.
  - Web Search's `count` caps at 20 and `offset` at 9.

### What changed since 2026-09
- The `BraveProvider` adapter calls `/web/search` with `extra_snippets`. Brave's docs now steer AI use to LLM
  Context, which is a different endpoint and response shape (`grounding.generic[]` with `snippets`, plus
  `sources{}`). Source ages reach extraction when they can be normalized.
- Answers currently ignores `enable_entities`.
- In Answers research, the results-per-query default fell from 60 to 30 (2026-08-21).
- The adapter needs an `llm_context` operation.

---

## 5. Firecrawl

### Products and endpoints
| Product | Endpoint | Notes |
|---|---|---|
| Search | `POST https://api.firecrawl.dev/v2/search` | `sources`: web, news, images or alexandria. `categories`: research, pdf, developer or gov (github was removed). |
| Scrape | `POST /v2/scrape` | Formats: markdown, json and others; `onlyMainContent`; `maxAge`; parsers. |
| Agent | `POST /v2/agent`, then `GET /v2/agent/{jobId}` | Model `spark-2`; `effort` low, medium or high; `maxCredits` defaults to 2,500. |

### Recommended parameters
**search**: `query`, `limit: 10`, `sources: [{type: web}]`,
`scrapeOptions` with Markdown, `onlyMainContent: true` and a ten-page PDF parser cap. Set `ignoreInvalidURLs: true`.
- One-step search plus scrape "is simpler and faster". "Don't summarize from search snippets alone."
  [Search feature](https://docs.firecrawl.dev/features/search)
- `highlights: true` is the default (query-relevant snippets from the new relevance model of 2026-07-22).
  [Search reference](https://docs.firecrawl.dev/api-reference/endpoint/search)
- Search defaults to the `instant` lane. It uses web results and Firecrawl's own indexes.
  The `ultra` lane adds paid sources only when Firecrawl determines the query warrants them.
  Ultra costs the Instant rate plus the price of each paid source called, up to 20 credits for
  the search itself. Scraping, when requested, is billed separately.
- The opt-in `firecrawl.search.ultra` setup adds `lane: "ultra"` to `firecrawl.search.highlights`.
  Both lanes can return the same supplemental records in `data.additionalResults`. The bench
  counts those records and scores only web results, so shared supplemental evidence cannot give
  one lane an advantage. A supplemental record's `asOf` describes data freshness.
- Search cells record the reply's lane and the number of supplemental records overall and by
  type when the reply provides those fields. The run summary gives each setup's number of cells
  with supplemental results, total supplemental results, and number of cells per returned lane.

**research**: Agent with `prompt`, `model: "spark-2"`, `effort: "high"` and `maxCredits: 1000`, then poll.
- Specific prompts use fewer credits, and most runs use "a few hundred credits". Partial results are flagged
  `partialSchemaValid`. [Agent](https://docs.firecrawl.dev/features/agent)
- The docs don't say what each effort level changes, so `effort` is unverified. `maxCredits` 1000 is our cap;
  Stage C's 100 was below a typical run.
- The opt-in `firecrawl.research.alexandria` setup adds `exchange` to `firecrawl.research.structured`.
  `exchange` enables Alexandria's data providers alongside web research. This setup allows up to
  16 provider calls. Firecrawl skips providers whose terms are unaccepted. Acceptance is always a
  person's decision and the default `onTermsRequired` behavior is `skip`.
- The cell saves a limited `exchange` receipt with its cost and stop facts. The receipt keeps only
  the string action type from `requiresAction`. Each skipped provider contributes its name and,
  when present, a string reason. Publishing applies the same limits to older cells. The full
  Agent reply stays local. The run summary totals paid calls, provider credits and skipped
  providers per setup. Cost accounting uses the Agent's top-level `creditsUsed`. Firecrawl's docs
  do not specify whether that total includes Alexandria provider credits, so inclusion is unverified.
  The runner warns when the receipt's provider credits exceed the credits booked for a cell.

### Query writing
Use plain, specific queries of at most 500 chars, sent verbatim. Stage C sent a separately written
`keyword_query`; nothing in the current docs prescribes that. Use `includeDomains` or `excludeDomains` (not both),
not `site:`. Agent prompts take up to 10,000 chars.

### Freshness and content controls
- Recency: `tbs` with `qdr:h|d|w|m|y`, a custom range `cdr:1,cd_min:M/D/YYYY,cd_max:M/D/YYYY`, or `sbd:1` (sort by
  date). `tbs` filters **web only**, not news or images.
- Content: `scrapeOptions.maxAge` defaults to two days of cache. PDF parsing costs one credit per page.
  The v2 server schema supports `parsers: [{type: "pdf", maxPages: 10}]`. Highlights alone have their own variant.
  [Server schema](https://github.com/firecrawl/firecrawl/blob/main/apps/api/src/controllers/v2/types.ts)

### Rate limits, pricing and pitfalls
- Search per minute: Free 10, Hobby 100, Standard 500, Growth 5,000. Agent per minute: 2, 20, 100 and 1,000.
  [Rate limits](https://docs.firecrawl.dev/rate-limits.md)
- Credits: search costs 2 per 10 results, rounded up; each scraped page costs 1, each PDF page 1, and JSON mode
  +4. Agent is metered. Five historical zero-credit receipts are consistent with a daily allowance,
  with no receipt establishing which allowance applied.
- The price table assumes $0.00083 per credit for the Standard subscription billed annually. PAYG
  top-ups cost $0.005 per credit on Hobby, $0.0025 on Standard, $0.002 on Growth and $0.001 on Scale.
  [Billing](https://docs.firecrawl.dev/billing.md)
- Per question: about **12 credits** for search (plus PDF pages) and **at most 1,000 credits** for research.
- Pitfalls:
  - The SDKs return `result.web`, not `.data`.
  - `limit` applies per source type.
  - The github category now returns a 400.
  - Alexandria requires team access.

### What changed since 2026-09
- July 22: new search relevance model, with highlights on by default.
- Agent now runs on `spark-2` with `effort`; spark-1 names route to it.
- New `categories`: gov and developer. The Alexandria source and tool discovery shipped in September.
- The v2 Extract endpoint was scheduled for retirement on December 10. Use Scrape with JSON format for
  structured extraction from one page, or Agent for searches and
  multi-page extraction. Firecrawl documents a Search and Scrape workflow for deep research.
  [Deep Research workflow](https://docs.firecrawl.dev/use-cases/deep-research)

---

## 6. Perplexity

### Products and endpoints
| Product | Endpoint | Notes |
|---|---|---|
| Search API | `POST https://api.perplexity.ai/search` | Ranked results with page content; `search_type` web, fast or people. |
| Context API | `POST /v1/context` | Page content from known URLs. Optional search post-step, unverified in live runs. |
| **Agent API** | `POST /v1/agent` (alias `/v1/responses`); `GET /v1/agent/{id}` (background) | Efforts: fast, low, medium, high, xhigh and ultra. `preset` was renamed to `effort` in October. |
| Sonar Chat Completions | `/chat/completions` | **Support ended 2026-09-27.** Sync and stream calls are being reformulated into Agent API calls; async Sonar no longer works. |
| Decisions | `POST /v1/decisions` | Not used. |

### Recommended parameters
**search** uses `query: [kw1, kw2(, kw3)]`, `search_type: "web"`, `max_results: 20`,
`max_tokens_per_page: 4096` and `country: "US"`. The result limit is shared across all queries, so
`keep_unique: 10` keeps the first 10 distinct results with text.
- Pass short, related keyword queries as a list of up to five in one request.
  [Search Best Practices](https://docs.perplexity.ai/docs/search/best-practices.md)
- `max_tokens_per_page: 4096` caps relevance excerpts. Global `max_tokens` and `search_context_size`
  differ across the public SDK and REST reference and are omitted here.
  [Search reference](https://docs.perplexity.ai/api-reference/search-post.md)

**Context post-step (unverified live).** For a pre-registered profile variant, use this `post_steps`
entry and add the post-step to the profile's `unverified_fields`. The response's `results[].markdown`
feeds `page_text`, and a failed `results[].status` is recorded on its item. The vendor schema specifies
`urls` and accepts `"markdown"` in `formats`. [Context API](https://docs.perplexity.ai/api-reference/context-post.md)

```json
{
  "op": "perplexity_context",
  "endpoint": "POST https://api.perplexity.ai/v1/context",
  "params": {"urls": "{{TOP_K_URLS}}", "formats": ["markdown"]},
  "top_k": 3
}
```

**research**: Agent with `effort: "high"`, `input: RESEARCH_BRIEF` and `background: true`, polled.
- Migration guide: `sonar-deep-research` maps to `high`.
  [Migrate from Sonar](https://docs.perplexity.ai/docs/agent-api/migrate-from-sonar/overview.md)
- `high` is a dynamic preset. December High includes Code Mode and can incur sandbox charges. Record
  the resolved preset and tools. The effect of explicit tool lists on preset composition is unverified.
  [Effort levels](https://docs.perplexity.ai/docs/agent-api/effort.md)
- The historical High pin remains unverified. The November request recorded the moving `high` name.
  The public effort documentation describes date-stamped presets, but the stored request provides no
  versioned identifier to match against that list.
  [Effort levels](https://docs.perplexity.ai/docs/agent-api/effort.md)
- `xhigh` now runs `openai/gpt-6.2-sol` (`xhigh@2026-11-18.0`; it ran `anthropic/claude-opus-5-5` before). `ultra` prioritizes coverage and has its own variant.
  [Changelog](https://docs.perplexity.ai/changelog), read 2026-12-06.

### Query writing
- Search uses the shared short keywords. Agent uses the shared research brief.
- Agent: `input` plus optional `instructions`. Old Sonar fields move as follows:
  - `search_domain_filter`, `search_recency_filter` and the date filters go into `tools[].filters` on `web_search`.
  - `search_context_size` becomes `max_tokens` and `max_tokens_per_page`.
  - `return_related_questions` has no equivalent and becomes a prompt pattern.
  - `search_mode: academic` has no equivalent and becomes domain filters.
  - Source: [How-to](https://docs.perplexity.ai/docs/agent-api/migrate-from-sonar/how-to.md)

### Freshness and content controls
- Search filters:
  - `search_recency_filter`: hour, day, week, month or year.
  - `search_after_date_filter` and `search_before_date_filter` (MM/DD/YYYY).
  - `last_updated_after_filter` and `last_updated_before_filter`.
  - `search_domain_filter` (at most 200; prefix `-` to exclude).
  - `search_language_filter`.
- Content: `max_results` is shared across the combined list. Some queries can contribute no results.
  Requests for more than 20 are reserved for People Search.

### Rate limits, pricing and pitfalls
- Search allows 50 query units per second, where each query in a multi-query request is one unit. The Agent API
  allows 1 QPS at tier 0 up to 33 QPS at tiers 4 and 5, and polling counts against it.
  [Rate limits](https://docs.perplexity.ai/docs/admin/rate-limits-usage-tiers.md)
- Search costs $5 per 1k requests (web) or $1 per 1k (fast), with no token charge.
- Agent tools: `web_search` costs $0.0025 standard or $0.001 fast. Presets default to fast since October.
  `fetch_url` costs $0.0005. Model tokens are billed on top.
  [Pricing](https://docs.perplexity.ai/docs/getting-started/pricing.md)
- Per question: **$0.005** for search and **about $0.3 to $1** for research (unverified).
- Pitfalls:
  - The `fast` preset bills at priority token rates (2x).
  - The `ultra` name errored in October and returned in November (`ultra@2026-11-05.0`).
  - Older OpenAI model IDs retired on 2026-10-24.

### What changed since 2026-09
- Sonar Chat Completions support ended (2026-09-27). Any Sonar or `sonar-pro`/`sonar-reasoning`/`sonar-deep-research`
  profile is obsolete; use Agent efforts.
- `preset` became `effort`; Fast Search defaults apply to presets; `max_steps` now goes up to 500.
- In the generic adapter, `max_chars` maps to `max_tokens_per_page`. Insight sends its profile body directly.
  The vendor's Search Evals harness uses background Responses. [Search Evals](https://github.com/perplexityai/search_evals)
- The agent lane sends `effort`. `preset` is a deprecated alias the vendor still accepts.

---

## 7. Native harness search

### 7a. Anthropic web search and web fetch (Messages API), and Claude Code WebSearch/WebFetch
**API tools:**
- `web_search_20250305` is basic. `web_search_20260209` adds **dynamic filtering**: Claude writes code that filters
  results before they reach context, on Claude 4.6 and later. `web_search_20260318` adds `response_inclusion`.
- Parameters: `max_uses`, `allowed_domains` or `blocked_domains` (not both), `user_location` (approximate city,
  region, country, timezone), and `allowed_callers`. From 20260209, `allowed_callers` defaults to
  `["code_execution_20260120"]`; set `["direct"]` for models without programmatic tool calling.
- Cost: $10 per 1k searches plus tokens. Failed searches are not billed. Citations are always on; `cited_text` is
  up to 150 chars.
- Continue on `pause_turn` by resending the assistant message. Results carry `encrypted_content`, which only
  Claude can read, so a non-Claude extractor cannot consume them.
- Source: [Web search tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool)
- `web_fetch_20250910`, `_20260209` (dynamic filtering), `_20260309` (`use_cache`) and `_20260318`
  (`response_inclusion`):
  - Parameters: `max_uses` (no default limit), `allowed_domains`/`blocked_domains`, `citations.enabled` (off by
    default), `max_content_tokens` and `url_sources`.
  - Fetch can only reach URLs already present in the context, and there is no JavaScript rendering. Fetch has no
    fee beyond tokens.
  - Source: [Web fetch tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-fetch-tool)
- Examples use the header `anthropic-version: 2026-10-21`.

**Claude Code tools:**
- WebSearch returns titles and URLs only, and "may issue up to eight backend searches per call".
  `allowed_domains`/`blocked_domains` are available; the backend is not configurable.
- The default session cap is 200 searches. In `-p` mode the cap applies per turn, and the refill default is zero.
  The profile sets `CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION=20`. The receipt labels the
  search budget advisory until the per-question limit is verified with the shipped CLI. [Environment variables](https://code.claude.com/docs/en/env-vars)
- WebFetch runs a prompt-driven small-model extraction over each page ("lossy by design"). It reads up to 100k
  chars per call and caches for 15 minutes. The tools reference describes the `web-fetch` subagent's
  Haiku alias and the background-task model used when that subagent is unavailable. The exact resolved
  model for the benchmark's fetch reader remains unverified.
  [Tools reference](https://code.claude.com/docs/en/tools-reference),
  [Model configuration](https://code.claude.com/docs/en/model-config)
- The `mode: standard|extended` field seen in this session's WebSearch tool schema is not described on the
  tools-reference page, so it is unverified and we don't rely on it.
- Source: [Tools reference](https://code.claude.com/docs/en/tools-reference)

**Profiles:**
- `claude-native.search` uses Sonnet and the extractor brief. `claude-native.research.cli` uses Opus
  and the research brief. Both restrict the CLI to WebSearch and WebFetch and record usage and tool counts.
  API-key mode keeps `--bare`, `--max-budget-usd` and the JSON cost receipt.
  [CLI reference](https://code.claude.com/docs/en/cli-reference)
- `claude-native.research` and its Sonnet variant stream Messages at high effort and resume `pause_turn` at
  most five times. The two `20260318` server tools set `max_uses: 20` and `response_inclusion: "excluded"`.
  These HTTP API arms are optional. Web fetch enables citations and caps text at 30,000 tokens. PDFs can
  exceed that token cap, and dynamic
  filtering means tool caps may vary across resumes. The cell records measured usage across all requests.

**Changes since 2026-09:**
- Tool versions 20260209 and 20260318 exist for both search and fetch.
- Dynamic filtering is now the default caller path.
- `use_cache` was added on fetch.
- Claude Code gained the session search cap, its env vars and refill.
- The $10 per 1k price is unchanged.

### 7b. Codex CLI web search
- `web_search` takes `disabled`, `cached`, `indexed` or `live`. The default is `cached` (an OpenAI-maintained
  index with no external access). Full-access sandboxes (`--yolo`) default to `live`. `indexed` permits external
  access only when the search index gates it.
- `tools.web_search` can be a boolean or `{context_size = "low|medium|high", allowed_domains = [...], location = {...}}`.
- `features.web_search`, `features.web_search_cached` and `features.web_search_request` are deprecated toggles.
- Hosted search ignores sandbox network rules.
- Sources: [Config reference](https://learn.chatgpt.com/docs/config-file/config-reference),
  [Web search](https://learn.chatgpt.com/docs/web-search). developers.openai.com/codex now redirects to
  learn.chatgpt.com.
- `codex-native.search` writes `web_search = "live"` at the top level of the isolated config and
  `context_size = "high"` under `[tools.web_search]`. Its spend proxy uses OpenAI's published API rate
  of $0.01 per search plus model tokens in API-key mode. `codex-native.research` uses the same model
  and search context. It sets `model_reasoning_effort = "high"` in the isolated config. Search uses
  `"medium"`. [Pricing](https://developers.openai.com/api/docs/pricing)
- Changes since 2026-09: the 4-value enum including `indexed`, the `tools.web_search` object form, and the
  deprecated `features.*` toggles.

#### Interpreting the Codex search and research comparison

In a 24-question subscription practice comparison, research used fewer hosted searches and page
actions, returned fewer output tokens, and earned fewer strict-credit insights. Its observed
search and fetch counts stayed well below the advisory caps. The profiles vary the brief,
reasoning effort, and prompt limits together, so the comparison leaves the cause of the effort
gap unresolved.

**Budgets and telemetry.** The runner appends `max_turns`, `max_searches`, and `max_fetches` to the
research prompt it sends on stdin to `codex --search exec --json --ephemeral`. All three are advisory.
The process driver enforces the 1,200-second wall-clock timeout. The cell receipt records values in
`budget` and their status in `budget_enforcement`. A recorded `turns: 1` is one `turn.completed`
event for the submitted prompt and can include many hosted actions. Older search receipts omitted
the turn count, so a reported zero from those receipts is missing telemetry. Both Codex arms now
count completion events. Search and fetch totals count completed hosted tool items, with `open_page`
and `find_in_page` classified as fetches. [Codex event definitions](https://github.com/openai/codex/blob/rust-v0.175.0/codex-rs/exec/src/exec_events.rs#L11-L25)

The following current prompts render the same fixture question with a December 11, 2026 request date
and a seven-day freshness window. Each column reads from top to bottom.

| Search (`EXTRACTOR_BRIEF`) | Research (`RESEARCH_BRIEF`) |
|---|---|
| Question: How does a synthetic service find records? | Research question: How does a synthetic service find records? |
| Search the web and read at most 10 pages. From what the pages actually state, list every specific, verifiable finding that answers the question (mechanisms, design details, numbers, names, dates, measured results, failure modes), each with the URL of the page that states it. Do not use prior knowledge. If something is not publicly disclosed, say so. | Search the web as needed and read primary sources such as engineering posts, documentation, talks, papers, filings, and code. Use credible independent reporting where it adds evidence. Run further searches to investigate material gaps or conflicting evidence. Look for specific facts that answer the question, including mechanisms, components, design decisions, measured results, and reported problems or failure modes. Report every distinct supported finding with enough context to verify it against its cited page. Identify who or what it concerns, what happened or how it works, when it applies, and any relevant numbers with their units. Cite the URL of the page that supports each finding. Say when a detail is not publicly disclosed. |
| Only use sources published on or after 2026-12-04. | Only use sources published on or after 2026-12-04. |
| | Use at most 24 turns, 15 web searches and 20 page fetches. Return the cited answer within 1200 seconds. |

**Brief.** The practice-run research brief asked for findings “as a short statement” and left
search and follow-up implicit. The December brief asks research arms to search as needed, read
primary sources, investigate material gaps or conflicts, and give each supported finding enough
context to verify it. Research arms use the shared brief with their own budget settings.
[Pre-data amendment](preregistration-2026-12.md#amendments-before-data-collection)

**Scoring.** Each distinct, positively valued cluster earns one insight when the arm's own cited
page supports a claim in it. More distinct, citable claims create more chances to earn credit.
Extra words and duplicate claims earn no credit on their own. The weighted score rewards a
decision-changing finding more than a corroborating one, while a synthesis assembled across
pages can lose credit if its cited page supports only part of the extracted claim. The report
explains strict credit and cluster values and leaves the breadth-versus-synthesis tradeoff implicit.
[Published methodology](../../reports/2026-11-11-software-factory-insight-bakeoff/METHODOLOGY.md)

### 7c. Grok CLI and other arms

- **Grok CLI** runs `grok-4.6` with the operator's login under `GROK_HOME`. The headless runner records
  the reported model, usage totals, search and fetch calls, and final answer citations. When the stream
  supplies complete per-message usage, the cell also saves `request_usage` with inclusive input, cached
  input, output, optional reasoning tokens, and prompt size. Web search and fetch are enabled. Subagents
  are disabled. [Grok CLI](https://www.npmjs.com/package/@xai-official/grok)

- **OpenAI Responses** (`openai-responses.research`) runs `gpt-6.3-astra` in background mode with required
  `web_search`, high search context and a 30-call tool budget. Raw output retains consulted sources and
  `url_citation` annotations. The older deep-research models are omitted from live profiles. [Web search](https://developers.openai.com/api/docs/guides/tools-web-search)
- **Gemini** has Deep Research and Max Interactions agents, a single-turn Carbon grounding variant, and a Flash
  answer harness with `google_search` and `url_context`. All four have pending terms. Google's terms restrict
  storage, analysis, programmatic access to cited links, and display beyond the submitting user. The Gemini
  platform's benchmarking and Search Suggestions clauses coexist with its grounding-specific terms.
  [Gemini API terms](https://aistudio.google.com/docs/terms#grounding-with-google-search) ·
  [Cloud terms §7 and §20(k)](https://cloud.google.com/terms/service-terms)
  - Gemini keeps the brief-level freshness suffix. The audit did not establish reliable date filtering.
    Vertex AI is now the Gemini platform, and Vertex AI Search is Agent Search. Interactions returns
    URL annotations. `generateContent` returns grounding metadata.
  - Grounding links can be temporary redirects. Keep the returned citation and available domain metadata.
    Permission must expressly cover automated verification. [Grounded results](https://docs.cloud.google.com/generative-ai-app-builder/docs/grounded-gen)
  - Google-Extended opt-outs limit grounding coverage even when a publisher appears in Google Search.
    [Google-Extended](https://developers.google.com/search/docs/crawling-indexing/overview-google-crawlers#google-extended)
  - `list (queries counted)` receipts price token usage and Google Search at $0.014 per call using
    a valid `google_search` count from `usage.grounding_tool_count` when available. Otherwise,
    distinct visible nonempty queries serve as the billing proxy. An invalid counter with no
    visible queries leaves the receipt estimated. Deep Research agent receipts keep the estimate
    and record their search counts separately. List prices exclude the free allowance. URL Context
    charges for fetched content as input tokens.
    [Pricing](https://aistudio.google.com/docs/pricing)
  - Custom Search is closing, Web Search Service is limited to partners and end-user traffic, and scrapers
    lack a first-party Google API contract. [Custom Search](https://developers.google.com/custom-search/v1/overview) ·
    [Web Search Service](https://developers.google.com/web-search-service)
- **xAI Grok** (`xai-grok.research`, optional):
  - Responses uses `grok-4.7`, ten assistant turns, inline citations enabled by default, and a source
    inclusion field marked unverified. The HTTP profile uses `web_search` at $5 per 1k calls.
    `x_search` has separate date bounds and billing. [X Search](https://docs.grok.com/developers/tools/x-search)
    [Web search](https://docs.grok.com/developers/tools/web-search) ·
    [Citations](https://docs.grok.com/developers/tools/citations) · [Pricing](https://docs.grok.com/developers/pricing)

---

## 8. Cross-provider table

| Arm | Search endpoint and key settings | Fetch post-step | Research endpoint and tier | Query transform | Search $/q | Research $/q | Async |
|---|---|---|---|---|---|---|---|
| Exa | Auto, dynamic highlights and text, n=10 | inline text | Agent Medium | verbatim / brief | 0.017 estimate | 0.10 | poll 10 s, `/stop` |
| Parallel | `/v1/search` advanced, client_model, n=10 | `/v1/extract` full_content, top 3 | Task `ultra` + auto schema | objective + 2-3 kw / brief | 0.008 | 0.30 | poll 15 s, up to 45 min |
| Tavily | Advanced, dates, 3 chunks, n=10 | focused Basic Extract, up to 10 | Research Mini | verbatim / brief | 0.020–0.032 | 0.30 estimate | poll 10 s |
| Brave | `/llm/context`, 10 URLs, 16,384 tokens | none (no fetch API) | Answers `enable_research` | verbatim / brief | 0.005 | ~0.1-1+ | SSE, 330 s |
| Firecrawl | `/v2/search`, n=10, scrape markdown on all | inline scrape | Agent spark-2 `high`, 1,000 credits | verbatim / brief | ~0.012-0.06 | <=1-5 | poll 30 s |
| Perplexity | Web, shared keywords, 20 candidates | Context variant | Agent High | multi-query / brief | 0.005 | 0.60 estimate | poll 10 s |
| Claude Code | Sonnet CLI | WebFetch | Opus CLI | harness / brief | subscription | subscription | headless |
| Codex | CLI, live search, high context | hosted web tool | CLI, high reasoning | harness / brief | subscription | subscription | headless |
| Grok | `grok-4.6` CLI | web fetch | `grok-4.6` CLI | harness / brief | subscription | subscription | headless |
| OpenAI (optional) | n/a | n/a | Responses + web_search | brief | n/a | ~6.0 | poll 10 s |
| Gemini (pending terms) | Flash harness with google_search + url_context | in-loop | Deep Research / Max / Carbon grounding | harness / brief | ~0.12 (tokens + $0.014 per counted query) | ~2.0 / ~5.0 / ~0.4 | agents poll 15 s |
| xAI (optional) | n/a | n/a | Responses + web_search | brief | n/a | ~0.5 | none |

The November controls had different settings and costs. Tavily averaged $0.026 for Advanced Search
with top-three Advanced Extract and $1.49 for Pro Research with long output. Perplexity's background
High Agent averaged $0.246. Brave research spent $10.64 across nine calls, a mean of $1.18 (HAR-07).
Firecrawl search used 315 credits, or $0.26145 at the assumed Standard subscription rate of $0.00083
per credit ($0.011 per cell). The repriced Firecrawl research mean of $0.40 uses that rate and values
five zero-credit runs at the paid-cell median of 501.5 credits (HAR-07, FC-04, FC-08).

Parallel Search is $0.005 per advanced request with up to 10 results, plus $0.001 per Extract URL or
additional search result (PAR-13). Gemini's count is a list-price proxy that can be reconciled with
Cloud Billing SKU totals (GOOG-05). Metered native API-key paths include token and tool usage. The
November table estimated about $0.80 for Claude Code search, $0.50 for Codex search, and $2.00 for
Opus or $1.00 for Sonnet Messages research with web tools and up to five stream resumes.
[Price table](../../config/price-table.yaml)

### Content delivered to the extractor

The extractor reads ranked URLs, titles and result text. For dated results with text and room in the
budget, a `Published: YYYY-MM-DD` line goes in that text. Exa supplies inline text, Parallel fetches
three pages, and Tavily can fetch up to ten. Firecrawl's highlights and inline Markdown
share the result budget. Brave supplies context snippets grouped by URL. Perplexity supplies search
snippets and can fetch Markdown in a pre-registered Context variant.

All search arms use the `bench.item_chars` and `bench.page_chars` caps from `_shared.json`, defaulting
to 6,000 per result and 20,000 per fetched page. Caps apply after link and image labels are unwrapped
and navigation, repeated passages and whitespace are reduced. When clipping is needed, vendor excerpts
come first, followed by passages ranked by overlap with the question and objective. Ties keep vendor
order. Cells record delivered and kept character counts, clipping mode, merged duplicate count, date
coverage and per-URL fetch errors.

## 9. Fairness rules

1. **Same top-k and budgets.** Send at most ten canonical results to the search grader. Disclose any
   larger candidate pool, in-search page text, or fetch depth up to ten. Apply common text budgets.
   Merge duplicates before top-k and fetches. Opt-in query variants interleave ranks within each
   round and record paid calls and costs. Audit native and research transcripts for the brief's
   ten-page reading budget.
2. **Same day.** Run each matched comparison on one UTC day. Use the same freshness window on each
   side and record which vendors enforce it. Separate publication dates from modification dates.
   Add hard filters only for explicit date windows. Run filter-on and filter-off as separate
   exploratory conditions. The bench settles each cell before submitting another and rotates
   through arms in question order. Freshness uses the recorded run date or the pinned window for
   a frozen control.
3. **Frozen params.** Hash each profile, shared prompt and question set before provider calls. Pin
   excerpt, retrieval, query, output and effort variants in the pre-registration. Keep the archived
   request and query transform for each frozen control. Report resolved model and preset changes.
   Freeze parameters before reviewing results.
4. **Same extractor.** Use the same model, excerpt selection, per-result extraction and caps across
   search arms. Preserve answer annotations and measure text delivered and retained. Include Exa
   notices and omit vendor warnings from extraction. Claude Code WebFetch may use a separate model
   to read pages. Report direct native-citation scoring separately if tested.
5. **Documented tuning only.** Apply frozen shared facets, keyword queries, planner budgets and any
   exploratory filtering policy consistently. Pin vendor-specific additions before execution. Prohibit
   hand-picked domains, `site:` operators, Goggles and per-question tuning in the main comparison.
   - Use the verbatim question where supported. Parallel uses the shared objective and keywords.
     Perplexity appends shared keywords to the question.
   - `writer-v3` saves one output per question with a 1,000-character objective, two or three
     keyword queries, and two to four focused facets naming the key entity. The prompt asks for 3–6
     words per keyword query and the validator accepts 3–8. It keeps the first compliant phrases
     verbatim when at least two comply and records the rest as dropped. The runner may retry once
     after validation fails. Stored `writer-v1` and `writer-v2` inputs serve their pinned runs.
   - Pre-register fan-out over the shared ordered facets and follow-up with one bounded gap check and
     up to two searches. Follow-up results follow the first round. Frozen controls use their archived
     requests.
6. **Same research brief.** Send the common question and core brief. Declare any structured output or
   planning variants in advance. Use comparable fact-and-source fields and verify each cited page equally.
   Apply the same brief-level freshness suffix where vendors lack a reliable date filter.
7. **Recommended tiers and visible cost.** Pre-register cheaper and deeper tiers as variants. Report paid
   units, declared rates, subscription usage, and dollars per question and verified insight. Use vendor
   dollar receipts and priced usage before falling back to estimates. Record explicit cost bases for
   free-allowance and counted-query list prices.
8. **Caps and failures.** Submit paid streamed and asynchronous research once. Use bounded backoff for
   transient GET errors, up to three retries. Retryable codes are 408, 429, 500, 502, 503 and 504.
   Submission and fetch POSTs back off only after a rate-limit rejection (HTTP 429).
   Keep the estimate for ambiguous POSTs without receipts and retain interrupted async run handles
   when available. A resume skips an ambiguous submission or an accepted async task. Score partial
   output at vendor stops, and record attempts, empty results and refusals. Empty and refused cells
   count against coverage and are excluded from scored question samples. Pre-declare any same-request
   empty retry within the original cap. Score changed query text as a separate variant.
9. **Pace and concurrency.** Stay within each documented rate limit and apply the declared profile pace.
   Budget for serial cell runtimes and pacing delays across arms. Requests within a query variant round
   may overlap. Apply pacing consistently across arms.
10. **Blind grading and strict credit.** Pool, deduplicate and shuffle with a recorded seed. Credit a claim
    only when its own cited page supports it. Any exploratory pool verification uses the same cap for
    every uncitable arm. Publish any direct native-citation metric separately.
11. **Terms gate.** Run an arm only if terms allow the storage, automated grading including source
    verification, and publication the study requires, or if the vendor has given written permission.
    Otherwise show `not run: vendor terms` and cite the reason.

## Exploratory profiles

Select these profiles explicitly with `--arms` in a separate exploratory run.

- `parallel.search.focused` requests focused Extract for up to ten canonical results, matching the
  page count of Tavily's focused fetch and Exa's inline text. The common text caps still apply.
- `parallel.research.structured`, `exa.research.structured`, and `tavily.research.structured` use
  the shared research brief with structured findings. The usual cited-page verification applies.
- `exa.research.auto` caps metered Auto at $1 per question and calls `/stop` at the
  30-minute timeout to retrieve partial results. `tavily.research.auto` requests Auto
  with the standard output length. `tavily.research.filtered` tries Tavily's hard research source
  filter at the Pro tier. Treat it as a vendor-specific comparison against Pro.
- `exa.search.filtered`, `parallel.search.filtered`, `tavily.search.filtered`, `brave.search.filtered`,
  `firecrawl.search.filtered`, and `perplexity.search.filtered` share the same fixed exclusion list.
  Use all six for a cross-vendor filtering comparison. The benchmark filters returned domains and
  subdomains before the rank cap and follow-up fetches. Vendor requests and candidate budgets match the
  unfiltered profiles, so an excluded inline result may still be billed.
- `brave.search.large-context` requests 32,768 tokens overall and 8,192 per URL. The shared extractor
  cap and ten-URL budget still apply.
