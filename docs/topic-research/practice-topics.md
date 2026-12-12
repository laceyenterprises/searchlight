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

## Claim kinds

`sew topic grade` asks the judge to label all verified claim clusters for a question in one call. The judge sees claim texts with arm names and URLs redacted. Each question with no verified clusters gets an empty result without a model call.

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

The dry-run default adds one call per frozen question for this step. The judge call counts against the shared bound in `model-calls.json`. Extraction, verification, stance and brief writing use that same bound, so allow for them when setting `--max-model-calls`. If grading stops before the claim-kind pass finishes, `grading/completion.json` marks the question incomplete. Rerun `sew topic grade` to fill missing results.

## Strength labels

The first matching rule wins. For domain counts, subdomains of one publisher count together. Only verified sources and verified conflicts count.

| Strength | Rule |
|---|---|
| `unanswered` | No verified claims, or the brief could not produce a checked answer. |
| `contested` | At least one verified conflict. |
| `vendor_only` | Every verified source is `vendor` or `aggregator`. Agreement among these sources alone ranks at most `thin`. |
| `settled` | At least two independent `research`, `practitioner`, `preferred` or `official` domains, at least one `measured` or `case` cluster and no verified conflict. |
| `supported` | At least two independent domains outside `vendor` and `aggregator`, or one `research`, `preferred` or `official` source. |
| `thin` | All other verified evidence. |

## Evidence mix

Each question in `brief.json` includes the counts below. Omitted categories have zero clusters. `BRIEF.md` and `brief.html` show the counts on one line per question.

| Brief field | Meaning |
|---|---|
| `evidence_mix` | Verified cluster counts for the question. |
| `evidence_mix.by_claim_kind` | Each verified cluster counts once under its final kind. |
| `evidence_mix.by_tier` | Each verified cluster counts once per tier represented by its verified sources. A cluster can count under several tiers. |

## Limits

This practice brief reports what verified public sources say practitioners do and what they measured. Recommendations for your situation require a separate assessment.
