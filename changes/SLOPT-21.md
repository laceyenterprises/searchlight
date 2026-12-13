# SLOPT-21 — render-v7 and insight-verify-v3

Two defects from the final Q01 smoke, fixed before the scale study. No study data had been
collected or graded; operator approval of the two changed pins is pending.

- **`render-v7` (Tavily).** Inline `[n]` markers refer to the numbered list a Tavily report ends
  with (a `Sources` or `References` heading, then `[n] <url>` lines, also `[n]: url`, `<url>`,
  bullets, markdown links and trailing text), not to `sources[n-1]`. The renderer maps each marker
  to the list's URL, falls back to the `sources` array only for a number the list lacks or when
  there is no list, and lets the list win on a disagreement. `render.citations_from_list` counts
  inline markers resolved from the list (the list's own entries are not counted); it is absent
  when the report has no list. Other renderers are unchanged, pinned by
  `tests/fixtures/insight-answers/renderer-golden.json`, recorded under `render-v6`.
- **`insight-verify-v3` (capture).** `capture_direct` upgrades an `http://` citation to the
  `https://` URL with the same host, path and query (port only if non-default) and never fetches
  plaintext. Every hop keeps the HTTPS and public-address checks, and `resolved_url` is the URL
  fetched. An HTTP 429 is retried once after `Retry-After` (cap 8 s, 4 s if absent or unparsable)
  when the wait fits inside a 15 s budget of the 30 s capture subprocess timeout; a second 429 is
  recorded as `http_429`. `sew.gap.calibrate` is untouched.
- **Verify reuse.** A verify record is reused only when its `version` equals `VERIFY_VERSION` and
  its digest matches; the digest now includes the version.
- The capture user agent is unchanged; no browser impersonation or paid fallback was added.
- Docs: one pre-registration amendment, the pin list, the README rendering and capture
  paragraphs, and the unverifiable-rate disclosure.
