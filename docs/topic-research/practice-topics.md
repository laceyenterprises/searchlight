# Practice topics

A reference question asks what a source establishes, such as what a regulation requires. A practice question asks what people do and what results they observed. A firsthand report, a study and a vendor's advice can each answer part of that question. Agreement among vendors alone gives limited evidence about outcomes for practitioners.

## The topic file

These optional fields build on the [topic file fields](README.md#the-topic-file). Domain lists match the named host and its subdomains, the same way `sources.prefer` does. Topic lists extend the built-in defaults.

| Field | Meaning |
|---|---|
| `kind` | `reference` (the default) uses the reference evidence rules. `practice` enables the tiers, claim kinds and strength rules below. |
| `sources.research` | Domains that publish research. Built-in defaults cover `arxiv.org`, `doi.org`, `acm.org`, `ieee.org`, `ssrn.com`, `nber.org` and hosts ending in `.edu`. |
| `sources.practitioner` | Domains where practitioners report their own work. Empty by default. |
| `sources.vendor` | Domains of vendors selling products or services related to the practice. Empty by default. |
| `sources.aggregator` | Domains that collect or summarize material from other publishers. Empty by default. |

See the [built-in tier defaults](../../config/topic/practice-tiers.json) and the [developer blog example](../../examples/topic/developer-blog-practices.yaml). The example has explicit questions and can go straight from validation to freezing:

```sh
mkdir -p ~/topics && cp examples/topic/developer-blog-practices.yaml ~/topics/
sew topic validate --topic ~/topics/developer-blog-practices.yaml
sew topic freeze --topic ~/topics/developer-blog-practices.yaml
sew topic run --topic ~/topics/developer-blog-practices.yaml --extractor-model MODEL_ID --dry-run
```

## Source tiers

`grading/sources.json` records one tier per source. The first match in this table wins. A tier describes the source's role based on its host and the configured lists.

| Tier | When it applies |
|---|---|
| `preferred` | Matches `sources.prefer`. |
| `official` | An official host or the named publisher's own policy page, using the same rules as reference topics. |
| `research` | Matches a built-in research domain or `sources.research`. |
| `practitioner` | Matches `sources.practitioner`. |
| `vendor` | Matches `sources.vendor`. |
| `aggregator` | Matches `sources.aggregator`. |
| `other` | Every other source. |

The effective domain tiers are saved in the run manifest. Older runs capture them on the first grade or resume after upgrade.

## Claim kinds

`sew topic grade` asks the judge to label the verified claim clusters for each question. The judge sees claim texts with arm names and URLs redacted. A question with no verified clusters gets an empty result.

| Kind | Meaning |
|---|---|
| `measured` | An observed number from an experiment, survey or production data. |
| `case` | One named organization's experience. |
| `recommendation` | Advice on what to do. |
| `opinion` | A judgment or belief. |

| Grading field | Meaning |
|---|---|
| `question_id` | The question being graded. |
| `digest` | Fingerprint used to reuse the result when the inputs are unchanged. |
| `kinds` | Final label per verified cluster in `grading/claim-kinds/<question>.json`. |
| `downgraded` | Cluster IDs relabeled from `measured` to `recommendation` because none of their verified claims contained a digit in the claim text outside a link. |

The digit check can also downgrade a firsthand outcome expressed only in words, such as
"signups doubled." The `downgraded` list identifies clusters affected by that rule.

The judge sees one representative text per cluster, capped at 1,200 characters, in batches
of up to 16 clusters. The digit check still uses all verified texts. The dry-run default adds
one call per frozen question for this step. Each batch counts against the shared bound in `model-calls.json`. Extraction, verification, stance and brief writing use that same bound, so allow for them when setting `--max-model-calls`. If grading stops before the claim-kind pass finishes, `grading/completion.json` marks the question incomplete. Rerun `sew topic grade` to fill missing results.

## Strength labels

The first matching rule wins. For domain counts, subdomains of one publisher count together. Only verified sources and verified conflicts count.

| Strength | Rule |
|---|---|
| `unanswered` | No verified claims, or the brief could not produce a checked answer. |
| `contested` | At least one verified conflict. |
| `vendor_only` | Every verified source is `vendor` or `aggregator`. Agreement among these sources alone ranks at most `thin`. |
| `settled` | At least two independent `research`, `practitioner`, `preferred` or `official` domains, at least one `measured` or `case` cluster verified by a source from one of those tiers, and no verified conflict. |
| `supported` | At least two independent domains outside `vendor` and `aggregator`, or one `research`, `preferred` or `official` source. |
| `thin` | All other verified evidence. |

## Evidence mix

Each question in `brief.json` includes the counts below. Omitted categories have zero clusters. `BRIEF.md` and `brief.html` show the counts on one line per question.

| Brief field | Meaning |
|---|---|
| `evidence_mix` | Verified cluster counts for the question. |
| `evidence_mix.by_claim_kind` | Each verified cluster counts once under its final kind. |
| `evidence_mix.by_tier` | Each verified cluster counts once per tier represented by its verified sources. A cluster can count under several tiers. |

## Playbook

After grading a `kind: practice` run, add `--style playbook` to the brief command.
`--style answers` is the default. It replaces the three brief files. Existing `PLAYBOOK.md`,
`playbook.html` and `playbook.json` keep the contents and model-call totals from their last
playbook generation.

```sh
sew topic brief --run RUN_ID --extractor-model MODEL_ID --judge-model JUDGE_MODEL_ID \
  --style playbook --max-model-calls 80
```

The writer proposes up to eight do or avoid items per topic cluster with verified
evidence. Questions outside named clusters share an “Other questions” group.
Each item is one imperative sentence with verified claim-cluster markers at the
end. Avoid items start with “Avoid” or “Prefer X over Y”. The brief's citation
checker verifies markers, numbers, links and polarity, and the blind judge
checks that the evidence supports the action. A rejected item gets one retry.

An item's strength and evidence note count its cited clusters and their sources.
An item touched by a verified conflict is `contested` and shows that conflict.
Each group lists `settled`, `supported`, `thin` and `contested` items in that
order. Within each strength, items citing more `measured` and `case` clusters
come first. Items rated `vendor_only` appear under **Vendor claims not confirmed
by independent sources**.

`playbook.json`, `PLAYBOOK.md` and `playbook.html` are written beside the normal
brief. JSON records kept items and dropped proposals with their reasons. The
human-readable pages carry the practice limits line and link sources at the end.
Playbook writing, checking and retries share the run's cumulative model-call
bound. The playbook's `model_calls` counts all calls made by this brief command.
If the bound is reached before the command finishes, it leaves outputs untouched.
Private artifacts are owner-only and their destination must be outside git work
trees and free of symbolic links.

## Limits

This practice brief reports what verified public sources say practitioners do and what they measured. Recommendations for your situation require a separate assessment.
