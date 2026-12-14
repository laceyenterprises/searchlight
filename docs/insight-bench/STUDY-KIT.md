# Running a sponsored insight study

This kit is for anyone, a search vendor included, who wants to run or sponsor an INS
study: the same questions posed to every search and research API, scored on verified
insight that no other API found. The method is in the [bench README](README.md), and the
vendor evidence behind every profile is in [provider best practices](provider-best-practices.md).

```
define the set ─► choose arms ─► dry run ─► run ─► import external arms ─► grade ─► report ─► publish
```

## 1. Define the question set

Write `catalogs/insight/<set_id>.json`. The `set_id` ends in a date, and the set is frozen once it
runs: a new version is a new file, so comparable runs stay comparable.

```json
{
  "set_id": "agent-memory-2027-01",
  "title": "How production agents store and reuse memory",
  "frozen_on": "2027-01-10",
  "context_for_judges": "Who reads the findings, what they already run, and what kind of fact would change their decision.",
  "baseline": "agent-memory-2027-01.baseline.md",
  "sponsor": {"name": "Acme Search", "products": ["acme"], "disclosure": "Acme paid for API credits and grading time; it did not see results before publication."},
  "questions": [{"id": "Q01", "text": "...", "freshness_days": null}]
}
```

- **Questions** go to every arm verbatim. Write the question a reader would ask, not a query tuned to
  one engine. `freshness_days` dates a recency window from the run date.
- **`context_for_judges`** is the only thing the value judge knows about the reader. It decides what
  counts as decision-changing (3), new design detail (2), corroborating (1) or generic (0).
- **`baseline`** (optional) is what the reader already knows. Findings it already states score 0.
- **`sponsor`** (optional) needs a name, a disclosure and the vendor arms that are the sponsor's own
  `products`. The disclosure is printed at the top of every report and dashboard. The sponsor's arms
  are tagged in every table.

## 2. Choose and add arms

Default arms are every profile in `config/insight/profiles/`, one per vendor and operation: a search
arm and the vendor's own research arm. Pass `--arms` to choose arm ids, or vendors to get every
default profile for that vendor.

- **A new arm** is a new profile file; the README's "Add or change an arm" section lists every field.
  Each field takes its value from the vendor's own documentation, with a docs link and a rationale.
  Anything not confirmed goes in `unverified_fields`.
- **A sponsor-requested arm** is a profile with `"requested_by": "<sponsor name>"`. A sponsor may
  request arms for its own `products` only. The run refuses a sponsor-requested profile for any
  other vendor.
- **Variants** (`<arm>.<operation>.<variant>.json`, for example `exa.research.xhigh`) are opt-in. They
  must be named before the run, and they are reported beside their primary arm, never instead of it.
- **The sponsor cannot tune other vendors' profiles.**
  - A sponsor may file a correction to another vendor's profile, but it lands only with that
    vendor's docs as evidence, and it changes the profile's hash.
  - A run never mixes profile hashes, so a corrected profile starts a new run.

## 3. Imported arms (harness-native and other external arms)

Some arms cannot run through a vendor API, for example a coding agent's own WebSearch and WebFetch,
or a vendor demo run by the vendor. Those arms join a run with `sew insight import`:

```sh
sew insight import --run RUN --arm claude-native.agent --claims claims.jsonl \
  --label "Claude Code native WebSearch/WebFetch" --usd 4.10 \
  --note "freeform research brief mapped to questions afterwards; not posed each question verbatim"
```

- **Input.** `claims.jsonl` holds one `{qid, claim, source_url, retrieved_via}` per line.
- **Same grading.** The run's own extractor re-reads the claims, and each claim is verified on its
  own page like every other arm's. Pre-split claims are never trusted as they are.
- **Caveat.** `--note` is the arm's caveat. It is printed wherever the arm appears, and the arm is
  always marked `imported`.
- **Cost.** `--usd` records reported spend. Without it, the arm's cost is shown as unknown, not as zero.
- **Refusals.** An arm id that collides with a profile is refused, and so is a question that is not
  in the set.

## 4. Budget and caps

```sh
sew insight run --set SET --extractor-model MODEL --dry-run
```

- **The dry run** prints every planned cell, its estimate, the per-arm caps, the arms that cannot run
  here, and every unverified profile field. It makes no calls and writes nothing.
- **The run cap.** A run whose estimate exceeds `--max-usd` is refused before submission.
  `--arm-max-usd` caps each arm and defaults to twice the arm's estimate, with a five-cent
  minimum. A profile can set `max_usd_per_question` for an individual cell.
- **The ledger.** It reserves each cell's estimate against the caps, then settles its cost before
  sending another cell. A cell that fails preflight is recorded as `skipped_cap`. A measured
  overrun is recorded in `cost.overshoot_usd`.
