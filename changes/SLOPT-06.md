# SLOPT-06 — Verify cited pages and report grading cost

Insight grading reads PDFs with the optional `pdf` extra and records capture
failures separately from unsupported claims. Deduplication judges candidates
in bounded batches and records its coverage. Reports show citation outcomes,
per-question pooled headroom, grading cost and method versions. Public bundles
include item hashes and clipping metadata while keeping vendor response text local.

See the [insight bench grading and reporting guide](../docs/insight-bench/README.md#grading).

Capture gives declared text priority and accepts public pages with sign-in navigation.
Cached grounding captures can be reused after seven days. Common numbers alone do not
create candidate pairs, and valuation waits for complete clustering. Existing v2 bundles
retain their published rendering.
