# PNB-08 — Run eligible Insight collection work through a kernel

Host and Command can run the shared query writer per question and eligible
Claude Code and Codex native retrieval per cell. The runner uses the existing
prompts, harness tools, profile limits, and cell receipt builder. The submitter
keeps the existing spend ledger and settles each cell before admitting the
next. A hold keeps its reservation and produces no cell file. An interrupted
caller can reconnect to the same unit. A failed or cancelled metered unit
without a receipt uses the existing spend reconciliation command, including
after a disconnect. So does a metered unit that disappears after the caller
records kernel admission. A settled but incomplete cell gets a fresh unit
on resume. Quota and auth refusals after billable activity produce a failed
cell receipt that is settled once. Terminal query-writer and subscription
retries use the currently selected worker classes.
Permanent subscription failures record the attempt, UTC receipt date and
available kernel usage. Stale subscription cells can start a replacement when
the old Result is unavailable, with unknown usage in the retired receipt.
November comparisons recover admitted native units after UTC midnight and release
unadmitted reservations without submitting new work. A previously admitted cell
can leave a quota hold after midnight. Its actual execution date is recorded,
any incurred spend is settled, and the comparison excludes it as `off_day`.
Recovery reports `study_day_ended` with the remaining cell count when it cannot
finish the planned comparison. On the study day, an
unadmitted reservation takes a fresh unit with the current checkout's code ref.
A later writer invocation can retry invalid replies within the remaining call
allowance. Arm reports include verified reconciliation spend even when the
kernel produced no cell receipt.

Local stays the default. HTTP retrieval, its follow-up checks, Grok, and
explicit account-auth native cells stay in process. Local follow-up checks
honor the selected extractor class. Kernel-backed native
profiles use matching kernel-provided credentials. Collection submits
serially because actual cell spend can exceed its estimate. For writer calls,
a failed or cancelled attempt with a potentially billed call and no committed
reply consumes a call slot conservatively.

Offline tests compare complete cell and ledger bytes across the Local and
Command paths for both harnesses. They also exercise the arm, cell, run, and
model-call caps and a quota hold that resumes without a partial or duplicate
cell.
