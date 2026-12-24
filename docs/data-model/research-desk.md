# Research desk private state

`PrivateRunStore` keeps a SQLite database named `private-runs.sqlite3` in the desk's private state root. Its `receipts` table has one row per run. `run_id` is a generated primary key, `status` is `running`, `succeeded` or `failed`, and `receipt` is the JSON payload mirrored in each run directory as `receipt.json`.

A receipt carries selected setup IDs, start and finish times, status and a fixed failure reason, known cost, an unknown-cost indicator, token counts, ZDR basis labels by provider and route, and collection fees for preflight attempts. An unknown probe fee has a null amount and a numeric allowance used for admission. It contributes to `cost_unknown`.

SQLite is authoritative if the process stops between a commit and the atomic receipt-file replacement. A run reaches `succeeded` after its report is stored in memory. Interruptions record `failed` with reason `not_resumable`. On startup the store recovers receipts still marked `running` to the same failure state and repairs missing or stale receipt files. Requests, owner identities, keys, drafts, plans, tokens used to authorize launch, checkpoints, pages and reports stay out of the receipt and its SQLite journals. Owner-scoped in-memory artifacts expire after one hour or on discard.

`AttestationStore` keeps a separate admin-managed SQLite file. Its `host_attestations` table is keyed by `(provider, account)` and carries the administering identity, timestamp, note and revocation flag. A revoke updates the flag in place. BYOK self-attestations live in the request and expire with it.

## Desk jobs and drafts

The HTTP service keeps `desk.sqlite3` under the host's `state_root("sew")` in the private `rod` directory. A process holds an exclusive desk-state lock before recovering or starting operations.

`jobs` stores a generated `id`, an opaque owner digest, an encoded `record`, and an optional `plan`. The record contains lifecycle state, a sanitized reason and nullable retry time, stage progress, metering, sharing, retention, key mode and the receipt. Its `pool_cost` array is available to SDK-kernel adapters. The `plan` column contains the frozen execution document for standard runs. No-capture and ZDR jobs persist receipt and lifecycle metadata. Their plan column is null. Confirmations, BYOK keys and private reports stay in process memory.

Per-run directories have mode `0700`. Standard runs store completed pipeline checkpoints and report formats there. Runs with publication-grade evidence also store the frozen pin manifest and page digests. The receipt mirror in `receipt.json` contains metering and timestamps. For private modes this receipt is the only file in the run directory. On restart the desk resumes interrupted standard host-key jobs, holds interrupted standard BYOK jobs for keys, and records `not_resumable` for interrupted no-capture or ZDR jobs. Unexpired standard jobs held with `model_temporarily_unavailable` or `collection_temporarily_unavailable` keep their hold and plan for owner resume. A held job whose deadline has passed is failed and settled on resume or restart. Finished private jobs preserve their existing terminal state and receipt.

`topics` stores a generated `id`, owner digest, expansion status, revision, sanitized reason, retention metadata and expansion receipt. The `draft` column carries the editable and frozen documents for standard topics. It is null for no-capture and ZDR topics, whose drafts live in expiring memory. On restart, unfinished expansions receive `not_resumable` and keep any stored standard draft. Expansions that already have a failure reason keep that reason and are not settled again. Confirmation tokens bind the owner, plan digest and draft revision.
