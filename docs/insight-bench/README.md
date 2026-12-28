# INS: the insight bench

**Which search or research API finds the most verified insight that no other API finds?**

INS poses one versioned question set to every arm (one service, with its request frozen in a profile) on the
same day. It turns what each arm returns into atomic claims, pools and clusters the
claims per question, and checks every claim on the page that claim cites. It then values the
verified clusters blind. An arm is credited only for claims its own source supports. The headline
is **unique verified insight**: what you lose if you drop that arm.

INS generalizes the one-off [search API head-to-head](../../reports/2026-09-26-search-api-head-to-head/REPORT.md)
(2026-09) into a repeatable command. It keeps that study's method: pooled results, blind and shuffled
grading with a recorded seed, claims verified on their page, strict per-claim credit, values of 3/2/1/0,
unique-to-arm counts, cost per new claim, sign tests and bootstraps. Each vendor's request follows
its own current documentation: see [provider best practices](provider-best-practices.md). To run or
sponsor a new study, start with the [study kit](STUDY-KIT.md). To answer your own questions from verified claims,
use [topic research](../topic-research/README.md).
To compare completed research reports, use the [report quality rubric](report-quality-rubric.md).

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="../readme/diagram-insight-tall-dark.svg">
  <source media="(max-width: 600px)" srcset="../readme/diagram-insight-tall-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="../readme/diagram-insight-dark.svg">
  <img src="../readme/diagram-insight-light.svg" alt="How an insight study works: a question set and frozen request profiles feed a shared query-writer, run once per question and stored; sew insight run sends every question to every service the same day, with a spend ledger, and stores each cell's request, raw response, cost and latency. Grading, with one fixed extractor and a blind judge: extract atomic claims with their source URLs, cluster the same finding per question, verify each claim on the page it cites, and value the verified clusters 0 to 3 blind in a seeded shuffle. sew insight report gives each service's unique verified insight.">
</picture>

The newest published study ranks each service by useful findings per question, with its 95% range; where ranges
overlap, the test cannot separate them. Every study is in the [reports index](../../reports/README.md).
The [December 2026 optimization audit](optimization-audit-2026-12.md) explains how the November grading
affected scores, what each vendor could improve, and why the proposed Google arms require permission.

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="../readme/study-tall-dark.svg">
  <source media="(max-width: 600px)" srcset="../readme/study-tall-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="../readme/study-dark.svg">
  <img src="../readme/study-light.svg" alt="Useful findings per question (Leading software factories and agent-platform architectures · 36 services · 24 questions · 2026-12-14): parallel.search.fast 84.5 (95% range 76.5–91.9, 24 questions); parallel.search 83.7 (95% range 76.8–90.1, 24 questions); brave.search.split 82.1 (95% range 73.6–89.8, 24 questions); exa.search.deep 82.0 (95% range 72.9–89.6, 24 questions); brave.search 79.0 (95% range 69.8–88.0, 24 questions). No clear winner: parallel.search.fast found the most useful findings per question (84.5), but its range overlaps 9 of the other 35 services&#x27;.">
</picture>

## Run it

Before starting paid retrieval, install the PDF reader in the same environment
as `sew`. Insight grading requires it even when there are no PDF citations. If
you installed Searchlight with `pipx`, run `pipx inject searchlight 'pypdf>=4,<6'`.
For a pip-managed installation, run `python -m pip install 'searchlight[pdf]'`
in that environment.

```sh
# 1. See the plan: cells, estimated spend, arms that cannot run here, and profile
#    fields still to confirm. This makes no calls and writes nothing.
sew insight run --set software-factories-2026-11 --extractor-model MODEL_ID --dry-run

# 2. Run every default arm on every question. The run refuses to start if the estimate exceeds --max-usd.
SEW_HARNESS_LIVE=1 sew insight run --set software-factories-2026-11 --extractor-model MODEL_ID --max-usd 200

# 3. Extract, cluster, verify and value, with the extractor pinned by the run.
SEW_HARNESS_LIVE=1 sew insight grade --run software-factories-2026-11-20261111 --judge-model MODEL_ID

# 4. Score into <run>/report/. This is offline and free, and can be re-run any time.
sew insight report --run software-factories-2026-11-20261111
open ~/.local/share/sew/insight/runs/software-factories-2026-11-20261111/report/dashboard.html

# 5. Package a shareable, sanitized study.
sew insight publish --run software-factories-2026-11-20261111 --to reports/2026-11-12-software-factories/
```

- **Choosing arms and questions.**
  - `--arms` takes vendors (`exa`: every default profile for Exa) or arm ids (`exa.search`,
    `parallel.research.pro`).
  - `--questions Q01,Q24` limits the questions.
  - `--arm-max-usd` caps each arm; the default cap is twice the arm's estimate.
  - `--arm-cap-multiplier 1.3` sets the pre-submission arm cap at 130% of the estimate for its
    assigned questions. It excludes `--arm-max-usd`. Resume includes the arm's earlier
    assignments and reuses the saved run cap and arm cap settings when the flags are omitted.
  - Start with one question across the selected arms (`--questions Q01`). The dry run shows its
    estimated cost and lists the unverified fields to check.
- **The extractor model** (`--extractor-model`) is fixed for the whole run. It is recorded in the
  manifest, writes the shared queries, fills Parallel's `client_model`, and extracts claims.
  `grade` refuses a different extractor.
- **Provider API keys** reach the run through `CredentialResolver`.
  - A resolved key fills the profile's header slot (for example `<EXA_API_KEY>`), is scrubbed from
    every file written, and is never printed.
  - **Standalone:** `op run --env-file keys.refs.env -- sew insight run ...`. The env file holds
    `op://` references for `SEW_EXA_API_KEY`, `SEW_PARALLEL_WEB_API_KEY`, `SEW_FIRECRAWL_API_KEY`,
    `SEW_BRAVE_API_KEY`, `SEW_BRAVE_ANSWERS_API_KEY`, `SEW_TAVILY_API_KEY` and
    `SEW_PERPLEXITY_API_KEY`.
  - **Agent OS:** set the matching `*_API_KEY_REF` variables, and the host resolves them through
    the broker.
  - `brave.research` uses the plan-scoped Answers key (`brave-answers`).
- **Query writing, extraction and judging** use judge harness auth (`--harness-auth broker` or `account`).
  The `run` flag also selects subscription auth for per-question Claude Code and Codex. Those cells
  require no API key, record `auth: "subscription"` and keep tool and token usage with $0 marginal
  API charge. `--harness-auth api-key` selects their metered API path, which remains the default when
  the flag is omitted. Grok uses the CLI login through `GROK_HOME` with account or broker selection.
  For pending Claude Code broker work, set `--claude-broker-provider` or
  `SEW_CLAUDE_BROKER_PROVIDER`. The flag takes precedence. For each provider,
  `claude_calls_by_provider` adds active retrieval cells that record the provider and
  recorded query-writing and follow-up calls. Archived cell receipts and retrieval
  retries are outside the count.

`insight run` defaults to `--kernel local`, which runs collection in process.
Use `--kernel host` to submit collection units to the resolved host, or
`--kernel command --kernel-command 'kernel-cli unit'` to use an external kernel.
The shared writer submits one unit per question and uses the pinned
`--extractor-model` with `--extractor-worker-class`. Eligible Claude Code,
Codex and Grok profiles submit one unit per cell. Select classes with
`--claude-code-worker-class`, `--codex-worker-class` or `--grok-worker-class`
for the native profiles you selected. Worker-class flags
accept ordered, comma-separated lists. Choose classes that serve the profile's
exact model and harness. Use separate runs to select different classes for
native profiles with different model pins on the same harness.

```sh
SEW_HARNESS_LIVE=1 sew insight run --set software-factories-2026-11 \
  --questions Q01 --arms claude-native.search,exa.search \
  --kernel host --harness-auth broker \
  --extractor-model MODEL_ID --extractor-worker-class writer-class \
  --claude-code-worker-class native-class
```

