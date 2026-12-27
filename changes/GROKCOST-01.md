# GROKCOST-01 — Price collection and finished reports

Grok cells retain complete request-level token usage alongside the existing
run totals. The receipt prices each recorded request using its prompt size
and the model’s configured bands. For older native cells, the receipt uses
standard rates. If aggregate input exceeds the standard-band limit, it marks
the amount `band: unknown` and shows the largest rate multiplier when published
long-context rates are available.

Run `insight cost-receipt --run RUN --include-collection` to see recorded API
spend and native harness token costs at API list prices. Each saved rubric
plan shows the cost per finished report for its selected questions, including
each setup’s share of the shared query planner and any fixed writer usage.
The receipt shows unavailable costs when older artifacts lack the usage or
attribution needed to price them, including when a remote writer unit contains
unmeasured calls. Grading and judging remain a separate
comparison. The default receipt keeps its existing format for legacy data.

Offline fixtures cover usage round-trips, pricing at the band boundary,
legacy estimates, spend reconciliation, report costs, and default output.
