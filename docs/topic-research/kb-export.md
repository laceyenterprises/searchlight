# Export a topic brief to a knowledge base

After [grading and briefing a topic run](README.md#from-topic-to-brief), export its verified answers to Markdown.

```sh
sew topic export --run gardening-20261208 --format kb --out ~/research-pages
sew topic export --run gardening-20261215 --format kb --out ~/research-pages \
  --schema kb-schema.json --merge --state-root ~/research-state
```

`--run` accepts a run ID or directory. `--state-root` overrides where IDs are looked up. `--format kb` selects
the knowledge-base format and `--out` names the destination directory.
Export reads `brief/brief.json` and `grading/sources.json` from the run and uses the
local grading completion check. A missing or invalid brief or incomplete grading stops the export.
Export refuses a symbolic link as the run directory.
The command runs offline without `SEW_HARNESS_LIVE`.

## Pages and provenance

- `<topic-id>.md` is the index. It names the run and date, counts the questions by strength, describes the arms
  and verification method, repeats the brief's limits and links to the cluster pages. For older briefs, the
  method gives the number of arms recorded in the grading inventory.
- `<topic-id>.<cluster-id>.md` contains the cluster's questions, strength labels, answer sentences, gaps,
  questions for an expert, conflicts and a sources table. The `_ungrouped` page holds standalone questions.
  Unanswered questions show the reason recorded in the brief.

Each answer sentence ends with a sorted set of provenance tags for its cited sources, such as
`[extracted — example.org, 2026-12-08]`. The tags replace the brief's citation markers, and the closing table
lists the domain, tier, capture date and URL. Distinct sources with identical tags share one tag. The default
`stale_after` date uses the brief’s capture freshness limit, including the topic default for questions with
no publication window.

## Schema

Use `--schema FILE` to override the [default schema](../../config/topic/kb-schema.default.json).
Export reports all schema validation problems together. This example renames several YAML fields and maps
public visibility to `full`.

```json
{
  "frontmatter": {
    "title": {"source": "title"},
    "updated": {"source": "run_date"},
    "review_after": {"source": "freshness_days"},
    "evidence": {"source": "provenance_summary"},
    "access": {"source": "visibility", "map": {"public": "full", "private": "private"}},
    "kind": {"value": "topic-brief"}
  },
  "provenance_template": "[verified on {domain}, captured {captured_on}]",
  "hand_added_marker": "hand-added",
  "tags": ["research"]
}
```

`frontmatter` maps YAML field names to a `source` or literal JSON `value`. Sources include `run_date`, `topic_id`,
`cluster_id`, `title`, `freshness_days`, `provenance_summary` and `visibility`. The index and the ungrouped page
have a null `cluster_id`. Freshness appears as a value such as `180d`, or null in older briefs that lack it.
New briefs use the shortest freshness window among the run’s questions, substituting the topic default
for any question without a publication window.
The provenance summary counts sources and domains for the page. Every schema needs a visibility field with a
`map` for both `public` and `private`. The optional top-level `tags` list writes a `tags` field.

`provenance_template` defaults to `[extracted — {domain}, {captured_on}]`. Include `{domain}` and `{captured_on}`
on one line. You can also use `{tier}` and `{url}`. Missing capture metadata appears as `unknown domain` or
`date unknown`. `hand_added_marker` defaults to `hand-added` and matches heading text regardless of case.

## Updating pages

`--merge` replaces the sections between Searchlight's begin and end markers in the body and YAML frontmatter.
It preserves text outside those markers, including manual YAML fields with distinct names. A `##` section with
the hand-added marker in its heading is preserved even when placed inside the generated body. On update it
moves just past the end marker. Generated section headings are reserved, even if they contain
the marker. A following generated question starts a new block. Without `--merge`, export
replaces the whole target page.

Each page's HTML export record includes the run ID, SHA-256 digests of the brief and schema, and the exporter
version. Merging the same brief with the same schema leaves the page bytes intact. On an update, **Changed
since the last export** records changes in strength, source URLs and answer wording using the
[topic diff](README.md#refresh-and-diff) comparison. If the recorded brief is missing or its digest differs,
the page says the previous run is unavailable.

## Private runs

Private exports require destinations outside git work trees, refuse symbolic links and write owner-only files.
Export sets the destination directory to mode `0700`, including when an existing export is already current.
The frontmatter uses the schema's mapped private visibility. The owner copies a private brief into a private
knowledge base by hand or with their own tooling, outside Searchlight.
