# Research desk work-unit recovery

The desk keeps an admitted unit and its pending reservation when scratch fails during collection, result reads or cleanup on the first wait or on resume. If the kernel reports a transient read failure while checking an uncertain resubmission, the desk holds for owner resume. A definitive missing unit at that point still settles unknown spend.

Topics save the kernel selected at admission for cancellation recovery. Older records use the configured kernel. Restart retries unconfirmed job and topic cancellations on a dedicated worker. Shutdown drops queued retries and stops between units, leaving unacknowledged intent available for the next restart.
