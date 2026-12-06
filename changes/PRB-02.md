# PRB-02 — capture dated persona references and separate truth tiers

`sew persona truth capture --set <id> --max-usd <approved-cap>` writes
`truth.jsonl` for the current UTC day. `--run-dir` selects the directory to
share with execution and grading. The default is `persona/runs/<set>` under
the Searchlight state root. Each row contains `subject`, `field`, `value`,
`as_of`, `source_url` and `tier`. Creator counts use `platform.followers`
(including YouTube or newsletter subscribers). Board listings use
`provider.jobs` and retain public role IDs, titles, job URLs and supported
structured salary ranges. An explicitly empty board remains an observation.

`first_party` reads Greenhouse, Ashby, Lever and Bluesky public APIs. GitHub,
YouTube and X use the corresponding `SEW_GITHUB_API_KEY`,
`SEW_YOUTUBE_API_KEY`, and `SEW_X_API_KEY` credential slots and their `_REF`
forms. X requires `--x-request-max-usd` with a conservative ceiling for each
attempt. `spend.sqlite3` stores the approved cap, UTC reservation timestamps,
and reconciled charges. An attempt, including a retry, can start only when
its full bound fits. The reservation stays charged against the remaining
balance until billing is reconciled. Subsequent stages can reopen the same
ledger with `StudyLedger` and the same cap.

For `public_page`, set `public_url` on a creator account to its own logged-out
HTTPS profile, site or newsletter about page. The neutral fetcher checks
robots.txt, excludes LinkedIn, and records SHA-256 of the decoded response
body. It extracts exact audience counts from publication metadata or
standalone labels. `public-pages.json` checkpoints each page attempt and
retains only its hash and allowed metrics. Redirects are refused, and an
interrupted or refused page stays unavailable for the day. Capture retains
that trade-off to avoid reading the same page twice on restart.

`consensus` is computed at grading time. It uses the median of the largest
unambiguous group of at least three distinct source arms within 3% of that
median. The scored arm and any arms that contributed to its recipe answer,
including fallbacks, are excluded. Recipe answers supply provenance and cast
no vote. A field without an available tier contributes coverage only.

Offline tests exercise the CLI, source tiers, first-party identity checks,
recorded board payloads, shared caps and retry reservations across restarts,
robots rules, LinkedIn exclusion, and consensus with recipe provenance.
