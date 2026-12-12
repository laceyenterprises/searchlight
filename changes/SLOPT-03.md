# SLOPT-03 — Budget search evidence per result

- Search cells merge canonical URL duplicates before result selection and page fetches. They clean
  Markdown and rank vendor excerpts and query-relevant passages within shared character caps.
- Cells record publication dates, date coverage, clipping, merged duplicates and per-URL fetch errors.
  Empty and refused cells count against coverage and are preserved on resume.
- Answer classification preserves streamed spacing and paragraph breaks, and reads answer fields
  from structured Firecrawl and Gemini responses while ignoring boolean and status metadata.
- Firecrawl highlights now reach the extractor, Perplexity can backfill unique results and optionally
  fetch Context pages, and Tavily uses the session header across related calls.
- The run manifest records the new method version and budgets. The frozen November profiles retain
  the original method.
- Cleanup preserves footnotes, fenced code and Markdown tables. Paired comparisons show how
  many jointly attempted questions each arm excluded for coverage failures.
- The automatic model-call budget covers query writing and follow-up planning. Grading
  uses a model-call limit when the operator explicitly sets one.
