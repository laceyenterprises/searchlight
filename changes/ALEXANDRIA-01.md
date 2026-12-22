# Firecrawl Alexandria and Ultra setups

- Add opt-in Alexandria research and Ultra search variants of the structured Agent and highlights search setups.
- Save the Agent's provider receipt and summarize paid calls, provider credits and skipped providers
  per setup. The Agent's reported total remains the source for cost accounting.
- Count `data.additionalResults` on both Instant and Ultra and score only web results, so shared
  supplemental evidence cannot give one lane an advantage. Record the returned lane and counts by
  type when supplied, and summarize cells with extras, total extras, and cells per returned lane
  per setup. Ultra adds paid sources only when Firecrawl determines the query warrants them.
- New Firecrawl search cells record `additional_results_scored: false` even without a lane or
  supplemental results in the reply. This includes the existing `firecrawl.search`,
  `firecrawl.search.highlights`, `firecrawl.search.nov26` and `firecrawl.search.loop2` setups.
  Older cells without the marker retain their saved results and may use either scoring rule.
