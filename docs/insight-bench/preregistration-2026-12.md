# December 2026 insight study pre-registration

Freeze this matrix, the question sets, request profiles and shared prompts at the study checkout before
the first provider call, including smoke. Save each dry-run plan with its commit and profile hashes.
Record the model each endpoint serves and any dynamic presets. Use the saved shared writer outputs on
resume. November controls use the published writer outputs and request dates. Run each comparison on
one UTC day. Q24 uses the November publication window on both sides of the same-run comparison.

## Question assignments and arms

The search arms use all 24 questions in `software-factories-2026-11`. Research and answer arms use
**Q01, Q02, Q06, Q08, Q11, Q14, Q17, Q22 and Q24**. Native CLI search and `gemini.search` use all 24.
Repeat the live search and research matrix on `practice-research-2026-12`, with the same nine numbered
positions for research. Practice comparisons are exploratory. Both sets ship with the bench.

| Group | Arms |
| --- | --- |
| November search controls | `exa.search.nov26`, `parallel.search.nov26`, `tavily.search.nov26`, `brave.search.nov26`, `firecrawl.search.nov26`, `perplexity.search.nov26` |
| December search | `exa.search`, `parallel.search`, `tavily.search`, `brave.search`, `firecrawl.search`, `perplexity.search` |
| Search variants | `exa.search.deep`, `parallel.search.fast`, `tavily.search.raw`, `tavily.search.split`, `brave.search.split`, `firecrawl.search.highlights`, `firecrawl.search.loop2`, `perplexity.search.context` |
| Research and Answers | `exa.research.medium`, `parallel.research.pro`, `tavily.research.mini`, `firecrawl.research.structured`, `perplexity.research`, `brave.answers` |
| Subscription CLI search | `claude-native.search`, `codex-native.search`, `grok-native.search` |
| Subscription CLI research | `claude-native.research.cli`, `codex-native.research`, `grok-native.research` |
| Gemini, software-factory set only | `gemini.search`, `gemini.research`, `gemini.research.max`, `gemini.research.grounding` |
| HTTP API research, optional, not in this matrix | `claude-native.research`, `claude-native.research.sonnet`, `openai-responses.research`, `xai-grok.research` |

> **Terms gate.** Run an arm only if terms allow the storage, automated grading including source
> verification, and publication the study requires, or if the vendor has given written permission.
> Otherwise show “not run: vendor terms” and cite the reason.

## Confirmatory comparisons

The outcome is the paired difference in per-question weighted strictly verified insight. Use the exact
two-sided sign test on non-ties and Holm correction across these 11 software-factory comparisons at
α = 0.05. Report a seeded 2,000-resample paired bootstrap interval for the total difference. Keep the
full family when an arm is dropped by assigning p = 1 to an untestable comparison. Report every omitted
pair and why. The bench prints the six same-run control pairs. Apply the study-wide correction to
those and the five variant pairs using the question rows from the report.

| December arm | Control | Hypothesis |
| --- | --- | --- |
| `exa.search` | `exa.search.nov26` | In-search text across ten pages increases verified insight. |
| `parallel.search` | `parallel.search.nov26` | Larger excerpts and validated short queries increase verified insight. |
| `tavily.search` | `tavily.search.nov26` | Focused fetch across ten results supplies more verifiable facts. |
| `brave.search` | `brave.search.nov26` | Literal query handling improves verified coverage of named entities. |
| `firecrawl.search` | `firecrawl.search.nov26` | Highlight-first evidence raises verified insight within the same result budget. |
| `perplexity.search` | `perplexity.search.nov26` | Short keywords and candidate backfill raise verified coverage across facets. |
| `exa.search.deep` | `exa.search` | Deep with the shared objective improves verified multi-part coverage. |
| `tavily.search.split` | `tavily.search` | Three facet searches increase distinct verified findings. |
| `brave.search.split` | `brave.search` | Three facet searches increase distinct verified findings. |
| `firecrawl.search.loop2` | `firecrawl.search` | Two or fewer targeted follow-ups add verified findings. |
| `perplexity.search.context` | `perplexity.search` | Named-page fetch adds verifiable detail to snippets. |

Exploratory comparisons cover whether Parallel Fast retains coverage at lower latency and price,
whether Tavily raw Markdown and Firecrawl highlights alone reduce cost per verified finding, and which
research and CLI arms gain verified coverage for their tool use, time and spend. Compare Gemini arms
on matching questions if they run. Measure filter-on versus filter-off for Q24 only as a separately
declared exploratory pilot. A stored-November regrade measures grading effects and supports a
separate drift comparison.

## Grading and budgets

Pin Claude Code with `claude-sonnet-5-5` for the writer and extractor and `claude-opus-5-5` for the
judge. Set the blind seed to **20261212**. The method pins below reflect the implementation and
were all approved by the operator, as recorded under "Amendments before data collection". Use
`writer-v3`, `insight-run-v6`, `insight-native-v2`, `extract-v2` in per-result mode, `render-v7`,
`insight-grade-v1`, `insight-cluster-v6`,
`insight-verify-v4` and `insight-report-v5`. Save the exact supplied and reported model identities and
all method versions. Search uses at most eight claims per result and 60 per cell. Answers use 60.

