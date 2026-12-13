# SLOPT-18 — insight-cluster-v6: probe absorbed members before merging two clusters

- `cluster_claims` (`CLUSTER_VERSION = "insight-cluster-v6"`) keeps every v5 behaviour and
  adds a merge probe. A merge of cluster Y into the cluster whose representative survives
  applies only if that representative is also judged equivalent to up to `PROBE_MEMBERS = 2`
  other members of Y: those least similar to it by the `candidate_pairs` measure, ties to
  the lower claim index. Exact-duplicate members are not probed; a Y with no other member
  needs no probe.
- Each round now has two judge phases over the same blinded `EQUIVALENT` payload and `BATCH`
  size: the representative pairs, then the probes of the accepted pairs. Merges apply in
  candidate order. A merge is re-queued if Y changed or a different representative would
  now survive; it is blocked and recorded if any probe is judged not equivalent. Probe
  verdicts share the verdict cache and the checkpoint, so a failure in the probe phase
  resumes without re-judging cached pairs, and results do not depend on `workers`.
- The cluster artifact gains `probe_pairs_judged`, `merges_blocked_by_probe` and
  `blocked_merges` (survivor, absorbed representative, probed members). `pairs_judged`
  (and `pairs_checked`) now count representative and probe pairs together;
  `rep_pairs_judged` counts representative pairs only. The end-of-run progress line adds
  the probe counts.
- `EQUIVALENT`, topic stance clustering and the other grading steps are unchanged.
- The pre-registration records the pin change as an amendment with operator approval
  pending, and the README clustering paragraph describes the probe.
