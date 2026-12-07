# PRB-08 — Build a research pack from a persona and a published recipe

`sew persona init [PATH]` writes a standalone persona template. `sew persona
research --persona P --max-usd N` selects the newest local published persona
recipe. Use `--recipe R` to pin another recipe, `--out DIR` to choose a new
pack directory, and `--firecrawl-tools FILE` to supply reviewed Alexandria
contracts when using the structured Firecrawl arm.

Research runs the recipe's discovery union and ordered fallbacks under a
single cap. It writes source-linked voice, metric, content, community and job
signal files, a phone-first HTML reader and the resolved recipe for later use.
Opt-outs and the user's own public handles belong in the adjacent `optout.txt`
or the file supplied with `--optout`. Anonymous voices carry a tier only.

Vendor and sample-derived metrics are marked `unverified`. Job-board lookup
uses the target organization ID as the board slug on supported platforms.
The pack includes the selecting study and the input recipe digest.

Offline tests exercise a pack from synthetic vendor responses, missing-key
fallbacks, the cap, anonymity, opt-outs and owner exclusions, and carried-forward
recipes with unresolved or cyclic steps refused before a call.
