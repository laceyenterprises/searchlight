# PRB-10 — Document the persona bench, the persona tool and the removal policy

`docs/persona-bench/` now has three documents. `README.md` covers the bench, the tool, the five task families, the
truth tiers, leave-one-out consensus, the recipe, the arms, the guardrails, the result bundle and the study directory
layout. `STUDY-KIT.md` walks through a study: truth capture, the arm run and grading share one study directory, one
`spend.sqlite3` ledger and one `--max-usd` cap, and a restart resumes from the same ledger. `REMOVAL.md` says how a
creator opts out, publicly or privately, and how fast removal happens: acknowledged within 2 business days, merged and
republished within 7 days. It also lists what removal cannot reach. All examples use the synthetic fixture set.

The root README adds a "Persona research" section with a 60-second quickstart for `sew persona
init|research|remeasure`. It also adds the bench to "What Searchlight measures", and `SEW_OPENAI_API_KEY` (the
persona extractor's key) to the key list. A new generated diagram, `diagram-persona`, ships in light, dark and phone
variants. It appears in both READMEs and on the methodology page. The Learn page glossary gains "Truth tier",
"Leave-one-out consensus" and "Recipe" from `design/vocabulary.md`, and the methodology section links to each. The
insight bench README no longer describes the curated `REPORTS` list that schema discovery replaced. The reports index
says how studies are discovered and links the removal policy.

Site discovery of persona studies landed with PRB-07. This change adds a focused test for it.

Tests (`tests/test_persona_docs.py`, offline):
- relative links and GitHub heading anchors resolve in every touched document;
- every README picture ships its light, dark and both phone variants, and they match a fresh build;
- every documented `sew persona` command parses with the real CLI;
- the study kit's three paid stages state the same cap;
- the removal policy gives a route and a deadline;
- the docs name only synthetic handles;
- the Learn page has the three entries;
- persona studies are discovered by summary schema like insight studies;
- `build_site.py --check` passes.

The methodology figure count in `tests/test_build_site.py` rose to seven. The publication fixture in
`tests/test_published_reports.py` now copies `docs/persona-bench/`, because the reports index links to it.

Trade-off: the 2-business-day and 7-day removal times are a commitment that the maintainers must staff. The private
route reuses the repository's private vulnerability report form, because Searchlight has no other private channel.
