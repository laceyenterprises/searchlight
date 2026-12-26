# Keep rubric work units within the host deadline limit

Rubric work units use smaller batches when the configured call timeout would
put a four-task batch over the host’s 3,600-second limit. Chunking applies to
every work-unit kernel. Batches that already fit keep their inputs and identity,
and replies return in the original task order. The rubric rejects a timeout
that can put a single claim inventory over the limit before submitting work.
