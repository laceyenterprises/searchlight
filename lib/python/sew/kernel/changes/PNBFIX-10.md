# Kernel conformance waits and vector settlement

`sew insight unit conformance` prints its wait budget and accepts
`--wait-seconds N` from 1 to 900. Waits default to 20 seconds for Local and
180 seconds for Host and Command. Remote state polling uses a one-second
interval to limit observe requests. A matching poll that starts within the
wait budget counts even if it returns after the deadline.

After each vector, the client uses the same budget to verify that its
submitted units have settled before starting the next vector. A held attempt
counts as settled only after the kernel confirms cancellation for that attempt.
Failure cleanup checks the current state before cancelling. If settlement also
fails, the original failure reason is preserved. Invalid `--wait-seconds`
values report the same required integer range.
