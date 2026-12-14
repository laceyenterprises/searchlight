# SLOPT-22 — insight-verify-v4

Five page-capture defects that made pages readable without JavaScript count as unverifiable. No
study data had been collected or graded; operator approval of the changed pin is pending.

- **Redirect to `http://`.** `capture_direct` rewrites every redirect target with `https_url`
  before the next hop (`_with_source_response(..., rewrite_url=...)`, off by default). Plaintext is
  never fetched; the HTTPS, credential, public-address checks and the hop limit still apply.
- **`<noscript>` article.** A `near_empty` page is extracted again with
  `readable_text(..., include_noscript=True)` (default off) and used if that captures.
- **Meta refresh.** A `near_empty` HTML page with an active refresh of at most 5 seconds and a URL is
  followed as one more hop (a reader raises `SourceRedirect`); `resolved_url` is the final URL.
  Relative targets honor the document's first active `<base href>`. Refresh tags inside templates
  and script content are inert. No script runs.
- **PDFs.** `grade_run` (and so `regrade_run` and `sew topic grade`) refuses to start without the `pdf` extra and
  records `pdf_reader` in the grading metadata. A missing reader inside the capture is
  `pdf_reader_missing`. Declared PDFs and `%PDF-` bodies are read up to 20,000,000 bytes
  (`pdf_too_large` above that); extracted text stays capped at `SOURCE_CAPTURE_LIMIT`.
  `_source_bytes` takes a `limit` keyword whose default is unchanged.
  Untyped and octet-stream bodies qualify for the PDF limit only after the decoded
  prefix contains `%PDF-` and is not recognizable HTML.
  Each PDF extraction records its reader version. Grade and regrade refetch captures with
  unknown reader provenance or a different reader version. Both Insight walkthroughs install
  the reader before paid retrieval.
- **Bot challenges.** An `HTTPError` marked `x-vercel-mitigated: challenge` or
  `cf-mitigated: challenge` is `bot_challenge` before following a redirect or retrying. Other 429s keep the retry.
  A successful response with either marker is also `bot_challenge` before any body read.
- `VERIFY_VERSION` is `insight-verify-v4`; v3 page captures and verify records are not reused.
  Grade and regrade both refetch versionless captures and retry transient failures. Regrade
  preserves the capture date and resolved URL of reused pages.
  In-place verification upgrades archive prior page and verdict records before replacing them.
  Report and publish validate verdicts for current claims. Publish stages the replacement and
  retains the previous bundle through installation and site generation. Public resolved URLs omit
  query strings and fragments.
  Gap capture behaviour is unchanged. The capture user agent is unchanged.
- Tests: the grading tests stub the reader check in `tests/conftest.py`; the tests of the check
  restore the real one.
