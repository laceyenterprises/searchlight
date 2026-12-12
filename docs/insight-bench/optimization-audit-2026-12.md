# Searchlight optimization audit, December 2026

## Summary

Most of the November study's reported citation loss and much of its search ranking trace back to our citation parser (HAR-01). The **extractor**, the model that turns evidence into claims, saw a string example for a source number. The code kept only integers. Of 2,164 uncited claims, 2,158 came from 97 entirely uncited cells. Nine were Brave Research cells whose final answers carried no citations, accounting for 193 claims (HAR-09). The other 88 cells contained 1,965 claims and are candidates for citation recovery. A **cell** is one question answered by one **arm**, a specific vendor product and configuration. The exact rejected formats are inferred because the raw extractor replies were not saved.

Our old renderer also hid the research answer entirely for Perplexity (9 of 9 cells) and usually for Parallel (6 of 9). The extractor mostly read search or evidence excerpts in those cells. The November research-versus-search comparison needs a regrade.

- **Search.** Give Exa and Parallel more excerpt text. Test Exa's in-search page text, Tavily's query-focused fetch, Firecrawl's built-in highlights, and Perplexity's Context API. Preserve Brave's dates and test shared short queries across vendors.
- **Answers.** Read each vendor's final answer with its own citations. Try Brave's cited single-search Answers and cheaper research tiers from Exa, Parallel and Tavily. Run Anthropic, OpenAI and xAI per question with explicit budgets. List all four Gemini arms behind the terms gate.
- **Next study.** Regrade the stored November run with extraction v2. On one new day, compare the frozen November requests with pre-registered December variants using the same v2 grading.

