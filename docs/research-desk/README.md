# Research desk

The research desk plans requests from explicit questions or reviewed topic drafts. Use `hq-sew` in a managed checkout or `sew` from a standalone installation.

## Plan a request

Save a `rod-request/v1` object as `request.json`.

```json
{
  "schema": "rod-request/v1",
  "kit": "general",
  "input": {"questions": ["Which public standards define this interface?"]},
  "routes": ["endpoint"],
  "setups": ["parallel.research.pro"],
  "diligence": "quick",
  "retention": "standard",
  "keys": "host",
  "budget": {"max_usd": 2}
}
```

```sh
hq-sew rod catalog --json
hq-sew rod plan --request request.json
hq-sew rod plan --request request.json --json
```

`catalog` prints JSON with the deployment's kits, routes, profile IDs, diligence levels, retention modes and per-cell collection prices. An unpriced component has a null price. `plan` prints a summary. `--json` includes `topic_yaml`, the TRP `frozen_set`, cells with profile digests, ordered pipeline steps, estimates, caps and compatibility reasons. To extract the TRP artifacts, use the frozen set's `set_id` as the basename for the `.yaml` and `.set.json` files. Both commands run offline and leave the filesystem untouched. Explicit questions use the same TRP frozen-set format with a null expansion digest.

| Request field | Accepted values |
| --- | --- |
| `kit` | A catalog kit ID. The initial intake supports `general`, `gtm`, `legal`, `practitioner` and `technical`. |
| `input` | `questions` with one to ten strings, or `topic_draft` with a frozen draft ID. Either can include `kit_fields`. The legal kit requires `jurisdiction` and `as_of` as `YYYY-MM-DD`. GTM accepts `company_market` and `region`. |
| `routes` | `endpoint` collects a vendor-written answer. `search_writer` uses search results with the existing query and report writers. `agent` uses an agent profile. |
| `setups` | Profile IDs from the selected kit and routes. |
| `diligence` | `quick` uses one setup with collection and any search writers. `cited` uses one or two setups and adds a brief and citation support check by a second model. `verified` uses two to four setups and adds claim extraction, clustering, page verification, agreement, conflict and source grading, and a brief. |
| `publication_grade` | Optional with a default of `false`. Verified diligence with at least two setups and judges from two vendors can add the `report-quality-v1` rubric, a frozen-pin manifest, a cost receipt and any configured reference-tier spot check. Standard retention also adds an evidence pack. |
| `retention` | `standard`, `no_capture` or `zdr`. No capture and ZDR use Local API-key routes and private sharing. Their publication grade is labelled “graded, not reproducible.” |
| `keys` | `host` for configured API credentials or `byok` for your own keys. The request travels separately from key values. |
| `zdr_self_attested` | Optional list of provider IDs with `keys: byok`. It applies to the key and request at hand. Admin attestations cover the specific host account that pays. |
| `sharing` | `private` by default. `team` is available with standard retention. |
| `never_send` | Optional list of terms that TRP's outbound guard must block. |
| `budget` | `max_usd` is required. `max_model_calls` and `deadline_minutes` are optional. An estimate above the spend cap is refused. If the caller supplies a user budget, the requested cap must also fit the per-run limit and remaining monthly budget after open reservations. |

The estimate combines the sourced price table with conservative request, tool and token counts. It reports unknown prices by setup and step and exposes the known subtotal for a partial estimate. When long-context rates can apply, the high figure describes an upper bound for the modeled workload. A plan contains no launch acknowledgement. The spend and call caps are carried to execution.

## Review a topic draft

```sh
hq-sew rod expand --topic topic.yaml
hq-sew rod freeze --draft DRAFT_ID
hq-sew rod freeze --draft DRAFT_ID --questions reviewed.json
```

