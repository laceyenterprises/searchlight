# Running a persona study

This kit is for anyone, a vendor included, who wants to run or sponsor a PRB study. In a study, every search and data
service gets the same persona research tasks on the same day, and each answer is graded against reference values
captured that day. The method is in the [bench README](README.md). The [removal policy](REMOVAL.md) covers the
creators a study names.

```
freeze the set ─► dry run ─► truth capture ─► run ─► import (optional) ─► grade ─► report ─► publish
                              └──────────── one study directory, one ledger, one cap ────────────┘
```

The examples below use the synthetic fixture set: `synthetic-study`, with `creator-a` (`@example-voice`) and
`example-org`. A real study uses a set under `catalogs/persona/`.

## 1. Freeze the study set

Write `catalogs/persona/<set_id>.yaml` with these parts:
- **Personas.** Each has an id, a description, skills, themes, audiences, platforms, exclusions and optional target
  orgs.
- **The panel.** Named creators with their handles on each platform.
- **Target orgs.** Each with its public job-board ids.
- **Task families.** `discovery`, `metrics`, `content`, `communities` and `org_signals`.

[`tests/fixtures/persona/synthetic-study.yaml`](../../tests/fixtures/persona/synthetic-study.yaml) shows every
field.

```sh
sew persona set validate --set synthetic-study
```

The panel policy is checked when the set loads:
- **Size.** Each panel creator has at least 10,000 followers on one platform at freeze time.
- **Activity.** Each has a public post in the last 90 days.
- **Opt-outs.** A handle in [`catalogs/persona/optout.txt`](../../catalogs/persona/optout.txt) is removed before any
  stage runs.
- **Public professional data only.** No contact fields and no personal-life details.

Once a set has run, it is frozen. A new version is a new `set_id`, so comparable runs stay comparable.

## 2. One study directory, one ledger, one cap

Truth capture, the arm run and grading are three paid stages, and they share one study:

| Shared | What it means |
|---|---|
| **Study directory** | `<state>/persona/runs/<set-id>/` by default, or `--run-dir DIR`. Pass the same `--run-dir` to every stage |
| **Ledger** | `spend.sqlite3` in that directory, created by the first paid stage. It records the cap, every reservation and every charge |
| **Cap** | `--max-usd` on every stage must equal the cap the ledger was created with. A different value is refused |
| **Identity** | The ledger pins the set's digest, the UTC observation date and the X request bound (`--x-request-max-usd`). A stage that disagrees with any of them is refused |

**Every billable call reserves first.** This covers reference fetches, arm calls, recipe steps, extraction, judging
and every retry:
- Before the call, the stage reserves a cost upper bound against the remaining study balance, and against the arm's
  cap if one applies.
- If the cost has no upper bound, or the reservation does not fit, the call is blocked.
- After the call, the reservation settles against the actual charge, and only the unused amount is released.

**The ledger is durable.** A reservation survives a crash or a restart. Until its charge is known it counts as spent
in full, so a restart can never spend the same dollars twice. Grading in particular cannot spend what truth capture
and the run already used. For example, with $149 already committed in a $150 ledger, a $2 grading call is refused
before the provider is contacted.

## 3. Dry run

```sh
sew persona run --set synthetic-study --extractor-model MODEL_ID \
  --recipe config/persona/recipes/persona-seed-v1.yaml --max-usd 150 --dry-run > plan.json
```

The dry run makes no calls and writes nothing. It prints the plan as JSON:
- the cells per task family and the arms;
- the estimated spend for the whole study, by stage (truth capture, arm run, grading);
- whether the estimate fits the cap;
- the estimated share of planned metric fields that a first-party or public-page source can cover;
- leave-one-out consensus coverage, marked `pending grading` because it can only be measured after grading;
- the profile fields still to confirm (`--questions` lists them for named cells);
- the opted-out and below-floor counts;
- `known_blocked_cells` and `known_blocked`: every (task, arm) the plan already knows will block before any call, with
  its reason code and how many cells it covers. The reasons are `tool_not_approved` (an unapproved Firecrawl tool: pass
  `--firecrawl-tools` with the reviewed Alexandria contracts), `missing_credential` or `credential_unavailable` (the
  provider has no key in local configuration, which the dry run checks without reading a key) and
  `billing_shape_unpinned`. A recipe cell is listed as `recipe_steps_blocked`, with each step's reason under `steps`,
  when every step it would try is blocked. The list only reports: it never refuses the run, and a step the task does
  not use (Firecrawl structured for a panel without LinkedIn or X accounts) is not listed.

