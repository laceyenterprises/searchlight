# PNB-07 — Run report grading as resumable units and record its cost

`insight rubric` can submit writing, coverage, claim inventory, faithfulness
and pairwise work through Host or Command using the shared bounded submission
loop. Each unit batches pending calls for a single role and stage. The original
call cache still identifies each finished reply, and a resumed inventory keeps
its repair turns and metering together. The default Local command preserves
the in-process transport and report artifacts.

The rubric plan's `schedule.json` records per-role call counts, tokens, known
USD and unpriced calls. It also keeps cumulative unit usage and any optional
kernel cost. Unit snapshots replace earlier attempts, so resumed replies are
counted once. Local usage is recorded per launched attempt, including failed
retries and replies without final text. Calls with no available usage remain
unpriced. A cache hit adds no cost to the current plan. Older replies with no
record of metering are flagged as legacy unmetered on reuse.

Repeat the kernel command after a transport failure to resume completed calls.
If a succeeded unit's output is unusable, its usage remains in the schedule and
its affected calls can be replanned. Kernel runs retain the last Local provider
identity for a later provider-pinned Local resume. Plans using a Claude token
pool retain their pool-specific call keys and require a separate run directory
when switching between Local with a token pool and Host or Command.

Offline fixtures compare Command and Local report files, calibration exports
and call caches byte for byte. They verify an interrupted repair resumes in
the same unit, the schedule keeps exact cumulative token and call counts, and
kernel cost survives collection. Batches contain up to four call keys. A
smaller final batch or a split at the bundle limit can run with fewer calls.
Fixtures also cover Local transport failure receipts, shared cache metering
across plans, and refusal of switches between a Local token pool and a kernel.
