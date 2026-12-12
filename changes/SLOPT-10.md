# SLOPT-10 · Exploratory search and research profiles

- Added focused Parallel Extract, structured Parallel, Exa and Tavily research, metered Exa Auto,
  Tavily Auto and source filtering, a shared ranked-search exclusion policy, and larger Brave context.
- Shared HTTP receipts capture vendor finish reasons and warnings through submit, poll and fetch.
  The HTTP paths share transient GET retry codes and bounded backoff, and async status polling
  also treats CDN errors 520 through 524 as transient.
- Ranked-search domain exclusions are counted once per canonical URL.
- The December study retains its registered arms, grading and budget. The new profiles are opt-in.

[Exploratory profiles](../docs/insight-bench/provider-best-practices.md#exploratory-profiles)