The `approval` block in `plan.json` pins the set digest, the observation date, the caps, the extractor model, every
profile digest and the recipe's digest and resolved steps. Review it, then run on the same UTC day.

**The first study** passes the seed recipe explicitly with `--recipe`. Later studies pass the recipe that the previous
study published. A missing, changed or unresolved recipe is refused before any billable call.

## 4. Truth capture

```sh
SEW_HARNESS_LIVE=1 sew persona truth capture --set synthetic-study --max-usd 150
```

This writes `truth.jsonl` for the UTC day:
- **`first_party`.** Job-board JSON (Greenhouse, Ashby, Lever) and the Bluesky public API. The YouTube Data API,
  GitHub API and X API are read when their keys are configured.
- **`public_page`.** Each creator's own logged-out page, read once by a neutral fetcher. The fetcher obeys robots.txt,
  records a content hash and never reads LinkedIn.

The first paid stage creates the ledger with the approved cap. If you set `--x-request-max-usd` here, pass the same
value to `sew persona run`.

## 5. Run

```sh
SEW_HARNESS_LIVE=1 sew persona run --set synthetic-study --extractor-model MODEL_ID \
  --recipe config/persona/recipes/persona-seed-v1.yaml --max-usd 150 --approved-plan plan.json
```

- **What runs.** Every arm runs every task cell on the observation day, and `recipe.default` runs the pinned recipe as
  one more arm.
- **What is kept.** Each cell keeps its filtered request, the permitted public professional evidence, its cost and
  its latency. Raw vendor responses are discarded once evidence is extracted. Contact fields and personal-life
  details are dropped, even when a vendor returns them unasked.
- **Refusals before any call.** The run refuses to start when:
  - the full-study estimate exceeds the cap;
  - the plan differs from the approved one;
  - the recipe or the shared query configuration changed after approval;
  - the UTC observation day has ended.
- **The manifest.** The first live run writes `manifest.json` from the approved plan. Later runs in the same directory
  must match it.

### Run on a subscription extractor

The run has two model roles: the query writer that prepares shared search inputs, and the extractor that reads
search results and pulls out claims. By default both make a paid OpenAI call, bounded by the fixed model rates and
reserved in the ledger first. Both can instead run on the Claude subscription harness, with the same flags as
`sew persona grade`. Pass the same flags to the dry run and the live run:

```sh
sew persona run --set synthetic-study --max-usd 150 --dry-run \
  --recipe config/persona/recipes/persona-seed-v1.yaml \
  --extractor-harness claude-code --harness-auth broker --claude-broker-provider claude-code \
  --extractor-model claude-sonnet-5-5 > plan.json
SEW_HARNESS_LIVE=1 sew persona run --set synthetic-study --max-usd 150 --approved-plan plan.json \
  --recipe config/persona/recipes/persona-seed-v1.yaml \
  --extractor-harness claude-code --harness-auth broker --claude-broker-provider claude-code \
  --extractor-model claude-sonnet-5-5
```

- **Flags.** `--extractor-harness claude-code` selects the harness, and `--extractor-model` names the Claude model.
  `--harness-auth` and `--claude-broker-provider` need the harness. `--claude-broker-provider` requires broker auth.
  `--judge-timeout-seconds` sets the per-call deadline.
- **No dollars, no OpenAI key.** The writer and the extractor reserve nothing and never read `SEW_OPENAI_API_KEY`.
  The dry run leaves their allowance out of the estimate. Search providers still reserve and bill as before. Calls use
  the same transport as harness grading, including its retry after a temporary process launch failure.
- **The malformed-reply retry applies to both paths.** One more call is made, with no new search.
- **The basis is pinned.** The manifest records `extractor_model` and an `extractor_harness` block (harness, auth and
  broker provider). A run started on one basis refuses to resume on another, whether that is the API or a different
  harness or auth, with a message naming both. Without the flags the manifest is unchanged.