Cap provider spend at **$185** across the two sets, including smoke. Allocate at most $20 to
software-factory search, $115 to software-factory research, $15 to practice search and $35 to practice
research. Debit any separate smoke spend from the corresponding allocation before setting `--max-usd`.
Use `--arm-cap-multiplier 1.3` with the full question assignment on scale runs and record each arm's
dry-run estimate and cap. The multiplier sets each arm's pre-submission cap at 1.3× its full assigned
estimate and excludes `--arm-max-usd`. Before submission the runner checks the estimate against the
remaining run and arm budgets and any configured per-question cap. It settles each cell from vendor
receipts or priced usage where available. One cell's actual cost can cross a cap. Leave room for
variable charges within the study allocations and report any overshoot. Use broker or account auth
for Claude Code and Codex and the login home for Grok.
Report subscription tokens, tool counts and wall time with $0 marginal API charge. Meter grading
separately under the pinned subscription and record held, estimated, and measured costs.

## Smoke, stopping and reporting

- Smoke Q01 on both sets for each runnable arm before scaling. Require a non-empty result, usable
  citations, more than zero mapped citations in the rendered evidence or extraction, and a cost
  receipt with usage or billable units. Subscription cells need the subscription basis and usage.
  Fix and re-freeze a failed arm before scaling or drop it. If the request changes, document the
  amendment and run smoke again within the same allocation.
- Reuse successful smoke cells only when their inputs, UTC day and method match. Stop at the cap, on
  an ambiguous billed submission, or when a same-day comparison can no longer finish. Keep and report
  partial cells and terminal reasons. Freeze the CLI research budgets in their profiles. Apply the
  CLI turn and wall-clock limits where supported and include all observed tool counts.
- Allow one same-request retry for an empty synchronous search in smoke only, within the arm and
  study allocation. Keep both receipts. Scale empties and refusals count against coverage. Paid
  streamed and asynchronous research submissions get one attempt. Reconcile ambiguous submissions
  before any resumption.
- Report all assigned, attempted, paired and omitted questions, including capped, empty, refused and
  off-day cells. Publish separate uncited, unsupported and unverifiable rates, excerpt and cap
  coverage, per-question and pooled insight, latency, tool calls, billed units and pricing basis.
  Publish sanitized request and method metadata. Keep strict cited-page credit as the headline.

