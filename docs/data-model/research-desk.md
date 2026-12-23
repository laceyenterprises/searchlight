# Research desk private state

`PrivateRunStore` keeps a SQLite database named `private-runs.sqlite3` in the desk's private state root. Its `receipts` table has one row per run. `run_id` is a generated primary key, `status` is `running`, `succeeded` or `failed`, and `receipt` is the JSON payload mirrored in each run directory as `receipt.json`.

A receipt carries selected setup IDs, start and finish times, status and a fixed failure reason, known cost, an unknown-cost indicator, token counts, ZDR basis labels by provider and route, and collection fees for preflight attempts. An unknown probe fee has a null amount and a numeric allowance used for admission. It contributes to `cost_unknown`.

SQLite is authoritative if the process stops between a commit and the atomic receipt-file replacement. A run reaches `succeeded` after its report is stored in memory. Interruptions record `failed` with reason `not_resumable`. On startup the store recovers receipts still marked `running` to the same failure state and repairs missing or stale receipt files. Requests, owner identities, keys, drafts, plans, tokens used to authorize launch, checkpoints, pages and reports stay out of the receipt and its SQLite journals. Owner-scoped in-memory artifacts expire after one hour or on discard.

`AttestationStore` keeps a separate admin-managed SQLite file. Its `host_attestations` table is keyed by `(provider, account)` and carries the administering identity, timestamp, note and revocation flag. A revoke updates the flag in place. BYOK self-attestations live in the request and expire with it.
