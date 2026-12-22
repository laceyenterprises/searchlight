# Archived Pages snapshots

The shared report validator also enforces numeric `maximum` and array size bounds in topic
brief history, playbook output and knowledge-base validation. Stored topic briefs must meet
these schema bounds when loaded.

`scripts/site_assets/study-pages.zip` holds the current versions of the eleven
pages listed in `LEGACY_ARCHIVE_SHADOWS` in `scripts/build_site.py`. The builder
checks and updates the archive. GitHub Pages extracts it over the older checkout
copies in `site/` before uploading the site. For a local preview of the published
pages, copy `site/` to a scratch directory and run the Pages workflow's archive
extraction step there.

In a separate generated-files cleanup, remove the eleven loose HTML copies and
`LEGACY_ARCHIVE_SHADOWS`, keeping the archive and the check that rejects shadow
copies. Run `python3 scripts/build_site.py --check` and verify the Pages staging
output matches before and after the cleanup. The deletion diff includes the
4 MB November study, so arrange review of that generated deletion separately.