See the [run guide](README.md#run-it) and [fairness rules](provider-best-practices.md#9-fairness-rules).

## Amendments before data collection

- **2026-12-12, proposed by the PR #152 authors.** The pre-spend audit in PR #152 introduced
  `insight-run-v6` and `insight-report-v4`. The `render-v4` pin records the renderer already
  present on `main` before PR #152, from PR #150. On 2026-12-12 at 23:39Z, before paid smoke, the
  operator approved running the study as pre-registered on `main` at that time, which recorded
  these pins with `writer-v2` and `insight-cluster-v3`, and asked for the smoke batch to be checked
  before scaling: "Approved. Let's check the first batch for issues before launching the big
  research study".
- **2026-12-12, shared research brief.** A practice comparison observed fewer searches and page
  actions and shorter answers in the research arm. The brief asked for short findings and left
  search and follow-up implicit. Before paid data collection, we amended the brief to ask all
  research arms to search as needed, read primary sources, run further searches on material gaps
  or conflicts, and give each supported finding the people or entities, event or mechanism, dates,
  numbers and cited page needed to verify it. December research arms use the amended brief.
  November controls retain their archived brief. The report must disclose that December-vs-November
  research deltas include the brief change. The comparisons, method and grader pins, seed, budget
  and stopping rules remain as specified above.
- **2026-12-12, writer limits and Gemini accounting (SLOPT-12).** The paid smoke on Q01 showed
  writer arms losing whole questions to the writer's mechanical limits: the five search arms that
  use the shared query writer failed with `writer_invalid`. An offline writer sweep of both sets
  (48 questions, one attempt plus one correction each, same prompt, model and auth) found that
  `writer-v2` left 15 of 48 questions usable within two attempts. Keeping the compliant phrases
  when at least two comply raised that to 35 of 48, and widening the keyword limit to 3–8 words
  raised it to 42 of 48. Both together left 48 of 48 usable, 46 on the first attempt. The model
  wrote 5 to 7 words per phrase in most replies, and three or four phrases per reply. The pin
  changes from `writer-v2` to `writer-v3`, as updated under "Grading and budgets". The prompt text
  is unchanged and still asks for 3–6 words, and `writer-v3` accepts up to 8, keeps the first
  compliant phrases verbatim, never edits text, and records what it drops. Corrections now name
  the phrase and its position, and a `writer_invalid` cell records the final violation text.
  The same smoke showed Gemini cells booking flat estimates although their usage was returned, and
  the Gemini research cells reporting zero searches. Gemini search is now priced from usage at
  the published `gemini-3.8-flash` rates, including the cached rate, and the Google Search fee
  per call, read from the Gemini API pricing page on 2026-12-12. The pricing page gives no rate
  for the Deep Research agents, so those cells keep their estimate and record the reason. Search
  counts for all Gemini cells come from the usage block's `grounding_tool_count`. No paid study
  data had been collected. On 2026-12-13 at 15:41Z, after the smoke and before any study data was
  collected or graded, the operator approved the changed pins `writer-v3` and, with SLOPT-13,
  `insight-cluster-v4` and `render-v5`: "approve pins".
- **2026-12-12, grading at study scale (SLOPT-13).** The Q01 smoke of the software-factories set
  graded one 34-arm question with the pinned extractor and judge. Extraction finished, but
  clustering did not: one 34-arm question produced 215,663 candidate pairs from 1,462 distinct
  claims, which needed up to 4,314 judge calls on a single thread, and the run was stopped after
  2 h 45 min. The same smoke showed one Perplexity agent cell mapping 0 of 105 inline links,
  because the final message carried markdown links and no annotations, so all 29 of its extracted
  claims lost their citation. We changed the grader before any study data was graded:
  clustering uses IDF-weighted Jaccard, keeps each claim's 8 nearest partners at a similarity of
  at least 0.15, and adds only number anchors shared by at most 6 claims, which bounds the
  candidates at 8 per claim plus those anchors. It judges batches in deterministic parallel rounds
  and checkpoints after every round. The renderer now maps inline markdown links in vendor answers
  that carry no annotations. The cluster pin changes from `insight-cluster-v3` to
  `insight-cluster-v4` and the render pin from `render-v4` to `render-v5`; the pin list in
  "Grading and budgets" is updated. No study data had been graded. The extractor and judge models,
  `extract-v2`, per-result mode and the verify step are unchanged. On 2026-12-13 at 15:41Z, after the smoke and before any study
  data was collected or graded, the operator approved the changed pins `writer-v3` (SLOPT-12) and
  `insight-cluster-v4` plus `render-v5` (SLOPT-13): "approve pins".
- **2026-12-13, full responses kept locally (SLOPT-14).** The smoke found one paid asynchronous
  research cell, a Perplexity agent run at the highest effort that cost $11.60, whose final response
  was 1,009,147 characters, mostly tool traces. The run stored only the first 1,000,000 characters, cut
  mid-JSON, so the final answer message was lost; the renderer fell back to its generic reader and
  grading extracted claims from tool traces. Other agentic research arms can return responses of
  that size, and each such cell is paid and gets one attempt. Every cell now keeps its full response
  locally, by one of two routes. Cells from the general HTTP path (single requests, asynchronous
  research, and the aggregate of a split search) write a response over 1,000,000 serialized
  characters, uncut, to a gzip file beside the cell, and the cell holds a small stub with the file
  name, sha256 and size. Cells that return before that size check keep the full response inline in
  the cell file at any size: streamed Anthropic cells (through `anthropic_cell`) and native
  harness cells. One loader reads either form back and refuses a missing or altered gzip file.
  Responses remain local only, and the gzip files are never published. This changes storage, not the method: the grading pins, render
  rules, prompts and models are unchanged, and the only pin that changes is the HTTP receipt
  version, from `insight-http-v1` to `insight-http-v2`. A legacy cell with a cut response is
  rendered as "answer unavailable: receipt truncated", flagged `truncated_receipt`, and its claims
  are not extracted. The lost smoke cell is reported as a smoke receipt whose answer is
  unavailable.
- **2026-12-13, clustering by representatives (SLOPT-15).** The Q01 smoke of the
  software-factories set graded one 34-arm question under `insight-cluster-v4`: 1,605 claims, 6,581
  candidate pairs and 1,617 judged pairs. The judge's equivalence calls held up on inspection, but
  v4 merged by the transitive closure of pairwise "same" verdicts. With about 30 arms restating the
  same dozen facts, that closure percolated and produced one cluster of 1,286 of 1,605 claims
  across all 34 arms, mixing plainly distinct findings. The next largest cluster had 20 claims. The
  published November study (150 to 310 claims per question) had largest clusters of 3 to 29, so
  scale caused the collapse. The loss was precision, not recall: in a measured sample, only 3 of
  108 judged-equivalent pairs that v4 never proposed ended in different clusters. We changed the
  grader before any study data was graded. Each cluster now has a representative claim, and two
  clusters merge only when the judge says their two representatives are equivalent, so a chain of
  pairwise paraphrases no longer joins its ends. The merged cluster keeps the representative of the
  larger cluster, with ties going to the lower claim index. Candidate pairs, still from the v4
  generator and unchanged, are processed in descending similarity in place of a seeded shuffle.
  Each round maps its candidates to their current representative pairs, skips same-cluster and
  already-judged pairs, judges the rest concurrently and applies merges in candidate order,
  re-queuing a candidate whose representative was absorbed. The judge prompt, extraction, verify,
  value and report steps are unchanged. The cluster pin changes from `insight-cluster-v4` to
  `insight-cluster-v5`; the pin list in "Grading and budgets" is updated. No study data had been
  graded. On 2026-12-13 at 16:24Z, before any study data was collected or graded, the
  operator approved the changed pin `insight-cluster-v5`: "approve cluster-v5".
- **2026-12-13, merge probe in clustering (SLOPT-18).** The operator validated
  `insight-cluster-v5` on an offline sample of the 34-arm smoke question (1,565 claims, Opus
  judge). The largest cluster fell from 82% of claims under v4 to 11.4%, so the fix for long chains
  worked. But 17.7% of within-cluster pairs were judged different facts, concentrated in three broad
  clusters (140, 159 and 96 claims) at 50%, 22% and 21%; the other clusters were 0 to 5%, about the
  judge's own noise. In the worst cluster the surviving representative was judged equivalent to only
  22 of 40 sampled members, so the cause is the merge history, not a lenient judge. v5 merges two
  clusters when their representatives are equivalent, but the absorbed cluster's other members are
  never compared with the surviving representative: a member joined because it matched its own
  representative, and that representative then matched another. In addition, 13.6% of equivalent
  candidate pairs were left in different clusters. Specific details, such as a stopping rule or named
  principles, were folded into a broad summary cluster and earned no separate credit, which biases the
  benchmark against depth. The grader now adds a merge probe. A merge of cluster Y into the cluster
  whose representative survives applies only if the surviving representative is also judged equivalent
  to up to two other members of Y, the members least similar to it by the candidate-pair measure (ties
  to the lower claim index). A Y with no other member needs no probe, and a blocked merge is recorded
  with its verdicts cached. Probes use the same blinded `EQUIVALENT` payload and batch size, in a
  second phase of each round. Candidate order, representatives, the verdict cache, re-queuing,
  checkpoints and resume are unchanged. A stricter `EQUIVALENT` prompt was tested and rejected: it
  rejected obvious paraphrases (40 of 40 fell to 25 of 40 in a clean cluster) and kept only 62.5% of
  genuine equivalences. The `EQUIVALENT` prompt is therefore unchanged. The cluster pin changes from
  `insight-cluster-v5` to `insight-cluster-v6`; the pin list in "Grading and budgets" is updated. A
  merge is also refused while any cached verdict says the surviving representative differs from a
  current member of the absorbed cluster; this correction was made before any v6 output was produced.
  No study data had been collected or graded. The v6 validation on the smoke question (same 1,565
  claims, only the clustering changed) measured within-cluster pairs judged different at 5.3% (v5:
  17.7%) and judged-equivalent candidate pairs left in different clusters at 17.4% (v5: 13.6%). On
  2026-12-13 at 21:07Z, before any study data was collected or graded, the operator approved the changed
  pin: "approve cluster-v6".
- **2026-12-13, Perplexity research arm swap.** The Q01 smoke measured `perplexity.research.ultra`
  (Agent API, effort `ultra`) at $5.28 on software-factories Q01 and $11.60 on practice Q01,
  against a $1.50 per-question estimate. At the mean of $8.44 per question, its 18 research cells
  would cost about $152, which exceeds the entire research allocation ($115 + $35 = $150). Under
  the smoke rule, the research group uses `perplexity.research` (Agent API, effort `high`) in
  place of `perplexity.research.ultra`, and the "Question assignments and arms" table is updated.
  The new arm gets its own Q01 smoke on both sets before scaling. The ultra smoke cells and their
  costs remain reported as smoke receipts. The comparisons, other arms, pins, seed, budget and
  stopping rules are unchanged.
- **2026-12-13, render and report version corrections.** PR #157 changed rendered CLI URL
  punctuation and spacing between Anthropic text blocks under the old `render-v5` pin.
  `render-v6` records those changes, preserves adjacency after opening punctuation, and
  separates words across blocks after closing parentheses, braces, and percent signs.
  Existing grading trees retain their renderer pin. Use a new tree to regrade stored answers.
  `insight-report-v5` records the exclusion of incomplete grading from score denominators and
  the marginal-spend disclosure for cells with free allowances. On 2026-12-13 at 20:00Z, before
  any study data was collected or graded, the operator approved the changed pins `render-v6` and
  `insight-report-v5` and the `tavily.search.split` estimate correction: "approve render-v6,
  report-v5 and the tavily estimate fix".
- **2026-12-13, profile receipt corrections from PR #157.** The `tavily.search.split` estimate
  now reserves $0.016 for the shared Extract step once per question. Each of its three searches
  reserves $0.016, for a total of $0.064 per question, previously $0.096. The 1.3× cap for a
  24-question assignment is $1.9968 per set, previously $2.9952. The request is unchanged.
  The profile digest changed from `93b69b6080808f6ba66e3bbb5374ee837a3b26b830b2e0a36040b69000580d74`
  to `9026321c3cbcc28d3048dc4c08550ffcbf60b4be6ee31c3b41112ffda60eb7f5`.
  The `perplexity.research.ultra` profile notes now describe the estimate and the unpinned
  search type for the ultra preset. Its $1.50 estimate and request are unchanged, and the
  arm remains subject to the swap above. The profile digest changed from
  `4580872e4a85dccce449bcc7f3c7f9fdd86a3f5fe5a767ae3683fca3ac0a1736`
  to `f47a9de2ae35aee236b75dda7f737bc078681bc3834b7ede231ae7cb26c11aec`.
  The [refreshed dry-run plans](dry-run-profile-corrections-2026-12.json) record the Tavily
  full assignments and the Perplexity ultra Q01 smoke scopes on both sets. Use the original
  checkout to read or resume a saved run pinned to a prior profile digest.
- **2026-12-13, Tavily citation numbering and plain-http page capture (SLOPT-21).** The final Q01
  smoke found two defects before any scale run. First, `render-v6` mapped each inline `[n]` in a
  Tavily research report to `sources[n-1]` of the response's `sources` array, but the report's
  numbers refer to the numbered list it ends with (a `Sources` heading followed by lines such as
  `[4] https://...`), and that list is in a different order. In one stored practice cell the report
  cites facts about one publisher's AI tool as `[4]` and `[5]`; in the report's list those are that
  publisher's articles, but positions 4 and 5 of the array are other pages, so the claims were
  credited to an unrelated page and 14 of 17 claims were judged unsupported. In a software-factories
  cell the two orders agree up to `[8]` and then diverge. `render-v7` maps each inline number to the
  report's list when the content has one, falls back to the `sources` array only for a number the
  list lacks or when there is no list, and lets the list win where the two disagree. The render
  metadata records `citations_from_list`. Every other renderer's output is unchanged, checked
  against the stored renderer fixtures. Second, the page capture refused every `http://` URL before
  fetching, so each such citation was recorded as `capture_failed: fetch_failed` and its claims
  earned no credit under strict credit. One search vendor returns `http://` URLs for pages served
  over HTTPS. In the smoke, all 19 claims lost this way belonged to that vendor's two search arms,
  for pages other arms were credited for (for example, one `http://` page answers 301 to its
  `https://` address). `insight-verify-v3` fetches the `https` URL with the same host, path and
  query, with a port only when a non-default one was cited. It never fetches plaintext, keeps the
  HTTPS and public-address checks on every hop, and records the URL fetched in `resolved_url`. It
  also retries an HTTP 429 once after the `Retry-After` wait, capped at 8 seconds and 4 when the
  header is absent or unreadable, and records a second 429 as `http_429`. The capture user agent is
  unchanged, and there is no browser impersonation or paid fetch fallback. Verify records now carry
  the version in what decides reuse, so a regrade under v3 does not reuse v2 records. The pin list
  in "Grading and budgets" changes `render-v6` to `render-v7` and `insight-verify-v2` to
  `insight-verify-v3`. No study data had been collected or graded. `render-v7` was approved by the
  operator together with `insight-verify-v4` (see the SLOPT-22 amendment); `insight-verify-v3` was
  superseded by v4 before any use.
- **2026-12-13, page-capture defects that made readable pages unverifiable (SLOPT-22).**
  Regrading the four smoke runs found five defects in the page capture, each of which marked a page
  that a reader without JavaScript can read as unverifiable, so the arm that cited it earned no
  credit under strict credit. (1) The capture upgraded a cited URL to `https` but refused any
  redirect hop whose target was `http://`, for example a trailing-slash redirect from
  `https://host/a/b` to `http://host/a/b/` while `https://host/a/b/` answers 200. One such page
  carried 30 claims. `insight-verify-v4` rewrites every redirect target to `https` before the next
  hop, never fetches plaintext, and keeps the HTTPS, credential and public-address checks on every
  hop and the limit of 5 redirects. (2) The text extractor skipped `<noscript>` content, but some
  pages render with JavaScript and keep the whole article there. One such page, about 9,400
  characters of article text, carried 16 claims. When a page's readable text is `near_empty`, the
  capture now extracts again with `<noscript>` content included and uses that text if it is
  captured; a page that already captured keeps byte-for-byte the same text. (3) A page that is only
  a redirect stub, an HTML meta refresh plus a script redirect with no prose, was recorded as
  `near_empty` although its target serves the full article. One such page carried 16 claims. When
  an HTML page is `near_empty` and has an active meta refresh of at most 5 seconds with a URL, the capture
  follows that URL as one more redirect hop (resolved against the page, upgraded to `https`,
  counted against the same limit of 5, same checks) and records the final URL in `resolved_url`.
  Refresh tags inside templates are inert. No script is run or parsed. (4) The PDF reader is the optional `pdf` extra. Without it every
  cited PDF was recorded as `pdf_unreadable` and nothing said why, and PDF bytes were read under the
  2,000,000-byte limit sized for HTML, so a normal 2.9 MB paper was refused. Insight `grade` and
  `regrade` now stop with an error naming the `pdf` extra when the reader cannot be imported, and
  record the reader and its version in the grading metadata. A missing reader inside the capture is
  `pdf_reader_missing`. PDFs, declared or recognised by their `%PDF-` header, are read up to
  20,000,000 bytes; a larger one is `pdf_too_large`. Extracted text stays capped at 2,000,000
  characters, and HTML and text keep the 2,000,000-byte limit. That limit also applies to
  recognizable HTML that has no declared type and mentions `%PDF-`. (5) Some hosts answer automated
  requests with a bot-challenge page sent as 429 (or another error status) and marked with a
  response header, `x-vercel-mitigated: challenge` or `cf-mitigated: challenge`. The 4-second retry
  added for rate limits got the same challenge and recorded `http_429`, which suggests a rate
  limit. A response carrying either marker is now recorded as `bot_challenge` at once, before
  following a redirect or retrying, whatever its status code. Other 429s keep the single retry. The capture user agent is
  unchanged, there is no browser impersonation, JavaScript execution or paid fetch fallback, and a
  challenge or a 403 is not retried or worked around. Pages captured under `insight-verify-v3` are
  captured again under v4, because verify records and page captures are reused only when their
  version matches. The pin list in "Grading and budgets" changes `insight-verify-v3` to
  `insight-verify-v4`. No study data had been collected or graded. Regrading the four smoke runs with only capture and
  verification changed (same 2,987 claims) moved supported from 82.2% to 85.5%, unsupported from
  8.2% to 8.4%, and unverifiable from 9.5% to 6.1%. On 2026-12-14 at 04:23 UTC, before any study
  data was collected or graded, the operator approved `render-v7` and `insight-verify-v4`:
  "approve render-v7 and insight-verify-v[4]" (the final character of the message was lost in
  transmission; v4 was the only verify pin pending).
- **2026-12-14, transient capture and judge failures are retried and classified (SLREL-01).**
  Grading on a heavily loaded host lost work that a quiet host does not lose: a page fetch that
  failed for any reason other than an HTTP status was recorded as `fetch_failed` with its cause
  dropped, a slow interpreter start-up counted against the fetch deadline, a judge call that timed
  out ended its question, and nothing paused for host load. Page failures are now typed
  (`tls_error`, `connection_failed`, `blocked_address`, `source_too_large`, `fetch_timeout`,
  `capture_worker_failed`, `capture_worker_timeout`), the fetch deadline starts when the capture
  process is ready, transient failures are retried up to twice more and swept once at the end of
  grading, a judge call on a subscription harness that times out or fails gets one more attempt,
  and an optional `--max-load` makes workers wait for a quieter host. The captured text, the
  fetch, the parser, the size limits and the verdict rules are unchanged, and a page that
  captured before captures to the same text now. No pin changed: `insight-verify-v4`, `render-v7`
  and the report and grading versions are as approved. When the fix merged at 07:57Z, stage A
  of both sets had been collected starting at 05:14Z and test-graded from 05:57Z to 06:49Z under
  the frozen collection commit, and stage B was collecting (corrected at close: 2026-12-15).
  The data remain valid because no pin changed.

## Amendments during data collection

- **2026-12-14, Grok CLI model id (GROKMODEL-01).** The Grok CLI arms pinned `grok-build`, which the
  Grok CLI now rejects as an unknown model id, so no Grok cell could run. Both Grok CLI arms now
  request `grok-4.6`. Data collection for the other arms had begun on 2026-12-14 from the frozen
  commit; no Grok cell had been collected or graded. Other arms, pins, seed, budgets and
  comparisons are unchanged. The Grok cells run from a clean checkout of the commit that merges this
  amendment. Every other arm keeps the earlier frozen commit, and the report names both commits.
  On 2026-12-14 at 14:58Z, before any Grok cell was collected, the operator approved the change:
  "approve grok model grok-4.6".
- **2026-12-14, Grok CLI output capture (GROKCAPTURE-01).** The first Grok Q01 smoke cell recorded an
  empty result, although the CLI completed the task. The pinned Grok CLI emits whole-message events,
  and the cell read only streaming events. The cell now reads the whole-message format. The Grok
  request (model, tools, limits, brief, argv) is unchanged. Under the smoke rule, the arm is fixed and
  re-frozen, and the Grok cells run from a clean checkout of the commit that merges this fix instead
  of the GROKMODEL-01 commit. Q01 is smoked again on both sets before scaling. The one empty cell is
  re-collected, as the rerun rule does for empty cells. No Grok cell had been graded. Every other arm
  keeps the frozen commit, and the report names the commits.
- **2026-12-14, Grok search page reads and turn count (GROKCAPTURE-02).** The repeated Grok Q01
  smoke cell had a full answer but failed the isolation check. The Grok CLI sometimes reports pages
  its search backend opens as calls named "Web search:", which the cell treated as a foreign tool.
  The cell now counts those page reads as fetches and takes the turn count from the CLI's own
  `num_turns`. The Grok request is unchanged. Under the smoke rule the arm is fixed and re-frozen
  again, and the Grok cells run from a clean checkout of the commit that merges this fix. Q01 is
  smoked again on both sets before scaling. Correction to the GROKCAPTURE-01 entry: the rerun rule
  keeps empty and failed cells as complete, so it does not re-collect them. Instead, the invalid Grok
  smoke cells are moved out of the run directory before re-collection. They are kept, and the report
  lists them. No Grok cell had been graded. Every other arm keeps the frozen commit, and the report
  names the commits.
- **2026-12-14, Grok tool-catalog lookup (GROKCAPTURE-03).** The repeated Grok research Q01 smoke cell had a full answer but failed the isolation check, because the model called the Grok CLI's built-in tool-catalog lookup (`search_tool`). The CLI always offers that lookup, and it reads neither the web nor files. The cell now records such calls as harness meta (`harness_meta_calls`), and they are not counted as searches or fetches. A tool the lookup leads to still has to be one of the two web tools, or the cell fails isolation as before. Failed cells now name the foreign tools. The Grok request is unchanged. The search arm had already passed its Q01 smoke under GROKCAPTURE-02 and is collected from that commit. The research arm is fixed and re-frozen, runs from the commit that merges this fix, and is smoked again on Q01 for both sets before scaling. The report names each commit.
- **2026-12-14, grading writer fix (GRADESURROGATE-01).** A grade run stopped while saving a verify
  page that held unpaired UTF-16 surrogate code points, which UTF-8 cannot encode. The shared JSON
  writer now replaces such code points with U+FFFD. Files without them are written exactly as before,
  so all earlier grading files stay valid and are reused. No grading method, prompt, model, pin or
  version changed. Grading resumes from a clean checkout of the commit that merges this fix, and the
  report names that commit.

- **2026-12-14, captured pages cleaned in memory (GRADESURROGATE-02).** GRADESURROGATE-01 cleaned
  the saved copy of a page but not the copy grading used in the same run, so the verify step could
  still stop on a freshly captured page with unpaired surrogates. A rerun read the clean saved copy
  and continued, so no grading result depended on the raw text. Captured pages are now cleaned
  before use. Clean pages, and pages already saved, have the same digest as before, so no saved
  verdict changes. No grading method, prompt, model, pin or version changed.

- **2026-12-14, bench guards after the study (BENCHGUARD-01).** Four behaviours that the 2026-12 study handled by hand are now in the bench: collectors wait for a busy run lock; an interrupted subscription-billed cell is archived and collected again on resume; broker auth needs an explicit Claude account; and a subscription usage limit stops a grade cleanly for a later resume. This study's data were collected and graded before this change. The manual equivalents it used are listed in the study report.

## Deviations recorded at close

- **2026-12-15, arm caps in stages A and B.** Both stages used the runner default of twice the
  estimate on the partial research assignment (Q01, Q02 and Q06). In both sets the cap skipped
  `brave.answers` Q06 before submission. The runner leaves `skipped_cap` cells eligible for
  collection, so stage C collected them. Stage A and B spend was within the planned caps based on
  1.3× the full assignment estimate. Stage C and later runs used the planned rule, with the
  arm-specific amendments below.
- **2026-12-14, cap amendment.** Measured charges exceeded the profile estimates, so the 1.3×
  caps skipped `gemini.search` Q19–Q24 in the software-factory set and `brave.answers` Q11, Q14,
  Q17, Q22 and Q24 in both sets. At about 14:50Z the operator approved the change with
  "approve cap amendment". The runner collected the skipped cells from the same frozen commit
  with raised caps for those two arms only. Total study spend stayed within the $185 budget.
- **2026-12-14, grounding cap amendment.** The same cap rule skipped `gemini.research.grounding`
  Q22 and Q24 in the software-factory set. At 18:23:53Z the operator approved the change,
  "approve grounding cap amendment". The runner collected those cells from the same frozen
  commit with a raised cap for that arm only.
- **2026-12-15, Gemini cost basis.** The ledger books the Gemini research arms at their profile
  estimates. During collection the vendor's prepaid balance fell by less than the ledger booked
  for Gemini over the same period. The study uses the ledger figures as an upper bound. Vendor
  usage can lag, so the balance readings document a difference in accounting basis. The
  software-factory `gemini.research` Q01 cell hit a vendor resource-exhausted error in stage A
  and is reported as failed under the completion rule.
- **2026-12-15, reuse of test grading and captures.** Final grading resumed a copy of the stage A
  and B test-grade tree with the same pins, seed and per-result extraction. It reused the frozen
  collection commit's extraction and verification for the first questions. The captured text
  and page digests for those pages are byte-identical under the SLREL-01 grading code.
- **2026-12-15, grading code commits.** `dad8a42` (PR #171) graded the early software-factory pass.
  `3e9a96e` (PR #177), which includes the judge-transport change in `7e37258` (PR #172), graded
  the practice fold-in pass up to the first usage-limit stop. `8e93f93` (PR #178) graded all
  subsequent passes. The pins, seed and method versions stayed the same.
- **2026-12-14, grading subscription account.** Grading moved to a second subscription account at
  14:52:52Z after the operator chose to keep one free for other work. The operator's instruction
  was "grade on corp (copy tree)". The grading tree kept the earlier request identity in its
  history, with the time and reason for the change. The pinned models, seed and method versions
  stayed the same.
- **2026-12-15, usage-limit stops.** The subscription hit its usage limit at the start of the
  software-factory fold-in, before it saved any extraction, and again during the practice judge
  stage. Grading resumed from checkpoints. The practice pass kept saved judgments and redid the
  remaining judgments after the reset. The BENCHGUARD-01 entry describes the guard added in PR #179.
- **2026-12-15, Grok collection commits and superseded cells.** Practice search Q02–Q12 used
  `f4c8956` (PR #175). All other Grok cells used `9b67c86` (PR #176). The latter change affects only
  cells that call the tool-catalog lookup and leaves the passing cells from PR #175 unchanged.
  The runner set aside and recollected a practice search cell from PR #174, a practice search
  smoke cell from PR #175, and a practice search cell and a practice research smoke cell affected
  by the defect addressed in PR #176. It also set aside and recollected a practice search cell
  interrupted by an operator stop. The superseded cells were kept.
- **2026-12-15, grading pass stopped before clustering.** A software-factory pass stopped before
  clustering because adding the Grok claims would invalidate every question's cluster digest.
  The digest covers all claims for the question. The final clusters come from one pass over all
  claims.
- **2026-12-15, grading cost is a lower bound.** The grade records priced usage reported by the
  model transports in the cumulative meter saved with the grading tree. Usage-limit attempts
  without reported usage add no priced cost. Usage from a stopped pass is included only to the
  extent its meter was saved and carried forward. Recomputing clusters after the Grok fold-in does
  not subtract earlier calls already in that meter.
- **2026-12-15, quote matches for answers.** `quote_found` is informational and is false by design
  for answer-kind claims. The grader looks for the quote in the cited source text, while the
  extractor quotes the answer passage. Support verdicts come from verification against the
  cited page.
- **2026-12-15, Gemini answer arms and strict credit.** The Gemini answer arms yielded more
  unsupported claims than other answer arms. A sample showed loose grounding attribution.
  The captures and citation mappings led to on-topic pages whose cited passages did not state
  the synthesized claims. The report discusses this finding under strict credit.
- **Software-factory grading at publication.** The software-factory grade was still in progress
  when the practitioner study was published. Its pins, seed and method versions are the same.
  Its completion and publication will be recorded when that study is published.
  (updated at the software-factory close, 2026-12-19: grading finished on 2026-12-19 at 13:59Z under the
  GRADESURROGATE-02 merge, `8e93f93`, with the same pins, seed and method versions; the deviations below
  record how it got there).

### Software-factory close (2026-12-19)

- **2026-12-15, grading moved back to the first subscription account to finish the set.** Work
  through 05:53:52Z ran on the second subscription account, which reached its weekly usage limit.
  After the operator approved "finish SF on personal (copy tree)" at 05:58:55Z, the remaining
  grading was copied to a new tree and resumed on the first subscription account. The harness,
  models, method versions, seed and caches stayed the same.
- **2026-12-15, grading stopped at the reserved floor and moved back.** At about 08:40Z grading
  stopped at the usage floor the operator had reserved on the first subscription account for
  other work. The grading tree was copied again and grading continued on the second subscription
  account after its weekly reset under the standing decision "grade on corp (copy tree)" recorded
  above. The grading tree's request-identity history records all three switches with their times
  and reasons.
- **2026-12-17, sign-in renewal delayed the resume.** The planned resume after the weekly reset
  failed because sign-in on the second subscription account needed attended renewal. Grading
  waited until the operator signed in on 2026-12-19 and resumed from saved checkpoints at 05:42Z.
  No grading work ran while it waited.
- **2026-12-19, an operator-side watchdog stopped a healthy run.** At 07:06:58Z the watchdog
  stopped grading while it was waiting for host load to fall, after verification had finished
  and most judge questions had been saved. Saved judgments were kept. Grading resumed at 13:15Z
  from checkpoints with the same pins, models, seed and caches and finished at 13:59Z. The
  watchdog's stall window was lengthened afterwards.
- **2026-12-19, published bundle placeholder.** The published bundle differs from the graded
  output in five files. One deployment-specific routing identifier was replaced with the
  placeholder `redacted-broker-provider`. No numbers changed.
- **2026-12-19, published as archives.** Like the practitioner study, the software-factory
  bundle is stored as archives in the repository and unpacked by the Pages build. The archives
  hold the bundle byte for byte against its manifest.

### Practitioner grounding addition (2026-12-20)

- **2026-12-20, Gemini grounding added to the practitioner set.** The arm table assigns the Gemini
  arms to the software-factory set only. After both studies were published, the operator approved
  adding `gemini.research.grounding` to the practitioner set at 04:16:16Z with "add grounding to the PR study".
  The arm ran on the nine research questions only, with the same profile and frozen collection
  commit as the rest of the collection and the runner default cap of twice its estimate. No other
  Gemini arm was added to this set.
- **2026-12-20, collected six days after the rest of the set.** The other practitioner cells were
  collected on 2026-12-14. These nine were collected on 2026-12-20. Answers to questions about recent
  events can differ with the collection date.
- **2026-12-20, regraded with the new arm.** The practitioner grade was rerun on the second
  subscription account with the same harness, models, method versions, seed and caches. Saved
  extractions for the existing cells were reused. Only the new cells were extracted. Pages whose
  capture had failed in the first grade were retried, and three now loaded. That settled claims
  which previously had no verdict. A question whose supported claims change is judged again as a
  whole, so the nine research questions and two search-only questions (Q10 and Q16, where the
  retried pages added supported claims) were re-judged. A fresh judging pass re-scores every
  claim in the question, so other setups' scores in those eleven questions can differ from the
  first publication. The other thirteen questions are unchanged. No verdict changed on any page
  that had loaded in the first grade.
- **2026-12-20, republished.** This bundle replaces the practitioner bundle first published in
  #186. The earlier bundle stays in the repository history. It carries the same placeholder
  substitution as the first publication and is stored as archives the same way. Practitioner
  comparisons remain exploratory.

### Publication correction (2026-12-21)

- **2026-12-21, corrected the December 19 archive description.** The repository stores the
  published graded bundle as archives. The December 19 entry overstated the verification by
  claiming byte-for-byte agreement with the manifest. The published files include the provider
  placeholder described in the preceding December 19 entry.

### Limitations

- **2026-12-15, evidence yield.** The primary outcome measures the yield of distinct verified
  claims. The strongest result-list arms reach the per-result and per-cell extraction limits
  specified above for `extract-v2`, compressing differences among them. An answer-kind arm returns
  one synthesized report with fewer distinct claims and scores lower on yield by construction.
  This study leaves synthesis, coverage of the question and calibration ungraded. A report-quality
  rubric is future work and would be pre-registered separately.
