# Practitioner evidence for content, knowledge bases and AI agents

[Open the interactive dashboard](https://searchlightai.dev/study-2026-12-14-practitioner-evidence-insight-bakeoff.html) or download the [study bundle](study.zip). The study bundle contains the report, dashboard, summary, methodology, reproduction commands, and profiles. Extract it and the `evidence-*.zip` archives in this directory to the same folder to browse the report and its evidence locally.

To preview the published site from a checkout, run these commands from the repository root. Pages applies the same archives before deployment.

```sh
preview=$(mktemp -d)
cp -R site/. "$preview"
for archive in scripts/site_assets/study-pages*.zip; do
  python3 -m zipfile -e "$archive" "$preview"
done
study=reports/2026-12-14-practitioner-evidence-insight-bakeoff
for archive in "$study"/*.zip; do
  python3 -m zipfile -e "$archive" "$preview/$study"
done
open "$preview/index.html"
```
