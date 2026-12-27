# TRP: topic research

**Point Searchlight at keywords, clusters of related terms and questions, and get back an answer brief in which every
sentence cites a claim verified on its own page.**

The [insight bench](../insight-bench/README.md) already extracts the claims each research service makes and checks
each one on the page it cites, but only to grade the services. `sew topic` reuses that machinery to answer your
questions. It expands a topic into specific questions that you review and freeze, runs several services on every
question within a hard spend cap, verifies every claim, and writes a brief. Every sentence in the brief cites verified
claims, and the brief says where the evidence is thin, contested or missing.

The bench decides what to trust, the brief only says what was verified, and the gaps are the questions an expert still
has to answer. Topic research ranks no services and publishes no bake-off: INS remains the bench.

Use a practice topic to distinguish measured outcomes and firsthand reports from advice and opinion.

**Contents:** [60 seconds](#the-pipeline-in-60-seconds) · [The topic file](#the-topic-file) ·
[From topic to brief](#from-topic-to-brief) · [Private topics](#private-topics) ·
[Strength labels](#strength-labels) · [Spend cap and model calls](#the-spend-cap-and-the-model-call-bound) ·
[Refresh and diff](#refresh-and-diff) · [KB export](kb-export.md) · [Limits](#limits) ·
[Layout](#layout) · [Practice topics](practice-topics.md)

## The pipeline in 60 seconds

From a checkout with the [Quickstart](../../README.md#quickstart) keys set, using the public example topic
[`examples/topic/gpai-obligations.yaml`](../../examples/topic/gpai-obligations.yaml). `MODEL_ID` and `JUDGE_ID` stand
for the model ids you pin; the judge must differ from the extractor.

Before starting a paid run, install the PDF reader in the same environment as `sew`.
`sew topic grade` requires it at startup, even for runs without PDF citations. If you
installed Searchlight with the Quickstart's `pipx` command, run:

```sh
pipx inject searchlight 'pypdf>=4,<6'
```

For a pip-managed install, install Searchlight with the `[pdf]` extra in that environment.

```sh
mkdir -p ~/topics && cp examples/topic/gpai-obligations.yaml ~/topics/
sew topic validate --topic ~/topics/gpai-obligations.yaml   # prints every problem, or "Topic file is valid"
SEW_HARNESS_LIVE=1 sew topic expand --topic ~/topics/gpai-obligations.yaml --extractor-model MODEL_ID   # writes gpai-obligations.expanded.yaml
sew topic freeze --topic ~/topics/gpai-obligations.yaml     # after you edit the expanded file; writes gpai-obligations.set.json
sew topic run --topic ~/topics/gpai-obligations.yaml --extractor-model MODEL_ID --dry-run   # the plan; no calls
SEW_HARNESS_LIVE=1 sew topic run --topic ~/topics/gpai-obligations.yaml --extractor-model MODEL_ID
SEW_HARNESS_LIVE=1 sew topic grade --run gpai-obligations-2026-12-20261208 --extractor-model MODEL_ID \
  --judge-model JUDGE_ID --max-model-calls 600
SEW_HARNESS_LIVE=1 sew topic brief --run gpai-obligations-2026-12-20261208 --extractor-model MODEL_ID \
  --judge-model JUDGE_ID --max-model-calls 800
open ~/.local/share/sew/topic/runs/gpai-obligations-2026-12-20261208/brief/brief.html
```

A run is named `<topic>-<yyyymmdd>` after the day it started. The `open` path assumes the default state root
(`$SEW_STATE_ROOT`, else `$XDG_STATE_HOME/sew`, else `~/.local/share/sew`; `--state-root` overrides it); the dry run
prints the real `run_dir`. To start your own topic, write a commented template.

```sh
sew topic init --topic ~/topics/my-topic.yaml
```

## The topic file

A topic file is YAML. Only `topic`, `title` and `context` are required. Unknown keys, duplicate keys and bad values
are all reported at once by `sew topic validate`; error messages give field names and positions, never the topic's
text.

```yaml
topic: gpai-obligations-2026-12
title: Obligations for general-purpose AI model providers in the EU
visibility: public            # private by default
jurisdiction: European Union
context: >
  A small team ships an open-weights model. They want to know what the EU AI Act
  requires of them, and by when.
defaults: {freshness_days: 180, questions_per_cluster: 3}
sources:
  prefer: [eur-lex.europa.eu, digital-strategy.ec.europa.eu]
  avoid: []
never_send: []                # terms that must never reach a vendor
arms: [exa.research, parallel.research.pro, tavily.research.mini, firecrawl.search]
max_usd: 10
keywords: [code of practice, systemic risk, training data summary]
clusters:
  - id: duties
    label: Provider duties
    description: What a provider of a general-purpose AI model must do.
    terms: [technical documentation, copyright policy, training data summary]
    questions:
      - Which duties apply to providers of open-weights models, and which are waived?
  - id: dates
    label: Deadlines
    description: When each duty applies, and to which models.
    terms: [entry into application, grandfathering]
```

| Field | Required | Meaning |
|---|---|---|
| `topic` | yes | The topic id: 1 to 48 of `a-z`, `0-9` and `-`. Run ids start with it. |
| `title` | yes | A one-line title, shown on the brief. |
| `context` | yes | What the research is for. Expansion and the judges read it; it is checked against `never_send`. |
| `visibility` | no | `private` (the default) or `public`. See [Private topics](#private-topics). |
| `jurisdiction` | no | A place the questions are about. Generated questions name it. |
| `defaults.freshness_days` | no | How old, in days, a question's oldest verified source may get before `sew topic refresh` re-runs it. Default 365. |
| `defaults.questions_per_cluster` | no | The most questions `expand` proposes per cluster. Default 3; 0 means only your explicit questions. |
| `sources.prefer` | no | Domains whose pages count as `preferred` sources. Subdomains match. |
| `sources.avoid` | no | Domains whose result items and citations the run skips. For answer profiles, the provider’s answer text is retained. |
| `never_send` | no | Terms that must never reach a research service. See [Private topics](#private-topics). |
| `arms` | no | The INS profiles to run, by exact id. Default: [`config/topic/defaults.json`](../../config/topic/defaults.json). |
| `max_usd` | no | The spend cap in US dollars. Default $25. `--max-usd` overrides it. |
| `keywords` | no | Loose terms. `expand` groups any keyword that no cluster names into an existing cluster or a new one. |
| `clusters` | no | Named groups of related terms; each is expanded into questions. |
| `clusters[].id` | yes, per cluster | 1 to 12 of `a-z` and `0-9`. Generated question ids are `<id>-NN`. |
| `clusters[].label` | yes, per cluster | A short name for the cluster. |
| `clusters[].description` | yes, per cluster | What the cluster covers; the question writer reads it. |
| `clusters[].terms` | no | The terms that belong to the cluster. |
| `clusters[].questions` | no | Questions you ask in this cluster. |
| `questions` | no | Questions that belong to no cluster. |
| `expansion_digest` | no | Written by `expand` into the expanded file, which binds it to its audit record. Do not set it by hand. |

A question is a string, or a mapping with these keys:

| Question key | Meaning |
|---|---|
| `text` | The question. Required in the mapping form. |
| `priority` | `high`, `normal` (the default) or `low`. Over the cap, the run asks you to drop low-priority questions first after generated ones. |
| `id` | An id of up to 32 letters, digits, `_` or `-`. Required for generated questions. |
| `generated` | `true` on questions `expand` proposed. The brief shows which questions were generated. |

Quote YAML values that could read as a number, date or boolean, such as `"NO"` for Norway.

## From topic to brief

1. **Validate.** `sew topic validate --topic F` checks the file and prints every problem. For a private topic it also
   checks that the file is outside every git work tree.
2. **Expand.** `sew topic expand --topic F --extractor-model M` requires `SEW_HARNESS_LIVE=1` and uses one fixed
   model at temperature 0 in two steps, using the prompts in [`config/topic/prompts.json`](../../config/topic/prompts.json):
   - **grouping**: keywords that no cluster names are placed in an existing cluster or a new one with a label and a
     description;
   - **expansion**: for each cluster, up to `questions_per_cluster` questions that each ask one thing, can be
     answered from public sources, name the jurisdiction when one is set, and do not repeat an explicit question.

   A proposal whose token Jaccard similarity to an existing question is 0.6 or more is dropped as a near-duplicate,
   and the drop is recorded with its reason. Expand writes `<stem>.expanded.yaml` beside the topic file, using the topic filename without its extension
   as `<stem>` (or to `--out`) and records the prompts, the model, the input digest and the raw replies in `<stem>.expansion.json`. Ids
   are stable when you expand the same input again. Expansion makes no call to a research service.
3. **Review.** Edit `<stem>.expanded.yaml`: reword, delete or add questions, and change priorities.
4. **Freeze.** `sew topic freeze --topic F` writes `<stem>.set.json`, an INS question set. Each question keeps its
   `cluster`, `generated` and `priority`; the set records `frozen_on`, the topic file's digest and the expansion
   digest. Pass `--reviewed` if the edited file is not at the default path. A topic with only explicit questions can
   be frozen without expanding.
5. **Plan.** `sew topic run --topic F --extractor-model M --dry-run` prints the plan as JSON without a call or a
   write: the cells (question × arm), the estimated spend by arm and in total, `fits_cap`, the model-call bound, the
   outbound guard's static result, the run directory and the digests. A run refuses a topic that was never frozen, or
   one whose file changed after freezing, and names the digest that differs.
6. **Run.** The same command without `--dry-run`, with `SEW_HARNESS_LIVE=1`, runs every selected cell through the INS
   runner: a shared query writer per question, then each service's frozen request profile. `--clusters` and
   `--questions` (comma-separated ids) select a subset. `--run <id>` resumes a run and skips finished cells.
   `--expect-topic-digest` and `--expect-set-digest` (each `sha256:<hex>`) make the run refuse, before any model or
   service call, when the topic file or frozen set is not the approved one; with them, the topic must declare `arms`.
7. **Grade.** `sew topic grade --run R --extractor-model M --judge-model J` extracts claims, clusters them per question
   and checks each claim on the page it cites, using the INS grader without its value step. Install the PDF reader
   in the `sew` environment during [setup](#the-pipeline-in-60-seconds). For a run created with
   a custom `--state-root`, pass that same option to `grade`, even when `--run` is an absolute path.
   With Claude Code broker auth, Topic grading can use the broker default provider. The grader writes:
   - `grading/sources.json` lists cited URLs with capture records, including each domain, capture status and date,
     citing arms and tier. Questions with absent capture records appear in `questions_with_missing_captures`.
     A domain in `sources.prefer` is `preferred`. The `official` tier recognizes `.gov`, `.mil`, `state.xx.us`,
     `gouv.fr`, `gc.ca`, `go.jp`, `govt.nz`, `europa.eu`, `parliament.uk`, `parliament.scot`, `senedd.wales`,
     `parl.ca`, `scc-csc.ca` and `gov.` followed by one of `au`, `br`, `gr`, `hk`, `ie`, `il`, `in`,
     `it`, `pl`, `sg`, `uk` or `za`. A publisher's own terms or policy page also qualifies when the question
     names that publisher. Everything else is `other`.
   - `grading/stance/<question>.json`: for pairs of verified claim clusters that share content words, at most 40 per
     question, the judge's label (`agree`, `conflict` or `unrelated`) and a one-line reason. The judge sees claim
     texts only, with no arm ids and no URLs.
   - `grading/completion.json` records questions with incomplete grading. An interrupted pass leaves all
     questions from that pass marked incomplete. If any are incomplete, `brief` asks you to rerun `grade`.
     If Claude pauses grading at a usage limit, rerun the same `sew topic grade` command after the
     limit resets. Grading reuses the saved checkpoints.
     For older grades without this record, the fallback checks cell extracts and cluster digests. Verification
     or stance failures in those grades can go undetected.
8. **Brief.** `sew topic brief --run R --extractor-model M --judge-model J` writes, for each question, an answer of 2
   to 6 sentences from that question's verified claim clusters only, plus its `gaps` (what no verified claim answers)
   and `for_an_expert` (what needs judgement or your own facts). A deterministic checker accepts an answer only when:
   - every sentence ends in citation markers, and each marker names a cluster with a claim verified on its page;
   - every number in a sentence appears in a cited claim;
   - every URL is in `sources.json`;
   - every obligation, permission, prohibition or negation word (must, shall, required, may, may not, cannot,
     prohibited, not, never, only, unless, except, all, none) appears with the same polarity in a cited claim;
   - the judge, reading the sentence beside the claims it cites and blind to arms and URLs, labels it `supported`
     rather than `overstated`, `contradicted` or `unsupported`.

   Before checking the answer, the brief repairs misplaced citations and splits items that contain several
   sentences. When a split would exceed six answer items, it joins the item's sentences with semicolons and moves
   their citations to the end. It converts advisory strings to lists and drops malformed advisory questions.
   Each attempt records its repairs. A retry includes the previous reply and points to the text that failed a check.
   Use `--attempts N` to set the limit from 1 to 4 attempts per answer (default 2). On the final attempt, the brief
   can drop items that fail deterministic sentence checks if at least two remain. The support judge must approve
   every remaining item. The brief records each dropped item's one-based index in the repaired answer before
   drops, along with the reason. If the attempt is refused, judge diagnostics use those same pre-drop positions.
   On success, judgment indices match the published answer, which shows the number dropped. A question without
   an accepted answer is marked `unanswered`.

   Up to 3 sentences per cluster summarize its answers, checked the same way. The brief is written to
   `<run>/brief/` or to `--out` as `brief.json` (validated by
   [`config/topic/brief.schema.json`](../../config/topic/brief.schema.json)), `BRIEF.md` and `brief.html`, a
   phone-first page with one card per question and a closing "For an expert" list. By default, the output directory
   also holds `rejected-replies.jsonl` when the published brief's invocation rejects an answer writer reply. Each line includes
   the original reply, question ID, attempt number, reason and repairs. Use `--no-keep-rejected` to disable the
   sidecars. When an invocation aborts with rejected replies, it writes `aborted-rejected-replies.jsonl`.
   A successful write clears the aborted-run sidecar and removes `rejected-replies.jsonl` if there are no replies to keep.

   Use `--questions ID,ID` with the answers style to rewrite selected questions in an existing brief from the
   same run. Use the same output directory as the original brief. The command preserves the other question
   entries, refreshes affected summaries, and rebuilds the Markdown and HTML. `brief.json` records each rerun
   and adds its model calls to the brief total.

## Private topics

A topic is private unless its file says `visibility: public`. Private topics keep three guarantees.

- **Never published.** `sew insight publish` refuses any run whose manifest is private. A brief or diff that
  includes a private run is private too.
- **Never inside a git work tree.** For a private topic, Searchlight refuses a topic file, expansion, frozen set,
  state root, run directory, brief `--out` or diff destination that lies inside a git work tree. It walks up from the
  resolved path to the first `.git` entry and names the work tree it found. Private runs refuse symbolic links, and
  their files and directories are created readable by the owner only. The check cannot see a work tree that git is
  told about from outside, such as a bare repository used with `--work-tree`, so keep private topics in a directory
  of their own.
- **`never_send` never reaches a service.** Matching is case-insensitive and whole-word, after Unicode NFKC folding,
  and it looks inside URL-encoded text and nested JSON. Error messages give a term's position in the list, never the
  term.
  - `expand` refuses to send a topic whose title, context, keywords, clusters or questions contain a listed term, so
    the model never receives one either.
  - `freeze` refuses a question or context that contains a listed term.
  - `run` checks every query-writer prompt, including corrections. Writer diagnostics and
    cached drop records omit blocked phrase text while retaining its position and reason.
  - `run` checks every final request, URL and body, after the query writer and before the call. On a hit, the query
    writer is asked to leave that idea out. Current writer-v3 runs and runs pinned to writer-v2 can retry an invalid
    rewrite once. A rewrite that still hits the guard records `blocked_term` without calling the research service.
    Two unusable writer replies record
    `writer_invalid` on the affected cells. A blocked facet is omitted from the cache along with the other facets,
    leaving clean objective and keyword inputs available to baseline cells. The dry run reports the number of
    listed terms and the static check from freeze, and says that the final
    requests are checked at run time, because the query writer has not run yet.

The extractor model reads the topic's text during `expand`. Research services only ever receive requests built from
the frozen questions, after the outbound guard. The guard also checks the titles and snippets
from first-round results before the gap planner sees them. A matching term records
`blocked_term` for gap planning, skips the follow-up round, and retains the first-round results.

## Strength labels

Every question in a brief carries a strength label. It is computed from the verified evidence, never written by a
model. The rules are checked in this order, and the first match wins:

| Label | Meaning |
|---|---|
| `unanswered` | No verified claim answers the question, or the answer failed the checker twice. |
| `contested` | At least one pair of verified claims was judged a `conflict`. The brief lists each conflict. |
| `settled` | Verified claims from 2 or more independent domains, at least one `preferred` or `official`, and no conflict. |
| `supported` | One `preferred` or `official` source, or 2 or more independent domains of tier `other`. |
| `thin` | One source of tier `other`. |

Subdomains of one publisher count as one domain. A label says how strong the evidence is, not whether the answer is
right for you.

## The spend cap and the model-call bound

- **Spend cap.** `--max-usd` defaults to the topic's `max_usd`, else $25. The INS spend ledger enforces it, together
  with each profile's own per-arm cap. A live run refuses to start when its estimate plus what the run has already
  spent exceeds the cap, and suggests dropping generated questions first, then low-priority ones with `--questions`.
  A resumed run keeps the cap it started with unless you pass `--max-usd` again. Requests still open when a run was
  interrupted stay held against the cap. After confirming a request was unbilled with the provider, invoke
  `sew topic run` with the usual `--topic`, `--extractor-model` and `--run` plus `--release-confirmed-hold ARM=USD`.
  The command makes no model calls. It first recovers staged responses for the run, which can publish cells and
  settle their holds before the requested amount is checked. Legacy staged responses for arms outside the
  current plan stay on disk and produce a warning. Check `held_usd` in a `--dry-run` preview and choose an amount
  for a confirmed unbilled request. If recovery reduces the remaining hold below that amount, the release fails
  and the recovery still stands. Check the updated hold before retrying.
- **Model-call bound.** Every model call for a run, failed ones included, is counted in `<run>/model-calls.json`,
  across `run`, `grade` and `brief` and across resumes. Each command stops with a clear message when the count
  reaches its `--max-model-calls`. The default budgets two shared-writer attempts per question, up to two
  writer-v3 attempts for each eligible guard rewrite, and one gap call per follow-up cell. `grade` and `brief` default to the run's
  limit, which leaves no room for extraction, clustering, stance and writing, so give them a larger cumulative
  `--max-model-calls`. A grade or brief override applies to that invocation. When resuming `topic run`, pass a
  limit that covers the cumulative calls already made if they exceed the run’s original bound. The dry run prints
  the run's bound and the calls already used. A brief with no verified evidence can be written offline.
  `SEW_HARNESS_LIVE=1` is required when briefing needs a model call.

## Refresh and diff

- **Refresh.** `sew topic refresh --run R` starts a new run for questions whose oldest verified source is older
  than `freshness_days`, whose grading inventory records missing captures, or whose grading is incomplete.
  Pass `--all` to refresh every question.
  The new run records `previous_run`, reuses the frozen set unless the topic was re-frozen, and keeps the previous
  extractor, cap and model-call bound. A topic cap that is
  now lower takes precedence. `--dry-run` previews the selection, and a live refresh needs `SEW_HARNESS_LIVE=1`. A
  refresh of a private run stays private. Grade and brief the new run as before.

  Refresh inherits the previous run's overlay digest when the topic digest matches. If the topic digest
  changed, pass `--overlay-digest DIGEST` to record the applicable overlay. Otherwise the refreshed run
  has no overlay digest.

  A damaged grading completion record makes refresh select the affected run's questions that still need
  evidence from that run. When grading is incomplete, refresh identifies the run and questions on stderr,
  including in dry runs. Rerun `sew topic grade` on that run first to reuse its search results. Proceeding with
  live refresh starts a new search. If a grade or brief holds the run lock during selection, retry refresh
  once that command finishes.
- **Diff.** `sew topic diff --run A --run B` compares two briefs. For each question it reports the strength change,
  new and lost sources, new and resolved conflicts, and whether the answer's wording changed. It writes `diff.json`
  and `DIFF.md` beside the newer run's brief. A diff is private when either run is private: it refuses a destination
  inside a git work tree, and refuses to write beside a public run's brief when the other run is private.

```sh
SEW_HARNESS_LIVE=1 sew topic refresh --run gpai-obligations-2026-12-20261208
sew topic diff --run gpai-obligations-2026-12-20261208 --run gpai-obligations-2026-12-20270310-0123456789ab
```

A refresh run's id adds a short random suffix to `<topic>-<yyyymmdd>`. The dry-run ID is provisional. Use the ID from the live refresh to resume or diff.

Use `sew topic export` to carry verified answers and their provenance into a Markdown knowledge base.

## Limits

- **A brief is not professional advice.** It reports what verified public sources say. Every brief carries the line
  "This brief reports verified public sources. Consult an expert for advice on your situation." Applying the sources
  to your own facts is what the "For an expert" list is for.
- **Public pages only.** Topic research reads pages a service cites and Searchlight can capture. Logged-in and
  paywalled sources are out of scope, and a claim whose page cannot be captured is not verified.
- **Verified is not the same as true.** Verification checks that a cited page supports the claim. A source can be
  wrong or out of date; strength labels, conflicts and `freshness_days` show where to look harder.
- **No ranking.** A topic run records which arms supplied verified claims but publishes no comparison of services.
  For that, run an [insight study](../insight-bench/STUDY-KIT.md).
- **On demand.** Nothing runs on a schedule; refresh when you want newer evidence.

## Layout

```
~/topics/                                       your topic, outside any repository if private
├── gpai-obligations.yaml                       the topic file
├── gpai-obligations.expanded.yaml              expand: questions to review and edit
├── gpai-obligations.expansion.json             expand: prompts, model, input digest, raw replies, drops
└── gpai-obligations.set.json                   freeze: the frozen INS question set

<state>/topic/runs/gpai-obligations-2026-12-20261208/
├── manifest.json                               topic id, digests, visibility, arms, caps, extractor model
├── ledger.json                                 spend ledger
├── model-calls.json                            the cumulative model-call count
├── query-writer/                               shared queries and guard rewrites
├── cells/                                      one record per question × arm: request, response, cost, status
├── grading/sources.json                        cited URLs with tiers
├── grading/completion.json                     questions with incomplete grading
├── grading/stance/<question>.json              agree, conflict and unrelated pairs
└── brief/                                      brief.json, BRIEF.md, brief.html, and diff.json, DIFF.md
```

The code is in [`lib/python/sew/topic/`](../../lib/python/sew/topic/); configuration is in
[`config/topic/`](../../config/topic/).
