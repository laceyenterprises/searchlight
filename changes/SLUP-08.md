# SLUP-08 — OSS catalog gains four current models and records harness version requirements

## Catalog

`config/oss-models.yaml` and `config/litellm-example.yaml` gain four routes. Every figure below was read from the
vendor's public page on 2026-12-06 and is recorded in the entry's `source` and `as_of`. Rates are USD per million
tokens, list basis.

| Route | Upstream id | Input | Output | Cached input | Context | Max output | Source |
|---|---|---|---|---|---|---|---|
| `glm-5.4` | `glm-5.4` | 1.4 | 4.4 | 0.26 | 1M (stated as "1M") | 128K (stated as "128K") | https://docs.z.ai/guides/overview/pricing (rates); https://docs.z.ai/guides/llm/glm-5.4 (id, limits) |
| `kimi-k3.1-pro` | `kimi-k3.1-pro` | 2 | 10 | 0.2 | 1,048,576 | 131,072 (default `max_completion_tokens`) | https://platform.kimi.ai/docs/pricing/chat (rates, context); https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart (id, limit) |
| `deepseek-v4-pro-0813` | `deepseek-v4-pro` | 1.32 | 3.96 | 0.044 | 1M | 384K | https://api-docs.deepseek.com/quick_start/pricing |
| `deepseek-v4.1-flash-1017` | `deepseek-flash` | 0.3 | 1.2 | 0.006 | 1M | 384K | https://api-docs.deepseek.com/quick_start/pricing |

Release notes confirming the snapshots: https://api-docs.deepseek.com/updates (2026-08-13 V4-Pro-0813, 2026-10-17
V4.1-Flash-1017), also read 2026-12-06.

- Where a vendor states a limit as "1M" or "128K" without a token count, the entry stores the decimal value, which is
  the conservative route cap. Moonshot states exact counts, so Kimi uses them.
- DeepSeek bills a peak rate and a half-price off-peak rate (peak is 01:00-04:00 and 06:00-10:00 UTC, Monday to
  Friday). The page does not label either as "list". The entry records the peak rate, so a cost estimate never
  understates what a cell could be billed.
- The Moonshot pricing table is rendered by script, so the Markdown export of the page is empty. The rates were read
  from the rows embedded in the page's HTML at the same URL.
- DeepSeek documents only the aliases `deepseek-v4-pro` and `deepseek-flash`; the dated ids are not listed as
  callable. The route names carry the snapshot, and the upstream is the documented alias, which DeepSeek may later
  point at a newer snapshot. A bundle's catalog snapshot keeps the rate and `as_of` it was run with.
- No existing entry changed. `glm-5.2`, `kimi-k3` and `together/deepseek-v4.1-flash` stay as the earlier pins, so
  historical bundles and reports are untouched.

## Harness versions

| Harness | Prior version | Current Searchlight requirement | Release pending live re-qualification (public, 2026-12-06) |
|---|---|---|---|
| Hermes Agent | 0.16.0 | Exactly 0.16.0 | [0.23.6](https://github.com/NousResearch/hermes-agent/releases/tag/v0.23.6) (published 2026-12-02) |
| Opencode | 1.17.3 | 1.19.6 or newer (advisory in `sew doctor`) | [`opencode-ai@1.19.6`](https://registry.npmjs.org/opencode-ai) (published 2026-11-17) |
| Pi | 0.79.8 | 1.8.0 or newer (enforced before launch) | [`@earendil-works/pi-coding-agent@1.8.0`](https://registry.npmjs.org/@earendil-works%2fpi-coding-agent) (published 2026-12-03) |

- `tests/test_oss.py::test_harness_versions_match_their_stubs_and_docs` checks Hermes `QUALIFIED_VERSION`
  (`0.16.0`), Opencode `MIN_VERSION` (`1.19.6`), Pi `MIN_VERSION` (`1.8.0`), and the corresponding version
  text in README and WORKBENCH.
- **Pending live re-qualification.** SLUP-08 ran no live cells on the candidate releases. Before qualifying those
  releases, recheck the Hermes `--help` flags and SQLite session ledger, the Opencode CLI flags and run JSON
  events, and the Pi CLI flags and `message_end` usage fields.
- **Current enforcement.** Hermes requires exactly 0.16.0 in `sew doctor` and before a live canary or task. That
  release keeps the one-shot turn in the cell process group. In 0.23.6, `-z` calls the gateway chat launcher,
  so an upgrade also needs to verify network isolation and cancellation.
  [Hermes 0.23.6 source](https://github.com/NousResearch/hermes-agent/blob/v0.23.6/hermes_cli/main.py#L2774-L2780)
- While live qualification is pending, keeping Opencode's 1.19.6 floor advisory in `sew doctor` lets live setup
  still use 1.17.3, the version used to check the adapter's CLI flags and event format. Pi's
  [`arm_spawn`](../lib/python/sew/pi_live.py) rejects versions below 1.8.0 before launching a cell, as covered
  by [`test_version_and_model_refused`](../tests/test_pi_live.py).
- **Offline evidence.** Replay exercises the Hermes Agent 0.16.0 session ledger and Opencode 1.17.3 run events.
  The [Pi replay fixture](../tests/fixtures/pi-session.jsonl) is a synthetic sample of the fields Searchlight
  reads from Pi 0.79.8 `message_end` events. It covers parsing and accounting for those fields.
- Pi: the package name `@earendil-works/pi-coding-agent` is now written beside the floor. The old
  `@mariozechner/pi-coding-agent` stopped at 0.73.1 and is deprecated on npm. The new scope also carries releases
  from 0.74.2, so the scope move predates 1.8.0; the 1.8.0 floor is the major-version jump. 1.8.0 needs Node 22.19
  or newer.
