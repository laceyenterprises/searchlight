# PRB-05 — Plan and run same-day persona benchmarks

`sew persona run --dry-run` prints the full task matrix, estimated spend by
stage, source eligibility and unverified profile fields as JSON. Save that
output and pass it back as `--approved-plan` on the first execution. Use
`--recipe config/persona/recipes/persona-seed-v1.yaml` for the first study and
pin `--extractor-model gpt-4.1-mini-2025-04-14`. The run manifest records the
recipe digest and resolved steps, the study snapshot, UTC date and spend caps.
Use the same `--run-dir` and `--max-usd` for truth capture and execution.

Each paid request reserves against the shared SQLite ledger. The recipe runs
its own calls and records their source arms on each observation. The run
resumes from its saved cells. Only projected public evidence, filtered request
metadata, fixed diagnostics, cost and latency reach disk. `sew persona import
--arm NAME --records FILE` projects common JSONL records into the existing study
under `native.NAME`. Imported timing and spend are unknown.

Discovery can retain short public creator names from profile URLs, and community
evidence can retain short conversation labels from community URLs. Both pass the
same credential, contact, personal information and opt-out filters as other
evidence. Panel evidence matches `twitter` accounts against canonical X URLs.
Content uses the study's persona themes, and shared target organizations use the
skills of every persona that targets them.

Structured Firecrawl requests take reviewed Alexandria tool contracts through
`--firecrawl-tools`. The file is a JSON object keyed by `linkedin` or `x`, each
with `profiles` and `posts` entries in the executor's `AlexandriaTool` shape.
The Perplexity profile's effort price is an estimate, so its cells are blocked
until its request has a verified billing bound. The same rule applies to
missing Firecrawl contracts for supported accounts. Firecrawl is `not_applicable`
when the creator has no supported accounts. A blocked query writer blocks the
search steps that require its output. Structured steps retain evidence from
successful accounts when another account is blocked or fails. The step reports
the failure or block while the cell remains `ok` if it retains evidence.
The extractor uses the pinned OpenAI snapshot
through `CredentialResolver` with a single bounded HTTP call per invocation.

Offline tests cover the dry-run estimate and approval, full-study and per-arm
reservation limits, interrupted spend reconciliation, resume, credential and
contact filtering, and import validation.

The publication scanner recognizes one exact historical synthetic credential
value from the Parallel spawn golden. The scanner still checks every tracked
path and reachable object.
