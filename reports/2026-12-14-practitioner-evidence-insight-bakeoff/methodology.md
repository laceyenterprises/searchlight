# Methodology: Practitioner evidence for content, knowledge bases and AI agents (2026-12-14)

This study ran the Searchlight insight bench (INS). Every question in the set went to every arm on the same day, with each vendor's request frozen in a profile taken from that vendor's own documentation. One fixed extractor model turned each arm's returned content into atomic claims; claims were pooled and clustered per question; each claim was checked on the page it cites; and a blind judge valued the verified clusters 0-3 against the reader context. The bench's README and provider best-practices page are `docs/insight-bench/` in the Searchlight repository.

## Scoring

- **Strict credit.** An arm earns a cluster only when one of its own claims there is supported by the page that claim cites.
- **Insight** is an earned cluster valued 1-3 (3 decision-changing, 2 new design detail, 1 corroborating); **unique** means exactly one arm earned it.
- **Headroom.** Each question reports the union of distinct verified insights and each arm's share of that union.
- **Citation outcomes.** Uncited is a share of all claims. Unsupported is a share of claims judged on their cited pages. Unverifiable is the share of cited claims whose captures failed. Answer cells explicitly marked as having no citations are counted separately.
- **Intervals.** Counts carry 95% question-bootstrap intervals and the citation rates carry Wilson intervals. The leader is compared with each arm by an exact sign test with Holm adjustment.

## Grading

- Extractor: {'auth_source': 'broker', 'broker_provider': 'redacted-broker-provider', 'harness': 'claude-code', 'kind': 'HarnessJudgeTransport', 'model': 'claude-sonnet-5-5', 'reported_models': ['claude-sonnet-5-5']}; judge: {'auth_source': 'broker', 'broker_provider': 'redacted-broker-provider', 'harness': 'claude-code', 'kind': 'HarnessJudgeTransport', 'model': 'claude-opus-5-5', 'reported_models': ['claude-opus-5-5']}; blinding seed 20261212.
- Method versions — extraction `extract-v2`, render `render-v7`, verify `insight-verify-v4`, report `insight-report-v5`.
- Extraction mode: `per-result`.
- PDF capture uses the optional `pdf` extra. Block, consent, login and near-empty pages (fewer than 500 characters of main text) are recorded as capture failures.
- Google grounding links are captured during grading. The grading record warns after seven days and keeps the final URL when available.
- Claim-pair candidates use lexical overlap, rare terms and shared numbers. Candidate and judged counts record any truncation at the grading call limit.
- Grading spend uses reported extractor and judge tokens and the configured model prices. Missing receipts or prices leave the total unknown.
- Judging payloads carried no arm labels, the value judge saw clusters in a seeded shuffle without URLs, and tested vendors' brand names were redacted from findings.

## Arms

| Arm | Kind | Profile sha256 | Unverified fields |
| --- | --- | --- | ---: |
| brave.answers | answer | `858ebadea2a784d3` | 2 |
| brave.search | results | `ec96428e1d07afdd` | 2 |
| brave.search.split | results | `07878d4d77e217b3` | 2 |
| claude-native.research.cli | answer | `8d45ea6287a7c3fa` | 0 |
| claude-native.search | answer | `dc9f91a930001034` | 2 |
| codex-native.research | answer | `fb40f5c2ed7e0d03` | 3 |
| codex-native.search | answer | `3d021aab47919123` | 2 |
| exa.research.medium | answer | `4af6c959dbb7a1d9` | 1 |
| exa.search | results | `80bc527984bc4ad6` | 2 |
| exa.search.deep | results | `18b3a08c0d3ea8b8` | 1 |
| firecrawl.research.structured | answer | `a2a270e7dcc23f48` | 2 |
| firecrawl.search | results | `8e8ae6d695e515c2` | 1 |
| firecrawl.search.highlights | results | `eef1019c19abd848` | 0 |
| firecrawl.search.loop2 | results | `15f8aa1cf894c300` | 1 |
| grok-native.research | answer | `da72df36b3f7d042` | 0 |
| grok-native.search | answer | `9721a27331b9391f` | 0 |
| parallel.research.pro | answer | `e347356eb305b46d` | 2 |
| parallel.search | results | `88308d01ed23b49e` | 1 |
| parallel.search.fast | results | `7ce93e8b5ea9ffeb` | 1 |
| perplexity.research | answer | `25667a04f6d8ee73` | 4 |
| perplexity.search | results | `7e817e31630bb738` | 2 |
| perplexity.search.context | results | `b0c34be72bbdfb72` | 2 |
| tavily.research.mini | answer | `bc249f62192e419e` | 2 |
| tavily.search | results | `710734f27f7dd41f` | 1 |
| tavily.search.raw | results | `a676f6ea1b4df4ac` | 1 |
| tavily.search.split | results | `9026321c3cbcc28d` | 1 |

Profiles are in [profiles/](profiles/_shared.json) and the question set in [set/](set/practice-research-2026-12.json).

## Caveats

- One run on one day: n = 24 questions at most; treat small gaps as noise.
- The extractor and judges are models; verdicts and values were not checked by hand.
- Strict credit: an arm earns a finding only if its own cited page supports it.
- Arm costs include list-price equivalents for free allowance. Ledger spend uses marginal charges.
- 38 profile fields are unverified against vendor docs; see the profile table.
- 9 arms ran on a subset of questions (brave.answers: 9, claude-native.research.cli: 9, codex-native.research: 9, exa.research.medium: 9, firecrawl.research.structured: 9, grok-native.research: 9, parallel.research.pro: 9, perplexity.research: 9, tavily.research.mini: 9). Their totals cover only those questions; compare per question, and the significance tests use only questions both arms ran.
- 3 cells did not return ok and earn nothing.

## Published data

`data/` holds the run manifest, the spend ledger, the shared query-writer output, every cell's request and metadata, and grading files for claims, clusters, verdicts and values. Items record delivered and kept character counts, clipping and text hashes where available. Claims record source indices, short quotes and quote matches when available, verdicts and capture statuses. Raw vendor responses, raw extractor replies, result text and captured pages stay local. Links to them read *local only*.
