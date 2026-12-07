# PRB-06 — Grade persona studies against independent evidence

Run `sew persona grade --set SET --run-dir DIR --max-usd CAP --seed 72` on an existing
study. Grading uses the run's pinned extractor and defaults to the same model for
judging. `--judge-model` can pin a different bounded model. Grading records the
seed, model IDs, input recipe, cell verdicts, arm scores, bootstrap 95% intervals,
overlap ties and cost per correct answer in `grading/grading.json`. Cached model
verdicts let the same run resume without repeating completed calls. Unavailable
pages and feeds can be retried on a same-day resume. Each paid call uses the
original study ledger and any applicable arm cap. Profile judgments are made and
cached per arm so each arm funds its own grading within its cap. Arms that cite
the same profile can incur separate charges and receive different verdicts.

Discovery verifies public profiles and scores relevance from 0 to 3, with 2 or 3
counting as relevant. Coverage by follower tier uses counts on the cited profile.
Communities verify each claim against its own cited page. Unique counts compare
independent arms that nominated the same verified citation. Recipe rows omit
uniqueness scores. An arm with malformed records is marked ungraded with
`run_cell_invalid`. The profile and community reader observes robots.txt and
records unavailable pages as ungraded evidence. Below-floor profile details stay
in the local grading artifact for the publication stage to anonymize.

Metrics report coverage, staleness, traps and accuracy separately for each truth
tier. Consensus uses same-day independent votes. A recipe contributes zero votes
and is graded with all of its contributing sources excluded. Where a structured
arm supplies posts, grading derives comparable metrics from original posts over a
28-day window and requires evidence that the sample reaches the start of the
window before estimating cadence.

Content compares up to three themes and formats against an independent sample
with a fixed extractor and a blind judge. The scorer accepts same-day reference
post samples from `truth.jsonl` and can read the public Bluesky author feed when
no sample was captured. Other accounts without an independent sample are
ungraded for content. Reference extraction preserves vendor names from the posts
and runs at most once per cell per grading pass. Job-board recall and precision
cover roles with titles that match the frozen persona's skills or themes on
captured Ashby, Greenhouse and Lever boards. Pay requires matching units and
experience requires an explicit first-party floor. Missing reference fields
have no accuracy score.

Offline fixtures cover all five task families, citation isolation, deterministic
blinding and intervals, recipe provenance, and a $2 model call refused before
transport when the shared ledger has already spent $149.
