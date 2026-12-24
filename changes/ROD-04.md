# ROD-04 — Research desk service and job API

The desk now serves its catalog, topic review, confirmed launches, job progress and report downloads over a local HTTP listener. It uses the existing research collection, grading and brief routines. The CLI can launch a confirmed plan with the same checks as the API.

Standard jobs persist checkpoints and reports in private run directories. BYOK keys stay in memory and have to be re-entered after a restart. No-capture and ZDR jobs persist content-free receipts and retain their reports temporarily in memory. Proxy authentication, origin checks and private socket permissions protect the API boundary.

Offline service fixtures exercise startup refusals, origin and body checks, confirmation binding, draft review, admission and metering order, cancellation, kernel holds, restart and report visibility. The first desk release uses no-op user budget hooks and a basic report bundle. User reservation accounting, polished report rendering and the complete SDK role mapping build on these interfaces.

TCP requests require a trusted Host, and proxy mode refuses startup when configured to require desk enrollment. The desk repairs permissions on its existing state directory, preserves standard drafts and failure reasons on restart, retries malformed model replies in the grading and writing stages, and settles polled provider tasks from their completed usage. Downloaded JSON reports use the finalized job receipt.

The desk preserves first-round evidence when an optional gap check fails and sizes the rubric claim-inventory output for the report it quotes. Transient model failures receive bounded retries. Standard jobs that exhaust those retries hold for owner resume from checkpoints, with their original deadline and remaining caps. Restart preserves terminal private receipts and settles only interrupted private jobs.

Transient collection outages now preserve standard jobs for owner resume. Completed cells are reused, including usable partial search results, and cells without material are skipped. Resume and restart settle expired holds. Topic expansion has separate workers, and model requests allow longer timeouts for large replies within the run deadline.

Large native responses survive desk checkpointing. Polled result transport outages hold standard jobs. Private jobs can finish using the evidence they collected, with a collection status for skipped cells. Verified plans allow up to 25 cited pages per cell plus retry headroom, and `rod run` supports private Unix sockets without an Origin setting.
