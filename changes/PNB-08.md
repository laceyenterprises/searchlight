# PNB-08 — Run eligible Insight collection work through a kernel

Host and Command can run the shared query writer per question and eligible
Claude Code and Codex native retrieval per cell. The runner uses the existing
prompts, harness tools, profile limits, and cell receipt builder. The submitter
keeps the existing spend ledger and settles each cell before admitting the
next. A hold keeps its reservation and produces no cell file. An interrupted
caller can reconnect to the same unit. A failed or cancelled metered unit
without a receipt uses the existing spend reconciliation command, including
after a disconnect. It does not submit another attempt on resume. Terminal
query-writer and subscription retries use the currently selected worker classes.

Local stays the default. HTTP retrieval, its follow-up checks, Grok, and
explicit account-auth native cells stay in process. Kernel-backed native
profiles use matching kernel-provided credentials. Collection submits
serially because actual cell spend can exceed its estimate. For writer calls,
a failed or cancelled attempt with a potentially billed call and no committed
reply consumes a call slot conservatively.

Offline tests compare complete cell and ledger bytes across the Local and
Command paths for both harnesses. They also exercise the arm, cell, run, and
model-call caps and a quota hold that resumes without a partial or duplicate
cell.
