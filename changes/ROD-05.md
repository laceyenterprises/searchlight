# ROD-05 — Research desk enrollment, budgets and sharing

The desk authenticates proxy identities and applies researcher, viewer and admin permissions. The operator CLI enrolls the first admin, and `users set` promotes a login that was enrolled automatically. A change that would leave no admin is refused. Admins can manage users, provider availability, host-account ZDR attestations and SDK model defaults. Owners control sharing for standard runs, and the audit trail records launches, cancels, shares, first-use enrollment and admin changes with their target, without research content.

Launches and topic expansions share the same monthly limit. Admission reserves the cap before queueing and creates an empty metering receipt. Settlement releases the reservation once, even after cancellation, overlapping calls or restart. It uses recorded costs when available and the full cap when spend remains unknown. An expansion refused with HTTP 401, 403 or 429 costs nothing, as for runs. Revoking a ZDR attestation or disabling a provider stops a running ZDR job before its next send.

Offline API and ledger tests cover proxy secrets, enrollment, roles, sharing, cap refusal, concurrent admission, cancellation and recovery. Initial public enrollment is deferred to a plan or expansion submission so catalog reads and option evaluation stay read-only. A rotated host key needs a renewed ZDR attestation. Existing jobs predate reservations and are not billed retroactively.

A running ZDR job also rechecks its host-key binding before each send. If an admin rotates the host key and re-attests the account mid-run, the next send is refused with `zdr_attestation_required` and costs nothing.
