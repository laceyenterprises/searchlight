# ROD-05 — Research desk enrollment, budgets and sharing

The desk authenticates proxy identities and applies researcher, viewer and admin permissions. The operator CLI enrolls the first admin. Admins can manage users, provider availability, host-account ZDR attestations and SDK model defaults. Owners control sharing for standard runs, and the audit trail records launches, cancels, shares and admin changes without research content.

Launches and topic expansions share the same monthly limit. Admission reserves the cap before queueing and creates an empty metering receipt. Settlement releases the reservation once, even after cancellation, overlapping calls or restart. It uses recorded costs when available and the full cap when spend remains unknown.

Offline API and ledger tests cover proxy secrets, enrollment, roles, sharing, cap refusal, concurrent admission, cancellation and recovery. Initial public enrollment is deferred to a plan or expansion submission so catalog reads and option evaluation stay read-only. A rotated host key needs a renewed ZDR attestation. Existing jobs predate reservations and are not billed retroactively.