`expand` takes a TRP topic YAML file and makes one capped proposal call. The cap defaults to `$0.25` and can be set with `--max-usd`. The command prints the `awaiting_review` draft ID, proposed questions and receipt. A successful proposal carries metered list-price spend when usage is present. `freeze` accepts the proposals as shown. To keep, drop, edit or add questions, pass `--questions` with a JSON array containing the final one to ten question strings. The frozen output includes the TRP frozen set. Use the draft ID in `input.topic_draft` and keep its key and retention modes when planning.

| Expansion flag | Behavior |
| --- | --- |
| `--topic F` | Reads TRP topic YAML and checks its `never_send` guard before sending the proposal request. |
| `--max-usd N` | Caps expansion independently of the eventual run. |
| `--keys host\|byok` | Defaults to `host`. The standalone adapter uses the existing OpenAI credential resolver for host mode and a no-echo terminal prompt for BYOK. |
| `--retention standard\|no_capture\|zdr` | Defaults to `standard`. ZDR requires a provider basis for the expansion model. |
| `--zdr-self-attested PROVIDER` | Repeat for each self-attested BYOK provider. |
| `--ack-no-retention` | Acknowledges that Searchlight keeps no evidence or report. Required for `no_capture` and `zdr`. |
| `--ack-non-reproducible` | Acknowledges that the operation cannot be reproduced or re-graded. Required separately for `no_capture` and `zdr`. |

Standard CLI drafts and content-free receipts live under `rod/drafts` and `rod/receipts` in the standalone state root (`SEW_STATE_ROOT` can override it). For no capture and ZDR, the CLI prints the review in the current process and persists only the content-free receipt. A separate CLI invocation can freeze a standard draft. An embedding application can keep a non-standard draft in memory for review and freeze for up to one hour.

## Deployment settings and Python interfaces

The commands read the bench's own `SEW_CONFIG` file. The `rod` settings used here are:

| Key | Behavior |
| --- | --- |
| `rod.profile` | `team` by default. `public` requires BYOK and disables the agent route. |
| `rod.kernel` | `local` by default. `host` or `command` describe a team deployment. The standalone CLI expansion adapter uses a direct OpenAI API call. |
| `rod.retention_modes` | List of exposed retention modes, with all three enabled by default. |
| `rod.byok_self_attestation` | Defaults to `true`. The catalog and compatibility responses expose the setting as read-only. |

Use `sew.rod.request.load_request` to load the schema-validated request and `sew.rod.options.evaluate` to get availability and reasons. `sew.rod.planner.plan` uses that same decision. Pass a draft resolver to `plan` and the frozen question count to `evaluate` when evaluating a frozen draft without compiling it. Both accept the same optional `BudgetContext` from `sew.rod.budget`.

The `Deployment` input supplies kits, provider availability, model choices, ZDR route rules and account attestations. A missing ZDR rule is refused. The standalone configuration supplies no provider ZDR registry or account attestations in this release. `sew.rod.drafts.expand` takes an injected model adapter and operation-scoped `BudgetHooks`. The adapter receives the retention controls and output bound. The hooks admit the cap and meter the call with a matching ID on success or failure. The caller owns settlement, and the default `NO_BUDGET` holds and charges nothing.

## Grok agent work units

The `grok-native.search` and `grok-native.research` profiles use the existing
native collection runner. For a Host or Command kernel, select an ordered
list of eligible classes with `insight run --grok-worker-class A[,B,...]` or
the `SEW_GROK_WORKER_CLASS` environment variable. Every candidate must serve
the profile's `grok-4.6` pin. The kernel must provision the Grok harness and
its `GROK_HOME` in the runner environment.

Before any model work, Grok quota and sign-in diagnostics hold the unit and
keep its reservation with no cell receipt. This includes diagnostics in an
error result and sign-in diagnostics from a boot timeout. After recovery,
resume the existing unit to settle the reservation.

Local collection remains the default and uses the local Grok login. Both paths
write subscription cell and ledger receipts. A unit's token usage supports a
separate API list-price estimate for uncached input, cache reads, and output.
The estimate is unavailable when aggregate prompt usage reaches the
long-context threshold and per-request counts are unavailable.