Among cells that kept citations, Brave moves from fifth to first and Perplexity from sixth to third. This is directional. Each arm kept a different set of questions, and the matched subset has just five questions. [November report](../../reports/2026-11-11-software-factory-insight-bakeoff/REPORT.md) · [Subset scores](#what-happens-to-the-search-ranking)

## How the audit is done

One reviewer per vendor reads current documentation, changelogs and vendor-authored skills. A vendor-neutral literature review checks how context length, query decomposition and evidence attribution affect retrieval and grading. The harness review traces requests, responses, extraction, verification and billing against the full stored 2026-11-11 run. We check the cited code against current main and distinguish changes already present there from changes the November run needs. We use stored responses and documentation for the measurements. No paid calls are needed for the audit. [Frozen profiles](../../config/insight/profiles@2026-11/) · [November methodology](../../reports/2026-11-11-software-factory-insight-bakeoff/methodology.md) · [Sources](#sources)

## Harness findings, in order of distortion

**Uncited** means the extracted claim has no usable URL. **Unsupported** means a readable cited page fails to support the claim. **Unverifiable** means we cannot assess the cited page. The November `unsupported_rate` divides uncited plus unsupported claims by all claims other than unverifiable ones. Between 79% and 95% of the numerator on the six search arms is uncited. **Strict credit** means we credit a claim only when its own cited page supports it. **Weighted findings** count each verified insight at its judge-assigned value of 1 to 3.

The order below starts with defects that change what the grader reads and can credit. It then covers coverage, spend and the quality of the public evidence. The ticket column assigns the implementing work. The findings describe the benchmark as run unless a row explicitly discusses main.

| Finding | Problem and evidence | Change | Ticket |
| --- | --- | --- | --- |
| HAR-01, GEN-01 | A string template for `source` met an integer-only check. Of 220 non-empty cells, 97 were entirely uncited. That total includes 9 Brave Research cells with 193 claims and no answer citations (HAR-09). The other 88 cells accounted for 1,965 claims and are candidates for parser recovery. Only 4 cells were partly uncited and none of 143 non-empty search cells was. Brave and Perplexity Search lost 13 and 14 of 24 cells respectively. A token overlap check finds a candidate containing at least 80% of the words that carry meaning for 80–90% of uncited search claims, depending on the arm. That check estimates attribution, and verification still decides credit. [Extractor](../../lib/python/sew/insight/grade.py) | Show an integer, accept common number spellings and known URLs, and retry once on a mostly unresolvable reply. Preserve raw replies locally for diagnosis. Regrade the full stored cells. | SLOPT-01 |
| HAR-02 | The November extractor read the first 40,000 characters of stored JSON with sorted keys. It missed every Perplexity final answer and six Parallel reports. In those Parallel cells, 21–25 extracted claims per cell matched the evidence excerpts. Tavily's answer survived while its source array was cut in 6 of 9 cells. [Renderer and legacy fallback](../../lib/python/sew/insight/answers.py) · [Cell writer](../../lib/python/sew/insight/run.py) | Main now renders each vendor's final answer before applying the 60,000-character section-aware budget. Use that path for the regrade and record how much the model sees. | SLOPT-02 |
| HAR-03 | The old renderer numbered the first 80 distinct URLs it found anywhere in the response. It missed 71 of 610 Tavily answer URLs and 88 of 203 Perplexity answer URLs. Tavily had 74 icon URLs in 614 source slots. On Tavily Q14, 78 of 80 index positions disagreed with the answer's markers. [Renderer](../../lib/python/sew/insight/answers.py) · [Grader transport](../../lib/python/sew/judge_transport.py) | Use the vendor's citation map, with stable source numbers and no icons or search result pages. Trim the answer separately and put the evidence before the extraction instructions. | SLOPT-02, SLOPT-01 |
| HAR-04 | We judged PDF bytes and block pages as evidence. Of 762 captures marked readable, 15 were raw PDFs and 18 contained under 1,500 characters. Those 33 drew 95 of 218 unsupported verdicts on captures, including 46 of Exa Search's 53. Another 132 captures failed and 3 were empty. [Capture](../../lib/python/sew/gap/calibrate.py) · [Verifier](../../lib/python/sew/insight/grade.py) | Extract PDF text, detect empty or blocked pages, and record capture failures as unverifiable. The cited page must still state the claim. | SLOPT-06 |
| HAR-09 | All nine Brave Research answers had zero citation links or markers. The answer text was visible. Its 193 claims therefore earned zero strict credit. The stream did carry lists of 21–363 candidate URLs, with no links from the claims to those URLs. [Brave Answers][brave-answers] · [Renderer](../../lib/python/sew/insight/answers.py) | Label these answers uncitable and compare with cited single-search Answers. A separate exploratory metric could check at most 20 vendor-returned URLs per question and show any support found in that pool. | SLOPT-02, SLOPT-06 |
| HAR-06, GEN-05 | The shared 25-claim cap was reached in 131 of 143 non-empty search cells and 40 of 53 non-empty research cells. It hides gains from extra evidence. [Extractor](../../lib/python/sew/insight/grade.py) | Try up to 8 claims per search result and 60 per cell, with the source fixed by the harness. Give answer cells a 60-claim cap. Record how often the limits bind and keep the old per-cell mode as a comparison. | SLOPT-01 |
| HAR-05, GEN-08 | The runner kept the first 6,000 characters per result and 20,000 per fetched page. It clipped 201 of 230 Firecrawl items and 99 of 240 Brave items. About 29% of the kept Firecrawl text was link or image markup. The page cap cut 43 of 72 Tavily and 17 of 72 Parallel fetches. [Item handling](../../lib/python/sew/insight/run.py) | Record delivered and kept sizes. Remove markup and use one vendor-blind rule that prefers vendor excerpts and then relevant paragraphs. Test a larger common cap as its own variant. | SLOPT-03 |
| GEN-04 | Exa, Parallel and Tavily fetched only the first three pages. Those pages supplied 77%, 74% and 70% of their cited claims. Exa's unfetched highlights had a 253-character median. [Post-steps](../../lib/python/sew/insight/run.py) | Compare a fixed fetch depth of 10 wherever the vendor has a fetch endpoint. Keep the shared page budget and score per result. The audit estimates about $0.017, $0.015 and $0.04 per question for the three respective arms. | SLOPT-03, SLOPT-09 |
| GEN-02 | The November prompt allowed `null` even when the evidence was a numbered search result. Extracts saved claim text and a URL but no quote. At least 1,398 search claims were uncited. [Extractor](../../lib/python/sew/insight/grade.py) | Ask for one fact from one result and a short verbatim quote. Check mechanically whether the excerpt contains that quote. Use this as a diagnostic and verify on the cited page. | SLOPT-01 |
| HAR-11 | HTTP success hid empty answers. Firecrawl Search Q15 returned no results and Brave Research Q01 returned a 657-character refusal. These zeros cover one of 24 and one of nine questions respectively. [Cell execution](../../lib/python/sew/insight/run.py) | Label empty or refused results. Allow a bounded, recorded, same-request retry where the budget and submission rules allow. Keep billed research submissions single-attempt. | SLOPT-03, SLOPT-07 |
| HAR-12 | Claim deduplication used token Jaccard, the share of common words among the combined set, and kept at most 400 pairs per question. Q01, Q06 and Q08 produced 797, 1,135 and 811 candidates. Q22 had 302 claims and only 24 candidate pairs, leaving 293 clusters. [Clustering](../../lib/python/sew/insight/grade.py) | Admit paraphrases that share uncommon words or numbers. Drop the fixed pair cap within the grading call budget and disclose any pairs left unjudged. | SLOPT-06 |
| HAR-07 | Firecrawl Search's 315 credits were recorded as $1.575 using $0.005 per credit. The plan rate gives about $0.26 and the top-up rate $0.79. Five of nine Firecrawl research responses reported zero credits. Brave Research spent $10.64 against a $5 cap while reserving only $0.50 per cell. [Ledger and costing](../../lib/python/sew/insight/run.py) · [Price table](../../config/price-table.yaml) | Record units, the rate and its basis. Show the list-price equivalent of zero-billed work alongside actual charges. Reprice the stored study, reserve against realistic per-cell costs and record overshoot. | SLOPT-07 |
| GEN-03 | The report combined two different failure types into one rate. Vendor-only search costs ran from $0.005 to $0.066 per question and grading was unmetered. Post-cap median text seen ranged from 18.9k to 73.5k characters per cell. [Report logic](../../lib/python/sew/insight/report.py) | Separate uncited, unsupported and unverifiable claims. Report grading cost beside vendor spend, quote matching, text seen, claims by rank, verified coverage per facet and each arm's share of the verified pool. | SLOPT-06 |
| HAR-10, GEN-09 | No item date reached extraction. Brave supplied dates for 218 of 240 results but recorded zero. Tavily also recorded zero dates. Only Q24 asked for a bounded date window. Filters and prompt suffixes impose different constraints. Parallel Task accepted a date floor with enforcement undocumented. [Adapter](../../lib/python/sew/providers.py) · [Overlay handling](../../lib/python/sew/insight/catalog.py) | Normalize and pass dates, request Tavily's date field, record whether the window is enforced or requested in prose, and audit dated claims. Preserve tool presets when adding filters if the vendor supports that merge. | SLOPT-03, SLOPT-01 |
| GEN-11 | The shared query writer violated its own 3–6 word limit on 55 of 72 queries. One objective was 1,036 characters against a 1,000-character prompt limit. The runner checked for non-empty values and clipped lengths. [Shared prompt](../../config/insight/profiles@2026-11/_shared.json) · [Query writer](../../lib/python/sew/insight/run.py) | Validate counts and lengths, retry once with the violations, and write a short query per named facet with the key entity included. Record the writer version and store the output. | SLOPT-04 |
| GEN-10 | Exact URL matching left 10 canonical URL duplicates and 24 same-title matches among Parallel's 240 results. Same titles are a signal for review and can also identify different pages. [Item handling](../../lib/python/sew/insight/run.py) | Canonicalize proven tracking and URL variants before keeping the top 10 and before fetching. Keep the first rank and retain useful text from repeats. | SLOPT-03 |
| HAR-08 | Brave's streamed paid POST could get three retries, since the one-attempt guard covered polled jobs. Its observed latency was 22–275 seconds. Actual retries in November are unknown. [Request handling](../../lib/python/sew/insight/run.py) | Submit paid streamed and asynchronous research once. Record ambiguous submissions and retry attempts. Allow time for synthesis beyond Brave's configured research duration. | SLOPT-07 |
| HAR-13 | No harness timeout fired in 54 research cells. Exa reported `iteration_limit_reached` in 8 of 9 cells, with `schema_satisfied` in the ninth. [Cell execution](../../lib/python/sew/insight/run.py) | Record vendor stop reasons and warnings. Disclose budget- or iteration-limited cells. | SLOPT-07 |
| HAR-14 | Public cells keep 300-character item previews and a size in place of the raw response. The published extracts cannot replay the old prompt or show what source value the parser rejected. [Publisher](../../lib/python/sew/insight/publish.py) | Publish text hashes, clipping and citation counts, source indices, quotes and verdicts where permitted. Keep the full input and raw model replies local. | SLOPT-06, SLOPT-01 |
| GEN-06 | Most arms got one blended query for questions of 154–328 characters covering several facets. The stored results do not measure the gain from splitting them. [Shared prompt](../../config/insight/profiles@2026-11/_shared.json) | Test shared **facet fan-out**, issuing focused queries for parts of a question. Freeze them once for every participating arm. Interleave by rank across queries, remove duplicates and keep 10. Include the original in an explicit fan-out comparison. | SLOPT-04, SLOPT-09 |
| GEN-07 | Search arms stopped after one round. Research cost $0.25–$1.49 per question across paid nonzero arms in the November report's cost model. An external ablation reports two rounds capture 95% of the gain from five on its task. [Run loop](../../lib/python/sew/insight/run.py) · [Retrieval ablation][lit-loop] | Test one follow-up round for missing facets, with the same planner, at most two follow-up queries and the same final 10-result cap. Count the extra requests and the planner call. | SLOPT-04, SLOPT-09 |

The November answer paths failed in different ways. The numbers below count what the extractor could read in its 40,000-character window, before the parser handled any extracted claims.

| Research arm | Answer shown | Citation evidence in the old input |
| --- | --- | --- |
| Exa | Full answer in 9 of 9 cells | All 208 answer URLs were in the numbered list. Four cells still lost every citation during extraction. |
| Parallel | Full answer in 3 of 9 cells, absent in 6 of 9 | The number list missed sources from the report. Q14 had 9 of its 27 answer URLs in the list. |
| Tavily | Full answer in 9 of 9 cells | 539 of 610 answer URLs reached the numbered list and index numbers shifted. |
| Firecrawl | Full answer in 9 of 9 cells | All answer URLs reached the list. Q14 and Q17 had row evidence but all extracted claims were uncited. |
| Brave | Full answer in 9 of 9 cells | No answer-level markers or links. Candidate URLs appeared in the stream's search trace. |
| Perplexity | Answer absent in all 9 cells | 115 of 203 answer URLs were in the list. In Q01, all 37 answer markers resolve against vendor results when mapped correctly. |

### What happens to the search ranking

| Published, all questions | Each arm's cells that kept citations | Five questions where all six kept citations |
| --- | --- | --- |
| Exa 26.25 | Brave 41.6 | Brave 43.8 |
| Parallel 22.92 | Exa 39.4 | Parallel 38.2 |
| Firecrawl 20.46 | Perplexity 38.4 | Perplexity 37.8 |
| Tavily 19.83 | Parallel 32.4 | Exa 35.0 |
| Brave 19.08 | Tavily 31.7 | Tavily 32.0 |
| Perplexity 16.00 | Firecrawl 27.3 | Firecrawl 30.2 |

Figures are weighted findings per question. Each arm's cited-only mean uses a different sample of 10–18 cells. The matched questions are Q02, Q17, Q18, Q19 and Q21. Both comparisons describe selected subsets of the original run. Their small size and question mix make the shift directional. The full regrade tests whether it holds.

## Exa

November requests and adapter behavior are visible in the [frozen profiles](../../config/insight/profiles@2026-11/) and [provider adapter](../../lib/python/sew/providers.py).

| Finding ID | What we did | What the vendor documents | Change | Fairness | Ticket |
| --- | --- | --- | --- | --- | --- |
| EXA-01 | Lost all URLs in 8 of 24 search cells and 4 of 9 research cells. | Search results have URLs and Agent supplies grounding. [Agent practices][exa-agent-practices] | Apply the shared parser repair and regrade. | Compatible | SLOPT-01 |
| EXA-02 | Used Dynamic Highlights at the default size. Seven results per question had no page fetch and their highlights had a 253-character median. | Dynamic Highlights shares a budget across results. The help page describes larger verbosity presets. Exact sizes can change. [Budget guide][exa-budget] · [Highlights][exa-highlights] | Test medium and high with the preview header. Confirm `verbosity` against the schema and keep `maxCharacters` out of those requests. | Rule change (3, 5) | SLOPT-09 |
| EXA-03 | Paid for three `/contents` pages after Search. | The contents guide includes up to ten results in Search. Another page still describes billing for stacked views. [Contents][exa-contents] · [Search practices][exa-search] | Test `contents.text` on all ten in `/search` at the same per-result budget. Check `costDollars.total`. The audit estimates $0.007 for Auto versus the observed $0.010. | Rule change (1) | SLOPT-03, SLOPT-07, SLOPT-09 |
| EXA-04 | Sent the question verbatim and left `objective` unset. | `query` describes what to retrieve and `objective` describes what evidence is useful. [Search practices][exa-search] | Add a shared, frozen objective in a pre-registered variant. | Rule change (5) | SLOPT-04, SLOPT-09 |
| EXA-05 | Used Auto or Lite profiles, without a Deep profile. | Deep iterates for multi-part searches and accepts a system prompt and distinct additional queries. [Deep Search][exa-deep] | Test Deep with a uniform primary-source instruction and the same ten ranked pages. Dynamic Highlights support on Deep is unverified. | Rule change (3, 5) | SLOPT-09 |
| EXA-06 | Agent produced prose and native grounding. The extractor read prose but made its own source list. | Agent supports prose grounding and typed output, meaning a response with a specified structure. [Agent practices][exa-agent-practices] · [Agent guide][exa-agent] | Render native citations. Compare prose with fixed rows of one fact and one URL, still checked against the page. | Compatible rendering. Rule change for rows (6) | SLOPT-02, SLOPT-09 |
| EXA-07 | Measured High at $0.50 per question. Xhigh was available as a variant. | Start at Medium for narrower research. Auto accepts a cost cap. [Agent guide][exa-agent] · [Pricing][exa-pricing] | Test Medium at $0.10 and Auto with a $1 cap. Report stop reasons. | Compatible | SLOPT-07, SLOPT-09 |
| EXA-08 | Passed every question verbatim. | A primary-page preface is useful when a question has an official answer page. [Search practices][exa-search] | Consider a uniform preface as a low-confidence variant. The study mixes these questions with synthesis questions. | Rule change (5) | SLOPT-09 |
| EXA-09 | Lite used standard highlights. | Lite supports text and highlight views and serves cached content. A published comparison runs Lite with Dynamic Highlights. [Search reference][exa-api] · [Budget guide][exa-budget] · [Comparison][search-index] | Test Lite with Dynamic Highlights and record cells with fewer than ten results. Test the in-search content price separately. | Rule change (1, 5) | SLOPT-09 |
| EXA-10 | Applied `startPublishedDate` only to Q24. 90 of 240 search items had no date. | A hard date filter drops undated results. Category filtering is legacy. [Search practices][exa-search] | Keep hard dates for bounded windows and leave broad filtering out. | Compatible | SLOPT-09 |

An Exa engineer would start with more text in the highlights and try getting page text in the search call we already pay for. They would put the evidence needs in `objective` and try Deep for questions that need several searches. They would measure the cheaper research tiers after we preserve grounding and verify the cited papers.

## Parallel

The baseline used [Advanced Search and Task `ultra`](../../config/insight/profiles@2026-11/). The bench sends the profile body directly and uses the shared [provider adapter](../../lib/python/sew/providers.py) to normalize results.

| Finding ID | What we did | What the vendor documents | Change | Fairness | Ticket |
| --- | --- | --- | --- | --- | --- |
| PAR-01 | Left the total excerpt size unset. The median excerpt was 949 characters. The separate provider adapter can still send the older per-result field. | Use top-level `max_chars_total`. The old `excerpt_settings.max_chars_per_result` is ignored. Price does not depend on excerpt length. [Search practices][par-search] · [CLI][par-cli] · [Pricing][par-pricing] | Test 50,000 characters across the results within the common per-result cap. Replace the stale field on the adapter path. | Compatible | SLOPT-03, SLOPT-09 |
| PAR-02 | Made one request with a 773-character mean objective. 55 of 72 keyword queries exceeded the intended length. | Use a focused objective, short related queries and follow-ups where needed. [Search evaluation][par-eval] · [Search practices][par-search] | Validate keywords. Test shared decomposed requests and a bounded second round. | Compatible validation. Rule change for extra calls (1, 5) | SLOPT-04, SLOPT-09 |
| PAR-03 | Pinned Advanced at a 2.7-second median. | Fast is $1 per 1,000 searches. Basic offers extended snippets, and Advanced is for multi-hop work. [Modes][par-modes] | Compare Fast and Basic with the same excerpt budget as Advanced. | Compatible | SLOPT-09 |
| PAR-04 | Lost all URLs in 7 of 24 search and 2 of 9 research cells. | The evaluation guide advises inspecting what reaches the reader and reporting failures. [Search evaluation][par-eval] | Apply the shared parser repair and regrade. | Compatible | SLOPT-01 |
| PAR-05 | The 40k window often exposed only `basis`, the evidence attached to each field. | `basis` maps fields, including list items, to sources, excerpts and confidence. [Deep Research][par-task] · [Research basis][par-basis] | Render each field with its own citations. If tested, score direct field-level credit beside common extraction. | Compatible rendering. Rule change for direct scoring (4, 10) | SLOPT-02, SLOPT-09 |
| PAR-06 | Ran Ultra at $0.30. The Pro variant did not run. | Pro targets exploratory research, Ultra deeper multi-source work. [Processor guide][par-processor] · [Pricing][par-pricing] | Compare Pro at $0.10 on the same research questions. | Compatible | SLOPT-09 |
| PAR-07 | Requested an auto-generated report structure. | Described JSON fields direct evidence gathering. The text format returns Markdown with inline citations. [Task practices][par-task-practices] · [Task specification][par-spec] | Compare fixed findings and disclosure fields with Auto. Preserve per-item evidence. | Rule change (5, 6) | SLOPT-02, SLOPT-09 |
| PAR-08 | Added an `after_date` floor to Task for Q24. HTTP 200 proves acceptance only. | The source policy guide supports a hard date floor on Search. Task's schema lists the field with enforcement undocumented. Search supports an explicit fetch age. [Source policy][par-policy] · [Advanced settings][par-advanced] | Keep the Task date in prose. Test bounded Search fetch age, measure latency and store Extract's acquisition time. | Compatible | SLOPT-03, SLOPT-09 |
| PAR-09 | Used three full-page fetch slots, including a duplicate in one cell. The bench did not expose per-URL errors. | Extract returns goal-aligned excerpts and per-URL failures. [Extract practices][par-extract] | Deduplicate before fetching and keep errors. Compare five focused fetches with the frozen three full pages. | Compatible deduplication. Rule change for depth (1) | SLOPT-03, SLOPT-09 |
| PAR-10 | Configured Responses High without `instructions` or `tools`. It did not run. | Separate instructions and input, span-based citations and Medium or Auto effort are documented. [Responses quickstart][par-responses] · [Citations][par-citations] · [Compatibility][par-compat] | Put the brief in `instructions`, preserve source spans and test $0.05 Medium against $0.25 High. | Compatible | SLOPT-02, SLOPT-09 |
| PAR-11 | Gave the writer a broad objective and included the date only for explicit freshness overlays. | A self-contained objective can include source and timing needs. [Advanced settings][par-advanced] | Keep focused objectives and carry an explicit time horizon where the question names one. | Compatible shared writer | SLOPT-04 |
| PAR-12 | The November run used REST, without a Parallel connector arm. | Parallel's public connector defaults to Fast and supports authenticated mode and budget overrides and metering. [Connector quickstart][par-connector] | If compared, pin mode and excerpt size and report metered use and live fetch behavior. | Compatible | SLOPT-09 |
| PAR-13 | Stored runs used cost estimates for Parallel. | Search and Extract have published prices per billable unit. Responses billing depends on effort used. [Pricing][par-pricing] | Price returned usage counts and the billed effort. Tag the cost basis. | Compatible | SLOPT-07 |
| PAR-14 | Paced requests at 0.2 seconds and did not surface the response's `warnings`. | Limits are per operation and Search can warn when it clamps result or query counts. [Limits][par-limits] · [Advanced settings][par-advanced] | Record warnings and actual calls before increasing fan-out. | Compatible | SLOPT-07 |

A Parallel engineer would first set the total excerpt budget and break the long objective into focused requests. They would make us read the Task report with its field-level evidence and compare Pro and Responses Medium before paying for Ultra again.

## Tavily

See the [frozen Tavily requests](../../config/insight/profiles@2026-11/tavily.search.json), [research profile](../../config/insight/profiles@2026-11/tavily.research.json) and [adapter](../../lib/python/sew/providers.py).

| Finding ID | What we did | What the vendor documents | Change | Fairness | Ticket |
| --- | --- | --- | --- | --- | --- |
| TAV-01 | Requested numbered prose. Six of nine cells lost all URLs even though the stored responses contained sources. | Research returns `content` and `sources` and can return typed rows. [Research polling][tav-poll] · [Research practices][tav-research-practices] | Map `[n]` to the matching source. Compare with one fact and one URL per structured row using the same brief. | Compatible rendering. Rule change for structured output (5, 6) | SLOPT-02, SLOPT-09 |
| TAV-02 | Used Pro with long answers, averaging 186 credits or $1.49 per question. | Mini is for narrow questions and Auto selects the tier. Length is a target. [Research reference][tav-research] · [Credits][tav-credits] | Test Mini and Auto at standard length. Consider a shared blocklist only as its own variant. | Compatible tiers. Rule change for a blocklist (5) | SLOPT-09 |
| TAV-03 | Sent a `session_id` field in the Search request body. HTTP 200 does not show it was used. | Related requests can send the documented `X-Session-Id` header. [Changelog][tav-changelog] | Send the documented header on related Search, Extract and Research requests. | Compatible | SLOPT-03, SLOPT-09 |
| TAV-04 | Fetched three full pages without a focus query. 43 of 72 pages hit the 20k cap. The adapter gives `content` precedence over `raw_content`. | Search can include raw Markdown. Extract accepts a query and per-source chunks. [Search practices][tav-search-practices] · [Extract][tav-extract] | Compare in-search Markdown at about $0.016 per question with query-focused basic Extract across ten URLs at about $0.032. Keep excerpts and page text distinct. | Rule change (1, 5) | SLOPT-03, SLOPT-09 |
| TAV-05 | Sent a compound question as one request. | Break multi-topic queries into focused requests. [Search practices][tav-search-practices] | Use the shared frozen facets and common rank merge. | Rule change (1, 5) | SLOPT-04, SLOPT-09 |
| TAV-06 | Applied `start_date` on Q24 and saw no published dates in any stored Search item. | `include_published_date` adds dates. A publication-date filter can exclude undated pages. [Search reference][tav-search] | Request and pass dates. Test strict filtering only on bounded windows and report recall and date coverage. | Compatible | SLOPT-03, SLOPT-09 |
| TAV-07 | Used Advanced with three chunks, no generated answer and explicit usage and cost controls. | Three chunks is the Search maximum. The answer field is optional and automatic parameters can change depth. [Search reference][tav-search] · [Credits][tav-credits] | Keep these settings in the baseline. | Compatible | SLOPT-09 |

A Tavily engineer would run separate focused searches and try query-based Extract before paying to read more whole pages. They would keep the numbered source list intact, then test whether Mini or Auto can sustain coverage at a lower price.

## Firecrawl

See the [frozen Search request](../../config/insight/profiles@2026-11/firecrawl.search.json), [research profile](../../config/insight/profiles@2026-11/firecrawl.research.json) and [adapter](../../lib/python/sew/providers.py).

| Finding ID | What we did | What the vendor documents | Change | Fairness | Ticket |
| --- | --- | --- | --- | --- | --- |
| FC-01 | Used page Markdown first and clipped 87% of search items. | Query-relevant Search Highlights replace the result description by default. Markdown is separate. [Search Highlights][fc-hl] | Test highlights alone at two credits per question and highlights followed by Markdown within the shared budget. | Rule change (1, 4, 5) | SLOPT-03, SLOPT-09 |
| FC-02 | Some result slots held login or video shells. The audit estimates about 8% had no usable text. | Some sites have provider-specific scrape rates. Search supports domain exclusions. [Search][fc-search] | Test a shared, frozen exclusion policy if adopted. Measure lost evidence, effective result count and spend for every arm. | Rule change (1, 5) | SLOPT-09 |
| FC-03 | One freshness cell cost 67 credits versus 10–12 in most other cells and included a large PDF. Exact cost attribution is inferred. | PDF parsing adds a per-page charge. `parsers: []` skips it. [Search][fc-search] · [Billing][fc-billing] | Verify a PDF page-cap request shape before using it. Disabling PDF parsing is a documented fallback and changes the evidence available. | Compatible cost guard. Pre-register evidence changes | SLOPT-07, SLOPT-09 |
| FC-04 | Five completed research cells reported zero credits. The four paid runs averaged 468 credits. | Agent lists five free daily runs. Whether that allowance caused these specific zero charges is unverified. [Agent][fc-agent] · [Billing][fc-billing] | Keep the reported units and give a paid equivalent with a rate basis. The mean paid cell prices to about $0.39 at the plan rate or $2.34 at the old rate. | Compatible | SLOPT-07 |
| FC-05 | Asked Spark 2 for free-form output. Some all-uncited cells already contained row-level URLs. | Agent accepts a `schema` and makes source snapshots available. Effort semantics are still unverified. [Agent][fc-agent] | Render row URLs where present. Compare a fixed fact-and-URL schema with the standard brief. | Compatible rendering. Rule change for schema (5, 6) | SLOPT-02, SLOPT-09 |
| FC-06 | Recorded the empty 283-character Q15 search as `ok`. | Search accepts queries up to 500 characters. The documentation does not establish why that request came back empty. [Search reference][fc-search-api] | Label the empty reply and use the bounded same-request retry where allowed. A shorter query belongs in the shared query variant. | Compatible retry. Rule change for rewriting (5, 8) | SLOPT-03, SLOPT-04 |
| FC-07 | Our adapter still advertises `/v2/extract`. | The retirement notice schedules removal for 2026-12-10. The current Deep Research recipe uses Search and Scrape with a model. [Extract retirement][fc-extract] · [Deep Research][fc-deep] | Record the retirement. Compare a shared search-and-read loop if testing Firecrawl as the retrieval layer. | Compatible doc correction. Rule change for loop (1, 5) | SLOPT-03, SLOPT-04 |
| FC-08 | Priced Firecrawl at $0.005 per credit while the price table had $0.00083. | Plan and top-up pricing vary. [Pricing][fc-pricing] · [Billing][fc-billing] | Show raw credits, declared rates and list-price sensitivity beside spend. | Compatible | SLOPT-07 |
| FC-09 | Used main-content Markdown, web results, the default cache, a custom date range and Spark 2 with a 1,000-credit cap. | These choices fit documented Search, Scrape and Agent controls. [Search][fc-search] · [Scrape][fc-scrape] · [Agent][fc-agent] | Keep them as the baseline. Treat cache changes as measured freshness comparisons. | Compatible | SLOPT-09 |

A Firecrawl engineer would ask why we pay for full pages and then throw away the relevant highlights. They would cap PDF costs, use structured Agent output for facts and compare the vendor's Search and Scrape workflow under the common follow-up budget.

## Brave

See the [frozen LLM Context profile](../../config/insight/profiles@2026-11/brave.search.json), [research profile](../../config/insight/profiles@2026-11/brave.research.json) and [current Answers renderer](../../lib/python/sew/insight/answers.py).

| Finding ID | What we did | What the vendor documents | Change | Fairness | Ticket |
| --- | --- | --- | --- | --- | --- |
| BRV-01 | Used research mode. Its nine final answer bodies had no citations. | Research mode cannot enable citations. Single-search Answers exposes span-linked `<citation>` chunks. [Answers][brave-answers] | Test cited Answers at about $0.02 per question after access and terms checks. Show the uncitable research mode separately with its costs. | Compatible | SLOPT-02, SLOPT-06, SLOPT-09 |
| BRV-02 | All claims lost their URLs in 13 of 24 LLM Context cells. | Each result carries a URL. [LLM Context][brave-context] | Apply the parser repair and regrade. | Compatible | SLOPT-01 |
| BRV-03 | Set a 16,384-token total vendor budget and clipped 99 of 240 items with our character cap. | LLM Context returns relevance-ranked snippets and exposes total and per-URL token budgets. [LLM Context][brave-context] | Test a larger common character cap. Optionally test the 32,768-token total with at most ten URLs as a distinct request variant. | Compatible with pre-registration | SLOPT-03, SLOPT-09 |
| BRV-04 | Dropped `sources[url].age` and left spellcheck and operator parsing on. | LLM Context returns age and allows both switches. Query rewriting effects in this run are unverified. [LLM Context][brave-context] | Map dates and compare the switches on verbatim wording. | Compatible | SLOPT-03, SLOPT-09 |
| BRV-05 | Sent a freshness range for Q24. | Freshness can use publication or modification date. Treatment of undated pages is undocumented. [LLM Context][brave-context] | Pre-register a symmetric date filter comparison and count undated primary sources. | Compatible as a labelled variant | SLOPT-03, SLOPT-09 |
| BRV-06 | Made one LLM Context call per question. | LLM Context runs one search per call. [LLM Context][brave-context] | Test shared facets and ranked interleaving. Three searches would cost about $0.015. | Rule change (1, 5) | SLOPT-04, SLOPT-09 |
| BRV-07 | Omitted Goggles, result-type filters and extra Web Search snippets. | Goggles are custom ranking rules. Extra snippets and result-type filters are Web Search features. [Web Search][brave-web] | Keep Goggles out of the proposed study. An experimental Goggle would require a separate, question-independent rule and comparison. | Rule change if tested (5) | SLOPT-09 |
| BRV-08 | Used LLM Context for evidence and Answers research mode for reports. | Web Search returns ranked results, LLM Context returns model-ready passages and Answers generates a report. Summarizer is deprecated. [Web Search][brave-web] · [LLM Context][brave-context] · [Answers][brave-answers] | Keep LLM Context as the retrieval arm and inventory the now-deprecated paths. | Compatible | SLOPT-09 |

A Brave engineer would keep LLM Context for retrieval and use single-search Answers when claim citations are required. They would give the grader Brave's dates and measure what it gains from the relevant snippets our character cap cut. They would separate the quality of an uncitable research answer from its eligibility for strict credit.

## Perplexity

See the [frozen Search request](../../config/insight/profiles@2026-11/perplexity.search.json), [Agent profile](../../config/insight/profiles@2026-11/perplexity.research.json) and [current renderer](../../lib/python/sew/insight/answers.py).

| Finding ID | What we did | What the vendor documents | Change | Fairness | Ticket |
| --- | --- | --- | --- | --- | --- |
| PPLX-01 | Put the long verbatim question first, then added three keyword queries. | Prefer short entity and constraint queries, up to five in one request. [Search practices][pplx-practices] | Test a frozen shared keyword-only list as its own variant. | Rule change (5) | SLOPT-04, SLOPT-09 |
| PPLX-02 | Shared ten result slots across four queries. All 24 cells returned ten flat results. | `max_results` caps the combined list. A query can return no slots. [Search overview][pplx-overview] | Test asking for 20 candidates while keeping the first ten unique results with text. Disclose the larger candidate pool. | Compatible with rule 1 clarification | SLOPT-03, SLOPT-09 |
| PPLX-03 | Used a 4,096-token per-page ceiling. Median snippet length was 1,841 characters and we did no fetch. | Snippets are relevance extracts. The Context API fetches Markdown and highlights for named URLs. [Search reference][pplx-api] · [Context][pplx-context] | Try fetching the top three with Context for about $0.003 more per question. Confirm the request fields. | Rule change (1) | SLOPT-03, SLOPT-09 |
| PPLX-04 | Lost all URLs in 14 of 24 Search cells despite a URL and text on every result. | Search returns URL and snippet per result. [Search reference][pplx-api] | Apply the shared parser repair and regrade. | Compatible | SLOPT-01 |
| PPLX-05 | Used the moving `high` effort alias. The date overlay replaces the request's tool list. | Dynamic presets can change. December High includes Code Mode and a sandbox. Interaction between explicit tools and preset tools is unverified. [Effort guide][pplx-effort] · [Pricing][pplx-pricing] | Keep the frozen request for the same-day comparison and disclose drift. Test a separately labelled November pin if the inferred ID resolves, and price a coverage-focused Ultra variant. | Compatible | SLOPT-09 |
| PPLX-06 | Scanned all JSON for URLs and never delivered the final answer in the nine research cells. | Agent references resolve against search-result IDs. The stored answer uses `[web:N]` markers. [Agent quickstart][pplx-agent] · [Streaming citations][pplx-citations] | Resolve the vendor's IDs from the final message and preserve source dates. | Compatible | SLOPT-02 |
| PPLX-07 | Used a publication-date filter on Q24. | Publication and last-update filters answer different questions. Handling of undated pages is undocumented. [Search overview][pplx-overview] | Compare with and without the filter under the same freshness test as Brave. Keep publication and update dates distinct. | Compatible as a labelled variant | SLOPT-03, SLOPT-09 |
| PPLX-08 | Used Search and background Agent. The practice doc still lists obsolete Search limits. | Search has Web, Fast and People types and up to 200 domain entries. The current Search schema omits `search_context_size` and global `max_tokens`. [Search reference][pplx-api] · [Changelog][pplx-changelog] | Correct the inventory and test Fast at $1 per 1,000 calls. | Compatible | SLOPT-09 |
| PPLX-09 | Did not establish a comparison with the vendor's own evaluation setup. | The vendor publishes a Search evaluation reference. Its adapter defaults were unread in the audit. [Search Evals][pplx-evals] | Check its request defaults during pre-registration and record any deliberate differences. | Compatible | SLOPT-09 |

A Perplexity engineer would use the request's short-query list and increase its candidate budget before keeping ten unique pages. They would add Context for page depth and check that the Agent's final answer and its source IDs reach the grader. For a repeat study, they would record the resolved effort version and any sandbox charge.

## Anthropic

The November study includes one [free-form import](../../reports/2026-11-11-software-factory-insight-bakeoff/REPORT.md), with 56 insights, 4.67 weighted findings per question, 49 searches and 48 fetches. It covered 24 questions with one brief, at unmetered cost. The four configured Anthropic, OpenAI and xAI profiles did not run per question. The [catalog](../../lib/python/sew/insight/catalog.py) requires an HTTPS endpoint and a recognized credential slot. The older [native runner](../../lib/python/sew/arms.py) is a separate entry point.

| Finding ID | What we did | What the vendor documents | Change | Fairness | Ticket |
| --- | --- | --- | --- | --- | --- |
| NAT-01 | Compared an import with per-question results. The CLI profile cannot run through the insight runner and the Messages key slot was missing. | The CLI returns a cost breakdown and Messages reports web tool usage. [Non-interactive CLI][anth-headless] · [Web Search][anth-search] | Add one run per question for the actual Messages and CLI products. Record usage, sources and model. | Compatible | SLOPT-05 |
| NAT-02 | The November renderer would read tool blocks and their encrypted fields before the final text. This is a code finding, with no November Messages cells. | Text blocks carry citations. The 20260318 tools can omit completed nested tool blocks with `response_inclusion: "excluded"`. [Web Search][anth-search] · [Web Fetch][anth-fetch] | Request the documented exclusion and render only final text and its citations, including across pauses. | Compatible | SLOPT-02, SLOPT-05 |
| NAT-03 | The profile leaves effort at the product default, uses a long non-streamed response and describes resumes without a runnable path. | The vendor describes streaming, explicit effort and unchanged `pause_turn` resubmissions. The fetch text limit does not bound PDF tokens. [Web Search][anth-search] · [Web Fetch][anth-fetch] · [Research design][anth-research] | Pin High, stream, bound resumes, prevent model fallback, and record actual tool counts. Test a fixed planning prompt separately if desired. | Compatible controls. Rule change for planning brief (6) | SLOPT-05, SLOPT-09 |
| NAT-04 | The Messages profile used Opus 5.5 while the extractor used Sonnet 5.5. | Model tier and tool effort affect cost and quality. [Research design][anth-research] · [Pricing][anth-pricing] | Test Sonnet 5.5 with the same tools, brief and effort as Opus. | Compatible | SLOPT-05 |
| NAT-05 | Configured Claude Code with an allowed-tool list and no turn or dollar bound. | An allowed-tool list pre-approves tools. `--tools` restricts the list and JSON output gives `total_cost_usd`. WebFetch may use a separate small reader. [CLI][anth-cli] · [Tools][anth-tools] · [Environment][anth-env] | Restrict tools, cap turns and spend, record actual cost and disclose the page reader. Pinning the background reader remains unverified. | Compatible | SLOPT-05 |
| NAT-09 | The native API profiles budgeted $0.20–$1.20 per question using estimates. | Messages returns search and fetch counts. The CLI meters total cost. [Web Search][anth-search] · [Non-interactive CLI][anth-headless] | Meter tool calls and tokens for each native arm using response usage and declared rates. | Compatible | SLOPT-05, SLOPT-07 |
| NAT-10 | Ranked a 24-question import whose request and tool budget differed from the search study. | Vendor research guidance scales work to each question. [Research design][anth-research] | Keep the import as contextual evidence and exclude it from comparative rankings. | Compatible | SLOPT-05, SLOPT-06 |
| NAT-11 | The native profiles use freshness suffixes in prose. | Web Search documents no publish-date parameter. [Web Search][anth-search] | Keep the shared brief and audit the cited dates. | Compatible | SLOPT-05 |

An Anthropic engineer would ask for one question per request and a clear record of what the model read. They would keep encrypted tool blocks out of the grader, meter tool use across pauses and show whether Claude Code's fetched pages went through a different reader. They would compare the Opus and Sonnet runs at the same tool budget.

## OpenAI

The frozen [Codex profile](../../config/insight/profiles@2026-11/codex-native.search.json) is a CLI profile. The older [CLI spawner](../../lib/python/sew/arms.py) writes live search but omits search context size. The [CLI flag policy](../../lib/python/sew/harnesses/codex.py) excludes free-form config flags.

| Finding ID | What we did | What the vendor documents | Change | Fairness | Ticket |
| --- | --- | --- | --- | --- | --- |
| NAT-01 | Had no runnable per-question OpenAI insight arm. | Codex JSON reports turn usage. Responses supports async web research. [Non-interactive CLI][oai-cli] · [Web Search][oai-search] | Add per-question products and record the question, model, tool counts and usage. | Compatible | SLOPT-05 |
| NAT-06 | The CLI profile's `context_size` flag never reached the old spawner's config. The price table used a $0.005 search proxy. | Codex accepts `[tools.web_search]` settings. The API tool fee is $0.01 per search plus model-priced content tokens. [Config reference][oai-config] · [Pricing][oai-pricing] | Write the setting to the generated config, pin model and effort, and label the API fee as a proxy for plan-billed CLI use. | Compatible | SLOPT-05, SLOPT-07 |
| NAT-07 | Configured only the CLI. | Responses `web_search` supports required tool use, citation spans, consulted sources and an explicit tool-call budget. The old dedicated models shut down on 2026-07-23. [Web Search][oai-search] · [Deep Research][oai-deep] · [Deprecations][oai-retired] | Use a pre-registered Responses arm with required Search and a fixed 30-call budget. Test higher effort on the same research subset. | Rule change (5) for the tuned controls | SLOPT-05, SLOPT-09 |
| NAT-09 | We had no per-question API cost record. | Responses reports token usage and web-search actions. [Web Search][oai-search] · [Pricing][oai-pricing] | Price billable searches plus model usage and record which sources were cited. | Compatible | SLOPT-07 |
| NAT-11 | The CLI profile used a freshness suffix. | Responses Web Search offers source and location controls with no documented publication-date filter. [Web Search][oai-search] | Apply the shared date suffix and check citation dates. | Compatible | SLOPT-05 |

An OpenAI engineer would use Responses with Web Search as the primary research test. They would require search to run, set its call budget and score the annotations on the final answer. If we also test Codex, they would verify the effective configuration and label the price proxy.

## xAI

The frozen [Grok profile](../../config/insight/profiles@2026-11/xai-grok.research.json) specified web search and had no recognized API key slot in the [catalog](../../lib/python/sew/insight/catalog.py).

| Finding ID | What we did | What the vendor documents | Change | Fairness | Ticket |
| --- | --- | --- | --- | --- | --- |
| NAT-01 | Had a documented request profile with no runnable cell. | The Responses API runs web search per request and reports usage. [Web Search][xai-search] · [Tool usage][xai-usage] | Enable the per-question run and capture provided metadata. | Compatible | SLOPT-05 |
| NAT-08 | Used `grok-4.7` without a turn cap or measured token cost. | `max_turns` bounds assistant turns. Inline links identify cited sources. Multi-agent Grok bills the leader's and other models' tokens. [Web Search][xai-search] · [Citations][xai-citations] · [Multi-agent][xai-multi] | Pin ten turns, keep inline citations and test four-agent reasoning on the research subset. Confirm the optional sources include field. Test `x_search` separately after checking that its citations can be verified. | Compatible | SLOPT-02, SLOPT-05, SLOPT-09 |
| NAT-09 | Used a $0.20 estimate that did not reflect research token volumes. | The response reports usage and server-side tool counts. [Tool usage][xai-usage] · [Pricing][xai-price] | Meter tokens and tools. The audit's unmeasured estimate is $0.30–$0.60 per question for `grok-4.7`. | Compatible | SLOPT-07 |
| NAT-11 | Used a freshness suffix for web search. | `x_search` has date controls, while Web Search has no documented publication-date filter. The documented upper date for X is exclusive. [Web Search][xai-search] · [X Search][xai-xsearch] | Keep the shared suffix and audit source dates in the web arm. | Compatible | SLOPT-05 |

An xAI engineer would pin the number of turns and use the actual token and tool usage to cost the run. They would preserve inline links, compare the four-agent tier on the same questions and give X posts their own test once we can verify those pages reliably.

## Google: in the space, but not as a results API

Google offers self-serve grounded answers and a hosted Deep Research product. **Grounding** lets a model use search to support an answer with links. Those links are unranked corroborating sources. The cloud product accesses Google's FastSearch index without exposing that index's ranked results. The remedies opinion attributes this limit to protection of intellectual property. [Google filing, ¶¶10–13][google-filing] · [Remedies opinion, ¶¶43–45][google-opinion] · [Search grounding][google-ground]

The self-serve Custom Search JSON API is closed to new customers. Existing customers can use it until 2027-01-01. Its suggested replacement, Agent Search, limits website search to authorized domains. The general results API requires a negotiated partnership, a partner client ID and the end user's IP address. Its acceptable use policy caps results at ten per request. The opinion describes a partnership with Meta and records that Google declined a request from OpenAI. [Custom Search][google-custom] · [Product update][google-custom-update] · [Service terms, §21][google-cloud-terms] · [Web Search Service][google-wss] · [Acceptable use][google-wss-policy] · [Remedies opinion, ¶50][google-opinion]

Court-ordered syndication covers qualified competitors and queries from human users in the United States. The judgment explicitly excludes synthetic queries, preserves ordinary restrictions on scraping, indexing and crawling, and does not require syndication of FastSearch results. Access was not operating as of the audit. The data-sharing template was reported filed on 2026-12-04. Google has separately pursued a scraping dispute. The provider's account of the November dismissal is unverified independently. [Final judgment, §§IV, V, IX][google-judgment] · [First status report][google-status-one] · [Third status report][google-status-three] · [2026-11-13 exhibit][google-exhibit] · [Public docket][google-docket]

Google uses temporary attribution redirects. Agent Search documentation says “up to 30 days” and warns against automated access. Actual lifetime is unverified. A Google SDK issue reports that callers cannot get the original URL from the API. Publishers can opt out of grounding using Google-Extended even when their pages appear in Search. The share that opts out is unknown here. [Google filing, ¶¶12–13][google-filing] · [Redirect documentation][google-redirects] · [SDK issue][google-sdk-url]

**Inferences.** Protecting the ranked index is an explicit motive for the FastSearch limit and a plausible explanation for the wider shift away from self-serve results. An answer product with Search Suggestions also fits an ad-funded search business because the suggestions link back to Google Search. The effects of the pending litigation on product choices are speculative. The restrictions on storing links and following redirects appear designed to prevent the use of grounding as a data feed. Google distributes Parallel grounding on the same cloud platform and advertises programmatic extraction and caching for that product. A vendor-authored comparison of 500 queries found roughly 56% normalized top-ten URL overlap between Tavily and Google, 47% for Brave and around 30% for Exa and other neural APIs. That suggests a Google row would add evidence about a different index. It gives no ranking for this question set. [Google filing][google-filing] · [Partner grounding][google-parallel] · [Vendor overlap comparison][google-overlap]

### Offering inventory

Status, prices and limits are from the December audit. A search results arm would require ranked pages. A **native search harness arm** asks the vendor's model to choose searches, read pages and produce an answer, so it belongs with model-plus-search products.

| Offering | Access and interface | Price and relevant limit | Benchmark fit |
| --- | --- | --- | --- |
| Gemini API Search grounding via `generateContent` | Self-serve `google_search` tool. Returns text, grounding chunks and supported text spans. | $14 per 1,000 executed queries for Gemini 3+, after 5,000 free queries per month. | Grounded answer. [Grounding][google-ground] · [Pricing][google-price] |
| Gemini API Search grounding via Interactions | Self-serve `/v1beta/interactions`. Returns search steps and final text with URL citation spans. | Same grounding rate plus model tokens. | Grounded answer and native search harness. [Interactions reference][google-interactions] |
| Dynamic retrieval | Legacy `google_search_retrieval` for Gemini 2.x. | Legacy billing per response with supporting URLs. | Legacy only. [Models][google-models] · [Grounding][google-ground] |
| Gemini platform Search grounding, formerly on Vertex AI | Cloud `generateContent`, OAuth and `googleSearch`. Grounding chunks add domain metadata. | $14 per 1,000 queries for Gemini 3/4 after the free allowance. Search Suggestions can be omitted below one million grounding prompts per day under the stated pricing conditions. | Grounded answer after permission. [Cloud grounding][google-cloud-ground] · [Cloud pricing][google-cloud-price] |
| Web Grounding for business | Cloud `enterpriseWebSearch`. Curated index refreshed every 6–24 hours. | $14 per 1,000 queries for current models. | Separate index and terms. [Business grounding][google-business] · [Service terms, §20(l)][google-cloud-terms] |
| Deep Research and Deep Research Max | Preview through background Interactions with stored task state and citation annotations. | Vendor estimates $1–$3 and $3–$7 per task. Maximum 60 minutes. | Documented research tier. [Deep Research][google-deep] |
| URL context | Fetches named URLs from cache or the live web. | Input-token billing. Up to 20 URLs per request and 34 MB per URL. | Page fetch for a native arm. [URL context][google-url-context] |
| Agent Search and Gemini for business | Cloud data stores, including website search for up to 50 owned or authorized domains. | Standard $1.50 and website search tier $4 per 1,000 per a third-party reading, unverified. | Site or collection search. [Service terms, §21][google-cloud-terms] · [Product names][google-names] |
| Programmable Search and Custom Search JSON API | Existing customers only. Ranked titles, links and snippets. | 100 queries per day free, then $5 per 1,000. Service ends for existing customers on 2027-01-01. | Closing results API. [Custom Search][google-custom] |
| Web Search Service API | Negotiated syndication with client ID and end-user IP. Ranked organic results. | Negotiated price and at most ten results per request. | Partner access. [Web Search Service][google-wss] · [Acceptable use][google-wss-policy] |
| Court-ordered syndication and index access | Qualified competitors. Human US queries for syndication. | Marginal cost for index data. The year-one eligible syndication share is capped at 40%. | Synthetic bench queries ineligible. [Final judgment][google-judgment] |
| Parallel grounding on the Gemini platform | Parallel's web index, offered on Google Cloud. | Parallel pricing. | Already measured directly as Parallel. [Partner grounding][google-parallel] |
| Google-managed connectors | Cloud products, Workspace, Maps and Developer Knowledge. | Product-specific. | No general web search in the catalog. [Supported products][google-connectors] · [Connector catalog][google-connector-repo] |
| AI Mode and AI Overviews | Consumer search surfaces. The Search Console API exposes metrics. | No developer API for the answer content. | No benchmark arm. [Search Console announcement][google-console] |

### Terms gate and proposed arms

This is not legal advice. The [Gemini API Additional Terms][google-terms], effective 2026-03-23, restrict grounded results and suggestions. They say that customers:

- “will only display the Grounded Results with the associated Search Suggestion(s) to the end user who submitted the prompt.”
- “will not ... cache, frame, syndicate, resell, analyze, train on, or otherwise learn from Grounded Results or Search Suggestions.”
- May not use grounding to extract these components for another purpose, including “using programmatic or automated means to collect Links, using Links to build an index, or using Links to identify destination pages for crawling or scraping.”
- “Unless permitted by Google in writing” may not “modify, or intersperse any other content with, the Grounded Results or Search Suggestions”. Storage exceptions cover limited display optimization, user history, resubmission and legal obligations. [Gemini API Additional Terms][google-terms]

[Google Cloud Service Specific Terms][google-cloud-terms] §20(k)(i) has comparable restrictions. General §7 says customers may “conduct benchmark tests of the Services” and “publicly disclose the results” with enough information to replicate them and permission for reciprocal testing. We infer that the general permission to publish benchmark results and the specific restrictions on collecting and analyzing grounded results have to be satisfied together. The Search Suggestions waiver covers a display obligation. We found no text reconciling these clauses for a study that stores responses, extracts claims, fetches the cited pages and publishes derived data. [Cloud terms, §§7 and 20(k)][google-cloud-terms] · [Cloud pricing][google-cloud-price]

**Bench decision (rule 11).** Add the four Gemini arms to the plan behind the terms gate. Show each as **“not run: vendor terms”** until Google permits storing raw responses for the study's retention period, automated extraction and grading, one automated verification fetch per cited link, and publication of derived claims, metrics and replication data. Seek written permission that covers all four activities. Google is absent from the November measurements. We exclude Custom Search, negotiated syndication and scraped results from the new study. [November report](../../reports/2026-11-11-software-factory-insight-bakeoff/REPORT.md) · [Frozen grounding profile](../../config/insight/profiles@2026-11/gemini-grounding.research.json)

| Proposed arm | Product and role | Estimated USD per question | Cost basis |
| --- | --- | ---: | --- |
| `gemini.research` | `deep-research-preview-04-2026`, standard research | About $2.00 ($1–$3) | Google estimate, around 80 searches plus inference |
| `gemini.research.max` | `deep-research-max-preview-04-2026`, higher-effort variant | About $5.00 ($3–$7) | Google estimate, up to around 160 searches plus inference |
| `gemini.research.grounding` | `gemini-4-carbon` with `google_search`, price-matched research | About $0.40 ($0.20–$0.70) | Tokens including reasoning plus about 8–12 queries |
| `gemini.search` | `gemini-3.8-flash` with `google_search` and `url_context`, native search harness | About $0.12 ($0.08–$0.20), about $0.18 after 2027-01-01 | Page text billed as input, plus roughly 3–6 queries. Flash token rates double at the price change |

All prices are unmeasured list-price estimates and exclude free allowances. Google bills unique nonempty search queries including uncited ones. The returned query list is a proxy for the billed count. Reconcile with billing when permitted to run. [Pricing][google-price] · [Deep Research][google-deep]

| Finding ID | Bench action | Fairness | Ticket |
| --- | --- | --- | --- |
| GOOG-01 | Fail closed on vendor terms and show gated arms in the plan and the report. [Terms][google-terms] | Rule change (11) | SLOPT-05 |
| GOOG-02 | Render final text and grounding spans from Interactions or `generateContent`. Map the documented citation offsets, handle UTF-8 byte offsets and drop search result links and suggestion HTML. This is based on docs and synthetic fixtures. [Grounding][google-ground] · [Interactions][google-interactions] · [Renderer](../../lib/python/sew/insight/answers.py) | Compatible | SLOPT-02 |
| GOOG-03 | Register standard and Max Deep Research. The preview requires background mode and stored task state. The proposed visualization switch is unverified. [Deep Research][google-deep] | Compatible behind rule 11 | SLOPT-05 |
| GOOG-04 | Pin Carbon and record the returned model. Google says Argon requests route to Carbon at Carbon rates from 2026-12-15. [Pricing][google-price] · [Changelog][google-log] | Compatible | SLOPT-05 |
| GOOG-05 | Price tokens and counted queries at the run-date rate. Label this as list-price computation. Compare with billed amounts when available. [Pricing][google-price] · [Costing](../../lib/python/sew/insight/run.py) | Compatible | SLOPT-07 |
| GOOG-06 | Keep redirect and publisher metadata. If the permission covers fetches, grade within seven days and retain the final URL reached for the verifier. Capture failures stay unverifiable. [Redirect documentation][google-redirects] · [Capture](../../lib/python/sew/gap/calibrate.py) | Compatible behind rule 11 | SLOPT-06 |
| GOOG-07 | Register Flash with search and URL context as a native harness arm. Check how many pages it actually reads against the brief's ten-page target. [URL context][google-url-context] | Compatible behind rule 11 | SLOPT-05 |
| GOOG-08 | Prefer the cloud product once permission exists. Use the product-specific cloud interface for each arm and confirm authentication. Express-mode API keys are unverified. [Cloud grounding][google-cloud-ground] · [Cloud Deep Research][google-cloud-deep] | Compatible behind rule 11 | SLOPT-05 |
| GOOG-09 | Disclose that Google-Extended can exclude publishers from grounding, even if indexed in Search. [Google filing, ¶13][google-filing] | Compatible | SLOPT-05, SLOPT-06 |
| GOOG-10 | Use a date requirement in the brief. The Developer API's date filter is documented with unverified enforcement and is unavailable in the Interactions schema reviewed. [SDK type][google-go-sdk] · [Filter issue][google-sdk-date] · [Interactions][google-interactions] | Compatible | SLOPT-05 |
| GOOG-11 | Leave ranked Google results out of the search-arm table. [Custom Search][google-custom] · [Web Search Service][google-wss] · [Final judgment][google-judgment] | Compatible | SLOPT-05, SLOPT-08 |

## Fairness rule changes proposed

These proposals use the numbering in [provider best practices](provider-best-practices.md#9-fairness-rules). Apply changes only to the pre-registered comparisons below. Keep the frozen requests as the control.

| Rule | Proposed change | Why it is still fair |
| --- | --- | --- |
| 1. Same top-k | Allow a disclosed candidate pool above ten, a documented fetch depth of up to ten and equivalent in-search content. This covers GEN-04, GEN-10, EXA-03, EXA-09, PAR-09, TAV-04, FC-01, PPLX-02 and PPLX-03. Apply the same cap to any shared domain-exclusion experiment (FC-02). Allow additional calls for the shared split and follow-up variants in GEN-06/07, PAR-02, TAV-05, BRV-06 and FC-07. | At most ten canonical results reach the search grader. Set common text and fetch budgets, and show actual calls and costs. Compare changes in a named variant. |
| 2. Same day | For the exploratory freshness comparison, settle on symmetric filter-on and filter-off conditions and record which vendors enforce the dates. BRV-05, PPLX-07, HAR-10. | Use the same UTC run day and date window. Distinguish publication and modification. Keep questions with no explicit date window free of hard date filters. |
| 3. Frozen params | Add the excerpt, retrieval, query, structure and effort variants to the pre-registration. This includes EXA-02/05 and GEN-06. | Hash every request, shared prompt and query set before paid calls. Keep the baseline beside each variant and disclose upstream model changes. |
| 4. Same extractor | Allow the common bounded excerpt selection and per-result extraction for HAR-05/06, GEN-05/08 and FC-01. Preserve native answer annotations. If testing direct credit from Parallel's field basis or any equivalent native citations (PAR-05), report it as a separate method. | Pin the same extractor and caps for all search arms. Apply the same rule for retaining vendor-highlight text and make actual text seen visible. Keep a common extraction score for all answer methods. |
| 5. No hand-tuning beyond vendor docs | Permit frozen shared facet and gap queries (GEN-06/07, PAR-02, TAV-05, BRV-06), common query rewriting (FC-06), a shared search-and-read loop (FC-07), short-only keyword lists (PPLX-01), and consistent documented vendor settings or instructions (EXA-02/04/05/08/09, TAV-04, FC-01, NAT-07). A shared filter experiment would cover FC-02 and TAV-02, and a separate brief and schema experiment would cover PAR-07, TAV-01 and FC-05. | Every participating arm gets the same facets, planner budget or filtering policy. Pin any per-vendor additions before the run. The main comparison continues to forbid hand-picked domains, `site:` operators, Goggles and per-question tweaks. BRV-07's proposed optional Goggle would need its own rule and is outside this comparison. |
| 6. Same research brief | Allow a separate variant with a fixed structured output or planning prompt (EXA-06, PAR-07, TAV-01, FC-05, NAT-03). | Use the same question and core brief. Use comparable one-fact-and-source fields where supported, and verify each cited page in the same way. |
| 8. Caps and failures | Make paid streamed POSTs single-attempt alongside paid async jobs (HAR-08). Predefine when an empty result can be retried within the original cap (HAR-09/11, FC-06). | Separate empty results, vendor stops and ambiguous paid submissions. Record all attempts. Any follow-up with different query text is scored as a query variant. |
| 10. Strict credit | Allow an exploratory pool-verified count for uncitable answers (HAR-09). Publish direct native-citation scoring separately if tested (PAR-05). | Strict credit remains the headline and still requires the claim's own cited page. Apply the same pool and capture budget to any uncitable arm that has a source pool. |
| 11. Terms gate | Run an arm only if terms allow the storage, automated grading including source verification, and publication the study requires, or if the vendor has given written permission. Otherwise show “not run: vendor terms” and cite the reason (GOOG-01). | Apply the same gate to all vendors. A 2026-11-13 filing quotes older Brave terms restricting AI model benchmarking. Applicability to Brave Answers and the current terms are unverified. Check them before the study. [Public filing][google-exhibit] |

## Next study design

1. **Pre-register before any paid call, including pilots.** Freeze the question set and research subset, the shared writer and outputs, request profiles, date and depth variants, model identities, grading versions, blind grading seed, budgets and terms decisions. For verification-only pilots, specify questions and acceptance criteria up front. Document each dynamic model or preset that the vendor can change behind a frozen ID. [Question set](../../catalogs/insight/software-factories-2026-11.json) · [Study kit](STUDY-KIT.md)
2. **Run the two live groups on the same UTC day.** Run the frozen 2026-11 profiles side by side with the optimized 2026-12 configurations. Keep the original question assignments and stored query transforms for the frozen requests. Pin changed models or effort names in separately labelled variants. Report ranked search, research answers and native search harnesses in their own groups. [Frozen profiles](../../config/insight/profiles@2026-11/) · [Live profiles](../../config/insight/profiles/)
3. **Grade both groups with extraction v2.** Deliver the final answer and its citations before extraction, give search results equal budgets, and keep verification blind to the vendor. Compare the v2 per-result mode with the old cap on the same cells if measuring how much the cap matters. Record extraction, renderer, verification and report versions together.
4. **Regrade the original November responses under v2.** Use the full stored cells and a fresh grading tree. This makes no new retrieval or research calls. Reprice the old paid usage at the declared rates as a separate calculation. Keep the November report and frozen profiles as immutable evidence. Compare November's published and v2-regraded scores for the effect of grading, the two same-day v2 groups for the effect of profile changes, and the two v2 baselines for drift. The last comparison also depends on changes in the index and vendor backends.
5. **Report paired differences and what readers actually received.** Include per-question findings and their uncertainty, the separate attribution and verification rates, cap-hit rate, text cut, facets covered, time, vendor spend, grading cost and pool coverage. Publish sanitized replication metadata. Explain uncitable, empty, budget-limited and gated cells. [November methodology](../../reports/2026-11-11-software-factory-insight-bakeoff/methodology.md) · [Report logic](../../lib/python/sew/insight/report.py)

The native review estimates $1.50–$2.20 per question for Opus Messages, $0.70–$1.10 for Sonnet Messages and $0.35–$0.80 for Claude Code. The OpenAI estimates are $1.00–$1.80 for a lower-cost Responses profile, $4–$7 for Astra on the research subset and $0.25–$0.45 for the secondary Codex profile. The xAI estimates are $0.30–$0.60 for Grok 4.7 and $0.50–$1.20 for its four-agent variant. These are planning estimates. Record actual usage when these arms run. [Anthropic pricing][anth-pricing] · [OpenAI pricing][oai-pricing] · [xAI pricing][xai-price]

## Stale or wrong in our docs/profiles

This inventory applies to the frozen [November report](../../reports/2026-11-11-software-factory-insight-bakeoff/REPORT.md), the [provider practice guide](provider-best-practices.md), and the [live](../../config/insight/profiles/) or [frozen](../../config/insight/profiles@2026-11/) profiles as indicated. Use the corrected descriptions in future material.

| Where | Correction or open question | Findings |
| --- | --- | --- |
| November report and scoring | The “Unsupported” column includes uncited claims and excludes unverifiable ones. The November Brave correction applies to that research response mode. The parser problem affects the broader run. The imported Anthropic row's unsupported rate is 64.9% on the same published denominator. The 3.5% in its row is its share of the pool. | HAR-01, GEN-01, GEN-03, HAR-09, NAT-10 |
| November methodology, grader and bundle | “A cited answer” did not reach the grader equally across vendors. The 25-claim cap and sorting behavior changed what could score. Public ellipses come from the 300-character publisher previews. Raw vendor bodies and extractor replies cannot be recovered from the public bundle. Main now has a vendor-specific renderer for known answer shapes. | HAR-02/03/06/14, GEN-05 |
| Shared profile and practice guide §8 | The extractor was promised dates but did not receive them. “Ten full pages” for Firecrawl and “16k-token context” for Brave describe requests or deliveries. The extractor has its own character limits, and `chars_delivered` is a pre-cut count. | HAR-05/10, GEN-08/09, BRV-03/04, TAV-06 |
| Shared writer and rule 1 | The word limit was unenforced and “unique URLs” meant exact strings. Ranked excerpts and page fetches count against different text budgets. | GEN-04/10/11, PAR-02/09 |
| Exa §1, budget and query notes | Dynamic Highlights is a research preview with a required beta header. Document `verbosity`, subject to schema confirmation. The 500-character result from an Exa evaluation was for standard per-page highlights. EXA-S-OBJ and EXA-D were named but had no profile files. SDK defaults for omitted `contents` can differ from the raw API. Keep the views explicit. [Highlights][exa-highlights] · [Budget guide][exa-budget] · [Schema][exa-schema] | EXA-02/04/05/09 |
| Exa §1, billing and product inventory | Up to ten search results include contents according to the contents guide. Check actual billing for stacked views because the practice page conflicts. Rate limits vary by plan and deep tier. `/research` retired 2026-04-01. Agent supports `systemPrompt`, stop reasons and a documented Ultra duration cap. The older paper category and Fast/Instant guidance lag the product. [Billing][exa-billing] · [Release notes][exa-log] · [Agent guide][exa-agent] | EXA-03/06/07/10, HAR-13 |
| Parallel §2, Search and Extract | Replace `excerpt_settings.max_chars_per_result` with top-level `max_chars_total`. Dynamic sizing delivered about 940 characters on average. The effect of the exact `client_model` string is unverified. Defaults differ across API, CLI and connector. Pin mode and measure excerpts. [Search practices][par-search] · [CLI][par-cli] · [Connector quickstart][par-connector] | PAR-01/03/12 |
| Parallel §2, Task and Responses | Task accepts a date floor with enforcement undocumented. Polling and the Task result route are documented. Responses documents both authorization forms and null `usage`. Its rate limit is still unpublished. Domains are supported by the Responses web-search filter and a date floor is undocumented. Chat has a Responses migration path. [Source policy][par-policy] · [Processor guide][par-processor] · [Compatibility][par-compat] · [Limits][par-limits] | PAR-08/10 |
| Parallel §2, release inventory | Add Lookback, Auto Responses effort, the newer connector tools, additional vertical search APIs and follow-up and usage features. The connector launch date differs between launch material and the release notes. [Lookback][par-lookback] · [Changelog][par-log] | PAR-08/10/12/13 |
| Tavily §3, Search | The result range is 0–20 and defaults to 10. Search takes at most three chunks, about 800 characters each in Advanced. Extract supports up to five. Extract is a recommended option and in-search raw Markdown is documented too. The adapter currently prefers excerpts. The documented request tracking field is a header. [Search reference][tav-search] · [Extract][tav-extract] · [Changelog][tav-changelog] | TAV-03/04/06/07 |
| Tavily §3, Research and site tools | `/research/{request_id}` is documented, including usage. Length is a target, and its credit effect is still undocumented. Research supports schemas, file inputs and hard exclusions. Map charges per ten pages and Crawl adds extraction. [Research polling][tav-poll] · [Research reference][tav-research] · [Credits][tav-credits] | TAV-01/02 |
| Firecrawl §5, adapter, and cost | `/v2/extract` was scheduled for removal on 2026-12-10. The current Deep Research workflow uses Search and Scrape. The adapter prefers Markdown to Search Highlights. The PDF page-cap shape and Spark 2 effort semantics are unverified. Five zero-credit runs are consistent with documented free daily credits. The observed records do not prove the allowance was applied. Report credits and explicit rate basis because the November price differed sixfold from the standard plan. [Extract retirement][fc-extract] · [Deep Research][fc-deep] · [Agent][fc-agent] · [Pricing][fc-pricing] | FC-01/03/04/05/07/08, HAR-07 |
| Brave §4 and Search profile | Set expectations for a `lenient` context threshold, retired snippet-count knobs and the retired old-pipeline pin. The dashboard and other vendor guidance give different query limits. Use the stricter 400 characters and 50 words. The longest November question was 328 characters and 44 words. LLM Context returns per-URL snippets, with no arbitrary-URL fetch. Summarizer is deprecated. [LLM Context][brave-context] · [Web Search][brave-web] | BRV-03/04/08, HAR-10 |
| Brave Research and Answers | The dashboard says research has no citation option. Its results-per-query default is 30. The research profile's $0.50 estimate was below its measured $1.18 mean ($0.07–$1.86). `brave-pro` is the Answers default, and the entity option is documented as currently having no effect. [Answers][brave-answers] | BRV-01/08, HAR-08/09 |
| Perplexity §6 and Search profile | Current guidance favors short queries. `max_results` applies to the combined list. The 4,096-token option is a ceiling on snippets. Global `max_tokens` and `search_context_size` are absent in current Search, and the domain limit is 200. Context now provides a named-URL fetch option. [Search practices][pplx-practices] · [Search reference][pplx-api] · [Context][pplx-context] | PPLX-01/02/03/08 |
| Perplexity Agent preset and freshness | Unpinned `high` can change and December High includes Code Mode. Confirm the exact November pin, the effect of explicit tools on the preset and any optional search type. The stored answer carries `[web:N]` IDs. [Effort guide][pplx-effort] · [Agent quickstart][pplx-agent] | PPLX-05/06/07, HAR-03/10 |
| Anthropic §7a and native profiles | Non-interactive runs default to zero search refills. The search cap accepts positive integers with supported CLI versions. Document the small page reader, explicit tool selection and budgets, JSON cost, streaming, pauses and PDF billing. `mode: standard/extended` remains unverified. [Environment][anth-env] · [CLI][anth-cli] · [Web Search][anth-search] · [Web Fetch][anth-fetch] | NAT-01/02/03/05/09/10 |
| OpenAI §7b and price table | The older spawner dropped the CLI context-size flag. An API proxy should use $0.01 per search with a declared basis. Document Responses with the current search tool and model rates, and keep retired deep research models out of new profiles. [Config reference][oai-config] · [Web Search][oai-search] · [Pricing][oai-pricing] | NAT-06/07/09 |
| xAI §7c and profile | The Grok Responses endpoint and tool are documented on the new docs host. Update turn limits, pricing, inline citations and `x_search` date handling. Legacy Live Search shutdown behavior and the optional consulted-sources field remain unverified. [Web Search][xai-search] · [Citations][xai-citations] · [X Search][xai-xsearch] | NAT-08/09/11 |
| Gemini §7c, §8 and grounding profile | Both REST response formats are documented. Interactions has URL annotations and `generateContent` has grounding metadata. The API revision header and exact preview behavior remain unverified. Carbon replaces Argon. Prices need token and list-price query components. Add Deep Research, Flash with URL context, the gate, temporary redirects and Google-Extended coverage. [Interactions][google-interactions] · [Grounding][google-ground] · [Pricing][google-price] · [Terms][google-terms] | GOOG-01/02/03/04/05/06/07/09/10 |
| Google product names and archived links | Vertex AI is now the Gemini platform, Vertex AI Search is Agent Search, Gemini Enterprise is Gemini for business, and Web Grounding for Enterprise is Web Grounding for business. Use current AI Studio URLs for new citations. The old Developer API docs URLs redirect. [Product names][google-names] · [Grounding][google-ground] | GOOG-04/08/11 |

## New products since 2026-11-11 worth an arm

The table also lists older products newly relevant to the study. “Unverified” marks release timing, capability, pricing or fit where the audit only has a launch claim or has yet to confirm an API detail.

| Product or configuration | Status and use in the next study |
| --- | --- |
| Microsoft Web IQ Auto and Auto Advanced | 2026-12-09 launch post. Server-side decomposition, ranked merge, deduplication and follow-up make it a comparator for fan-out and the bounded loop. API details and price unverified. [Launch post][ms-web-iq] |
| Amazon Bedrock AgentCore Web Search | Announced GA 2026-11-10, just before the freeze. Up to 25 results with extracts and dates per the launch post. API settings and pricing unverified in this audit. [Launch post][aws-agentcore] |
| Exa Answer, Deep Search, Agent Auto, and Snapshot | Older offerings. Answer is a low-cost cited answer candidate. Deep and a $1-capped Auto bracket coverage and cost. Snapshot can replay page versions on eligible plans. [Answer][exa-answer] · [Deep Search][exa-deep] · [Agent guide][exa-agent] · [Release notes][exa-log] |
| Exa Decisions | Announced 2026-12-02. Typed answers about results can aid page selection. Keep it separate from common scoring. [Decisions][exa-decisions] · [Announcement][exa-decisions-blog] |
| Parallel Responses Medium/Auto and Task variants | Test lower-priced Responses and Task text or structured output. Fast Task processors are older and were not reviewed in detail. [Responses][par-responses] · [Task specification][par-spec] · [Processor guide][par-processor] |
| Parallel Lookback and connector | Lookback, dated 2026-12-01, enables as-of search. The connector can supply a Responses-backed research product. Reconcile its launch date. Decisions predates the freeze and is a separate potential verifier. Vertical search and entity products are outside the question set. [Lookback][par-lookback] · [Connector quickstart][par-connector] · [Changelog][par-log] |
| Tavily structured Research, raw Search content and targeted Extract | Test typed claims on Mini or Auto and in-search text or query-focused fetch. Max-age and source preference controls predate the study and are candidates for explicit comparisons. The CLI offers multi-query convenience and Map/Crawl is site-specific. [Changelog][tav-changelog] · [Research][tav-research] · [Search][tav-search] |
| Firecrawl highlights, structured Agent and Search/Scrape loop | Test default Search Highlights as the evidence. Scrape-level model-selected highlights add four credits per page. A schema matters more than extra Agent controls for this study. Try the documented loop with the shared planner and budget. [Highlights][fc-hl] · [Scrape][fc-scrape] · [Agent][fc-agent] · [Deep Research][fc-deep] |
| Brave cited Answers and multi-query LLM Context | Answers is already profiled and has not been run here with citations. Account access and the terms gate apply. Test shared queries and log source dates. Answers context-size and output-budget settings were untested. [Answers][brave-answers] · [LLM Context][brave-context] |
| Perplexity Context, Fast Search and Agent Ultra | Context has December highlight additions. Run it as a page fetch variant and test Fast Search and Ultra on price and coverage. `snapshot_as_of` can support a replay. The December Browser tool uses a different reading and billing path and belongs in its own comparison. [Context][pplx-context] · [Search overview][pplx-overview] · [Effort][pplx-effort] · [Changelog][pplx-changelog] |
| OpenAI Responses with Astra, xAI four-agent Grok | Current research candidates. Release timing relative to November is unverified. Use Xhigh reasoning for the higher-effort Responses comparison and Medium for the four-agent beta. [OpenAI Web Search][oai-search] · [Astra][oai-astra] · [xAI Multi-agent][xai-multi] |
| Anthropic hosted deep researcher and updated web tools | Current documented options, with release timing relative to the study unverified. Hosted cost and per-question fit are unverified. The existing tool versions support response exclusion and an optional fetch cache bypass. [Research design][anth-research] · [Web Search][anth-search] · [Web Fetch][anth-fetch] |
| Gemini Deep Research, Max, Carbon, Flash and Hydrogen | Deep Research previews predate the study. Carbon went GA on 2026-11-10. Add the four gated arms above and consider Hydrogen (GA 2026-11-12) as an optional native harness variant. Neon, Live, tool retrieval and AI metrics offer no additional arm for this comparison. [Changelog][google-log] · [Deep Research][google-deep] · [Models][google-models] |

## Sources

Dates indicate when the audit reports read the documents. An earlier date identifies evidence carried forward. References used in multiple sections point to the same source below.

- **Exa, 2026-12-11.** [Search practices][exa-search], [Search reference][exa-api], [Highlights][exa-highlights], [Budget guide][exa-budget], [token-budget demo][exa-demo], [Dynamic Highlights announcement][exa-dynamic], [Contents][exa-contents], [Deep Search][exa-deep], [Agent practices][exa-agent-practices], [Agent guide][exa-agent], [pricing][exa-pricing], [billing][exa-billing], [release notes][exa-log], [Answer][exa-answer], [Decisions][exa-decisions], [Decisions announcement][exa-decisions-blog]. [OpenAPI schema][exa-schema] is a verification target for `verbosity`.
- **Parallel, 2026-12-01.** [Modes][par-modes], [Extract practices][par-extract], [Lookback][par-lookback].
- **Parallel, 2026-12-02 to 2026-12-07.** [Research example][par-task] and [Task practices][par-task-practices] (Dec 2), [Responses citations][par-citations] (Dec 4), [Research basis][par-basis] (Dec 6), [Task specification][par-spec] and [pricing][par-pricing] (Dec 7).
- **Parallel, 2026-12-09 to 2026-12-11.** [Processor guidance][par-processor], [Responses quickstart][par-responses] and [connector quickstart][par-connector] (Dec 9), [Search evaluation][par-eval], [source policy][par-policy], [advanced settings][par-advanced], [Responses compatibility][par-compat] and [rate limits][par-limits] (Dec 10), [Search practices][par-search], [CLI][par-cli] and [changelog][par-log] (Dec 11).
- **Tavily, 2026-12-11.** [Search][tav-search], [Extract][tav-extract], [Research][tav-research], [research polling][tav-poll], [Search practices][tav-search-practices], [Research practices][tav-research-practices], [credits][tav-credits] and [changelog][tav-changelog].
- **Firecrawl, 2026-12-11.** [Search][fc-search], [Search reference][fc-search-api], [Search Highlights][fc-hl], [Scrape][fc-scrape], [Agent][fc-agent], [Extract retirement][fc-extract], [Deep Research][fc-deep], [billing][fc-billing], [pricing][fc-pricing] and [changelog][fc-log].
- **Brave, 2026-12-11.** [LLM Context][brave-context], [Answers][brave-answers], [Web Search][brave-web], [Answers skill][brave-skill-answers] and [benchmark methodology commentary][brave-bench]. [Search plan pricing][brave-price] is carried forward from 2026-11-11.
- **Perplexity, 2026-12-11.** [Search overview][pplx-overview], [Search practices][pplx-practices], [Search reference][pplx-api], [Context][pplx-context], [Agent effort][pplx-effort], [Agent quickstart][pplx-agent], [streaming citations][pplx-citations], [quote-finding example][pplx-quote], [pricing][pplx-pricing] and [changelog][pplx-changelog]. The [Sonar migration guide][pplx-migration] is carried forward from 2026-11-11. [Search Evals][pplx-evals] is a reference to inspect before pre-registration.
- **Anthropic, 2026-12-11.** [Web Search][anth-search], [Web Fetch][anth-fetch], [CLI][anth-cli], [tools][anth-tools], [environment][anth-env], [non-interactive CLI][anth-headless], [pricing][anth-pricing], [research design][anth-research], [document-first prompting][anth-prompt] and [search result citations][anth-result].
- **OpenAI, 2026-12-11.** [Web Search][oai-search], [Deep Research][oai-deep], [citation formatting][oai-cite], [pricing][oai-pricing], [Astra model][oai-astra], [deprecations][oai-retired], [CLI configuration][oai-config] and [non-interactive CLI][oai-cli].
- **xAI, 2026-12-11.** [Web Search][xai-search], [tool usage][xai-usage], [citations][xai-citations], [X Search][xai-xsearch], [pricing][xai-price] and [multi-agent configuration][xai-multi].
- **Google product docs, 2026-12-11.** [Grounding][google-ground], [pricing][google-price], [models][google-models], [changelog][google-log], [URL context][google-url-context], [Deep Research][google-deep], [Interactions][google-interactions], [Cloud grounding][google-cloud-ground], [business grounding][google-business], [cloud Deep Research][google-cloud-deep], [cloud pricing][google-cloud-price], [product names][google-names], [redirects][google-redirects], [partner grounding][google-parallel], [Go SDK][google-go-sdk], [SDK date-filter issue][google-sdk-date], [SDK redirect issue][google-sdk-url], [managed connectors][google-connectors], [connector catalog][google-connector-repo] and [AI Search Console metrics][google-console]. Some Interaction revision header examples are carried forward from 2026-12-06.
- **Google search access and terms, 2026-12-11.** [Custom Search][google-custom], [product update][google-custom-update], [Web Search Service][google-wss], [acceptable use][google-wss-policy], [Gemini API terms][google-terms] and [Cloud terms][google-cloud-terms].
- **Public filings, reviewed 2026-12-11.** [Remedies opinion][google-opinion], [judgment][google-judgment], [Google filing][google-filing], [May status report][google-status-one], [November status report][google-status-three], [November exhibit][google-exhibit] and [scraping dispute docket][google-docket].
- **Literature, 2026-12-11.** [Evidence position][lit-position], [citation evaluation][lit-alce], [generative search verifiability][lit-verifiable], [browsing effort][lit-browse], [multi-step retrieval][lit-frames], [retrieval iterations][lit-loop], [decomposition and reranking][lit-rerank], [diverse rewrites][lit-rewrite], [fresh evidence][lit-fresh], [deep-research factuality][lit-research], [long contexts][lit-long], [passage competition][lit-compete], [per-document reasoning][lit-doc], [evidence-first generation][lit-attribute], [multi-source attribution][lit-provenance], [pooled evidence][lit-pool], [fabricated references][lit-refs], [redundancy][lit-dupes] and [selective diversification][lit-diverse]. Results from these benchmarks motivate experiments here. Their effect sizes have not been measured on our question set.
- **Public comparisons, 2026-12-11 to 2026-12-12.** [Search Index][search-index], [search and fetch comparison for Exa][compare-exa], [search and fetch comparison for Tavily][compare-tav], [multi-step search comparison][compare-multi] and [Google URL overlap comparison][google-overlap].
- **Launch posts, 2026-12-11.** [Web IQ Auto][ms-web-iq] and [AgentCore Web Search][aws-agentcore].

[exa-search]: https://exa.ai/docs/search/best-practices.md
[exa-api]: https://exa.ai/docs/reference/search
[exa-highlights]: https://exa.ai/docs/search/highlights.md
[exa-budget]: https://tpc-search.exa.ai/getting-short-excerpts-from-exa-within-a-token-budget
[exa-demo]: https://demos.exa.ai/tokencalculator/how-it-works
[exa-dynamic]: https://exa.ai/blog/dynamic-highlights
[exa-contents]: https://exa.ai/docs/contents/quickstart.md
[exa-deep]: https://exa.ai/docs/search/deep-search.md
[exa-agent-practices]: https://exa.ai/docs/agent/best-practices.md
[exa-agent]: https://exa.ai/docs/agent/quickstart.md
[exa-pricing]: https://exa.ai/docs/admin/pricing.md
[exa-billing]: https://exa.ai/docs/admin/billing.md
[exa-log]: https://docs.exa.ai/changelog
[exa-schema]: https://exa.ai/docs/exa-spec.yaml
[exa-answer]: https://exa.ai/docs/reference/answer.md
[exa-decisions]: https://exa.ai/docs/search/decisions.md
[exa-decisions-blog]: https://exa.ai/blog/exa-decisions
[par-search]: https://docs.parallel.ai/search/best-practices.md
[par-cli]: https://docs.parallel.ai/integrations/cli
[par-pricing]: https://docs.parallel.ai/getting-started/pricing.md
[par-eval]: https://docs.parallel.ai/search/evaluating-search.md
[par-modes]: https://docs.parallel.ai/search/modes.md
[par-task]: https://docs.parallel.ai/task-api/examples/task-deep-research.md
[par-basis]: https://docs.parallel.ai/task-api/guides/access-research-basis.md
[par-processor]: https://docs.parallel.ai/task-api/guides/choose-a-processor.md
[par-task-practices]: https://docs.parallel.ai/task-api/best-practices.md
[par-spec]: https://docs.parallel.ai/task-api/guides/specify-a-task.md
[par-policy]: https://docs.parallel.ai/resources/source-policy.md
[par-advanced]: https://docs.parallel.ai/search/advanced-search-settings.md
[par-lookback]: https://docs.parallel.ai/search/lookback.md
[par-extract]: https://docs.parallel.ai/extract/best-practices.md
[par-responses]: https://docs.parallel.ai/responses-api/responses-quickstart.md
[par-citations]: https://docs.parallel.ai/responses-api/features/citations.md
[par-compat]: https://docs.parallel.ai/responses-api/openai-compatibility.md
[par-connector]: https://docs.parallel.ai/integrations/mcp/quickstart.md
[par-limits]: https://docs.parallel.ai/getting-started/rate-limits.md
[par-log]: https://docs.parallel.ai/resources/changelog.md
[tav-search]: https://docs.tavily.com/documentation/api-reference/endpoint/search
[tav-extract]: https://docs.tavily.com/documentation/api-reference/endpoint/extract
[tav-research]: https://docs.tavily.com/documentation/api-reference/endpoint/research
[tav-poll]: https://docs.tavily.com/documentation/api-reference/endpoint/research-get
[tav-search-practices]: https://docs.tavily.com/documentation/best-practices/best-practices-search
[tav-research-practices]: https://docs.tavily.com/documentation/best-practices/best-practices-research
[tav-credits]: https://docs.tavily.com/documentation/api-credits
[tav-changelog]: https://docs.tavily.com/changelog
[fc-search]: https://docs.firecrawl.dev/features/search
[fc-search-api]: https://docs.firecrawl.dev/api-reference/endpoint/search
[fc-hl]: https://docs.firecrawl.dev/features/search-highlights
[fc-scrape]: https://docs.firecrawl.dev/features/scrape
[fc-agent]: https://docs.firecrawl.dev/features/agent
[fc-extract]: https://docs.firecrawl.dev/features/extract
[fc-deep]: https://docs.firecrawl.dev/use-cases/deep-research
[fc-billing]: https://docs.firecrawl.dev/billing
[fc-pricing]: https://www.firecrawl.dev/pricing
[fc-log]: https://www.firecrawl.dev/changelog
[brave-context]: https://api-dashboard.search.brave.com/documentation/services/llm-context
[brave-web]: https://api-dashboard.search.brave.com/documentation/services/web-search
[brave-answers]: https://api-dashboard.search.brave.com/documentation/services/answers
[brave-skill-answers]: https://raw.githubusercontent.com/brave/brave-search-skills/main/skills/answers/SKILL.md
[brave-price]: https://brave.com/search/api/
[brave-bench]: https://brave.com/blog/search-api-benchmarks/
[pplx-overview]: https://docs.perplexity.ai/docs/search/overview.md
[pplx-practices]: https://docs.perplexity.ai/docs/search/best-practices.md
[pplx-api]: https://docs.perplexity.ai/api-reference/search-post.md
[pplx-context]: https://docs.perplexity.ai/docs/context/quickstart.md
[pplx-effort]: https://docs.perplexity.ai/docs/agent-api/effort.md
[pplx-agent]: https://docs.perplexity.ai/docs/agent-api/quickstart.md
[pplx-citations]: https://docs.perplexity.ai/docs/cookbook/examples/streaming-citations
[pplx-quote]: https://docs.perplexity.ai/docs/cookbook/examples/decisions-quote-finder
[pplx-pricing]: https://docs.perplexity.ai/docs/getting-started/pricing.md
[pplx-changelog]: https://docs.perplexity.ai/docs/resources/changelog.md
[pplx-migration]: https://docs.perplexity.ai/docs/agent-api/migrate-from-sonar/overview.md
[pplx-evals]: https://github.com/perplexityai/search_evals
[anth-search]: https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool
[anth-fetch]: https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-fetch-tool
[anth-cli]: https://code.claude.com/docs/en/cli-reference
[anth-tools]: https://code.claude.com/docs/en/tools-reference
[anth-env]: https://code.claude.com/docs/en/env-vars
[anth-headless]: https://code.claude.com/docs/en/headless
[anth-pricing]: https://platform.claude.com/docs/en/about-claude/pricing
[anth-research]: https://www.anthropic.com/engineering/multi-agent-research-system
[anth-prompt]: https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices
[anth-result]: https://platform.claude.com/docs/en/build-with-claude/search-results
[oai-search]: https://developers.openai.com/api/docs/guides/tools-web-search
[oai-deep]: https://developers.openai.com/api/docs/guides/deep-research
[oai-cite]: https://developers.openai.com/api/docs/guides/citation-formatting
[oai-config]: https://learn.chatgpt.com/docs/config-file/config-reference
[oai-cli]: https://learn.chatgpt.com/docs/non-interactive-mode
[oai-pricing]: https://developers.openai.com/api/docs/pricing
[oai-astra]: https://developers.openai.com/api/docs/models/gpt-6.3-astra
[oai-retired]: https://developers.openai.com/api/docs/deprecations
[xai-search]: https://docs.grok.com/developers/tools/web-search
[xai-usage]: https://docs.grok.com/developers/tools/tool-usage-details
[xai-citations]: https://docs.grok.com/developers/tools/citations
[xai-xsearch]: https://docs.grok.com/developers/tools/x-search
[xai-price]: https://docs.grok.com/developers/pricing
[xai-multi]: https://docs.grok.com/developers/model-capabilities/text/multi-agent
[google-ground]: https://aistudio.google.com/docs/google-search
[google-price]: https://aistudio.google.com/docs/pricing
[google-models]: https://aistudio.google.com/docs/models
[google-log]: https://aistudio.google.com/docs/changelog
[google-url-context]: https://aistudio.google.com/docs/url-context
[google-deep]: https://aistudio.google.com/docs/deep-research
[google-interactions]: https://aistudio.google.com/api-reference/interactions-api
[google-cloud-ground]: https://docs.cloud.google.com/gemini/platform/models/tools/grounding/grounding-with-google-search
[google-business]: https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/grounding/web-grounding-enterprise
[google-cloud-deep]: https://docs.cloud.google.com/gemini-enterprise-agent-platform/agents/use-deep-research
[google-cloud-price]: https://cloud.google.com/model-garden/pricing
[google-names]: https://docs.cloud.google.com/gemini/platform/name-changes
[google-terms]: https://aistudio.google.com/docs/terms#grounding-with-google-search
[google-cloud-terms]: https://cloud.google.com/terms/service-terms
[google-wss]: https://developers.google.com/web-search-service
[google-wss-policy]: https://developers.google.com/web-search-service/acceptable-use-policy
[google-custom]: https://developers.google.com/custom-search/v1/overview
[google-custom-update]: https://programmablesearchengine.googleblog.com/2026/01/updates-to-our-web-search-products.html
[google-redirects]: https://docs.cloud.google.com/generative-ai-app-builder/docs/grounded-gen
[google-sdk-url]: https://github.com/googleapis/python-genai/issues/1512
[google-sdk-date]: https://github.com/googleapis/python-genai/issues/1207
[google-go-sdk]: https://pkg.go.dev/google.golang.org/genai
[google-parallel]: https://developers.googleblog.com/expanding-choice-in-gemini-enterprise-agent-platform-introducing-grounding-with-parallel-web-search/
[google-connectors]: https://docs.cloud.google.com/mcp/supported-products
[google-connector-repo]: https://github.com/google/mcp
[google-console]: https://developers.google.com/search/blog/2026/12/search-console-api-ai-platforms
[google-filing]: https://www.justice.gov/atr/media/1474416/dl
[google-opinion]: https://www.govinfo.gov/content/pkg/USCOURTS-dcd-1_20-cv-03010/pdf/USCOURTS-dcd-1_20-cv-03010-3.pdf
[google-judgment]: https://www.justice.gov/atr/media/1421546/dl
[google-status-one]: https://www.justice.gov/atr/media/1439461/dl
[google-status-three]: https://www.justice.gov/atr/media/1474346/dl
[google-exhibit]: https://www.justice.gov/atr/media/1474481/dl
[google-docket]: https://www.courtlistener.com/docket/72059948/google-llc-v-serpapi-llc/
[google-overlap]: https://cloro.dev/blog/tavily-vs-google-search/
[lit-position]: https://arxiv.org/abs/2307.03172
[lit-alce]: https://arxiv.org/abs/2305.14627
[lit-verifiable]: https://arxiv.org/abs/2304.09848
[lit-browse]: https://arxiv.org/abs/2504.12516
[lit-frames]: https://arxiv.org/abs/2409.12941
[lit-loop]: https://arxiv.org/abs/2606.21553
[lit-rerank]: https://arxiv.org/abs/2507.00355
[lit-rewrite]: https://arxiv.org/abs/2411.13154
[lit-fresh]: https://arxiv.org/abs/2310.03214
[lit-research]: https://arxiv.org/abs/2506.11763
[lit-long]: https://arxiv.org/abs/2510.05381
[lit-compete]: https://arxiv.org/abs/2611.04169
[lit-doc]: https://arxiv.org/abs/2501.05366
[lit-attribute]: https://arxiv.org/abs/2403.17104
[lit-provenance]: https://arxiv.org/abs/2606.23989
[lit-pool]: https://arxiv.org/abs/2607.10198
[lit-refs]: https://arxiv.org/abs/2604.03173
[lit-dupes]: https://arxiv.org/abs/2608.13956
[lit-diverse]: https://arxiv.org/abs/2610.09412
[search-index]: https://artificialanalysis.ai/agents/search-api
[compare-exa]: https://openbenchmarks.com/multi-turn-company-search/exa-for-research-agents
[compare-tav]: https://openbenchmarks.com/multi-turn-company-search/tavily-for-research-agents
[compare-multi]: https://cloro.dev/blog/web-search-api-benchmark/
[ms-web-iq]: https://techcommunity.microsoft.com/blog/azuredevcommunityblog/web-iq-auto-from-complex-questions-to-cited-evidence/4580111
[aws-agentcore]: https://aws.amazon.com/blogs/machine-learning/introducing-the-web-search-api-on-amazon-bedrock-agentcore/
