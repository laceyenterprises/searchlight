# Persona research bake-off · synthetic-study

Observed 2026-12-07 UTC. Each task family has its own ranking and 95% bootstrap ranges.

[Dashboard](dashboard.html) · [Summary data](summary.json) · [Selected recipe](recipe.yaml) · [Methodology](methodology.md) · [Reproduce](reproduce.md)

Grading basis: paid API calls charged to the study ledger. The judge ran `gpt-4.1-mini-2025-04-14` on the paid API (14 recorded attempts, 14 accepted answers). The extractor ran `gpt-4.1-mini-2025-04-14` on the paid API (1 recorded attempt, 1 accepted answer). Dollar totals include only API calls.

## Discovery

**Verified relevant voices per persona.** Top ranges overlap for exa.people, recipe.default.

| Rank | Arm | Score (95% range) | Graded / partial / ungraded | Traps |
| --- | --- | --- | --- | --- |
| 1 | `exa.people` | 3.00 (3.00–3.00) | 1 / 0 / 0 | — |
| 1 | `recipe.default` | 3.00 (3.00–3.00) | 1 / 0 / 0 | — |
| 2 | `exa.search` | 1.00 (1.00–1.00) | 1 / 0 / 0 | — |

| Measure | Arm | Score (95% range) |
| --- | --- | --- |
| Cost per correct answer | `exa.people` | $0.343 ($0.343–$0.343) |
| Follower tier spread | `exa.people` | 3.00 (3.00–3.00) |
| Followers 100k to 1m | `exa.people` | 1.00 (1.00–1.00) |
| Followers 10k to 100k | `exa.people` | 1.00 (1.00–1.00) |
| Followers 1m plus | `exa.people` | 0.00 (0.00–0.00) |
| Followers below 10k | `exa.people` | 1.00 (1.00–1.00) |
| Followers unknown | `exa.people` | 0.00 (0.00–0.00) |
| Profile verification | `exa.people` | 100.0% (100.0%–100.0%) |
| Relevance | `exa.people` | 3.00 (3.00–3.00) |
| Unique relevant voices | `exa.people` | 2.00 (2.00–2.00) |
| Unique verified voices | `exa.people` | 2.00 (2.00–2.00) |
| Cost per correct answer | `exa.search` | $1.020 ($1.020–$1.020) |
| Follower tier spread | `exa.search` | 1.00 (1.00–1.00) |
| Followers 100k to 1m | `exa.search` | 0.00 (0.00–0.00) |
| Followers 10k to 100k | `exa.search` | 1.00 (1.00–1.00) |
| Followers 1m plus | `exa.search` | 0.00 (0.00–0.00) |
| Followers below 10k | `exa.search` | 0.00 (0.00–0.00) |
| Followers unknown | `exa.search` | 0.00 (0.00–0.00) |
| Profile verification | `exa.search` | 50.0% (50.0%–50.0%) |
| Relevance | `exa.search` | 3.00 (3.00–3.00) |
| Unique relevant voices | `exa.search` | 0.00 (0.00–0.00) |
| Unique verified voices | `exa.search` | 0.00 (0.00–0.00) |
| Cost per correct answer | `recipe.default` | $0.343 ($0.343–$0.343) |
| Follower tier spread | `recipe.default` | 3.00 (3.00–3.00) |
| Followers 100k to 1m | `recipe.default` | 1.00 (1.00–1.00) |
| Followers 10k to 100k | `recipe.default` | 1.00 (1.00–1.00) |
| Followers 1m plus | `recipe.default` | 0.00 (0.00–0.00) |
| Followers below 10k | `recipe.default` | 1.00 (1.00–1.00) |
| Followers unknown | `recipe.default` | 0.00 (0.00–0.00) |
| Profile verification | `recipe.default` | 100.0% (100.0%–100.0%) |
| Relevance | `recipe.default` | 3.00 (3.00–3.00) |

Recipe union — `exa.people`, `brave.search`.

## Reach and cadence

**First-party accuracy.** recipe.default leads.

