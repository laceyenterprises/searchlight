# SLOPT-03 — Budget search evidence per result

- Search cells merge canonical URL duplicates before result selection and page fetches. They clean
  Markdown and rank vendor excerpts and query-relevant passages within shared character caps.
- Cells record publication dates, date coverage, clipping, merged duplicates and per-URL fetch errors.
  Empty and refused cells count against coverage and are preserved on resume.
- Firecrawl highlights now reach the extractor, Perplexity can backfill unique results and optionally
  fetch Context pages, and Tavily uses the session header across related calls.
- The run manifest records the new method version and budgets. The frozen November profiles retain
  the original method.
