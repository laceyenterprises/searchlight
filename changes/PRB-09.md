# PRB-09 — Refresh persona packs and compare observations

Run `sew persona remeasure --pack DIR` to replay the saved recipe's metrics and
content steps for the named public accounts. The new `remeasure-YYYY-MM-DD/`
folder inside the pack links each result back to its original voice ID and
follower tier. It includes refreshed evidence, follower growth as a percentage,
cadence changes in posts per week, and engagement changes in percentage points.
Missing evidence has an explicit status. Changes require a later dated value.
Each pack can create one refresh per UTC day.

The refresh uses the research pack's spend cap by default. Use `--max-usd` to
set a different cap, `--firecrawl-tools` to supply reviewed structured provider
contracts, and `--optout` to apply an additional local removal list. The pack
and its parent directory can also supply `optout.txt`. Anonymous entries have
no saved identity to query. New packs save the cap and eligible content themes
for future runs. Older packs use the cap in their guide and can refresh formats
and post evidence without a saved theme list.

`--baseline me.csv` takes one numeric row with one or more of `followers`,
`posts_per_week`, and `engagement_rate`. Use fractional rates such as `0.025` for
2.5%. The local output shows how far the median for each original tier is above
or below that baseline, with a sample size for each metric. The command opens
the CSV only during comparison, after the provider and model requests finish.

Offline tests compare two synthetic captures through the CLI, inspect provider
and model requests for baseline isolation, and verify that missing and anonymous
voices appear in the results.