- **A signed-out subscription stops the run.** The run ends instead of saving every remaining cell as failed. Fix the
  login and resume with the same flags.

**Import a native-harness arm** (optional):

```sh
sew persona import --set synthetic-study --arm claude-native.agent --records records.jsonl
```

Each line in `records.jsonl` is one record in the common shape:
`{task, persona_or_subject, field, value, as_of, source_url, via}`. Invalid records are refused.

## 6. Grade

```sh
SEW_HARNESS_LIVE=1 sew persona grade --set synthetic-study --max-usd 150 --seed 20261206
```

- **Scoring.** Each task family has its own scorer. Metrics are scored separately by truth tier.
- **Consensus.** Leave-one-out consensus is computed here. It never counts the arm being scored. For the recipe, it
  leaves out every source arm behind the recipe's answer.
- **The blind judge.** It never sees an arm name, and it sees answers in a shuffle seeded by the recorded seed.
  Vendor names are redacted from what it reads.
- **Refusals.** Grading refuses a study whose set changed, a cap that differs from the ledger, and a directory with no
  ledger.
- **Budget.** Work skipped for lack of budget is marked `ungraded`, with the reason. Reference reads made during
  grading happen only on the observation date.
- **Page reads under load.** A cited-page read that fails for a transient reason (a reset connection, a timeout, a
  busy host) is tried again. The final sweep retries transient reads and subscription model failures once.
  A paid request already dispatched without a usable reply stays ungraded during the sweep. Reads are bounded by
  UTC midnight of the observation day. The command prints a capture summary by reason. On a shared host, add
  `--max-load L` (and optionally `--load-wait-seconds`, default 900) to `sew persona run` and `sew persona grade`:
  workers wait, in 15-second steps and never past the observation day, while the 1-minute load average is above `L`.

### Grade on a subscription harness

Grading has two model roles: the blind **judge**, and grade-time **extraction** (for example, labeling the reference
post sample). By default both make a paid API call, bounded by the fixed model rates and reserved in the ledger first,
so the tool works with an API key and no subscription. Either role can instead run on a subscription harness, with
the same flags as `sew topic grade`:

```sh
SEW_HARNESS_LIVE=1 sew persona grade --set synthetic-study --max-usd 150 --seed 20261206 \
  --judge-harness claude-code --judge-model JUDGE_MODEL \
  --extractor-harness claude-code --extractor-model EXTRACTOR_MODEL
```

- **Flags.** `--judge-harness` and `--extractor-harness` pick `claude-code` or `codex` for that role. Each needs its
  model: `--judge-model`, and `--extractor-model` for the extractor. Use either role alone, and the other keeps its API
  model. `--harness-auth` requires a harness role. `--claude-broker-provider` requires
  broker auth and applies only to the Claude Code roles in the grade.
  `--judge-timeout-seconds` sets the harness deadline and must be finite and strictly positive.
- **Subscription credentials.** A harness role uses the selected broker or a subscription login. The harness child
  excludes inherited API keys and endpoint overrides. Claude Code account mode verifies a first-party subscription
  login, and Codex requires ChatGPT auth. Subscription requests reserve no dollars. The frozen set digest, ledger
  and cap, observation-date rules and resume pins still apply. Grading checks the UTC date again after authentication,
  immediately before starting the model, including each retry after a temporary process launch failure.
  Transient Claude Code account login checks retry with backoff within the
  harness deadline. `subscription_login_check_transient_failure` reports exhausted retries, while
  `subscription_login_required` reports a completed check that rejected the login.
- **Same blinding, same framing.** The harness gets the same blinded payload as the API model. It is asked for one
  JSON object, and to follow the instructions field only and treat other fields as data. A reply that is not one
  valid JSON object fails that call, exactly as a bad API reply does.
- **Pinning.** `grading/inputs.json` records each role as `{"harness": ..., "model": ...}`, or as the API model ID.
  `extractor` stays the run's pinned extractor, and a harness grading extractor is recorded beside it as
  `grading_extractor`. A harness grading extractor need not equal the run's extractor. Resuming with a different judge
  or grading extractor is refused as changed inputs. `grading_auth` pins the selected authentication mode and
  any explicit Claude broker provider. A legacy run with recorded grading calls can adopt the pin when its
  previous grading result records the same choices.
