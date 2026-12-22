# PRB: the persona research bench

**Which search or data service gets persona research right?**

Teams that build a public voice, plan content or pick accounts to reach start with the same research:
- Who already speaks to this audience?
- How big are their audiences, and how often do they post?
- What do they post, and what performs?
- Where does the audience gather?
- What are the target organizations asking for?

Every vendor claims to answer these questions. PRB measures which one does.

PRB has three parts. The **bench** sends every arm (one service, with its request frozen in a profile) the same
persona research tasks on the same day. It grades every answer against reference values captured that day, and a
blind judge, on a subscription harness or on a pinned API model, grades what a reference cannot settle. The
**tool**, `sew persona research`, turns a persona spec into a research pack. Its default **recipe** is the set of arms
that won each task in the newest published study. The recipe is also graded as an arm, `recipe.default`, so every
study shows whether the mix beats every single vendor.

The bench picks the recipe, the tool runs the recipe, and re-measurement keeps it honest. A pilot on 2026-12-05
([notes](pilot-2026-12-05.md)) found that each service won a different part of the job. It also found that each one
failed in ways nobody notices without a cross-check:
- name-alike profiles;
- reposts counted as posts;
- a year returned as a follower count;
- one creator's follower count differing by about a third between tools.

To run or sponsor a study, start with the [study kit](STUDY-KIT.md). To have a creator removed, read the
[removal policy](REMOVAL.md).

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="../readme/diagram-persona-tall-dark.svg">
  <source media="(max-width: 600px)" srcset="../readme/diagram-persona-tall-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="../readme/diagram-persona-dark.svg">
  <img src="../readme/diagram-persona-light.svg" alt="How a persona study works: a study set of personas, a named creator panel and target orgs passes the panel policy (10,000+ followers, a public post in 90 days, opt-outs removed). Then, in one study directory with one spend cap: sew persona truth capture reads first-party APIs and the creators' own public pages on the same day; sew persona run sends every arm every task the same day, with the recipe as one more arm; sew persona grade scores each task by truth tier, with leave-one-out consensus and a blind judge; sew persona report gives 95% ranges, traps by arm and the next recipe. sew persona research runs that recipe and writes a pack with every number's source.">
</picture>

Published persona studies sit in the [reports index](../../reports/README.md) beside the insight studies. The site
lists them on its studies page.

## The tool in 60 seconds

```sh
sew persona init my-persona.yaml        # a persona spec: skills, themes, audiences, platforms, target orgs
sew persona research --persona my-persona.yaml --max-usd 15 --out ./persona-pack
open ./persona-pack/pack.html
sew persona remeasure --pack ./persona-pack --baseline me.csv   # months later: growth, cadence, engagement
```

- **The recipe.** `research` uses the newest published persona recipe it can find under `reports/`. Until the first
  study is published, pass the seed recipe from a checkout: `--recipe config/persona/recipes/persona-seed-v1.yaml`.
