# TRP-07 — Document topic research and ship a public example topic

`docs/topic-research/README.md` documents `sew topic` end to end. It covers every topic file field and question key;
the steps from validate and expand through review, freeze, the dry run, the run, grade and brief, including the
citation checker; the private-topic guarantees (never published, never inside a git work tree, `never_send` never
reaching a research service, and the work-tree check's one blind spot); the strength labels in the order they are
applied; the spend cap and the cumulative model-call bound; refresh and diff; the limits (a brief reports verified
public sources and is not professional advice); and the files each step writes.

`examples/topic/gpai-obligations.yaml` is the spec's example topic with `visibility: public`. The root README gains a
"Topic research" section after "Persona research", with a quickstart, a contents link and layout entries. The insight
bench README gains one cross-link and is otherwise unchanged.

Tests (`tests/test_topic_docs.py`, offline):
- `sew topic validate` passes on the example, and the docs show the example verbatim;
- the example freezes and dry-runs through the CLI in a temp directory with no calls and nothing written;
- every documented `sew topic` command parses with the real parser, and every flag it uses appears in that
  subcommand's `--help`;
- every subcommand in `sew topic --help` is documented, as are the key flags of each step;
- every `Topic`, `Cluster` and `Question` field is in the field tables;
- the strength labels match `config/topic/brief.schema.json`, in the order the rules apply;
- the limits line matches the one every brief carries;
- links and anchors in the new doc, the README and the insight bench README resolve;
- the insight bench README has exactly one topic research link.

Trade-off: the docs' grade and brief examples pass an explicit `--max-model-calls`. The counter is shared with the run,
whose default bound covers query writing only, so the default would stop grading early. The docs say so instead of
changing the default here.
