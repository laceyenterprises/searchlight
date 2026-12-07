# TRP-04 — Grade topic sources and compare verified claims

`sew topic grade --run R --extractor-model M --judge-model J` reuses the
insight extractor, clustering and page verifier. It checks the frozen set
against the run's digest and uses the extractor pinned in the run manifest.
It skips arm-value judging. Topic clustering sends claims that differ in
details such as single-digit numbers to the equivalence judge.

`grading/sources.json` inventories claim citations by URL, with citing arms,
hostname, capture status, UTC capture-attempt date, and a deterministic tier.
Preferred domains include their subdomains. Official tiers recognize
government, legislature and court hostnames and named publishers' first-party
policy pages. The hostname and path rules are conservative and use the
`other` tier for unfamiliar patterns. An older cached capture can have an
unknown date.

`grading/stance/<qid>.json` records a seeded order of up to 40 candidate
pairs, with verified cluster IDs, labels and reasons. The judge receives
representative verified claim texts with links and vendor references removed.
The overlap filter and cap can leave some pairs unjudged.

Grading uses the cumulative model-call limit recorded by `sew topic run`.
Allow for grading when choosing `--max-model-calls`, since the existing
default is sized for query writing. If an approved limit for a later pass is
available, `sew topic grade --max-model-calls N` applies it to the cumulative
count. Cached steps reuse their results without model calls.

Offline fixtures cover tier rules, capture outcomes, stance labels and
blinding, the pair cap, reuse of cached results, the cumulative call limit
including retries, frozen-set validation, and the existing INS value step.
