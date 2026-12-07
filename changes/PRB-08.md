# PRB-08 — Build a research pack from a persona and a published recipe

`sew persona init [PATH]` writes a standalone persona template. `sew persona
research --persona P --max-usd N` selects the newest local published persona
recipe. Use `--recipe R` to pin another recipe, `--out DIR` to choose a new
pack directory, and `--firecrawl-tools FILE` to supply reviewed Alexandria
contracts when using the structured Firecrawl arm.

Default recipe selection skips reports without a `recipe.yaml`. Supply
`--recipe` until a published persona study with a recipe is available locally.
Research runs the recipe's discovery union and ordered fallbacks under a single
cap, including across UTC midnight. Each cell uses its UTC start date for
evidence checks, and sample metric windows use the run's UTC end date. The pack
reports the observation date range and committed spend. It writes source-linked
voice, metric, content, community and job signal files, a phone-first HTML
reader and the resolved recipe for later use.
Opt-outs and the user's own public handles belong in the adjacent `optout.txt`
or the file supplied with `--optout`. Anonymous voices carry a tier only.
Display names from discovery and metrics are withheld from the pack when the
voice is anonymous. Community citations can point to Reddit threads or GitHub
Discussions. Organization-level discussions use the organization slug as the
community name. Reddit thread citations keep the post ID and omit the title
slug, and hashtags require an X hashtag citation.

Vendor and sample-derived metrics are marked `unverified`. Job-board lookup
uses the target organization ID as the board slug on supported platforms.
The pack includes the selecting study and the input recipe digest.

Offline tests exercise a pack from synthetic vendor responses, missing-key
fallbacks, the cap, anonymity, opt-outs and owner exclusions, and carried-forward
recipes with unresolved or cyclic steps refused before a call.