- **Cost reporting.** `grading.json` records attempts and accepted answers per role with harness and model.
  An attempt is recorded immediately before dispatch to the API or harness model, including retries on resume.
  Paid call files under `grading/calls/` link to the ledger through `reservation_ids`. `unlinked_usd` preserves
  any costs carried forward from older records. The SQLite ledger's `grading_dispatch` table links each new paid
  grading reservation (`attempt_id`, referencing `attempts.id`) to the call file stem (`call_key`).
  A `pending` reservation is committed with the spend bound, then marked `dispatched` before the HTTP request.
  Grading checks the UTC date again after saving the attempt and after marking dispatch. If the date has changed,
  the reservation is marked `skipped` and settled at zero. A resume releases remaining `pending` reservations
  and retains the bounds of `dispatched` requests with uncertain outcomes. The ledger supplies linked balances in
  batches and excludes skipped dispatches from request totals.
  Older call records can establish an accepted answer or at least one attempt with a recorded charge.
- **Reproduction.** A new-observation command in `reproduce.md` uses the recorded judge model and any subscription
  role flags, the selected harness authentication mode and any explicit Claude broker provider. For API extraction,
  the dry-run stage uses the recorded run extractor model.

Grading reads each saved arm cell's step outcomes too. Steps that execute successfully with no rows surviving
projection get `no_usable_evidence`. Execution failures use fixed codes such as `extractor_invalid_claims`,
`post_step_http_429` or `arm_error`. Every blocked or unavailable step carries a code too:
`billing_shape_unpinned` when the profile has no pinned billing shape and cost bound (the arm never made a
request), `call_blocked` when a spend cap or another bound refuses a call, `tool_not_approved`, or
`missing_credential`. `approval_requested` means Codex stopped the query writer or extractor for approval.
The same reason can leave a persona grade ungraded. A malformed extractor reply triggers one retry. A step that rejects an extractor reply
records `reply_shapes` whether the retry succeeds or the step fails with `extractor_invalid_claims`. Each shape
records the reply type and up to 10 top-level keys for an object, with unsafe or overlong keys replaced by
`<redacted>`. Reply values are omitted. `REPORT.md` counts diagnostics by arm and reason. Historical failures
without a reason count as `not_recorded`.

A step that failed also saves `error_class` (the exception's class name, or `ProviderError` when the provider
answered with an error status) and `stage`: `search`, `post_step`, `extract`, `poll` or `timeout`. A `timeout`
also saves `timeout_seconds`, the limit that elapsed. A step that never sent a request fails in `search`. No
message, URL, query or reply is saved. The subscription query writer saves one of four reasons on every step that
needed its queries: `query_writer_invalid_reply` (the reply broke the JSON contract twice; `reply_shapes` says how),
`query_writer_unsafe_output` (`filter` is `secret` or `unsafe_text`, never the text), `query_writer_error`
(`error_class` is the exception class only) and `query_writer_unavailable` (no writer was configured).
Writer reply shapes retain only field names from the writer contract, with other keys shown as `<redacted>`.

`REPORT.md` reads each arm's run spend from the ledger, including attempts interrupted before a cell was saved.
Unreconciled reservations count at their reserved amount. A resumed cell includes every ledger attempt linked to
that cell. Older attempts without a cell link stay in the arm total. The Outside saved cells column shows how
much of the arm total is absent from the run costs used for cost per correct answer. Grading attempts with
durable grading links are excluded from the run totals. Older grading attempts can lack those links.

## 7. Resume from the same ledger

Every stage resumes when you run the same command again with the same directory and cap:
- **The ledger.** Settled charges stay settled. An interrupted attempt's reservation counts as spent until its
  charge is reconciled. Grading releases pending reservations that could not have reached HTTP dispatch.
- **The run.** Cells already written are skipped, and only missing cells run. The run's output counts the skipped
  cells as `resumed`.
  Each new attempt must fit the remaining balance. Within the same UTC day, a manifest approved before the
  retirement of `perplexity.sonar` keeps its frozen arms and original approval checks. Any missing Sonar cells
  save `billing_shape_unpinned` before dispatch. New study directories omit Sonar.