- **Keys.** Keys come from the same variables as every other Searchlight run (see the
  [Quickstart](../../README.md#quickstart)). The seed recipe uses `SEW_EXA_API_KEY`, `SEW_FIRECRAWL_API_KEY` and
  `SEW_PARALLEL_WEB_API_KEY`. The fixed extractor model uses `SEW_OPENAI_API_KEY`. A step whose key is missing is
  marked `unavailable` in the pack; the run continues. Firecrawl's structured LinkedIn and X steps also need reviewed
  provider contracts (`--firecrawl-tools`).
- **A subscription extractor.** `sew persona run` writes queries and extracts claims with the paid OpenAI model by
  default. It can use a Claude subscription harness instead, with no OpenAI key and no model dollars reserved. The
  search providers still bill as before.

  ```sh
  SEW_HARNESS_LIVE=1 sew persona run --set synthetic-study --max-usd 150 --approved-plan plan.json \
    --extractor-harness claude-code --harness-auth broker --claude-broker-provider claude-code \
    --extractor-model claude-sonnet-5-5
  ```

  The run manifest records the harness, the model and the auth basis, and a run cannot resume on another basis. See
  [STUDY-KIT.md](STUDY-KIT.md#5-run).
- **Your own profile stays local.** Put your own handles in `optout.txt` beside the persona spec, or pass `--optout`.
  The persona spec may not name a handle or a URL. `--baseline` is read on your machine after every provider call has
  finished, and it is never sent anywhere. If the CSV is malformed, the dated refresh is still saved with its
  spend and public observations. The refresh README counts withheld voices. If writing the refresh fails after
  the ledger is initialized, the error reports committed spend. Refresh queries reuse the pack's saved themes.
  They omit the original persona description, skills, audiences, platforms and exclusions, so those criteria can
  affect comparability.
- **The pack.** It holds `voices.csv` (with follower tiers), `metrics.csv` (each value with its source, date and truth
  tier, or `unverified`), `spacing.csv`, `content.md`, `places.md`, `signals.md`, a phone-first `pack.html`, a README and the
  resolved recipe. `--max-usd` is a hard cap that includes extraction.

## What a study measures

| Task family | The question | Scored on |
|---|---|---|
| `discovery` | Who already speaks to this persona's audience? | Does the voice exist on the profile it cites; a blind 0–3 relevance score against the persona spec; unique verified voices (the voices you lose if you drop the arm); spread across follower tiers |
| `metrics` | How big is each audience, and how active? | Share of fields within tolerance, by truth tier: ±2% for counts, ±10% for medians, ±0.5 for posts per week. Also field coverage, staleness in days and trap hits |
| `content` | What do they post, and what performs? | Agreement on top themes and formats with labels from the reference post sample, judged blind |
| `communities` | Where does the audience gather? | Each claim verified on its own cited page; size within ±10% of the official page; unique verified communities |
| `org_signals` | What are the target orgs asking for? | Recall and precision of matching open roles against the org's own job board; accuracy of pay and experience floors |

Every score gets a bootstrap 95% range and a cost per correct answer. When two ranges overlap, the arms tie, and the
report does not rank inside a tie.

**Traps** are named by arm. Each arm applies the same feed rules. A trap hit is recorded, never scored as a value:
- **Reposts and other people's posts.** Only original posts count. Reposts, and other people's posts that mention the
  creator, are dropped.
- **Name-alikes.** A follower count must belong to the requested handle. A count for someone else is a trap hit.
- **Year-like counts.** A count field that holds something like `2026` is flagged.

## Posting spacing

Structured arms request the published date-time when the source shows it. Post records keep the source publish date
and, when available, a UTC timestamp in `published_at` rounded down to the minute. A date-time without a UTC offset is
read as UTC. Older records with dates alone still support day-level gaps.

Spacing uses original posts from the 90 days preceding the observation date, with at least five posts in the window.
If the sample stops within the window, at least four complete seven-day blocks must lie entirely newer than its oldest post.

| Metric | Meaning |
|---|---|
| `median_gap_days` | Median days between consecutive posts, rounded to the nearest day when all gaps use dates alone |
| `gap_cv` | Population standard deviation of the gaps divided by their mean. Zero means even spacing |
| `max_gap_days` | Longest gap in days |
| `active_week_share` | Fraction of complete seven-day blocks with at least one post, counted back from the observation date within the window and strictly newer than the oldest sampled post |
| `long_gap_share` | Fraction of gaps longer than seven days |
| `burst_share` | Fraction of timed gaps shorter than 12 hours, shown when at least 80% of gaps have minute precision at both ends |
| `spacing_posts` | Number of original posts in the window |
| `spacing_window_days` | Days from the observation date back to the oldest sampled post, capped at 90 |

Missing posts create false gaps. The bench shows per-arm, per-voice post recall against the highest available truth
post list for that platform, or the union of distinct original posts returned by all arms. Packs use the first usable
metrics sample and compare it with the evidence returned by the other recipe metrics arms within the spend cap.
A union can still miss posts. Packs mark spacing values with recall below 80% as `incomplete_sample`
and use `recall_unmeasured` when fewer than two arms provide comparable post samples.
Spacing has separate scores by truth tier. Tolerances are the larger of half a day or 25% for median gap, the larger
of one day or 25% for maximum gap, 0.15 for gap CV, and 0.10 for each share.

The Spacing section in the pack and bench report pools posts aged seven through 90 days from voices with at least
five eligible posts on a platform. It shows the post and voice counts by gap, from same-day through more than
seven days. Timed gaps also support an overlapping under-12-hour row. Engagement and views are divided by each
voice's median for that platform before pooling. A rate needs a positive median, and engagement needs both
reactions and comments. Medians have fixed-seed bootstrap intervals, resampling voices when more than one contributes.
The public views columns require at least three voices with relative views in the bucket. `spacing.csv` contains
the post-level evidence for voices eligible for named output. Public spacing rows use their own
`spacing-voice-NN` identifiers, separate from the identifiers used in other report sections.

The comparison is observational. A voice's posting schedule, topics and formats change together. It covers recent
posts only, and public reach is available only where view counts are visible.

On remeasurement, `changes.csv` includes the spacing metrics and `growth.csv` pairs earlier and later dated follower
counts. `growth_per_30d` is the relative follower change scaled linearly to 30 days.
`sample_covers_interval` is `yes` when recall is at least 80% and a sampled post reaches the earlier
follower date. It is `no` when recall is measured and either condition fails. It is `unmeasured`
when fewer than two arms supply comparable post samples.
`growth.md` reports Spearman correlations with gap CV, posts per week and active week share, with sample sizes
and bootstrap intervals. Pooled correlations require at least eight voices and each follower tier requires at least
five. Growth differs by account size, so the comparison is descriptive.

For your own reach, pass `sew persona remeasure --pack PACK --baseline-posts FILE`. Export one row per original post
with `published` (an ISO date or date-time) and `impressions`, plus optional `reactions` and `comments` columns.
The command reads the export locally after every provider call has finished and writes `own-spacing.csv` and
`own-spacing.md` with relative impressions and engagement by gap. Keep both files local when sharing the pack.
Impressions on most professional networks are visible only to the author, so the local export is the source for
measuring reach there.

## Truth tiers

Reference values are captured on the run day by `sew persona truth capture`. Every value records its field, subject,
value, date, source URL and tier. The three tiers are reported separately.

| Tier | Where the value comes from |
|---|---|
| `first_party` | Public first-party APIs: Greenhouse, Ashby and Lever job-board JSON; the Bluesky public API; and the YouTube Data API, GitHub API and X API when their keys are configured |
| `public_page` | The creator's own logged-out page: a personal site or a newsletter's about page. One neutral fetcher reads it once, obeys robots.txt and records a content hash. LinkedIn pages are excluded |
| `consensus` | Computed at grading time: the median of at least three independent source arms that agree within ±3% |

**Leave-one-out consensus** never grades an arm against itself:
- Each underlying source arm casts at most one vote per field.
- The arm being scored is left out.
- When the recipe is scored, every source arm that contributed to its answer is left out too. A recipe answer with no
  recorded source has no consensus truth.
- Derived recipe answers cast no votes.

A field with no truth from any tier is scored for coverage only. LinkedIn has no first-party tier, so its fields are
graded against consensus, labelled as such, and never mixed into a first-party headline. The structured vendor feeds
are often the most complete source, but they are arms, never truth.

## The recipe

A recipe names the arms the tool runs for each task family:

```yaml
recipe: persona-default
from_study: 2027-01-15-example-persona-study
tasks:
  discovery:   [exa.people, firecrawl.search]   # union: the ranges overlap, both kept
  metrics:     [firecrawl.structured]           # fallback order for the other tasks
  content:     [firecrawl.structured]
  communities: [exa.search]
  org_signals: [parallel.task]
```

- **Built from the scores.** `sew persona report` writes `recipe.yaml` from the best arm per task family. Tied
  discovery arms run as a union. Other ties become a fallback order.
- **The recipe arm.** The study runs the current recipe as one more arm, `recipe.default`. Where the hybrid wins a
  family, the published recipe carries the concrete steps it ran, with the input recipe's digest.
- **Executable only.** Every step must resolve to a registered arm. Cyclic or unresolved references are refused
  before any call. `recipe.default` is an arm id for the bench only; a recipe step cannot name it.
- **The first study** runs the shipped seed, [`config/persona/recipes/persona-seed-v1.yaml`](../../config/persona/recipes/persona-seed-v1.yaml),
  named explicitly with `--recipe`. Its digest and steps are pinned for the dry run, the live run and the report.
- **Recency.** A recipe records the study and date it came from. The tool shows both, and re-running the study
  refreshes the recipe.

## Arms

| Arm | What it returns |
|---|---|
| `exa.search`, `exa.research`, `firecrawl.search`, `parallel.search`, `brave.search`, `tavily.search` | Pages or answers. Profiles in [`config/persona/profiles/`](../../config/persona/profiles/) use the INS profile format and follow each vendor's documentation ([provider best practices](../insight-bench/provider-best-practices.md)) |
| `exa.people` | Exa search with `category: people` |
| `firecrawl.structured` | Firecrawl's catalogued LinkedIn and X profile and post providers, through the documented provider API |
| `parallel.task` | A Parallel task with a JSON output schema |
| `recipe.default` | The current recipe, run as one arm |
| imported | A native-harness arm added with `sew persona import` from JSONL records |

One shared query-writer and the run's fixed extractor model turn every answer into records of one shape:
`{task, persona_or_subject, field, value, as_of, source_url, via}`. A record is credited to its arm only when the
arm's own source supports it.

## Guardrails

- **Read-only.** PRB never posts, likes, follows or messages anyone, and never logs in to a platform.
- **Public professional data only.** Panel creators need at least 10,000 followers on one platform at freeze time and
  a public post in the last 90 days. Contact fields (emails, phone numbers, home locations) and personal-life details
  are never requested, and are dropped when a vendor returns them unasked.
- **Opt-outs at every stage.** A handle in [`catalogs/persona/optout.txt`](../../catalogs/persona/optout.txt) is
  removed from the panel, from discovery output, from packs and from published files. See [REMOVAL.md](REMOVAL.md).
- **Below the floor.** A creator under 10,000 followers who turns up in discovery appears as `voice-NN` in published
  files.
- **No raw vendor responses** are kept after extraction, and none are published. Keys reach a run only through
  `CredentialResolver` and are scrubbed from every file.

## The result bundle

`sew persona report --run-dir DIR` writes `DIR/report/`, and `sew persona publish` writes the same files under
`reports/<yyyy-mm-dd>-<slug>/`:

| File | What it is |
|---|---|
| `summary.json` | Everything, checked against [`config/persona/summary.schema.json`](../../config/persona/summary.schema.json) (schema `sew-persona-summary`) |
| `REPORT.md` | The human report, rendered from the summary |
| `spacing.csv` | Dated post evidence and within-voice comparisons when spacing was measured |
| `dashboard.html` | A phone-first page: one card per task family, ranges drawn, traps named |
| `recipe.yaml` | The recipe the tool runs next |
| `methodology.md`, `reproduce.md` | How the study was run and how to run it again |

The reports gates and the site find a study by its summary's `schema`, the way they find insight studies. `sew persona publish` updates
`reports/README.md`. The site builder adds the study to the studies page and the report list on the results page. `scripts/check_reports.py` and `scripts/build_site.py --check` must pass before a
study merges.

## Layout

```
<state>/persona/runs/<set-id>/   the study directory, shared by every stage (or --run-dir)
  spend.sqlite3        the study ledger: the approved cap, every reservation and charge, the pinned identity
  truth.jsonl          reference values with field, subject, value, as_of, source URL and tier
  public-pages.json    content hashes of the public pages the reference fetcher read, and the reason for any it could not
  manifest.json        set, profile and recipe digests, observation date, extractor model, caps
  cells/<cell>/<arm>.json   each cell's filtered request, allowed evidence, per-step status and reason code, cost and latency
  imports.json         imported arms
  grading/             inputs.json (pinned grading inputs and roles), calls/ (attempts and cached answer per request key),
                       grading.json (seed, scores, recorded attempts and accepted answers per role, ungraded work)
  report/              the result bundle
```

`<state>` is `~/.local/share/sew` in standalone mode. The [study kit](STUDY-KIT.md) shows how the three paid stages
share this directory and its cap, including how a restart resumes from the same ledger.

## Add a study set

A study set is a YAML file under `catalogs/persona/`, with a version, its personas, a panel of named creators and
their per-platform handles, target orgs with their public job-board ids, and the task families. The synthetic set in
[`tests/fixtures/persona/synthetic-study.yaml`](../../tests/fixtures/persona/synthetic-study.yaml) shows every field.
`sew persona set validate --set SET` prints every policy problem. Never edit a set after its first run: copy it to a
new `set_id` instead.
