# SLOPT-19 — insight-cluster-v6: a blocked merge cannot later bypass its failed probe

No v6 output had been produced, so `CLUSTER_VERSION` stays `insight-cluster-v6` and the rule
is corrected in place.

- A merge now never applies while any cached verdict says the surviving representative
  differs from any current member of the absorbed cluster. Probes are still the two least
  similar members; the new check adds every known negative verdict. Before, a blocked pair
  could merge later if the absorbed cluster gained two less-similar members that matched, or
  if it was absorbed into another cluster whose probes skipped the member that had failed.
- `cluster_claims` keeps a per-claim set of negative verdicts, rebuilt from the checkpoint's
  verdicts on resume, and resolves each member's cluster at check time, so it stays correct
  as clusters grow by union. The check runs when probes are planned (no new probes are judged
  for a merge already known to fail) and again when merges apply.
- `blocked_merges` records each (survivor, absorbed) pair once. The third field now lists the
  absorbed members whose cached verdicts blocked the merge. The checkpoint format is unchanged.
- Cleanups: `merge` reuses `survivor`, the checkpoint-restore loop no longer shadows it, and
  the `request` docstring covers probe batches.
- Tests: the two bypass scenarios, a checkpoint resume of the known negative, record
  uniqueness and never-merged-later checks, and a `grade_run` test that the cluster artifact
  keeps the probe fields and resumes from a probe failure without re-judging cached pairs.
- The pre-registration SLOPT-18 amendment gains one sentence, and the README clustering
  paragraph states the rule.
