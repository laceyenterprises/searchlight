# ROD-08 — Team-mode desk runs send model work to the host kernel as work units

With `rod.kernel: host`, a standard host-key run sends each model call to the host's work-unit kernel. That covers query writing and topic expansion, report writing, extraction, verification, briefs, publication judges and native agent cells. The desk finds the host through `sew.host.resolve_host()` and reaches its kernel through `HostKernel`. HTTP collection stays in the desk process, with vendor keys from the host's credential service. Each payload is the same one the Local pipeline sends. Only the transport changes, through `insight-unit` bundles on the existing `calls.json` and `collection.json` runner paths. The runner treats the new `rod-*` stages like the grading stages, so a non-JSON reply counts as a retryable empty reply.

Each unit runs on one worker class from `rod.worker_classes`. The primary judge uses the first `judge` entry, and the agreement judge uses the first distinct class with a different vendor. An agent unit uses the `agent` entry for its setup's vendor. Every other role uses its first entry. A unit's model is the admin default for its role and worker class, read when the unit is built. Without one, the unit uses the worker class's default model: the setup's pin for an agent, otherwise the desk's own model from that vendor. A model the host refuses fails the run with `unit_refused` before any provider call, and the job's `detail` gives the host's reason. The desk counts a refusal as made before any call only when the host never admitted the unit. A host error after admission fails the run with `kernel_unavailable`, and that unit's cost is recorded as unknown. A held unit shows on the job as `held`, with the unit's reason and retry time. The job goes back to its working stage when the unit resumes. Each unit's `Result.cost` is written once into the job's `pool_cost` and the run receipt, which the ROD-07 cost receipt reads.

`evaluate` now covers team mode. Publication grade needs judge entries from two vendors. An agent setup needs an `agent` entry for its vendor. Each model step needs an entry for its role. Otherwise the option is greyed out with its reason. No capture, ZDR and BYOK runs stay on the Local kernel with direct API keys, and they use the setup and the existing Local model defaults. Launch repeats these checks. It also refuses with `kernel_unavailable` when the host provides no kernel, so nothing is queued and no provider call is made. `rod.worker_classes` is validated once, in `load_deployment`, against the setup catalog's provider IDs. A class cannot declare conflicting vendors across roles. When terminal-result collection remains unavailable during reattachment, the run holds for owner resume with the original unit and reservation. The `Deployment.pool_agents` field is gone, because `agent` entries replace it.

Topic admission also checks the kernel before queueing. A queued expansion that loses access to the kernel records `kernel_unavailable`. On restart the desk reattaches to pending and metered units without reserving a second call. Resuming a transient hold skips metered failures and native cells that returned a transient outage. Host waits count against the desk deadline. When it expires, the desk asks the host to cancel active units and keeps uncertain spend reserved for settlement. The desk uses the worker class model to price native agent estimates and reservations, and records the unit’s pricing and token counts in both receipts. Routed model calls, including expansion, carry the desk’s requested output limit, subject to the host cap.

`tests/test_rod_team.py` runs offline against a fake host kernel and checks the following:

- a verified publication-grade run completes end to end, with a unit that is held and then resumed;
- the two judge units go to worker classes from different vendors, each with its model default;
- a single judge vendor greys out publication grade;
- a Grok agent setup goes only to the xAI agent class;
- after an admin `PATCH /v1/admin/models`, the next writer unit carries the new model;
- a refused model fails the run before any call;
- a host error after a unit was admitted charges the unit's reservation, not zero;
- no capture and ZDR requests run Local, or are refused;
- topic expansion runs on the `query_writer` class;
- a host without a kernel is refused at launch;
- no host SDK import appears outside `sew/host.py`.

Trade-offs accepted:

- The `command` kernel has no config key for its command line, so the desk uses it only when an embedding caller passes a kernel client to `Desk`. Without one, `hq-sew rod serve` refuses team-mode launches with `kernel_unavailable`.
- When a unit fails without usable metering, the full reservation for that call is charged. This follows the same rule as any other call whose cost is unknown.

The state-machine declaration now covers live host-hold expiry. Replay keeps the original unit specification and reconciles exact owner charges on recovery. Interrupted or expired host work is cancelled where possible, with unconfirmed run cancellations retried on restart. Topic expansion bounds host waits and persists its unit for cancellation on timeout, shutdown or restart. Reattachment retries transient host reads and holds the run with its reservation if reads stay unavailable. Native calls with ambiguous usage retain their allowance. Capped model calls require a host API route with an enforceable output ceiling and preserve known usage when the provider reaches that ceiling. The desk settles terminal usage it has collected before enforcing the run deadline. A fresh model retry reads the current worker-class default and recomputes its reservation. Native receipts preserve separately reported reasoning tokens.
