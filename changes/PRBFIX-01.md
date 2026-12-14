# PRBFIX-01 — make persona research results gradable

Three defects stopped a persona smoke run from producing usable scores.

- **Identity.** A Bluesky handle that contains a dot is a domain the creator
  controls. A page whose host equals the handle or is a subdomain of it
  (ignoring case) now matches the account. A shared
  suffix alone (`notexample.com` for `example.com`) never matches, and handles
  without a dot are unchanged.
- **Extractor retry.** A reply that is not a mapping with a `claims` list is
  asked for once more with the same input and one added line in the
  instructions. No search or post-step call is repeated. Two invalid replies
  still fail with `extractor_invalid_claims`. The step records the type and up
  to 10 top-level keys of each rejected reply as `reply_shapes`. It replaces
  unsafe or overlong keys with `<redacted>` and omits all values. The retry is
  an ordinary metered model call.
- **Blocked reasons.** A search arm whose profile has no pinned billing shape
  now blocks with `billing_shape_unpinned` instead of `call_blocked`, which
  stays the spend-cap code. `perplexity.sonar` is such an arm: its
  `cost_model` states that the effort model's token price was not read, so no
  bound can be pinned. It is not in the shipped recipe, and it stays blocked
  with the new reason until its price is read.

- **Subscription writer and extractor.** `sew persona run` accepts `--extractor-harness claude-code`,
  `--harness-auth` and `--claude-broker-provider`, like `sew persona grade`, and `--extractor-model` then names the
  Claude model. The query writer and extractor use `HarnessModel` over the existing `HarnessJudgeTransport`
  (`contract="json"`), so they reserve no dollars and the run reads no OpenAI key. The manifest gains an
  `extractor_harness` block only when the flag is used. A run started on one extractor basis refuses to resume on
  another. A signed-out subscription stops the run. Without the flag the OpenAI `JsonModel` path and the manifest are
  unchanged.

Persona schema versions do not change: `reply_shapes`, the new reason code and
`extractor_harness` are additive.
