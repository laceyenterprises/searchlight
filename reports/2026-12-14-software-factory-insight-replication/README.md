# Leading software factories and agent-platform architectures

[Open the interactive dashboard](https://searchlightai.dev/study-2026-12-14-software-factory-insight-replication.html) or download the [study bundle](study.zip). The study bundle contains the report, summary, methodology, reproduction commands, and profiles. The [dashboard archive](evidence-24.zip) is one of the `evidence-*.zip` archives. Extract `study.zip` and all the `evidence-*.zip` archives in this directory to the same folder to browse the report and its evidence locally.

To preview the published site from a checkout, run these commands from the repository root. Pages applies the same archives before deployment.

```sh
preview=$(mktemp -d)
cp -R site/. "$preview"
for archive in scripts/site_assets/study-pages*.zip; do
  python3 -m zipfile -e "$archive" "$preview"
done
study=reports/2026-12-14-software-factory-insight-replication
for archive in "$study"/*.zip; do
  python3 -m zipfile -e "$archive" "$preview/$study"
done
open "$preview/index.html"
```