| Rank | Arm | Score (95% range) | Graded / partial / ungraded | Traps |
| --- | --- | --- | --- | --- |
| 1 | `recipe.default` | 100.0% (100.0%–100.0%) | 1 / 0 / 0 | — |
| 2 | `exa.people` | 0.0% (0.0%–0.0%) | 1 / 0 / 0 | — |
| 2 | `exa.search` | 0.0% (0.0%–0.0%) | 1 / 0 / 0 | Name-alike or mismatched account (1), Repost in original-post results (1), Year-like follower count (1) |

| Measure | Arm | Score (95% range) |
| --- | --- | --- |
| Consensus cost per correct answer | `exa.people` | Ungraded |
| Leave-one-out consensus coverage | `exa.people` | 0.0% (0.0%–0.0%) |
| Field coverage | `exa.people` | 10.0% (10.0%–10.0%) |
| First-party cost per correct answer | `exa.people` | Ungraded |
| First-party coverage | `exa.people` | 10.0% (10.0%–10.0%) |
| Public-page cost per correct answer | `exa.people` | Ungraded |
| Public-page coverage | `exa.people` | 0.0% (0.0%–0.0%) |
| Staleness days | `exa.people` | 0.00 (0.00–0.00) |
| Consensus cost per correct answer | `exa.search` | Ungraded |
| Leave-one-out consensus coverage | `exa.search` | 0.0% (0.0%–0.0%) |
| Field coverage | `exa.search` | 10.0% (10.0%–10.0%) |
| First-party cost per correct answer | `exa.search` | Ungraded |
| First-party coverage | `exa.search` | 10.0% (10.0%–10.0%) |
| Public-page cost per correct answer | `exa.search` | Ungraded |
| Public-page coverage | `exa.search` | 0.0% (0.0%–0.0%) |
| Staleness days | `exa.search` | 0.00 (0.00–0.00) |
| Consensus cost per correct answer | `recipe.default` | Ungraded |
| Leave-one-out consensus coverage | `recipe.default` | 0.0% (0.0%–0.0%) |
| Field coverage | `recipe.default` | 10.0% (10.0%–10.0%) |
| First-party cost per correct answer | `recipe.default` | $1.000 ($1.000–$1.000) |
| First-party coverage | `recipe.default` | 10.0% (10.0%–10.0%) |
| Public-page cost per correct answer | `recipe.default` | Ungraded |
| Public-page coverage | `recipe.default` | 0.0% (0.0%–0.0%) |
| Staleness days | `recipe.default` | 0.00 (0.00–0.00) |

Recipe fallback order — `firecrawl.structured`, `exa.people`.

## Content

**Agreement on themes and formats.** Top ranges overlap for exa.people, exa.search, recipe.default.

| Rank | Arm | Score (95% range) | Graded / partial / ungraded | Traps |
| --- | --- | --- | --- | --- |
| 1 | `exa.people` | 100.0% (100.0%–100.0%) | 1 / 0 / 0 | — |
| 1 | `exa.search` | 100.0% (100.0%–100.0%) | 1 / 0 / 0 | — |
| 1 | `recipe.default` | 100.0% (100.0%–100.0%) | 1 / 0 / 0 | — |

| Measure | Arm | Score (95% range) |
| --- | --- | --- |
| Cost per correct answer | `exa.people` | $0.507 ($0.507–$0.507) |
| Format agreement | `exa.people` | 100.0% (100.0%–100.0%) |
| Theme agreement | `exa.people` | 100.0% (100.0%–100.0%) |
| Cost per correct answer | `exa.search` | $0.507 ($0.507–$0.507) |
| Format agreement | `exa.search` | 100.0% (100.0%–100.0%) |
| Theme agreement | `exa.search` | 100.0% (100.0%–100.0%) |
| Cost per correct answer | `recipe.default` | $0.507 ($0.507–$0.507) |
| Format agreement | `recipe.default` | 100.0% (100.0%–100.0%) |
| Theme agreement | `recipe.default` | 100.0% (100.0%–100.0%) |

Recipe fallback order — `firecrawl.structured`, `exa.people`, `exa.search`.