- **Grading.** Grading resumes from `grading/inputs.json`, and refuses inputs that changed after grading began.
- **The observation date.** It bounds every paid stage. On a new UTC day the same directory refuses further paid work.

If a batch is unfinished when its observation day ends:
- stop live calls, and keep the ledger as it is: its charges and open reservations still count against the cap;
- exclude the unfinished batch's evidence from grading and publication;
- before starting again on a new date, get a fresh approval with a no-call estimate of the whole replacement, and
  start again from truth capture only if that estimate fits the remaining balance.

## 8. Report and publish

```sh
sew persona report --run-dir ~/.local/share/sew/persona/runs/synthetic-study
sew persona publish --run-dir ~/.local/share/sew/persona/runs/synthetic-study \
  --to reports/2026-12-06-example-persona-study/
python3 scripts/check_reports.py && python3 scripts/build_site.py
```

- **`report`.** Offline and free. It writes `report/`: `summary.json`, `REPORT.md`, `dashboard.html`, `recipe.yaml`,
  `methodology.md` and `reproduce.md`.
- **`publish`.** Writes the same bundle sanitized:
  - no raw responses;
  - opt-outs removed (`--optout` adds a local list);
  - creators below the floor shown as `voice-NN`.
- **Discovery.** The reports gates and the site find the study by its summary's `schema`, the way they find insight
  studies. `sew persona publish` updates `reports/README.md`. The site builder lists the study on the studies page
  and in the report list on the results page.
- **Late opt-outs.** `--replace` refreshes the same bundle after an opt-out.

### Read the spacing results

Compare spacing alongside posting volume. `median_gap_days` gives the typical time between original posts,
`gap_cv` measures unevenness, and `max_gap_days` gives the longest gap. `active_week_share` counts complete weeks
with a post, `long_gap_share` counts gaps over seven days, and `burst_share` counts timed gaps under 12 hours when
at least 80% of gaps are timed. `spacing_posts` and `spacing_window_days` give the sample size and window length.
When the window has fewer than five posts, or the sample fails the coverage rule, the metrics are omitted.
[Posting spacing](README.md#posting-spacing) defines the windows and tolerances.

Look at post recall beside the spacing scores. Missing originals make schedules look more irregular than they
are, and the union of arms can miss posts too. Packs label spacing from samples below 80% recall
`incomplete_sample`. The report and pack compare relative engagement and public views by the gap before each
eligible post. Posts younger than seven days are excluded. The results are observational because topics and
formats can change with spacing, and reach is visible only where the platform shows view counts.

Run `sew persona remeasure --pack PACK` on a later date to produce `growth.csv` for comparable follower
observations and `growth.md` for descriptive correlations across the panel and in sufficiently large follower
tiers. Check `sample_covers_interval` when interpreting those comparisons.

Use `--baseline-posts FILE` with a local analytics export containing `published` (ISO date or date-time) and
`impressions`, with optional `reactions` and `comments`. Impressions usually require author access. The export is
read after every provider call has finished and stays local, along with `own-spacing.csv` and `own-spacing.md`.

## 9. Fairness and disclosure rules

1. **Same day, same tasks.** Every arm gets every task cell on one UTC day, from one frozen set, with frozen profiles.
2. **Every vendor at its documented best.** Profiles follow each vendor's own docs, with links and a rationale per
   field. Unconfirmed fields are listed in the dry run and the report.
3. **Truth is never an arm.** Structured vendor feeds are graded like any other arm. Consensus never grades an arm
   against itself.
4. **Blind judging.** Judges never see arm names. The seed is recorded, so the shuffle repeats exactly.
5. **Honest ranges.** Every score has a 95% range. Overlapping ranges are reported as ties, and the report never ranks
   inside one.
6. **Disclosure.** An imported arm did not run under the study's profiles or ledger. Say so wherever its result is
   quoted. A sponsor, and what it paid for, is disclosed wherever the study is announced.
7. **Corrections are published beside the original numbers, never in place of them.**
