# TRP-05 — Write answer briefs from verified claims

`sew topic brief --run R --extractor-model M --judge-model J` produces
`brief.json`, `BRIEF.md` and a phone-first `brief.html`. Set `--out` to choose
another destination. The writer uses the run's pinned extractor model. A
distinct judge reviews each sentence against its cited claims with vendor
names and URLs hidden. Deterministic checks enforce citations, numeric values,
URLs, and modality and polarity markers before judging. A rejected answer
gets one retry with feedback, and the JSON records both attempts and any
reason a question remains unanswered.

Answer links must come from the cited verified sources or appear verbatim in
the cited claims. This also allows quoted dotted terms such as `package.json`.
Gaps and expert questions may use the question's verified source URLs and
dotted terms from the question or its verified claims.

The brief calculates strength from verified sources and conflict pairs.
Cards show source tiers, capture dates, gaps, and questions for an expert.
Cluster summaries reuse up to three checked answer sentences and run through
the checker again. The brief identifies open questions based on the writer's
reading of the verified evidence. Domains are grouped by parent domain with
common country-code suffixes accounted for. This conservative rule can group
independent publishers on shared hosting.

Private outputs use the topic path guard. Publication refuses private runs
before replacing an existing bundle. Brief generation uses the cumulative
model-call limit from the run. Use `--max-model-calls` to apply an approved
limit for this pass.

Offline tests cover deterministic rejections, blind semantic judgments,
retry and unanswered behavior, strength ordering, output schema and layout,
and private path and publication refusals.