## Communities

**Community claims verified.** Top ranges overlap for exa.people, exa.search, recipe.default.

| Rank | Arm | Score (95% range) | Graded / partial / ungraded | Traps |
| --- | --- | --- | --- | --- |
| 1 | `exa.people` | 100.0% (100.0%–100.0%) | 1 / 0 / 0 | — |
| 1 | `exa.search` | 100.0% (100.0%–100.0%) | 1 / 0 / 0 | — |
| 1 | `recipe.default` | 100.0% (100.0%–100.0%) | 1 / 0 / 0 | — |

| Measure | Arm | Score (95% range) |
| --- | --- | --- |
| Cost per correct answer | `exa.people` | $1.010 ($1.010–$1.010) |
| Size accuracy | `exa.people` | 100.0% (100.0%–100.0%) |
| Unique verified communities | `exa.people` | 0.00 (0.00–0.00) |
| Verified communities | `exa.people` | 1.00 (1.00–1.00) |
| Cost per correct answer | `exa.search` | $1.010 ($1.010–$1.010) |
| Size accuracy | `exa.search` | 100.0% (100.0%–100.0%) |
| Unique verified communities | `exa.search` | 0.00 (0.00–0.00) |
| Verified communities | `exa.search` | 1.00 (1.00–1.00) |
| Cost per correct answer | `recipe.default` | $1.010 ($1.010–$1.010) |
| Size accuracy | `recipe.default` | 100.0% (100.0%–100.0%) |
| Verified communities | `recipe.default` | 1.00 (1.00–1.00) |

Recipe fallback order — `exa.search`.

## Organization signals

**Matching open roles found.** Top ranges overlap for exa.people, exa.search, recipe.default.

| Rank | Arm | Score (95% range) | Graded / partial / ungraded | Traps |
| --- | --- | --- | --- | --- |
| 1 | `exa.people` | 100.0% (100.0%–100.0%) | 1 / 0 / 0 | — |
| 1 | `exa.search` | 100.0% (100.0%–100.0%) | 1 / 0 / 0 | — |
| 1 | `recipe.default` | 100.0% (100.0%–100.0%) | 1 / 0 / 0 | — |

| Measure | Arm | Score (95% range) |
| --- | --- | --- |
| Cost per correct answer | `exa.people` | $1.000 ($1.000–$1.000) |
| Experience floor accuracy | `exa.people` | Ungraded |
| Pay floor accuracy | `exa.people` | Ungraded |
| Precision | `exa.people` | 100.0% (100.0%–100.0%) |
| Cost per correct answer | `exa.search` | $1.000 ($1.000–$1.000) |
| Experience floor accuracy | `exa.search` | Ungraded |
| Pay floor accuracy | `exa.search` | Ungraded |
| Precision | `exa.search` | 100.0% (100.0%–100.0%) |
| Cost per correct answer | `recipe.default` | $1.000 ($1.000–$1.000) |
| Experience floor accuracy | `recipe.default` | Ungraded |
| Pay floor accuracy | `recipe.default` | Ungraded |
| Precision | `recipe.default` | 100.0% (100.0%–100.0%) |

Recipe fallback order — `parallel.task`, `exa.search`.

## Verified discovery profiles

| Voice | Verified follower count |
| --- | ---: |
| `@example-voice (youtube)` | 150000 |
| `voice-01` | 2500 |

## Spend by arm

| Arm | Spent | Unreconciled | Outside saved cells |
| --- | ---: | ---: | ---: |
| `exa.people` | $5.000 | $0.000 | $0.000 |
| `exa.search` | $5.000 | $0.000 | $0.000 |
| `recipe.default` | $5.000 | $0.000 | $0.000 |

Spent is each arm's run spend. The ledger excludes attempts linked to grading and can include older grading attempts without those links. Unreconciled dollars are reservations that never settled to a measured charge, such as after a timed-out step. They count toward Spent at their reserved amount. Outside saved cells shows ledger spend missing from the run costs used for cost per correct answer. A dash means the comparison to the ledger is unavailable.
