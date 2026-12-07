# SLCI-04 — pull-request scope diffs only the PR's own change

On `pull_request` events the Standalone workflow checks out a synthetic merge
of current main and the PR head, but the recorded PR base can lag main. The
scope selector diffed that stale base against the merge commit, so commits that
only main had made showed up as PR changes. A text-only PR then ran the
tests that reach those unrelated files, and code PRs ran tests for code they
never touched.

`scripts/ci_scope.py` now picks the diff base for pull requests:
- when the head is a merge commit with exactly two parents and the second is
  the PR head, it diffs against the first parent (current main);
- otherwise it diffs against `git merge-base base head`;
- if any git command fails, the full suite runs, as before.

The workflow passes the PR head as `CI_PR_HEAD` so the second-parent check is
exact. When `CI_PR_HEAD` is absent, the selector uses the merge base.
`select()`, the path classification, the battery logic and the job and step
names are unchanged.
