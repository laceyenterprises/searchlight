# BENCHGUARD-01 — Guard insight collection and grading resumes

- `sew insight run` waits up to 1,800 seconds for busy run and set locks. Grading uses the
  same deadline for the run and grading-tree locks. Set `--lock-wait-seconds 0` to fail immediately.
- Resume archives interrupted $0 subscription receipts before collecting those cells again.
  The report counts those receipts. Ambiguous paid submissions retain their reconciliation
  requirement.
- Pending Insight collection work and Insight grading with Claude Code broker auth require a
  provider selected with `--claude-broker-provider` or `SEW_CLAUDE_BROKER_PROVIDER`. The run
  summary counts active retrieval cells and recorded writer calls per provider. Grading
  records the provider per role. Legacy Insight grading trees with a null provider require a
  fresh regrade. Topic grading can use the broker default and resume trees saved that way.
- Claude CLI usage and rate-limit refusals stop grading after in-flight calls finish.
  The command saves checkpoints and prints how to resume, with the reset time when available.
  Classification follows the CLI's `usage_limit_reached` result, rejected `rate_limit_event`,
  and “You've hit your … limit” text, plus the documented 429 `rate_limit_error`.
  [Claude Code print-mode output](https://github.com/anthropics/claude-code/issues/103820)
  · [Anthropic API errors](https://platform.claude.com/docs/en/api/errors)
