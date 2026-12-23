# ROD-03 — Gate private research runs on provider retention controls

Added a route-aware ZDR registry, host-account and per-run BYOK attestation handling, and an opt-in Parallel EU basic Search and Extract setup. The Local transport applies provider controls, verifies xAI on every successful response and discards HTTP error bodies and completes all planned Firecrawl probes before passing research content. Probe attempts are included in the cap and receipt.

Added an in-process Local boundary for private collection, model calls and page capture. Private state persists only receipts. Reports expire after one hour and interrupted runs are marked `not_resumable` during finalization or on restart. Private admission requires a priced collection bound. OpenAI research uses synchronous requests under ZDR. Page capture uses a bounded child with parent-side redirect checks. BYOK keys stay in the run scope and key checks return sanitized verdicts.

ZDR admission and transport reject requests whose configured tools would all be removed by policy. Private budget admission accounts for the largest collection reservation beyond the known estimate. Firecrawl reserves for every configured follow-up search and the gap check. Local collection settles known charges for empty or refused results when submission is certain and preserves caller-supplied Anthropic API versions.

Offline tests cover the built request objects, verification and retry failures, fee accounting, account scope, owner-only report access, and content and key scans across SQLite journals, receipts and logs.

Firecrawl's public API reference confirms the search control and no qualifying 403 discriminator was found. Generic Firecrawl 403s follow the retry path. Provider documentation sites outside the worker's egress allowlist could not be rechecked directly. The registry retains the spec's dated evidence for those rows.

The General kit offers `parallel.search.eu-basic` on the Search Writer route when explicitly selected.
