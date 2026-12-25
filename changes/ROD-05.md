# ROD-05 — Research desk enrollment, budgets and sharing

The desk authenticates proxy identities and applies researcher, viewer and admin permissions. The operator CLI enrolls the first admin, and `users set` promotes a login that was enrolled automatically. A change that would leave no admin is refused. Admins can manage users, provider availability, host-account ZDR attestations and SDK model defaults. Owners control sharing for standard runs, and the audit trail records launches, cancels, shares, first-use enrollment and admin changes with their target, without research content.

Launches and topic expansions share the same monthly limit. Admission reserves the cap before queueing and creates an empty metering receipt. Settlement releases the reservation once, even after cancellation, overlapping calls or restart. It uses recorded costs when available and the full cap when spend remains unknown. An expansion refused with HTTP 401, 403 or 429 costs nothing, as for runs. Revoking a ZDR attestation or disabling a provider stops a running ZDR job before its next send.

Offline API and ledger tests cover proxy secrets, enrollment, roles, sharing, cap refusal, concurrent admission, cancellation and recovery. Initial public enrollment is deferred to a plan or expansion submission so catalog reads and option evaluation stay read-only. A rotated host key needs a renewed ZDR attestation. Existing jobs predate reservations and are not billed retroactively.

The desk checks the current host-key binding when admitting each ZDR run or topic expansion content call. Admission and admin re-attestation share the desk lock, which is released before provider I/O. A superseded key is refused with `zdr_attestation_required`. Run metering never starts for that call, and a refused expansion settles at zero cost.

Upgrading a single-user desk configured with `rod.listen.socket` requires a
listener change. Set `rod.listen.loopback_port` for single-user authentication,
or use `proxy-header` authentication with enrolled users for a Unix socket.
