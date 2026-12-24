# Kernel conformance waits and vector settlement

`sew insight unit conformance` prints its wait budget and accepts
`--wait-seconds N` from 1 to 900. Waits default to 20 seconds for Local and
180 seconds for Host and Command. Remote state polling uses a one-second
interval to limit observe requests.

After each vector, the client uses the same budget to verify that its
submitted units have settled before starting the next vector. A settlement
timeout marks the vector as failed and the run continues.