The kernel supplies model access for these units. For Claude Code and Codex,
`--harness-auth broker` requests subscription access, the default API-key mode
requires a metered key from the kernel, and `--harness-auth account` keeps the
cells on their local login. Grok uses its CLI login with both `account` and
`broker` and submits units with either setting under Host and Command kernels.
Those runs require `--grok-worker-class` or `SEW_GROK_WORKER_CLASS`. Use
`--kernel local` for local Grok collection. See the
[research desk](../research-desk/README.md#grok-agent-work-units).
HTTP requests and their follow-up checks run locally. Local follow-up checks
use the selected `--extractor-worker-class` when provided. A held native unit keeps
its spend reservation until the kernel finishes. The cell appears only after
a successful result. To resume an interrupted collection, use the same
`--run`, kernel, and profile and auth settings, and include any reserved cell
in the selection. The caller admits one cell at a time and settles its actual
cost before checking the next cell against the arm and run caps. A settled
cell that remains eligible for collection starts a fresh unit on resume.
Metered quota and auth refusals with billable activity produce a failed cell
receipt so the caller can settle the attempt. When a metered unit fails or
is cancelled without a cell receipt, or the kernel no longer knows an
acknowledged metered unit, collection stops for spend reconciliation. Use
`insight reconcile` to record verified spend before continuing the run.

`sew insight run` waits for busy run and set locks for up to 1,800 seconds. `sew insight grade`
and `sew insight regrade` use the same deadline for the run and grading-tree locks. They print
the lock name when they start waiting. Use `--lock-wait-seconds` to change the deadline
or set it to `0` to fail immediately.

`--profile-dir DIR` loads the request profiles and `_shared.json` from a frozen set or local
operator directory without editing the live profiles. Dry runs and manifests identify profiles by
arm and hash. Add `--baseline-profile-dir config/insight/profiles@2026-11` in a source checkout to pair
selected live search arms with the published November search requests. The baseline uses the original
question assignments and stored transforms, including the Q24 publication window, and adds `.nov26`
to its cell ids. Use the same flags when resuming. Both groups receive the live content budgets and
grading. The runner starts new cells and query writing only on the UTC date saved in the manifest.
At UTC midnight, it stops starting new work in that comparison. If planning crosses midnight
before a new comparison starts, rerun the command to plan it for the new date.
Dry runs show that saved date and flag a later-day resume with work left. You can still recover
an interrupted reservation, reconcile spend, grade and report after that date.
Collection reconnects to an admitted unit and releases an unadmitted reservation
without starting a new unit after midnight. An admitted unit that leaves a
quota hold after midnight can incur spend. The report excludes that receipt as
`off_day`. If other cells remain after recovery, collection stops with
`study_day_ended` and reports how many cells remain.
[December pre-registration](preregistration-2026-12.md)

Supply the study's seed and both model identities explicitly when grading:

```sh
SEW_HARNESS_LIVE=1 sew insight grade --run RUN --harness-auth account \
  --extractor-harness claude-code --extractor-model claude-sonnet-5-5 \
  --judge-harness claude-code --judge-model claude-opus-5-5 --seed 20261212 \
  --extraction extract-v2 --extract-mode per-result
```

The run and each cell record their method version. Start a new run to submit cells after a
method change. Stored runs remain available to grade and report. Save the dry-run output with
the study checkout commit. It includes the assigned questions, run date, writer and runner
versions, and input hashes.

## Extraction

`extract-v2` sends the documents first. Each source carries its number, URL, title, stored
`published` date or `null`, result text, and any returned `page_text`. The extractor picks a
verbatim quote of at most 200 characters, then writes one atomic claim that the quote supports.
The per-cell response has this shape:

```json
{"claims":[{"text":"The queue uses an append-only log.","source":1,"quote":"The queue uses an append-only log."}]}
```

- `source` is the integer from the supplied source list. An answer claim without a link can
  use JSON `null`. The parser also accepts number strings such as `" 3 "`, `"[3]"`, `"S3"` and
  `"#3"`, URL strings matching a supplied URL, and lists whose first resolvable entry supplies
  the citation. URL matching ignores the HTTP/HTTPS scheme, leading `www.`, trailing slashes,
  fragments and `utm_*` parameters. Each unresolved source yields a null URL for that claim.
- If sources exist and over half the parsed claims have unresolved citations, the extractor gets
  one corrective retry. The reply with more resolved citations supplies the claims, with the first
  reply kept on ties. Raw replies for every attempt stay local under `extract/<Q>/raw-replies/`.
- Each claim stores `quote` and `quote_found`. The latter checks for the quote in the cited
  source text or `page_text` after collapsing whitespace and folding case. A research answer
  can supply a quote next to a link without providing the linked page text. Such a quote has
  `quote_found: false`. Independent page verification still determines credit.

| `--extract-mode` | Search cells | Research answer cells |
|---|---|---|
| `per-result` (v2 default) | One call per result, capped at 8 claims. The result supplies the URL implicitly. Keep up to 60 claims by taking one from each result in rank order before taking the next from each. | One call, capped at 60 claims. |
| `per-cell` | One call for the cell, capped at 25 claims. | One call, capped at 60 claims in v2. |

### Method versions

The grading manifest pins `extraction_version` and `extract_mode`. Fresh insight grades default
to `extract-v2`. `sew insight grade --extraction extract-v1` uses the original per-cell extraction
contract with a 25-claim cap on both kinds of cell. Legacy grading trees imply `extract-v1` and
`per-cell`. A resume keeps the tree's method and refuses a different version or mode. Compare
scores only within the same extraction version, mode, and answer rendering version. The new
citation handling and claim limits change what can earn credit, so extract-v2 scores are not
comparable with extract-v1 scores.

### Regrade stored cells

```sh
SEW_HARNESS_LIVE=1 sew insight regrade --run RUN --extraction extract-v2 --judge-model MODEL_ID
sew insight report --run RUN --grading grading-extract-v2
```

Regrade reads the stored cells and re-runs extraction, clustering, verification and valuation
in `grading-extract-v2/`. `--out NAME` selects another new directory inside the run, and
`--extract-mode per-cell` selects one extraction call per search cell. The original `grading/`
is preserved. The corresponding report goes in `report-<grading name>/`.
After an interrupted regrade, repeat the command with `--resume` and the same `--out`
and model settings. Completed artifacts are reused and the call limit applies anew.

Regrade makes zero search or research API calls and spends nothing from the vendor ledger.
It uses the run's pinned extractor and the same live model controls as `grade`. Use
`--max-model-calls N` to bound all extractor attempts and judge calls. Verification uses saved
page captures when available, and can fetch cited pages directly when a capture is missing.
Without a grading override, grading and regrading inherit a cap explicitly set on the run.
The automatic run cap applies to query writing and gap planning only.
Full stored cells are needed for a faithful replay. Private runs stay local and cannot be
published as insight studies. Topic runs use `sew topic grade`.

## Import an external arm

An arm produced outside the bench can join a run as a graded arm. The first use is a native
harness research run:

```sh
sew insight import --run software-factories-2026-11-20261111 --arm claude-native.agent \
  --claims claims.jsonl --label "Claude Code native WebSearch/WebFetch" \
  --note "freeform research brief mapped to questions afterwards; not posed each question verbatim"
```

- **Input.** `--claims` is JSONL with one claim per line: `{qid, claim, source_url, retrieved_via}`.
- **Cells.** Each question with claims becomes one `ok` answer cell. Its response is the claims as
  text with their URLs, so the run's own extractor re-extracts them, and verification, clustering and
  valuation treat them like any other arm. The pre-split claims are never trusted as they are.
- **Manifest.** The entry is marked `imported`, with the label, the note, the source file's sha256 and
  the cost basis: `reported` with `--usd`, otherwise `unknown`.
- **Refusals.** A question that is not in the set or the run is refused, and so is an arm id that
  collides with a profile. Only the imported arm's own cells are written; re-importing replaces
  exactly those.
- **Report.** Imported arms are marked `(imported)`, and the report prints their caveat. They did not
  run under the run's profiles, date or spend ledger, so their latency is n/a, and their cost is n/a
  unless `--usd` reported it.

## Fairness rules

The full list, with the vendor evidence behind it, is in
[provider best practices section 9](provider-best-practices.md#9-fairness-rules). The bench
enforces these rules:

1. **Same day, frozen parameters.**
   - The run id defaults to `<set>-<UTC date>`, so re-running the same command on the same day
     resumes that run.
   - The manifest freezes the hashes of the set, `_shared.json` and runnable profiles, along with
     the extractor model. Pending terms records can refresh on resume. An arm recorded as pending
     can start running only in a new run.
   - For each question, the bench settles one arm's cell before starting the next. The report lists
     any cell that ran on a different day from the run date.
2. **Each vendor at its best.**
   - A profile is the exact request body that vendor operation receives, and the exact headers,
     beta headers included. The body is chosen from the vendor's documentation as read on the frozen
     date, with docs links and a rationale per field.
   - Search arms and research arms are separate arms: `exa.search` and `exa.research` each earn their
     own credit.
3. **The same question, the same shared transforms.**
   - Baseline arms that take natural language receive the verbatim question (`{{QUERY}}`).
   - Research arms get the one shared `{{RESEARCH_BRIEF}}`.
   - The shared query-writer prepares inputs before the first arm runs, using the pinned model and
     prompt. Parallel and Perplexity consume its objective or keyword queries through their
     existing profile slots. A study can also pre-register search variants that use the stored
     facets for separate queries or request a bounded follow-up round.
   - Freshness questions apply each profile's `freshness_overlay`, dated from the run date.
4. **Same top-k, same evidence budget.**
   - Each search arm delivers at most 10 results in vendor order for the baseline.
      [Query variants](#query-writing-and-search-variants) interleave ranks within each round.
      URLs that differ only by
     scheme, host case, `www.`, a trailing slash, fragments or tracking parameters (`utm_*`,
     `gclid`) share a single result. The `ref` parameter is kept because it can select a document
     revision. The first URL and rank are kept, and text is merged before top-k and page fetches.
   - `_shared.json` sets the same `bench.item_chars` and `bench.page_chars` for every arm. The
      defaults are 6,000 characters per result and 20,000 per fetched page. Research answer
      renderers have a 60,000-character budget, with a 40,000-character legacy fallback.
   - Link and image labels survive cleanup. Navigation, repeated passages and surplus whitespace
     are removed. When a cut is needed, vendor excerpts come first, then passages with the most
     terms in common with the question or shared objective, then the head for ties.
   - Cleanup keeps footnote text and preserves the formatting and repeated rows or lines inside
     Markdown tables and fenced code blocks that fit within the evidence budget.
   - The extractor reads the URL, title, bounded result text and any bounded fetched page text.
     When the result has text and space permits, the ISO publication date is included as a line
     in its text. Cells also store `published` separately, `dated_item_share`, `duplicates_merged`,
     and any per-URL `fetch_errors`. `chars_delivered` counts the selected vendor text before
     cleanup, and `chars_kept` and `clip` describe what the extractor sees.
     Filtered search cells count `results_excluded_by_domain` once per canonical URL.
   - The manifest records the budgets and `insight-run-v6`. Standalone November frozen profile runs and
     existing `insight-run-v2` manifests retain the original field order, exact-URL deduplication
     and head cuts.
   - HTTP cells record `http_receipt_version`, retry attempts, vendor warnings, and any reported
     stop or finish reason. Warnings from submissions, polling, results and fetches remain available
     in the cell receipt. Per-URL fetch errors stay attached to their result.
   - A response is never cut. On the general HTTP path (single requests, asynchronous research and
     the aggregate of a split search), one over 1,000,000 serialized characters is stored as
     `{"_full_response": "<cell>.response.json.gz", "sha256": ..., "chars": ...}` in the cell, and
     the full body sits in that gzip file next to the cell. Streamed Anthropic cells
     (`anthropic_cell`) and native harness cells return before that check and keep the full
     response inline at any size. `sew.insight.receipts.load_response` returns the inline or
     sidecar response and raises on a missing or damaged file. Sidecars are local only and are
     not published. A legacy cell with a `_truncated` response renders as "answer unavailable:
     receipt truncated" with `truncated_receipt: true`. Its **answer** yields no claims, but any
     stored result items stay eligible for extraction. A published bundle keeps the flag on the
     cell and leaves out the answer's extract, so replaying the bundle rejects the same claims.
5. **Strict credit.**
   - An arm is credited with a claim cluster only when one of its own claims in that cluster is
     supported by the page that claim cites.
   - Claims without a source are uncited. Claims that cite a failed capture are unverifiable.
     Pages that refuse automated fetching (HTTP 403), render only with JavaScript, or are
     videos remain unverifiable. The capture identifies itself honestly and does not imitate a
     browser.
   - Each page is fetched in a child process, and a failure is a typed `reason` on the page
     record, never a lost message. Permanent reasons are `tls_error`, `blocked_address` (the host
     resolves to a non-public address), `source_too_large`, other `http_4xx`, `bot_challenge`,
     `near_empty` and the `pdf_*` reasons. They are tried once and reused when grading resumes.
     Transient reasons are `connection_failed`, `fetch_timeout`, `http_429`, `http_5xx`,
     `capture_worker_failed` (the child crashed or could not start; the record names the
     exception class and a scrubbed last stderr line) and `capture_worker_timeout` (the child
     did not finish start-up). The 30-second fetch deadline starts when the child reports it is
     ready, and start-up has its own 30-second bound, so a slow start on a busy host is not
     counted as a slow site. A transient page is retried up to two more times, after about 2 s
     and then about 8 s. Start-up, fetch and backoff share a 120-second budget, with optional
     host-load waits outside that budget. The record keeps `attempts` and
     the reason of each failed attempt. `grade` and `regrade` then try each page and question
     that still ended transient once more, in the same process, before the result is written,
     and print a capture summary: counts by reason, transient apart from permanent. A record that
     predates typed reasons (`fetch_failed`) is fetched again on resume. None of this changes
     what a captured page contains: the same fetch, parser and limits give the same text.
   - On a shared host, `--max-load L` (with `--load-wait-seconds S`, default 900) makes `run`,
     `grade` and `regrade` wait, in 15-second steps, while the 1-minute load average is above
     `L` before each capture, judge call or native arm. After `S` seconds a worker goes ahead
     anyway, so load never fails a run. A judge call on a subscription harness that times out
     or whose process fails gets one more attempt; a paid API call is never retried.
   - A claim is unsupported when its captured page was judged and did not support it.
6. **Blind valuation.**
   - Judging payloads carry no arm labels, and `assert_blind` refuses one that does.
   - The value judge sees cluster texts in a shuffle seeded by the recorded grading seed, with no URLs.
   - Tested vendors' brand names are redacted, unless the question or reader context names them.
   - Exa `notices` reach the extractor. Vendor `warnings` never reach a model.
   - Clusters are valued against the set's reader context, and against its baseline knowledge file if
     there is one. A finding the baseline already states scores 0.
7. **Frozen budgets, scored as returned.**
   - When a research run reaches its frozen `timeout_s`, the runner calls the vendor's stop endpoint
     once where one exists (Exa `/stop`). It checks the vendor status before settling and scores
     the output collected by a confirmed stop. An unconfirmed stop requires reconciliation.
   - Status and result polling GETs back off on transient failures. Paid search and fetch GETs
     get one attempt. A 5xx on a paid GET deliberately stops the run for reconciliation because
     it does not establish whether the vendor charged for the request. Streamed and asynchronous
     submissions get one attempt. Other synchronous POSTs may retry HTTP 429. Receipts record each
     retry's stage, attempt and reason.
   - The runner saves the reservation and submission marker before the provider call. On interruption
     it settles a saved receipt once or retains the estimate for an ambiguous cell. An async receipt
     preserves the vendor run handle when available. Definite pre-send failures are uncharged and
     remain eligible on resume.
   - Resume can collect a $0 subscription cell again when its receipt records
     `interrupted_submission` or `interrupted_before_submission`. It saves the old receipt
     in `cell-history/` before removing it from the active cells. The run summary and report
     count the archived receipts.
   - An ambiguous paid submission stops the run. The runner blocks other runs of the same set in the
     same runs directory while a reservation is pending or spend is unreconciled. If a process
     interrupted the run, repeat the original command with `--run RUN` using the original run ID
     to settle the interrupted reservation and surface the stopped cell. Confirm the total charge
     and that any queued or active work has ended with the vendor. Record the verified cell total with
     `sew insight reconcile --run RUN --cell Q01/ARM --actual-usd AMOUNT`. The command preserves
     the original receipt and records the adjustment in the ledger. To resume eligible cells, use
     `--run RUN` again so the command keeps the original ledger and assignments across UTC dates.
   - An oversized response is staged beside its cell before the cell is committed. A resume
     finishes whatever it finds, for an insight cell and for a topic cell alike. If only the staged
     body survived, the resume publishes it as the cell's sidecar and records the cell as an
     uncertain `recovered_staged_response` error, never as `interrupted_submission`. The stopped
     cell then needs the same spend reconciliation as any ambiguous submission.
   - `empty` cells have no usable result or answer text. `refused` cells have an explicit refusal.
     Both are coverage failures and are excluded from scored question samples. Resuming the same
     run keeps these completed cells and makes no new provider call for them.
   - Brief refusal-like answers with a semicolon or contrast clause can still be scored. This
     keeps evidence that follows an opening caveat eligible for grading.
   - The report includes assigned questions, attempt counts, terminal status and omissions by
     question. Same-run November pairs require two graded responses from the study day.
     Their Holm column covers the report's pairs. Apply the December study's 11-pair
     correction to the question rows as specified in the pre-registration.
   - The report lists per-arm coverage exclusions beside each paired comparison with missing
     answers among questions both arms ran. A question can count against both arms.
   - All answer-kind cells can record `vendor_stop` with the vendor's status, reason or reported
     limit. The report counts only abnormal reasons and statuses as vendor stops.
     Streams use the last reported finish reason unless a benchmark limit was reached, and
     retain distinct reported reasons when they differ.
     `warnings` retains vendor warnings, including those returned by polls and fetches.
   - After an async run is accepted, HTTP 520 through 524 on status polls are transient and
     polling can continue until the deadline. HTTP 501 and 505 are terminal.
8. **Spend caps.**
   - A ledger in the run directory reserves the next cell's estimate against the cell, arm and
     run caps. It settles the cell before admitting another, so at most one in-flight cell can
     cross a cap. Budget wall time for the sum of cell runtimes and each profile's pacing
     delays across all questions and arms. A cell that fails the preflight is recorded as
     `skipped_cap`. An overrun is recorded under `cost.overshoot_usd`, by cap.
   - A run whose estimate exceeds the run cap is refused, so the arms that start first cannot use up
     the budget of the others.
9. **Pre-registered variants only.** Variant profiles such as `exa.research.xhigh` are opt-in. They
   are named on the command line and reported beside their primary arm.

### Query writing and search variants

`writer-v3` writes one shared output per question. The objective restates the question, describes
the pages that would answer it, and preserves any explicit time horizon. It has a 1,000-character
limit. There are two or three keyword queries and two to four focused sub-questions called facets.
Both kinds of query have a 200-character limit and omit `site:` operators. The prompt asks for the
question's key entity in each search. The runner checks the structure and limits, and retries an
invalid reply once with the failed checks in the prompt. Each correction quotes the offending
phrase and names it as "phrase N of M". It saves the output and `writer_version` in
`query-writer/<Q>.json`. Resumes reuse the saved output, including `writer-v1` and `writer-v2` files,
and a run pinned to either version keeps that version's validator. If both attempts produce unusable
replies, cells that need that question's writer output end with `writer_invalid`, and the cell's
`error` holds the final violation text. Other cells continue.
A final transport failure records `writer_transport_failed` in the local cell. Published
`writer_invalid` cells retain their error class and omit the free-form error text.
Interrupted local writer attempts retain accrued usage for resume. If resuming after a checkout
change replaces a kernel writer with accounted calls, the planner receipt marks the retired
usage as unmeasured so its cost is reported as unavailable.
Handled kernel writer failures store usage by unit ID in `query-writer/<Q>.failed-usage.json`.
Recollecting a unit refreshes its rows, and a distinct unit adds its own rows. Once the writer
succeeds, the final receipt includes the accumulated calls in its flat `usage` list.

Malformed JSON gets a fixed response-contract correction. Public bundles retain
the field, index, and reason for dropped phrases. The rejected text stays in the local run.

`writer-v3` differs from `writer-v2` in two ways. Both rest on an offline sweep of the production
writer over both study sets, in which the strict `writer-v2` limits left 15 of 48 questions usable
within two attempts.

- **Word tolerance band.** The shared prompt still asks for 3 to 6 words per keyword phrase and
  targets 6. The validator accepts 3 to 8, because the model regularly writes 7 or 8 words and
  those phrases are sound. The prompt text is unchanged, so the writer's instructions and its
  recorded measurements stay the same.
- **Compliant phrases are kept.** When a list has surplus phrases, or some phrases break a limit,
  the validator keeps the first compliant, distinct phrases exactly as written, up to 3
  keyword phrases or 4 facets. It does this only when at least two remain. It never truncates or
  rewrites a phrase. Each phrase it drops is listed under `dropped` in the saved output as
  `{"field", "index", "text", "reason"}`, where `index` is the zero-based position in the reply's
  array. A reply with nothing to drop has no `dropped` key. The objective limit is unchanged and
  still rejects the whole reply.

Profile values can route the objective with `{{OBJECTIVE}}`, use the facets as a list with
`{{FACETS}}`, or splice them into an array with `{{FACETS...}}`. Register either search variant
before running the study. Both are opt-in and excluded from baseline arms.

- **Facet fan-out.** `fanout: {"source": "facets", "merge": "round_robin", "max_queries": 4}`
  sends one request per selected facet, with starts spaced by the profile's `pace_seconds`.
  All participating arms read the same stored list in the same order. Requests overlap and the
  merge takes rank 1 from every query, then rank 2, and continues in that order, removing duplicate
  URLs and keeping at most 10. A mix of successful and failed first-round requests records the
  cell as `partial`. Use `{{QUERY}}` in the profile for a single-query field, including
  `["{{QUERY}}"]` for an array. On resume, the runner retains a partial cell if repeating the
  round would replay a billed or ambiguous POST. Other partial cells can retry under the
  remaining spend cap.
- **Gap-driven follow-up.** `followup: {"max_queries": 2, "model": "{{EXTRACTOR_MODEL}}"}`
  gives the pinned model the question, the facets and short title and snippet excerpts from the
  first round's retained results. It can propose up to two searches for uncovered facets or
  return an empty list. Any new results are interleaved within the second round and appended after
  the first, within the same limit of 10 unique URLs. A full first round can leave no room for new
  results. The runner makes at most one planning call per cell and counts it, including failures,
  against `--max-model-calls`. Once the bound is reached the cell keeps its first-round results.
  An extractor-class stop during the gap check saves the first round as `partial`.
  If its POST was billed or could have been billed, resume retains that cell and
  neither grading nor rubric scoring includes it. To collect the question again,
  start a new run for that question and arm once the extractor is available, and
  budget for another first round.
  Gap-planning calls serialize across arms because the shared harness transport stores usage and
  error details on the instance. Serial calls keep those details associated with the correct cell.

Each variant cell records the rendered requests, ranked result URLs per query, duplicates of
retained URLs, and billed search calls. Post-steps fetch from the final list. Before starting a
cell the ledger reserves for the maximum number of searches using the profile's estimate, plus
$0.01 for a possible gap-planning call. When a profile declares `est_cost_usd_post_steps`, that
portion of its estimate is reserved once for the final fetches. The ledger settles each search's
observed cost or estimate, the fetch cost, and the gap call's list-price cost when available. A gap call with unknown
pricing settles at the $0.01 estimate. A skipped gap call adds no cost.

## Scores

| Metric | Definition |
|---|---|
| Insight | a credited cluster valued 1 or more |
| Weighted | the sum of values (3 decision-changing fact or measured result, 2 specific new design detail, 1 corroborating or minor, 0 generic or trivia) |
| Unique | an insight credited to exactly one arm |
| Share of pool | the arm's weighted score over the pooled weighted value; shares overlap |
| Pooled headroom per question | the union of distinct verified insights across arms, with each arm's unweighted share of the union |
| Cost per (unique) insight | the arm's recorded spend over its (unique) insight count |
| Uncited rate | claims without a source / all extracted claims |
| Unsupported rate | unsupported claims / claims judged on their cited page |
| Unverifiable rate | claims citing a failed capture / all cited claims |
| Uncitable cells | successful answers explicitly recorded as having zero citations |
| Grading cost | extractor and judge tokens and spend at the configured model prices, beside the vendor ledger |
| Overlap matrix | the insights each pair of arms both earned |
| If you could only buy k | a greedy order by added weighted insight, with ties going to the cheaper arm |
| Per-question winners | the arm(s) with the top weighted score on each question |
| Is the lead real? | the leader against each arm on per-question weighted score: an exact sign test with Holm adjustment, and a seeded question-bootstrap 95% CI, each labeled with n |
| Profile fields to confirm | every `unverified` profile field, to check against the recorded requests and responses |

Repeat runs are comparable when they share the set hash, profile hashes, grading models and method versions,
including extraction version and mode.
`sew insight report` writes a **comparable key**, and appends the run to
`<state>/insight/history/<set>.json`. The report then tabulates every earlier comparable run.

## The result bundle

`sew insight report` writes `<run>/report/`:

| File | What it is |
|---|---|
| `summary.json` | Everything, versioned and checked against [`config/insight/summary.schema.json`](../../config/insight/summary.schema.json): the set, the sponsor and disclosure, each arm's profile hash, docs and unverified fields, per-arm metrics with n and 95% intervals, overlap, best-k, per-question winners, every cluster with its claims, arms, verdicts, values and sources, spend, and the caveats |
| `REPORT.md` | The human report, cross-linked like the summary |
| `dashboard.html` | One self-contained page: data embedded, no network, works from `file://` and when published |

**Every metric and every claim links to the raw files it came from:** the cell, the extract, the
cluster, verify and value files, the query-writer output and the ledger. The bundle is stable:
re-reporting an unchanged run writes identical bytes.

When the renderer marks an answer uncitable, the arm note explains that the
answer carried no citations. For older runs that lack renderer metadata, an
arm with only uncited claims gets a note about extracted claims without links.
The report header and summary record the extraction, rendering, verification
and reporting method versions.
Summaries may also carry an optional `corrections` list of notes in
`YYYY-MM-DD: explanation` or `YYYY-MM-DD — explanation` format, shown before the
results in the report and dashboard. Preserve the original figures and explain
any change there.
`score()` and `sew insight report` retain corrections from the run's existing
`<run>/report/summary.json` while recomputing scores; `sew insight publish` carries
them into the published bundle. If a correction was added only to a published
summary, copy its `corrections` list back to `<run>/report/summary.json` before
re-scoring or re-publishing that run. A fresh run has no corrections to inherit.
All stored arm notes, including imported-arm caveats, also appear on report,
dashboard and studies ranking rows; the Markdown arm cell includes the note.

**The dashboard** has a view for each of these:
- the leaderboard, sortable by every metric;
- what only one arm found;
- the overlap heatmap, with counts in every cell;
- best-k marginal contribution;
- cost against unique insight, with marker shapes for search, research and imported arms;
- a per-question drill-down: clusters, arms, verdicts, values and sources;
- claim search;
- every raw file.

The arm filter applies to every view. The dashboard follows the system theme, or you can switch it.
It is keyboard navigable (arrow keys move between tabs) and readable at phone width. Every color
signal also has text or a shape.

**`sew insight publish`** packages a study under `reports/<yyyy-mm-dd>-<slug>/`, following the
2026-09 head-to-head:
- the bundle, the set, the frozen profiles, and generated `methodology.md` and `reproduce.md`;
- `data/`: the manifest, the ledger, the query-writer output, sanitized cells, extracts,
  clusters, verdicts and values;
- a link from `reports/README.md`.

Published items record `chars_delivered`, `chars_kept`, `clip` and SHA-256 digests of the
delivered and kept text. The delivered digest is null if the full text is unavailable in an
older, clipped response. Claims keep their source index, short quote and quote match when
available, verdict and capture status. The recorded verdicts, clusters and values reproduce
the scoring arithmetic. Result text, raw responses, raw extractor replies and captured pages stay local, and their
links read *local only*. Resolved redirect URLs keep their full form in local evidence. Public
bundles omit query strings and fragments from resolved redirect URLs. Publish validates and stages
its replacement before swapping the existing bundle, and restores the previous bundle if installation
or site generation fails. The published bundle passes `scripts/check_reports.py`. The gates and the site find
studies by their summary's `schema`, so rebuilding the site adds the study with no list to edit.

## Running the report rubric with a kernel

`insight rubric` defaults to `--kernel local`, using the existing in-process
writer and judges. `--kernel host` submits the rubric's model work to the
resolved host. `--kernel command --kernel-command 'kernel-cli unit'` uses a
compatible executable. Both take ordered `--writer-worker-class`,
`--judge-worker-class`, and `--agreement-worker-class` lists and use the
same model defaults as Local. The role's model flag overrides its default.
Command takes its expected harnesses from `--writer-harness`,
`--judge-harness` and `--agreement-judge`. Host resolves each harness from
its class metadata. When a model flag is omitted, the corresponding harness
flag still selects the default model pin for Host. If a class uses a different
harness, pass its harness flag or set the role’s model explicitly to a model
the class allows. The two judges still require distinct harnesses.
`--dry-run` checks the kernel flags without resolving Host class metadata
or launching the Command executable.

```sh
sew insight rubric --run RUN --kernel host \
  --writer-worker-class class-a --judge-worker-class class-b \
  --agreement-worker-class class-c
```

The kernel handles sign-in and quota waits while the rubric submits batches
of up to four call keys per stage and role. Inventory repairs stay with the
original inventory call. Repeat the command to reuse the call cache and
resume outstanding units. Keep the run's private `.rubric-units/` directory
for that resume. Active and successful units take precedence over failed
or cancelled retries. When a failed or cancelled batch is superseded,
the rubric saves its usage in `schedule.json` before removing its bundle.
If a kernel call times out or its process fails, repeat the rubric command
to resume the interrupted unit and reuse its completed calls. A succeeded
unit with unusable output keeps its usage receipt, and the next run plans
replacement work for the affected call keys. Local plans using
`--claude-token-pool` resume with the original pool. Their call keys include
the Local pool identity. Use a separate run directory to switch between
Local with a token pool and Host or Command, in either direction.

Each rubric plan's `schedule.json` records `rubric_cost` totals for the
writer, judge and agreement roles. Its `units` map records per-call usage,
the kernel and any cost supplied by the kernel. `known_usd` prices available
usage at the bench's listed rates. Calls without price or usage are counted
as unpriced, including Local transport failures with no usage. Cache hits
do not add spend to the current plan. The schedule sets `legacy_unmetered`
when it reuses an older reply with no record that its call was metered.

## Grading

`insight grade` and `insight regrade` default to `--kernel local` and use
the in-process grader. Use `--kernel host` to submit model work to the
resolved host, or `--kernel command --kernel-command 'kernel-cli unit'`
to use a compatible executable. Kernel grades take model pins and the ordered
`--extractor-worker-class` and `--judge-worker-class` lists. The run and grading
tree can supply saved model pins. Host can also use a class's default model.
The kernel handles sign-in and
quota waits. The grader prints queued, held, running, done and failed counts
to stderr, including the reason for each kind of hold.

```sh
sew insight grade --run RUN --kernel host --unit-size 4 \
  --extractor-model EXTRACTOR_MODEL --extractor-worker-class class-a,class-b \
  --judge-model JUDGE_MODEL --judge-worker-class class-c
```

`--unit-size N` caps the cells per extraction unit and the cited pages per
verification unit (default 4). Clustering and valuation each use one unit per
question. `--max-model-calls` reserves the remaining invocation allowance
for one unit at a time. A resume reuses current artifacts and collects
completed units whose files are missing, even after the checkout changes.
Ordinary failures and cancellations at the current code ref can retry with
the original unit ID and committed replies. After a checkout change, retrying
failed or cancelled work starts a fresh unit at the current ref and retains
the old unit's usage in its receipt. `grading_reply_unusable` starts a new unit
with an empty checkpoint. A committed extraction timeout also starts a new unit.
It carries forward replies and usage up to the first timeout in each affected
cell and keeps the committed replies from other cells. Grading prefers active
or completed work before reading deadline checkpoints. An ordinary failure or
cancellation of the replacement at the current timeout retries that unit.
A new replacement uses the eligible deadline checkpoint with the most reusable
replies. When the source result is unavailable, it can start with an empty
checkpoint.
Billing totals count carried calls once and retain the original timeout usage.
A kernel that has forgotten a unit leaves its old receipt intact and starts work
with a fresh call allowance. A verify unit that hits a blinding failure replans
its other pages. Only the offending page stays failed at the same code ref.
Uncaptured
pages and questions with no findings to value are recorded without submitting
model work. For `regrade`, use the same output directory with `--resume`.

The grading tree's `units.json` records the latest collected attempt per unit,
including its role, candidate classes, kernel, usage and available cost. A
kernel can report the class that ran a unit in `Result.worker_class`. The
receipt uses `null` when the kernel omits it and for LocalKernel.

The verifier captures each cited page once with a bounded fetch (`insight-verify-v4`). A
citation with an `http://` URL is fetched at the `https://` URL of the same host, path and
query, with a port only when a non-default one was cited, because some search vendors return
`http://` for pages served over HTTPS. Every redirect target, including one that names
`http://`, is upgraded the same way before the next hop. The capture never requests plaintext,
and every hop keeps the HTTPS, credential and public-address checks and the limit of 5
redirects. Local `resolved_url` records the URL actually fetched.

A page that classifies as `near_empty` gets two more chances, with no script run. First, its
text is extracted again with `<noscript>` content included, since some pages keep the whole
article in that fallback, and that text is used if it captures. Second, an active meta refresh
of at most 5 seconds with a URL is followed as one more redirect hop (same upgrade, checks and
limit). Relative refresh targets use the document's first active `<base href>`, when present.
Refresh tags inside templates and script content are inert. Pages that already capture keep exactly the same text.

PDFs need the optional reader: **install `searchlight[pdf]` before grading, because insight
`grade` and `regrade` refuse to start without it.** The grading metadata records the installed
reader and its version. Each PDF extraction records the reader that performed it.
PDF bytes are read up to 20,000,000 bytes (declared PDFs and `%PDF-` bodies);
a larger one is `pdf_too_large`. The extracted text is capped at 2,000,000 characters, and
HTML and text keep the 2,000,000-byte limit. Recognizable HTML without a declared type keeps
that limit even when it mentions `%PDF-` near the start. Inside the capture, a missing reader is
`pdf_reader_missing` and a corrupt or image-only PDF is `pdf_unreadable`.

A rate-limited page (HTTP 429) is retried once after its `Retry-After` wait, capped at 8
seconds and 4 when the header is absent or unreadable. A second 429 is recorded as `http_429`.
A response marked `x-vercel-mitigated: challenge` or `cf-mitigated: challenge` is a bot
challenge, not a rate limit: it is recorded as `bot_challenge` at once, whatever its status,
before any redirect or retry. GAP's own capture is unchanged. A verify record is reused only when its
`insight-verify` version and digest both match, and a page capture only when its version
matches and its failure reason does not warrant retrying. Grade and regrade refetch older
captures with unknown PDF provenance and PDFs extracted with a different reader. Regrade keeps
the original capture date and resolved URL when reusing a capture. A regrade under v4 never
reuses v3 captures or verdicts. Before replacing evidence from an older verification method
in place, grading saves the prior page and verdict records under `verification-history/` in
that grading tree. Those records stay local. Report and publish require verdicts for current
claim URLs to match the tree's recorded verification version. Obsolete verdicts stay local.
Finish grading or regrade into a separate tree if current verdicts differ.
Unreadable PDFs, block, login and consent pages, bot challenges, and captures with fewer than 500 characters of main
text get a capture-failure reason. The verifier skips those pages and their claims earn no
credit. Captures are kept in the local grading cache. A fresh grading directory permits a new
capture.

Google grounding links are followed during grading, as soon as their citations are known.
Run grading within seven days of the cell date. If grading starts later and needs a fresh
capture, the grader records a warning. The capture records `resolved_url` when the redirect
reaches a publisher. Reports with Google arms disclose that publishers who opt out via
Google-Extended cannot be cited.

Clustering (`insight-cluster-v6`) weights each token by `log((n + 1) / df)` over the question's distinct
claims, so shared topic words count for little. Each claim keeps its 8 most similar partners at an
IDF-weighted Jaccard of at least 0.15. Pairs sharing a number carried by at most 6 claims are
added at any score. The candidate count is therefore at most `8 * n` plus those anchors. The run
prints the distinct claims, candidate pairs and how many batches the pending candidates would fill
before filtering or re-queuing. Filtering can reduce how many judge calls are needed, while
re-queuing and retries can add calls.

Exact duplicates fold first. Each cluster then has a representative claim, and two clusters merge
only when the judge says their two representatives are equivalent, so a chain A≈B≈C≈D does not
join A and D unless a representative comparison says so. The earlier closure over pairwise
verdicts (`insight-cluster-v4`) let one cluster take 1,286 of 1,605 claims in a 34-arm question.
A merged cluster keeps the representative of the larger cluster, and a tie goes to the lower claim
index. Candidates run in descending similarity, so representatives are the most typical phrasings.
Each round takes the next `50 * 8` candidates, maps them to their current representative pairs,
drops same-cluster pairs, duplicates and pairs already in the verdict cache, judges the rest in
batches of up to 50, and applies the merges in candidate order. A merge applies only while both
representatives still represent distinct clusters; otherwise the candidate is re-queued. The round
size does not depend on `--workers`, which only sets how many batches run at once, so the clusters
do not depend on thread timing or worker count. When a model-call limit or a per-call budget guard
is active, clustering judges one batch at a time so a batch and its retries finish before the next
batch can use the budget. Each candidate causes at most one representative-pair judgment unless
a merge invalidates it and it is re-queued, plus the probes described below. The checkpoint records
`pairs_considered`, `rep_pairs_judged`, `requeued`, `pairs_scanned`, the verdict
cache, each cluster's representative and the cluster-size distribution (largest five and the
singleton count); the run prints the same counts when clustering ends. Every round writes a
checkpoint. If a batch fails or the call limit stops a round, the checkpoint saves successful
verdicts from that round and leaves its candidates and clusters at the start of the round.
On resume, the grader requests only missing verdicts before applying that round's merges.
Representatives alone still let a member ride along through two levels of merges, so v6 adds a
merge probe. When the judge accepts a representative pair, the cluster whose representative survives
must also be judged equivalent to up to `PROBE_MEMBERS = 2` other members of the absorbed cluster:
the members least similar to the surviving representative by the same IDF-weighted Jaccard, ties to
the lower claim index. Exact-duplicate members are not probed, and an absorbed cluster with no other
member needs no probe. A probe judged not equivalent blocks the merge; the blocked merge is recorded
and its verdicts are cached, so the same pair is not judged twice. Probes use the same blinded
`EQUIVALENT` payload and batch size, as a second phase of each round: judge the representative
pairs, judge the probes of the accepted ones, then apply merges in candidate order. A merge applies
only while the absorbed cluster is unchanged and the same representative still survives since the
probes were chosen; otherwise it is re-queued. A merge also never applies while any cached verdict
says the surviving representative differs from any current member of the absorbed cluster, even a
member that was not among this round's probes. The check runs when probes are planned, so a merge
already known to fail is not probed again, and again when merges apply. A blocked merge is refused
again while the same representative survives, even if the absorbed cluster later gains members; if the
roles later reverse, the new survivor is checked against its own known negatives. Each
blocked (survivor, absorbed) pair is recorded once. The probes add at most two judgments per accepted
representative pair. The `EQUIVALENT` prompt is unchanged. The checkpoint also records
`probe_pairs_judged`, `merges_blocked_by_probe` and the blocked merges, and `pairs_judged` counts
representative and probe pairs together.
Valuation waits for clustering to complete. Paraphrases without lexical overlap can still be missed.

New bundles use summary schema v3. The report and dashboard renderers preserve the v2
format for existing bundles.

Grading records token receipts for extractor and judge calls, including retries when the
transport supplies their usage. It prices those tokens against `config/price-table.yaml` and
records the rates, date and basis. Missing usage or pricing leaves the grading total
unavailable, with any priced subtotal shown beside vendor spend.

### Choosing worker classes

Use `--extractor-worker-class` and `--judge-worker-class` for `insight grade`
and `insight regrade`. For `insight rubric`, use `--writer-worker-class`,
`--judge-worker-class`, and `--agreement-worker-class`. Each flag accepts an
ordered list such as `class-a,class-b`. The corresponding environment variables
are `SEW_EXTRACTOR_WORKER_CLASS`, `SEW_JUDGE_WORKER_CLASS`,
`SEW_WRITER_WORKER_CLASS`, and `SEW_AGREEMENT_WORKER_CLASS`. A flag takes
precedence over its environment variable. These variables apply to every
subcommand with that role flag, and the CLI names the variable when it supplies
the selection. Agent OS supplies the classes,
credentials, allowed models, and capacity at runtime. A class's configured
fallbacks are considered after the explicitly listed candidates. A role can use
a worker class or a legacy account selector.

```sh
sew insight grade --run RUN \
  --extractor-worker-class class-a,class-b --judge-worker-class class-c
```

A role starts on a ready class that serves its `--<role>-model` pin. If the
model is omitted, the first selected class supplies the model pin. A resume
prefers the last bound class when it is still eligible. A usage limit, the
consecutive `--auth-failure-threshold`, or Agent OS reporting `at_floor` or
`exhausted` can move the affected role to the next eligible class. The refused
request is retried there. `--max-account-switches` limits the total swaps per
invocation. If no candidate can serve the role, grading pauses at its checkpoint
with the candidate reasons and the earliest known reset. If the worker-class
host service is unavailable or returns invalid data during class or model
resolution, routing reports the host failure and keeps the saved model pin.

The model pin normally applies to every swap. To allow a change for a specific
role, pass `--allow-model-change ROLE` with `--model-change-reason TEXT`.
The grading metadata and report caveats record each permitted model change.

Grade and regrade check which extracts and judge artifacts still need work.
Rubric reuses saved replies and selects a class when a role needs a new reply.
The primary and agreement judges must use distinct harness families. A class
that matches the other judge's bound or legacy harness is ineligible, including
during a swap. Each judge keeps its initially selected family so cached replies
and later calls remain comparable.
The tree records skipped roles, selected classes and models, candidate refusals,
and the time, role, old and new classes, trigger, and models for every swap.
A credential provider can rotate inside a class while its harness and model
stay pinned. Grading records those changes in `worker_class_provider_history`.
A role found to need work later is bound at its first call. The same remaining-work
check applies to legacy harness and account flags. Research arms keep their
configured harnesses and accounts.

## Layout

```
<state>/insight/runs/<run-id>/
  manifest.json          set, _shared and profile hashes and bodies, run date, writer and extractor versions
  query-writer/<Q>.json  writer version, shared objective, keyword queries and facets
  model-calls.json       cumulative query-writing and gap-planning calls
  ledger.json            spend per arm, caps, interrupted reservations and reconciliation
  cells/<Q>/<arm>.json   request (headers with key slots only), raw response, items, notices,
                         cost and usage receipts, latency, stopped_at_timeout, retries, vendor_stop, warnings
  cell-history/<Q>/<arm>/<digest>.json  interrupted subscription receipts kept on resume
  grading/               grading.json (version, mode, seed, models, auth requests and receipt descriptors),
                         extract/, clusters/, pages/, verify/, judge/
  report/                summary.json, REPORT.md, dashboard.html
<state>/insight/history/<set>.json
```

Every artifact records a digest of its inputs, so a rerun redoes only what is missing, transient or
stale. `grading.json` also freezes the requested extractor/judge model and auth identities before
work begins and records any serving model identities reported by the CLI. A resume enforces these
pins, with a broker account change allowed under the rules below. Use `regrade` to select a new tree for extract-v2
grading. Legacy grades without a request record are reusable only
when their recorded descriptors match. A resume that makes no calls keeps its receipt metadata.
When a Claude Code account reaches a usage limit without a pool, grading finishes calls already
running, saves checkpoints, and exits non-zero with the reset time if available. Repeat the same
`sew insight grade` command to resume. The refusal consumes no retry and leaves no question marked
incomplete on its account. If a citation retry is refused, the extraction stays uncheckpointed
and resume extracts that cell again.
Raw vendor text stays in the state root and is never committed.

## How research answers are rendered

The grader reads the final answer from the stored response. Citation markers
index the vendor's source list in returned order (Tavily: the report's own numbered list, see below), with repeated URLs sharing a
number. The grader excludes favicons, logos, tracking pixels and search result
pages. It keeps the full answer when it fits in 60,000 characters and otherwise
stops at a complete section, paragraph, line or sentence. An oversized answer
with no boundary inside the budget is omitted.

- **Parallel** renders Task content with its field-level `basis` citations and short evidence excerpts when space allows. Responses citations follow the vendor's annotation spans.
- **Exa** renders Agent prose with grounding citations or structured findings with each row's source URL.
- **Tavily** renders Research `content`. Its report ends with its own numbered list (a `Sources` or `References` heading followed by lines such as `[3] https://...`), and the inline markers refer to that list, whose order can differ from the `sources` array. The renderer maps each marker to the list's URL and falls back to the `sources` array only for a number the list lacks, or when the report has no list. `render.citations_from_list` counts the inline markers resolved from the list. Structured findings are rendered one per line.
- **Perplexity** renders the Agent's final message and resolves `[n]` and `[web:N]` against search result IDs, a nonempty citation list, or a single result list by position.
- **Brave** renders Answers content and converts `<citation>` chunks to source markers. Research answers without citation chunks have an empty source list.
- **Firecrawl** renders the Agent's `data` with its `sources` and any explicit row-level citations in the returned data.
- **Anthropic** renders the final group of Messages text blocks with their web search and web fetch citations. A trailing tool call or result preserves the last available answer.
- **OpenAI** renders Responses text and inserts markers at the ends of its web search citation spans.
- **xAI** renders Responses text and uses inline citation links and the declared citation list.
- **Native CLI** renders the final answer and any linked citations without reading tool output.
- **Google** renders Gemini grounded text with markers at the ends of supported segments. Deep Research Interactions use the final report and its citations.

The optional structured research profiles record `structured_output` with the parser version and
selected format, including when a timeout leaves a response available. If the structured payload
cannot be decoded, the renderer uses the available vendor prose and citations and records the
fallback reason.
[Exploratory profiles](provider-best-practices.md#exploratory-profiles)

Unknown response shapes fall back to the legacy 40,000-character view and URL
scan. Answer extracts record the renderer, input and output character counts,
and mapped and unmapped citation counts before the budget cut. A cut records
`chars_dropped`. A research answer with an empty source list records
`render.uncitable`.

`grading/grading.json` records `answer_render_version`. Existing answer grades
without that field use `render-v1`. Use `sew insight regrade --extraction extract-v2`
to grade stored answers with the current `render-v7` in a new tree.

## Add a question set

Write `catalogs/insight/<set_id>.json`:

```json
{
  "set_id": "my-topic-2026-12",
  "title": "...",
  "frozen_on": "2026-12-01",
  "context_for_judges": "Who reads the findings and what counts as valuable to them.",
  "baseline": "my-topic-2026-12.baseline.md",
  "questions": [{"id": "Q01", "text": "...", "freshness_days": null}]
}
```

- `baseline` is optional. It names a file next to the set that holds what the reader already knows.
- `purpose` is optional set-level author context. `area` is an optional question grouping for study authors.
  These fields are kept in the set and its digest for reference. Judges and reports use their own inputs.
- Never edit a set after its first run. Copy it to a new `set_id` instead, so history stays comparable.

## Add or change an arm

Profiles are data. A new vendor product, Exa 3.0's for example, is one file
`config/insight/profiles/<arm>.<operation>[.<variant>].json`. Response parsing goes through that
vendor's adapter in `sew/providers.py`, with a generic fallback that reads any record carrying a
web URL.

Profile sets are dated. `config/insight/profiles/` is the current set (2026-12). A set that a published report
measured is kept beside it as a frozen copy, `config/insight/profiles@2026-11/`, and is never edited: the
report's comparable key hashes those exact bytes. Change a current profile in place, never a frozen one. Runs take
a different set through the `profile_dir` argument of `sew.insight.run.plan_run`.

| Field | Meaning |
|---|---|
| `arm`, `operation`, `variant` | the vendor, the product and an optional pre-registered variant; together they form the arm id and the file name |
| `endpoint` | HTTPS method and URL, or the documented CLI surface when `harness` is set |
| `harness` | `claude-code` or `codex` for a supported native CLI arm. Its `kind` is `answer` and `params` pin the brief, model, and run settings |
| `headers` | header templates, including slots such as `{{SESSION_ID}}`. A key slot `<EXA_API_KEY>` names the `CredentialResolver` id; a profile whose slot no id serves is not runnable |
| `params` | the request body or CLI settings, using `{{QUERY}}`, `{{RESEARCH_BRIEF}}`, `{{OBJECTIVE}}`, `{{KEYWORD_QUERIES}}` (a list, or spread with `{{KEYWORD_QUERIES...}}`), `{{EXTRACTOR_MODEL}}`, `{{SESSION_ID}}` and the date slots. Harness answer arms can use `{{EXTRACTOR_BRIEF}}`. |
| `freshness_overlay` | applied when a question has `freshness_days`. A dotted key (`advanced_settings.source_policy`) sets or merges; `<path>_suffix` (`query_suffix`, `messages[0].content_suffix`) appends text |
| `post_steps` | `[{op: fetch, endpoint, params with {{TOP_K_URLS}} (one batch call) or {{URL}} (one call per page), top_k}]`. Default fetch depth is 3. `op: perplexity_context` enables the opt-in Perplexity Context fetch. |
| `text_fields` | optional ordered response fields. Selected fields and vendor `highlights`, `description`, `summary`, `excerpts` and `chunks` are joined. Profiles without this field use the adapter's usual item text. |
| `keep_unique` | retain up to this many unique results with non-empty text, within `top_k`. For Perplexity multi-query Search, request up to twice this number, capped at 20. |
| `source_exclude_domains` | Optional profile hostnames to exclude, including subdomains. The bench applies these before the result cap and fetches, or when rendering answer citations. |
| `structured_answer` | Opt-in research profile field that enables the versioned structured parser for Exa, Parallel or Tavily. |
| `async` | `timeout_s` sets the request timeout for synchronous profiles. Polled profiles also use `poll_endpoint` with an `{id}`-style slot and may set `result_endpoint`, `interval_s`, `terminal_states`, and `on_timeout` (a stop endpoint) |
| `terms_gate` | Pending terms appear as `not run: vendor terms` in the plan, dry run, manifest and report. The dry run emits `not_run` only when it contains pending arms. Record the requirements, source URL and any permission in the profile |
| `platform` | Gemini uses the Developer API by default. After permission, `gemini-platform` selects the Cloud endpoint in `gemini_platform` |
| `top_k`, `pace_seconds` | results kept and the courtesy gap after each cell |
| `est_cost_usd_per_question`, `max_usd_per_question`, `cost_model` | the default reservation and dry-run estimate, optional per-cell USD cap, and pricing notes. In API-key mode Claude Code reserves at least `max_budget_usd` and uses that amount as its estimate if the harness returns no cost. Measured spend always wins. Reported credits are priced at `cost_model.usd_per_credit`, or at the bench's upper-bound rate |
| `params.max_budget_usd` | required positive finite limit for `claude-code` profiles, enforced by the CLI in API-key mode |
| `unverified_fields`, `unverified` | fields the docs did not confirm, shown by `--dry-run` and in the report |
| `default_arm`, `optional` | `false` or `true` respectively keep the arm out of runs that do not name it; variants are never default |
| `docs`, `rationale` | the evidence for every choice |

## Cost

At the frozen estimates, the 24-question software-factories set costs about **$108** for the twelve
arms that ran. Per question:
- **Search arms:** $0.005 to $0.036.
- **Research arms:** $0.30 (Parallel ultra), $0.50 (Exa high, Brave research), $0.60 (Perplexity
  high), $1.00 (Tavily pro) and $1.50 (Firecrawl, 1,000-credit cap).

`--dry-run` prints the reservation estimates. Live cells use these cost bases.

- `measured` uses vendor dollars or observed billing units. Exa reports `costDollars`, Perplexity
  reports `usage.cost`, Brave streams `<usage>`, and Parallel reports SKU counts or the billed
  tier on a completed task or response. Anthropic, OpenAI and xAI use reported token and tool
  usage at published rates when a dollar receipt is unavailable. Each call's billing fields
  are kept in `cost.usage`.
- Tavily `usage.credits` and Firecrawl `creditsUsed` use the rate and source in
  [`config/price-table.yaml`](../../config/price-table.yaml). A completed paid Firecrawl Agent
  cell that used the free allowance retains zero billed credits. Its
  `list (free allowance used)` dollar cost uses the request's `maxCredits` at the table rate, or
  the profile estimate if no credit bound was set. The receipt carries a zero `marginal_usd`
  charge for the free allowance and the ledger uses that charge. When vendors supply both dollars and
  credits, the charge uses the dollars and the receipt keeps the credit count. Firecrawl caps travel in the exact profile
  body as `params.maxCredits` for Agent and `params.scrapeOptions.parsers` (PDF `maxPages`) for
  Search.
- `list (queries counted)` prices Gemini token usage plus Google Search calls at the published
  fee. The call count is the `grounding_tool_count` entry of type `google_search` in the usage
  block when it is valid, which is also what `cost.tool_counts.searches` reports. Otherwise it
  is the distinct nonempty grounding queries in the response. An invalid or missing counter
  without visible queries leaves the cost estimated, including when the response has a Google
  Search step with no query text; the count is never assumed to be zero. An explicit zero
  counter stays valid and is priced at list. The count excludes the effect of any
  free allowance. Reconcile it against Cloud Billing's grounding and token SKUs for the same
  run window. [Google pricing](https://aistudio.google.com/docs/pricing)
  - Live Gemini receipts retain per-call billing evidence in `cost.usage` and the number of
    billed calls in `cost.billed_calls`, including when the full response is truncated.
  - Interactions prices cache separately when cached tokens exceed the reported prompt count.
    When a nonzero cache count fits within the reported prompt count, the receipt uses an estimate
    because the usage block leaves the overlap ambiguous. Search-only tool traces exclude
    `usage.total_tool_use_tokens`, and URL Context-only traces bill those tokens as input. Mixed
    traces or missing tool evidence leave the allocation estimated when URL Context was enabled
    or the saved evidence cannot establish whether the tool was used. The estimate retains the
    raw token aggregate and is at least the sum of independently priced token charges and search
    fees. Receipts save whether the rendered request enabled URL Context for repricing.
    For overlapping cache counts, the estimate uses the cache-inclusive prompt allocation as
    the lower bound. Repricing can recover missing tool traces for a single call from its saved
    full response.
    Cloud `usageMetadata.toolUsePromptTokenCount` bills as input independently of URL Context.
  - The cache rule above is an assumption, not a measurement. This repository holds no
    Interactions usage schema and no billed amount for any Interactions call. Its three recorded
    usage blocks, from the 2026-12 smoke on Q01 (`SMOKE_USAGE` in `tests/test_insight_cost.py`),
    do not settle the overlap. The `gemini.search` block (127,193 cached tokens against 3,236
    input tokens) cannot be cache-inclusive, so a prompt count does not always include cache. The
    two Deep Research blocks have a cache count within the prompt count (15,573 of 313,073 and
    55,054 of 614,996) and read the same under either rule. Pricing therefore switches abruptly
    at the boundary: a cache count equal to the prompt count is an estimate, and one token more
    is priced as separate cached input. Reconcile one partial-cache call against Cloud Billing
    before relying on list pricing for that band.
  - Live settlement and repricing select Gemini tariffs using the saved study date. A historical
    freshness date still controls request rendering for November comparisons.
  - List-priced receipts record `price_source` and `price_as_of`, the older verification date
    among their token and search rates.
  - The pricing page lists per-token rates for `gemini-3.8-flash` and per-query search fees. It
    bills Deep Research agent inference at standard list rates without naming the agent's model or
    giving an agent rate, so Deep Research cells keep the estimate and record the reason under
    `estimate_reason`. Their search counts still come from the usage block.
- `estimate` applies when at least one billed call has incomplete pricing evidence. The cell
  uses the profile estimate as a floor and retains any usage it received.

Run `sew insight reprice --run RUN` to print stored and recalculated spend as JSON without
calling vendors or writing run files. It uses the current price table and the run's saved
profiles. For Firecrawl free runs, it uses the median reported credits of the paid cells on the
same arm when available. Legacy cells retain measured totals for receipts that were discarded.
Gemini repricing applies the current table's rates effective on the saved run date. Older Gemini
`computed_list` cells can be repriced when their saved response still contains usage.
For example, `RUN` can be `reports/2026-11-11-software-factory-insight-bakeoff/data`. The repriced
totals are normalized costs and can differ from billed cash spend.

Grading
runs on harness auth. Extraction starts with one model call per search result in `per-result`
mode and one per cell otherwise. Clustering batches 50 candidate pairs per call, verification
batches claims by cited page, and valuation runs by question.

### Grading and rubric cost receipt

```sh
sew insight cost-receipt --run RUN --reference-model claude-fable-5-2
```

The offline command reads grading unit usage and report rubric schedules. It
writes `cost-receipt.json` and `cost-receipt.md` under
`<run>/report/`. `--run` accepts a run directory or run ID. `--state-root`
selects the state directory used to resolve an ID.

Use `--include-collection` to add acquisition costs and a cost-per-finished-report
table for each rubric plan. API totals use ledger spend when available. Native
harness totals value the latest saved attempt per cell at API list rates.
`band: unknown` means the saved token counts cannot identify the pricing band.
The receipt shows an upper multiplier when the price table supplies one. Costs
show as unavailable when usage or rates are missing, charges are unsettled, or
API ledger spend cannot be attributed to the selected subset of cells.

`--reference-model` defaults to `claude-fable-5-2`. The receipt prices the
recorded tokens at each model's own rates and at the reference rate using
`config/price-table.yaml` or the table supplied with `--price-table FILE`.
Both columns are estimates with rate bases and sources. Input token counts
include cache reads and writes. Those tokens use the corresponding cache
rates when available and the input rate otherwise. With multiple priced write
retentions, the estimate assumes the shortest because unit usage only records
aggregate writes. Legacy and unpriced calls leave coverage gaps in the totals.
Subscription and local calls have zero incremental per-call billing in the
receipt. Metered charges without recorded dollar amounts show as unavailable.
Units with amortized cost and no new or unmeasured calls contribute zero to
incremental billing and to both token-price estimates.

The amortized estimate uses kernel cost data first. `--plan-prices FILE` can
supply missing estimates using actual quota attribution recorded per unit.
Supply one quota window per unit and a share between zero and one. The formula
is `plan_usd × window_seconds / billing_period_seconds × window_share`. Costs
with neither source show as unavailable.

```yaml
version: 1
units:
  "<unit id from the grading index or rubric schedule>":
    plan_usd: 100
    window_seconds: 18000
    billing_period_seconds: 2592000
    window_share: 0.25
```

### Reference model spot check

```sh
SEW_HARNESS_LIVE=1 sew insight spot-check --run RUN --reference-model MODEL --sample 20
```

`--sample N` draws up to N eligible cells, balancing the sample across arms
and questions. `--seed S` defaults to `0` and reproduces the selection for
the same eligible cells. `--role judge` is the default. It holds the
production clusters and support verdicts fixed and reruns valuation. A cell
agrees when every credited finding receives the same 0–3 score. Cells need
at least one current valued finding. `--role extractor` reruns claim
extraction and compares normalized claim text and source URLs. Its score is
distinct claim count. Use `--set-root PATH` for a custom frozen question set
and `--state-root PATH` to resolve a run ID from another state directory.

`--kernel` accepts `local`, `host`, or `command`. Local is the default and
can infer the native worker class from recognized Claude and OpenAI model
IDs. Use `--reference-worker-class CLASS` to set it explicitly. Host and
Command require that flag. Command also requires `--kernel-command PREFIX`,
the command protocol CLI prefix. A configured resolver checks whether the
class serves the requested model. A standalone Command kernel checks its
class pins at admission.

`--noise-reruns K` defaults to `1`. The production model reruns on the same
sample and on the recorded class for each task. Override those classes with
`--production-worker-class CLASS`, which must serve the production model.
The override is required for noise reruns when sampled tasks lack a recorded
class, including legacy Local grades. Use `--noise-reruns 0` to skip those
calls and report production noise as unavailable.
Production reruns require a recorded model pin. Validating an override
without a rerun requires a resolver that knows the class.

The Markdown and JSON reports live in `<run>/report/spot-check/` under a
directory for the experiment. They show agreement and rerun disagreement
with descriptive 95% Wilson intervals, score differences, the portion of
reference disagreements within observed cell-level rerun noise, and separate
reference, noise, and total spend. Repeat the same command from the same checkout commit after a partial
failure to reuse completed unit outputs and include recorded spend from previous attempts. A changed
checkout commit starts new units and excludes receipts from earlier commits. A failed or cancelled unit can
retry when its result is unavailable. Spend depends on the usage the kernel can recover. The grade and its
pins are read-only.

## Native and Gemini arms

The insight bench can send one question per cell to Anthropic Messages, OpenAI Responses or xAI
Responses. These research arms use the same brief and freshness suffix. Claude Code and Codex
run with isolated configuration and the shared extractor brief. Their cells are labelled harness
arms. `sew insight import` records freeform native-agent evidence with its own provenance.
The native CLI arms use the corresponding `SEW_ANTHROPIC_API_KEY` or `SEW_OPENAI_API_KEY`.

Native HTTP POST submissions are sent once per attempt. If the transport fails or returns a
5xx, the ledger charges the profile estimate when no measured cost is available. The synchronous
xAI, Gemini Carbon and Gemini Flash profiles have a 1200-second request timeout.

Gemini Deep Research, Deep Research Max, Carbon grounding and the Flash harness are pending written
permission covering raw storage, automated grading and citation fetches, and publication. The Gemini
platform option takes `GOOGLE_CLOUD_PROJECT` and a short-lived OAuth bearer token from
`SEW_GEMINI_PLATFORM_ACCESS_TOKEN` or its `_REF`. The Cloud Interactions route for Deep Research
still needs confirmation. Gemini list-price accounting counts Google Search calls at the published
rate and ignores the free allowance. Deep Research uses the profile estimate when the serving model
and its token rates are unavailable.

Google's self-serve Custom Search API is closed to new customers and ends on January 1, 2027.
Web Search Service requires a negotiated partner ID and a human end user's IP. Scraper-based
services offer no first-party Google API contract for a repeatable study. The benchmark uses
Gemini's grounded answer surface subject to its terms gate. [Custom Search](https://developers.google.com/custom-search/v1/overview) ·
[Web Search Service](https://developers.google.com/web-search-service) ·
[Grounding terms](https://aistudio.google.com/docs/terms#grounding-with-google-search)

## Deviations and deferred work

- **Query-writer temperature.** Harness transports cannot set temperature 0. Every arm and every
  resume reads the same stored writer output for a question.
- **Brave.**
  - LLM Context (`/res/v1/llm/context`) is called as profiled. Its `grounding.generic[].snippets`
    are read by the generic parser, not by a `BraveProvider` `llm_context` operation (deferred).
  - Brave research streams SSE. The bench reads the stream as one body and records its
    `<usage>` receipt when present.
- **Variants shipped.**
  - Available: `exa.research.xhigh` (EXA-R-XHIGH), `parallel.research.pro` (PAR-R-PRO),
    `tavily.research.mini` (TAV-R-MINI) and `exa.search.std` (EXA-S-STD, the fallback if dynamic
    highlights is refused).
  - Not yet written: EXA-S-OBJ, EXA-D, PAR-R-RESP, TAV-S-SPLIT3, FC-S-TOP3 and PPLX-S-SINGLE. The
    best-practices page names them; each needs one profile file.
- **Exa 3.0 adapter changes (section 1a).**
  - Made: item 1 (type-enum guidance), item 4 (`warnings` and `notices` recorded as counts; notices
    go to the extractor, warnings never do) and item 5 (`resolvedSearchType` is no longer recorded).
    The bench itself sends exact profile bodies and headers, including the `Exa-Beta` header and the
    Agent `/stop` endpoint.
  - Deferred, because the bench does not route through `ExaProvider._request_body`: items 2
    (`lite`'s strict options), 3 (a `dynamic` content view for the retrieval lane) and 9 (an Agent
    operation in the adapter).
  - Deferred, for other suites: items 7 (categories) and 8 (findSimilar). Items 6 and 10 need no
    change.
- **Reuse notes.**
  - `claim_verification.py` (DSB vendor-claim separability) and `entity_resolution.py` (DSB identifier
    scoring) solve different problems, so INS does not use them.
  - Page verification reuses GAP's bounded HTTPS source capture.
  - Model calls reuse `HarnessJudgeTransport`, which gained a `json` contract mode.
  - Cells reuse the vendor adapters' parsers, `CredentialResolver`, `measured_spend` and the shared
    backoff.

## Internals: corporate grading on Agent OS

For corporate Claude grading on Agent OS, pin the extractor/judge models and
pass `--harness-auth broker --claude-broker-provider claude-code-corp` to
`sew insight run` (the shared query-writer) and `sew insight grade`. The updated SDK host
forwards the model entitlement and provider; no `CLAUDE_MODEL_ID` or `CLAUDE_BROKER_PROVIDER` environment overrides
are needed. `grading/grading.json` records the auth source and broker provider
for executed extractor/judge calls. A provider selector requires broker auth and at least one Claude
Code role. Broker grading requires both models to be pinned (the extractor may come from the
manifest). An explicit provider flag takes precedence over `SEW_CLAUDE_BROKER_PROVIDER`.
A requested provider must be confirmed in the broker receipt or the call is refused.
If a legacy Claude broker grading tree recorded `broker_provider: null` for a role, start a fresh
`sew insight regrade --out NEW_TREE` with the provider selected. Existing checkpoints lack the
provider identity needed to resume consistently.
Hosts without selector support report a model/provider-selector error.

### Grading with codex

Use `--extractor-harness codex`, `--judge-harness codex`, or both with
`sew insight grade` or `sew insight regrade`. Supply the corresponding models
with `--extractor-model` and `--judge-model`. A run's pinned extractor model
still takes precedence.

With `--harness-auth broker`, optionally select `--codex-broker-provider codex`
or `--codex-broker-provider codex-corp`. `SEW_CODEX_BROKER_PROVIDER` supplies
the default for Codex roles using broker auth, including the writer
and judges in `sew insight rubric`. The broker must confirm an explicit pin.
The grading manifest records each role's harness, model, and broker
provider. An older host that omits the provider can still serve unpinned
requests, which record an unknown provider. On resume, an otherwise matching
grade or rubric plan records the first confirmed provider without using an
account switch. For grades without a Claude token pool, use
`--account-switch-reason TEXT` to change a known provider on resume.

When Codex refuses a call because of a usage or rate limit, grading stops
at a checkpoint and prints the role and any available reset time. Repeat
`sew insight grade`, or repeat `sew insight regrade` with `--resume`, to
continue from the saved checkpoints. Grading also pauses if the served
provider changes mid-run or the broker stops confirming its pin. Restore the
bound provider before resuming. For a paused rubric plan, repeat the same
`sew insight rubric` command to reuse completed calls.
Completed Codex calls within a partially graded item are saved on a grading
stop and reused on resume. A preflight refusal leaves a new tree
uncreated, so a fresh regrade can retry with the same command.

### Token pools and account changes

`sew insight grade` and `sew insight rubric` accept `--claude-token-pool ROLE`
or `SEW_CLAUDE_TOKEN_POOL`. Select a role such as `pool-a` with broker auth and at
least one Claude Code grading role. Choose either a pool or an explicit broker
provider. The host selects the account when the invocation starts or resumes.
If initial pool selection fails for a fresh regrade, the same command can
be retried with the same output name once an account is available.
Each Claude Code call uses the bound account until a switch. A subscription
limit or a streak of `harness_auth_failed` replies reaching
`--auth-failure-threshold` (default five) triggers a new pool selection. The
host applies its eligibility rules, and the bench excludes refused accounts
until their reset time when known. The call that triggered the switch retries
on the new account. Completed checkpoints stay in use.

`--max-account-switches N` caps account changes per invocation, including a
resume that binds a different account. It defaults to two. Set it to zero to
keep the initial account. If the cap prevents a change or no account is
eligible, grading reports why it stopped and shows any available reset time.
For a grade with an explicit broker provider, resume with the new provider and
`--account-switch-reason TEXT` to authorize that provider change. Pool
resumes must use the same pool and restore the original Codex broker provider
if it changed. `--account-switch-reason` is unavailable with
`--claude-token-pool`. Models, harnesses, auth mode and method pins must still
match.

`grading.json` records the current requests and an ordered
`request_identity_history` with the previous and replacement requests, switch
time, trigger, reason, pool role, consumer tag and any operator decision.
Triggers include `usage_limit`, `auth_failures`, `resume`, `operator`, and
`pool_exhausted` when the pool cannot switch because it has reached the cap.
An explicit operator switch refused by `--max-account-switches 0` leaves
`grading.json` unchanged. The rubric records pool changes in its schedule. Account-tracked grades meter calls by provider and
report the account count and switch times. Published bundles use stable labels
such as `account-1` and `account-2` in first-use order, preserve harness IDs
and omit free-text operator decisions. Published JSON substitutes `POOL_ROLE`
for local pool names, matching `--claude-token-pool POOL_ROLE` in the
reproduction instructions. Reproduction commands use `BROKER_PROVIDER` and
`CODEX_PROVIDER` for redacted Claude and Codex broker providers, respectively.

## Work-unit kernels

`work-unit/v1` lets a caller submit a resumable batch of calls for one model role.
Local runs the batch in-process through the judge transport. Host asks the
resolved host for its optional kernel. Command invokes an external executable
with `submit`, `observe`, `collect`, `cancel` or `describe` appended to its
argument list. Each invocation exchanges one UTF-8 JSON object on stdin and
stdout. A prefix with arguments can be quoted as one `--kernel-command` value.
[Wire schemas](../../schemas/work-unit/v1/README.md)

```sh
sew insight unit conformance --kernel local
sew insight unit conformance --kernel host --fixture-controls /absolute/path/to/control-dir
sew insight unit conformance --kernel command --kernel-command 'kernel-cli unit' \
  --fixture-controls /absolute/path/to/control-dir
sew insight unit run --bundle /path/to/bundle --out /path/to/attempt-output
```

`unit conformance` defaults to `--kernel local` and prints its wait budget before
one pass or fail per vector. Each state or signal wait and each vector settlement
gets 20 seconds with Local or 180 seconds with Host or Command. Use
`--wait-seconds N` to set a budget from 1 to 900 seconds. Host and Command runs
require the synthetic app registration and a shared private control directory.
Install Searchlight in a virtual environment and bind `fixture-run` with its
absolute Python interpreter so the command also works when the host clears the
environment.

```sh
/absolute/path/to/venv/bin/python /absolute/path/to/fixture-run.py --controls /absolute/path/to/control-dir
```

Pass the same directory to the conformance client with `--fixture-controls`
and configure any fixture admission the host runs to use it. The runner and
client fall back to `WORK_UNIT_FIXTURE_CONTROL_DIR` when their respective flags
are omitted. Local conformance allocates a temporary directory if neither
`--fixture-controls` nor the variable is set.
[Fixture setup](../../tests/fixtures/work-unit/v1/README.md)

The registered `searchlight` command `insight-unit` runs `unit run`. Its `--bundle`
directory contains `unit.json`, an input file under `files/` and, on resume,
the matching `checkpoint.json` and `usage.json`. `calls.json` holds a fixed list
of judge payloads. Its call digest covers the zero-based index and payload.
Grading uses `grade.json` for stage inputs and creates payloads as replies
arrive. Each grading call digest also covers the task's stage and inputs.
The runner checks the Unit's code ref against its checkout. A wheel launcher
can set `WORK_UNIT_RUNNER_CODE_REF` to the ref that built the installed wheel.
The kernel supplies the attempt as `WORK_UNIT_ATTEMPT` (default 1 when run
manually) and provides model access in its environment.

- For harness credentials, set `WORK_UNIT_HARNESS` to `claude-code`, `codex`
  or `grok`.
  The runner accepts `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_API_KEY` for Claude
  Code, and an explicit `CODEX_HOME` with provisioned `auth.json` or
  `OPENAI_API_KEY` for Codex. If both are provisioned, Codex uses the isolated
  copy of `auth.json`. Otherwise the runner supplies the key to `codex exec` as
  `CODEX_API_KEY`. Harness children receive their provider's base URL override
  (`ANTHROPIC_BASE_URL` or `OPENAI_BASE_URL`), HTTP and HTTPS proxy settings,
  proxy exclusions, and CA overrides when provisioned.
  Grok native collection requires an absolute `GROK_HOME` with a provisioned
  CLI login.
- For a model route, set `WORK_UNIT_MODEL_BASE_URL` and `WORK_UNIT_MODEL_TOKEN`.
  The base URL ends at the API prefix, such as `/v1`. The runner posts to its
  OpenAI-compatible `chat/completions` endpoint using bearer auth. Set
  `WORK_UNIT_MODEL_MAX_OUTPUT_TOKENS` to override the default per-call output
  cap of 4096 tokens. The remaining execution budget also limits each call.
  A route reply that hits this output limit reports `max_output_tokens_exhausted`.

The runner writes `result.json`, `checkpoint.json` and `usage.json` under `--out`.
On success it also writes `replies.json` for a fixed call list or
`grade-results.json` for grading tasks. Exit codes are 0 for
success, 1 for failure, 2 for a recoverable hold and 3 for cancellation. Calls,
tokens and elapsed time are capped per execution. Send `SIGTERM` or `SIGINT` to
cancel a CLI attempt. It publishes the committed checkpoint and usage, signals
an active harness to stop, and stops waiting for an active HTTP model request.
For crash recovery, keep each attempt's output directory private and separate.
After a hard stop, read the atomically replaced `.progress.json` in that
attempt's output directory. Its `checkpoint` object and `usage` array are one
matched snapshot for the associated Unit and attempt. Copy them respectively
to `checkpoint.json` and `usage.json` in the next attempt's bundle, and use a
fresh output directory. If no progress file was written, reuse the previous
bundle's matched pair. Rerunning with the same `--out` does not import it.
Each committed call rewrites and syncs the full snapshot. Prefer tens of calls
per unit for long fixed call lists, and use smaller extraction or verification
batches when replies are large. With similarly sized replies, total checkpoint
writes grow quadratically in the number of calls.

An explicit retry can revise
the budget or worker classes and skips committed calls. `sew.kernel.run_units`
keeps submissions within the app's cap and retries capacity refusals. Missing
and zero retry hints use exponential backoff. Submissions and polls retry
transient internal errors up to three times. Collection of a terminal unit also
stops after three retries when the result remains unavailable or consistently
mismatches the same terminal State. Command polling defaults to five seconds
because each observation starts a subprocess for the unit. Local retries a
provider hold no earlier than its reported reset and applies a 30-second to
15-minute backoff across consecutive holds without progress. A Result
collected during a retry can still belong to the previous attempt. Match the
Result's attempt to the State before treating it as current.

`sew insight unit replay-grade` checks a completed Host grade using its stored
cells, page captures and private reply checkpoints. Give it `--run RUN`,
`--host-state-root`, `--checkpoint` (the unit checkpoint directory) and
`--replay-state-root` (a fresh destination). Use `--grading NAME` for an
alternate regrade tree. Replay reads the private index in the Host run to
select units that produced the final artifacts, including after a sweep.
Replay runs in LocalKernel and fails when it finds a missing or unused reply
in the selected checkpoints, or a difference in the grading tree under the
documented comparison. Replay requires each page's final verification to come
from a single unit. Kernel grading defers pages that unfinished extractions
could cite and includes already extracted claims even when clustering fails.
Replay reports existing incremental page verification as unsupported.
[Replay invocation and comparison](../../changes/PNB-06.md)
