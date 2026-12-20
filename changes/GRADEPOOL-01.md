# Grade with a broker token pool

Insight grading and report rubrics can bind a Claude Code broker account from
a token pool and switch on subscription limits or repeated authentication
failures. The switch cap applies to each invocation, including a change on
resume. Grades also accept an operator reason for resuming on a different
explicit provider. Local artifacts record the account history, and published
bundles use neutral account labels in first-use order and replace the local
pool role with `POOL_ROLE`. A fresh regrade can retry the same output name
after initial pool selection fails.