- **Smoke first.** Start with `--questions Q01` across every arm. It confirms the unverified fields
  for a few dollars.

### Practice research set

`practice-research-2026-12` measures which services find verified practitioner evidence,
first-hand cases and independent research. Its 24 questions cover AI-assisted content
operations, technical writing for developers, professional social and B2B thought
leadership, knowledge bases for AI agents, and evaluation of agents in production.
Q04 allows sources up to 1,460 days before the run date. This window included early
public audits of AI-assisted articles when the set was frozen. For example, a
January 31, 2023 audit is in scope through the January 30, 2027 run date.
[Frozen question set](../../catalogs/insight/practice-research-2026-12.json)

```sh
sew insight run --set practice-research-2026-12 --dry-run
sew insight run --set practice-research-2026-12 --questions Q01 --dry-run
```

On December 11, 2026, the offline full-set dry run planned **288 cells** across
**12 default runnable arms** at an estimated **$107.904** in provider charges.
The Q01 smoke planned **12 cells** at **$4.496**. Rerun both commands for today's
arm count and spending estimate before setting `--max-usd`. Dry runs work
without provider keys. Start an approved study with Q01, which asks about
publication throughput after adopting AI-assisted drafting. Budget separately
for query writing and grading. For an approved live study, pin the
extractor model and follow the normal study kit below for reporting and publishing.

## 5. Run, grade, report, publish

Before starting paid retrieval, install the PDF reader in the same environment
as `sew`. Insight grading requires it even when there are no PDF citations. If
you installed Searchlight with `pipx`, run `pipx inject searchlight 'pypdf>=4,<6'`.
For a pip-managed installation, run `python -m pip install 'searchlight[pdf]'`
in that environment.

```sh
SEW_HARNESS_LIVE=1 sew insight run --set SET --extractor-model MODEL --max-usd N   # resumable, same day
sew insight import --run RUN --arm ...                                             # optional
SEW_HARNESS_LIVE=1 sew insight grade --run RUN --judge-model MODEL                 # resumable
sew insight report --run RUN                                                       # offline, free
sew insight publish --run RUN --to reports/YYYY-MM-DD-SLUG/
```

- **`--max-load`.** On a shared host, add `--max-load L` (for example the core count) to `run`, `grade`
  and `regrade`. Workers then wait while the 1-minute load average is above `L`, for at most
  `--load-wait-seconds` (default 900) per wait, before each page capture, judge call or native arm. It never
  fails a run. [Capture and retries](README.md#fairness-rules)
- **`grade`** records the extraction version and mode. Fresh grades use extract-v2 with
  per-result extraction for search cells. Use the same method across the study.
  [Extraction and stored-run regrading](README.md#extraction)
- **`report`** writes `<run>/report/` with three files:
  - `summary.json`, versioned and validated against `config/insight/summary.schema.json`;
  - `REPORT.md`;
  - `dashboard.html`, a single self-contained page with a leaderboard, the unique insights, the
    overlap, best-k, cost against unique insight, a per-question drill-down, claim search and
    every raw file.

  Every metric and every claim links to the raw files it came from. Open the dashboard straight
  from disk.
- **`publish`** packages a shareable study:
  - the report, the set, the frozen profiles, generated `methodology.md` and `reproduce.md`, and
    sanitized data;
  - a link from `reports/README.md`.

  Captured pages, result text and raw vendor responses stay on the machine that ran the study.
  Published items carry text hashes, character counts and clipping flags. Claim records carry
  verdicts and capture statuses, with source indices and short quotes when available.
  Links to local files read *local only*.

## 6. Fairness and disclosure rules

1. **Same day, same questions, same budgets.**
   - Every arm gets every question verbatim on one UTC day.
   - Research arms all get one shared research brief.
   - Search arms use the same per-result and fetched-page character budgets. The harness merges
     duplicate URLs before top-k and retains vendor excerpts and query-relevant passages when
     clipping. The extractor also reads the publication date when the result supplies one.
2. **Every vendor at its documented best.** Profiles follow each vendor's own docs, and no vendor
   gets hand-tuned queries, operators or domain lists. The one shared query-writer feeds only the
   vendors whose docs prescribe it.
3. **Frozen before results.** The set, the shared templates, every profile and the extractor are
   hashed into the run. A change starts a new run, and nothing is retuned after results are seen.
4. **Strict, blind grading.**
   - Credit needs the arm's own cited page to support the claim.
   - Judges never see arm names, URLs or vendor brands, and they see findings in a seeded shuffle.
5. **Disclosure.**
   - A sponsor, its products and its disclosure appear at the top of every report.
   - Imported arms are marked and carry their caveat.
   - Unverified profile fields are listed.
   - Every figure is labeled with its n and interval.
6. **Corrections are published beside the original numbers, never in place of them.**
