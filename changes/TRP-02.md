# TRP-02 — Expand and freeze reviewed research questions

`sew topic expand --topic FILE --extractor-model MODEL` groups loose keywords
and proposes questions with stable IDs for identical proposals. The local
expansion audit captures prompts, input digests, allowed raw replies and
duplicate matches. Exact matches take precedence over near matches. Expansion
refuses source content that matches `never_send` before calling the extractor
or writing artifacts. Every extractor prompt and reply is checked as well.
Blocked replies are retried within the usual attempt limit, with only the
redacted refusal recorded in the audit. Edit `<topic>.expanded.yaml` before
freezing. If you used `--out`, pass the edited file to
`sew topic freeze --topic FILE --reviewed PATH`.

Freeze keeps the original topic's context and run settings, and takes the
question list and cluster assignments from the review. It also supports
freezing explicit questions directly, with a null expansion digest. The INS
set records the source and expansion digests. Freeze refuses the entire set
if a question or the context matches `never_send`. The loader for topic run
planning refuses missing sets and changed source bytes before making calls.

Offline fixtures exercise both prompt contracts, response retries, zero-question
expansion, duplicate reasons, stable IDs, the review handoff, INS compatibility,
source digest checks and private-path and `never_send` refusals.
The publication scan also recognizes the exact fingerprint of a historical
synthetic credential fixture.
