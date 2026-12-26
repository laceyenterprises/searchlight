# Research desk

Use the research desk in your browser to run cited research, review the evidence and download a report. The public profile uses your own provider API keys. Use `hq-sew` in a managed checkout or `sew` from a standalone installation.

[Run research](#run-research) · [Retention](#retention-and-provider-policy) · [Public deployment](#public-deployment) · [Threat model](#threat-model) · [CLI and API](#plan-a-request)

## Run research

1. Sign in through the desk's identity-aware proxy. Choose the kit that fits your question.

   | Kit | When to choose it |
   | --- | --- |
   | GTM | Company, market or competitive research. Add the relevant market and region. |
   | Legal | Research that starts with statutes, regulations, court opinions or official guidance. Supply a jurisdiction and an as-of date. Reports carry a legal research disclaimer. |
   | Practitioner | How people do the work in practice. The kit prefers practitioner and community sources. |
   | Technical | Research about software, tools and implementations. The kit prefers primary documentation. |
   | General | A question without a specialist source preference. |

2. Enter a question or ask the desk to expand a topic. Topic expansion is a separately capped provider call. Review, revise and freeze the proposed questions before planning. Use **Never send** for terms the desk should block from outbound research requests.
3. Select research types and providers. A **research endpoint** writes an answer directly. **Search + writer** pulls sources from a search provider and uses a model to write from them. Greyed-out choices show their reasons. The **Agent** route is disabled in the public profile.

   | Diligence | What it does |
   | --- | --- |
   | Quick answer | One setup and a cited answer. |
   | Cited report | One or two setups and a separate model check of citation support. |
   | Verified report | Two to four setups, page verification of claims, and checks for agreement, conflicts and source quality. |
   | Publication grade | An option on Verified. Uses two judge vendors and adds a grade card and cost receipt. Standard runs can also download the evidence pack. |

4. Choose retention and enter the API keys for the providers you selected, including any writer or judge shown in the plan. **Check keys** makes a free or minimal provider call to check access. The result says whether the key works. For ZDR, review the separate provider basis. Select **My account has ZDR** only when the account behind that exact key has the required arrangement.
5. Review the estimate and set a spend cap. For No capture and ZDR, read and tick both acknowledgement boxes before the first call, including topic expansion. Launch the run and watch progress in the desk.
6. Review the grade card and receipt. Download Markdown, JSON or HTML, which you can print to PDF. Save an ephemeral report before it expires or choose **Discard** to clear it immediately. A saved download is your own copy.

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
hq-sew rod kits
hq-sew rod kits --json
hq-sew rod catalog --json
hq-sew rod plan --request request.json
hq-sew rod plan --request request.json --json
```

`kits` lists kit IDs and labels. `kits --json` shows the full definitions, which also appear under `kits` in `catalog --json`. The rest of the catalog describes the deployment's routes, profile IDs, diligence levels, retention modes and per-cell collection prices. An unpriced component has a null price.

`plan` prints a summary. `--json` includes `topic_yaml`, the TRP `frozen_set`, cells with profile digests, ordered pipeline steps, estimates, caps, compatibility reasons, the kit's `report_template` and run `manifest_fields`. To extract the TRP artifacts, use the frozen set's `set_id` as the basename for the `.yaml` and `.set.json` files. These commands run offline and leave the filesystem untouched. Explicit questions use the same TRP frozen-set format with a null expansion digest.

| Request field | Accepted values |
| --- | --- |
| `kit` | A catalog kit ID. Choose `general`, `gtm`, `legal`, `practitioner` or `technical`. |
| `input` | `questions` with one to ten strings, or `topic_draft` with a frozen draft ID. Either can include `kit_fields`. Use `kits --json` to see the field names, types and requirements. |
| `routes` | `endpoint` collects a vendor-written answer. `search_writer` uses search results with the existing query and report writers. `agent` uses an agent profile. |
| `setups` | Profile IDs from the selected kit and routes. |
| `diligence` | `quick` uses one setup with collection and any search writers. `cited` uses one or two setups and adds a brief and citation support check by a second model. `verified` uses two to four setups and adds claim extraction, clustering, page verification, agreement, conflict and source grading, and a brief. |
| `publication_grade` | Optional with a default of `false`. Verified diligence with at least two setups and judges from two vendors can add the `report-quality-v1` rubric, a frozen-pin manifest, a cost receipt and any configured reference-tier spot check. Standard retention also adds an evidence pack. |
| `retention` | `standard`, `no_capture` or `zdr`. No capture and ZDR use Local API-key routes and private sharing. Their publication grade is labelled “graded, not reproducible.” |
| `keys` | `host` for configured API credentials or `byok` for your own keys. The request travels separately from key values. |
| `zdr_self_attested` | Optional list of provider IDs with `keys: byok`. It applies to the key and request at hand. Admin attestations cover the specific host account that pays. |
| `sharing` | `private` by default. `team` is available with standard retention. |
| `never_send` | Optional list of terms that TRP's outbound guard must block. |
| `budget` | `max_usd` is required. `max_model_calls` and `deadline_minutes` are optional. The planner refuses a spend cap below the estimate or required reservations and a call cap below the planned model-call count. If the caller supplies a user budget, the requested cap must also fit the per-run limit and remaining monthly budget after open reservations. |

The estimate combines list prices with conservative request, tool and token counts. The profile estimate sets the minimum high figure for model-backed collection. Private admission includes collection reservations and the cost of any required ZDR probes, including one possible retry per probe. It reports unknown prices by setup and step and exposes the known subtotal for a partial estimate. When long-context rates can apply, the high figure describes an upper bound for the modeled workload. A plan contains no launch acknowledgement. The spend and call caps are carried to execution.

## Choose a kit

| Kit | Intake and source preferences |
| --- | --- |
| GTM | `company_market` and `region` are optional. Prefers company filings and other original disclosures. Offers company and people search. |
| Legal | `jurisdiction` and `as_of` are required. Use a date in `YYYY-MM-DD` form. Prefers official statutes, regulations, opinions and guidance. |
| Practitioner | `practice` and `context` are optional. Prefers firsthand accounts and community sources. Offers a research-paper index. |
| Technical | `technology` and `version` are optional. Prefers upstream documentation and standards. Offers developer and research-paper indexes. |
| General | No domain-specific intake or source preferences. |

Kit definitions use `rod-kit/v1`. `id` matches the YAML filename and `label` is the display name. `intake` maps field names to `label`, `type` (`string` or `date`) and `required`. The planner combines the kit's `sources.prefer` and `sources.avoid` with the topic's preferences. An avoid preference takes precedence. Preferred domains also receive a higher evidence tier. The practitioner and technical kits leave community sites such as GitHub and Stack Overflow eligible for retrieval at the ordinary evidence tier.

Kit intake and `sources.primary_source_rules` provide judging and report context. Collection uses the question text, so include any jurisdiction, as-of date, version or other constraint the provider needs in the question itself.

An optional `source_freshness_days` sets the window on frozen questions for profiles that support date filtering. A kit can set it to `null` to disable the publication-date window. Legal plans use `null` so older controlling authority remains eligible. The legal `as_of` field gives the date for evaluating which law applied. When the publication window is disabled, refresh uses the topic's freshness default to check the age of evidence captures.

Each entry in `routes` lists offered `setups` and named `data_sources` with a `label`, `profile` and `sha256` pin. A data-source profile is selected as a setup on its route. The legal search profile filters to official sites in its pinned domain list. Other jurisdictions can use the kit's general search and research endpoint setups. `defaults` suggests setup IDs for `quick`, `cited` and `verified`. `default_sharing` is `private` for every shipped kit. Requests specify their selected setups and routes explicitly. `evaluate` checks the choices against the kit and deployment.

`report_template.sections` gives the section order. `required_fields` names required intake values for the report and `disclaimers` lists the report notices. When `every_page` is true, the renderer repeats those fields and notices on each page. The legal template specifies the jurisdiction, as-of date and research-not-legal-advice notice on every page.

`search_profiles` in `config/price-table.yaml` records each data-source profile's `source`, `as_of` and `meter`. `vendor_rate` uses the existing list tariff. `credits` uses `credits_per_request` and the vendor's credit rates. `unpriced` keeps the amount unknown. The paper, company and people profiles have no confirmed category price in the table.

## Private overlay

Set `SEW_ROD_OVERLAY` to a private JSON file outside every Git checkout. The loader rejects paths in ordinary checkouts and linked worktrees, including symlinks into or out of them. An unset or empty variable runs with the shipped defaults. `load_deployment` reads and validates the overlay once when it builds a deployment snapshot.

| Overlay key | Value |
| --- | --- |
| `schema` | Required. Set to `rod-overlay/v1`. |
| `recommendations` | Optional map of kit IDs to setup IDs ordered by rank. IDs must be distinct and offered by the kit. `kits --json` and `catalog --json` surface the ranks when the overlay is loaded. |
| `cost_priors` | Optional measured token workloads per route. `endpoint` and `agent` each take `low` and `high` pairs. `search_writer` can supply separate pairs for `query_writer` and `report_writer`. |
| `low`, `high` | Each pair is `[input_tokens, output_tokens]` per modeled call. Counts are integers from 0 through 2,147,483,647. The lower pair must contain a positive count and each upper count must be at least its corresponding lower count. |

Estimates apply the relevant private workload bounds at list price, falling back to the shipped assumptions for any missing bounds. Recommendations leave kit defaults and request selections intact. The plan includes `manifest_fields.overlay_digest` when it uses a deployment with an overlay. When starting a run from the plan's extracted artifacts, pass that value as `sew topic run --overlay-digest DIGEST` or pass `**plan["manifest_fields"]` to `sew.topic.run.plan_topic_run`. The run manifest records the digest. `--run` uses the saved digest when the flag is omitted and refuses a conflicting value before resuming or releasing a hold. Refresh inherits the digest when the topic digest matches the prior run. For a changed topic, pass `sew topic refresh --run RUN --overlay-digest DIGEST` to record the applicable overlay. Without that flag, a changed topic starts without an overlay digest. The overlay's location, ranks and raw measurements stay out of the manifest.

## Retention and provider policy

| Mode | What Searchlight keeps | What providers keep |
| --- | --- | --- |
| Standard | The request, checkpoints, captured evidence, report and receipt. A standard BYOK run that needs to resume after a restart asks for its keys again. The run can be shared with other enrolled users if you choose team sharing. | Each provider applies the policy for the paying account, endpoint and features. |
| No capture | A content-free receipt on disk. Research content stays in memory. The report is owner-only for one hour after completion, or until discarded. A restart loses in-memory work. | The same provider policy as Standard. |
| Zero data retention (ZDR) | The same Searchlight behavior as No capture. The receipt also records the basis used for each provider. | Each selected route must have a ZDR basis for the key paying for that call. See the table below. |

No capture and ZDR runs cannot be reproduced or re-graded. They require both retention acknowledgements before launch or topic expansion and use direct API keys through the Local runner. Reading the report leaves it available until discard or expiry. The desk keeps operational account, budget and audit records, including identity, action, timing and charges. It keeps BYOK keys in request or run memory in every mode. The page keeps keys in the open tab's memory.

On restart, interrupted No capture and ZDR runs become `failed` with reason `not_resumable`. Finished runs retain their terminal receipt and their in-memory reports expire. See the [private state model](../data-model/research-desk.md).

### Provider registry

The versioned [ZDR registry](../../config/rod/zdr.yaml) describes each provider with `basis`, `controls`, `disabled_features`, `verification`, `source` and `as_of`. The `providers` mapping uses canonical provider IDs. `routes` overrides a provider row by endpoint and mode. Each override inherits any omitted fields from the provider. A missing provider or an `unavailable` row is refused. A source-backed `refusal` may specify `field`, `value` and `source` for a Firecrawl ZDR-specific HTTP 403. No discriminator is configured for the published Firecrawl rows.

Under the shipped ZDR policy, both Claude native research setups are unavailable because Anthropic web search and fetch are disabled. The planner refuses setups whose configured tools would all be removed, and the Local transport refuses to send a request if policy removes all its tools.

Private budget admission adds the largest collection reservation not already covered by the known estimate. If the cap is too low to cover that amount, the desk shows the minimum before making provider calls.

| Basis | Check |
| --- | --- |
| `per_request` | Apply the route's documented controls and run the required preflight. |
| `default_endpoint` | Use a route documented to provide ZDR by default. `parallel.search.eu-basic` uses Parallel's EU Search API in basic mode and its EU Extract API in fast mode. Parallel Research requires an account attestation. |
| `verified_header` | xAI must return `x-zero-data-retention: true` on successful preflight and content responses. HTTP error bodies are discarded and their status is handled as a provider error. |
| `account_attested` | Match the admin attestation to the host credential's account or require the BYOK user's self-attestation for this run. |
| `unavailable` | Refuse the route. Firecrawl Research uses agent threads and falls here. |

For Firecrawl the run probes Search with `enterprise: [zdr]` and Scrape with `zeroDataRetention: true` whenever the plan uses those routes. A search with `scrapeOptions` requires both probes. The probes send fixed public input. General failures get one retry if the spend cap permits it, then return `zdr_preflight_unavailable`. Missing xAI verification and a Firecrawl refusal matching a sourced rule return `zdr_attestation_required`. Each attempt appears in the receipt with its fee or an unknown cost and an admission allowance.

The `rod.byok_self_attestation` deployment setting controls whether self-attestation is available. The request's `zdr_self_attested` list applies only to its BYOK keys. The receipt stores the basis label. For host keys, an admin names the paying account and selects its configured host credential. The desk binds the statement to that credential at enrollment and checks the binding before sending run content. Renew the attestation after rotating a key. Separate credentials, such as `brave-answers`, need their own binding. Revoking a provider and account removes all bindings for that pair. A running ZDR job rechecks the current statements and provider availability before each content send, so a revocation or a disabled provider stops it with `zdr_route_unavailable`. Disabling a provider takes effect for standard and no-capture runs when they next enter the pipeline, including after restart. A standard run that needs a disabled provider is held with `provider_disabled` and can resume after an admin enables it.

The provider registry tracks available documentation and account statements. Direct citation fetches contact source sites over HTTPS and hold returned pages in memory. Site operators can see requests to their pages.

### Provider retention

The Standard and No capture column describes the behavior the desk accepts in both modes. Providers can keep query or output content, abuse logs, or state for particular features under their own terms. Check the linked provider documentation and your account agreement for retention periods and exceptions. The desk uses the route rules in the [ZDR registry](../../config/rod/zdr.yaml).

| Provider | Standard and No capture | ZDR |
| --- | --- | --- |
| Anthropic | The account's API policy covers prompts and completions. | Requires self-attestation for the paying key. The desk disables non-ZDR features such as batch and files. [Policy](https://platform.claude.com/docs/en/build-with-claude/zero-data-retention) |
| OpenAI | The account's API policy covers abuse logs and any application state retained by the endpoint. | Requires self-attestation. The desk uses `store: false` where supported and disables stored state and background features. [Policy](https://platform.openai.com/docs/guides/your-data) |
| xAI | The team's API policy applies to requests and responses. | The account or team must enable ZDR. The desk checks `x-zero-data-retention` on a content-free probe and each response. [Policy](https://docs.x.ai/developers/enterprise/zero-data-retention) |
| Gemini API | Gemini API data terms govern prompts, responses and service logs. | Unavailable in the desk. `store: false` alone leaves provider retention in effect. [Policy](https://ai.google.dev/gemini-api/docs/zdr) |
| Parallel | The account and endpoint policies cover queries, extracts and research task state. | EU Search in Basic mode and EU Extract in Fast mode qualify by endpoint. Research requires self-attestation. [Policy](https://docs.parallel.ai/resources/eu-data-residency) |
| Exa | The account's plan governs search and research data. | Requires self-attestation for an eligible Growth or Enterprise account. The desk disables Websets and research continuation. [Plans](https://exa.ai/pricing) |
| Tavily | The account and endpoint policies cover queries and research tasks. | Unavailable in the desk. [Research API](https://docs.tavily.com/documentation/api-reference/endpoint/research) |
| Brave | Search API terms and the account's plan govern query retention. | Requires self-attestation for an enterprise account with ZDR. [Search API](https://brave.com/search/api/) |
| Perplexity | The account and endpoint policies govern query and response retention. | Requires self-attestation for a covered account and eligible model. The agent API has no eligible route. [Policy](https://docs.perplexity.ai/docs/sonar/data-retention) |
| Firecrawl | The account and endpoint policies cover search and scrape data and research thread state. | Search and Scrape require a ZDR-enabled team. The desk sends route-specific ZDR controls and probes each used route before sending research content. Research is unavailable. [Search and Scrape controls](https://github.com/firecrawl/firecrawl/blob/main/apps/elixir-sdk/openapi.json) |

A self-attestation states that the user checked the paying account. Only the provider can change its retention policy. A report shows whether the basis came from an attestation, an endpoint default or a provider check.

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

## Run the desk

```sh
hq-sew rod serve
hq-sew rod run --plan confirmed-plan.json --confirm "$CONFIRM_TOKEN"
```

`serve` defaults to single-user mode on IPv4 loopback port `8765`, without account enrollment. For a shared deployment, terminate TLS at a trusted identity-aware proxy. The proxy must strip any client-supplied copies of the identity and secret headers before setting its own values. Plain `proxy-header` requires a private Unix socket. Verify that the proxy can open the socket and that a separate worker UID cannot. Proxied TCP and the public profile require `proxy-header+secret`.

`run` sends a confirmed plan to the configured single-user desk and prints the queued job record. Use the `plan` field or the whole response from `POST /v1/plans` for `--plan P`. Use `--plan -` to read it from standard input, which allows a no-capture or ZDR plan to pass through the CLI without a plan file on disk. Pass the `confirm_token` response field to `--confirm T`. The command prompts for BYOK keys on the terminal. For proxy authentication, launch through the authenticated API.

For no capture or ZDR, pass both `--ack-no-retention` and `--ack-non-reproducible` when launching. The plan step accepts the request without these acknowledgements. The two flags acknowledge that the desk keeps no evidence or report and that the job cannot be reproduced or re-graded. The owner has up to one hour after completion to download the report.

### Use the browser page

Open the desk's root URL in a browser at `http://127.0.0.1:8765/` in single-user mode or at the proxy's address in a shared deployment. `GET /` serves the page and `GET /static/{file}` serves its stylesheet and module scripts from the installed package. These files contain no desk data, so they load before sign-in. Data calls in shared deployments require the proxy identity. The page's Content-Security-Policy allows scripts, styles, images and connections from the desk's own origin and blocks inline code, form submission and framing. The page and its assets send `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY` and same-origin opener and resource policies. The public profile also sends these headers on API responses and adds HSTS and a Permissions Policy disabling camera, microphone and geolocation.

The page has these screens: New research, Review questions (for a topic), Confirm, Run, Report, Runs, Keys and, for admins, Admin. Every option, greyed-out choice and reason comes from `GET /v1/catalog` and `POST /v1/options/evaluate`. The page calls evaluate again after each change. Each provider row shows the ZDR basis label from the evaluation. A topic draft must be expanded, reviewed and frozen before the page asks for an estimate. Before expansion, the page shows the expansion cap. Under no capture or ZDR it also shows the two acknowledgements.

The Confirm screen shows the plan, estimate and retention warnings. Under no capture or ZDR it also shows two acknowledgement checkboxes, which become `acknowledged_no_retention` and `acknowledged_non_reproducible`. Launch stays disabled until the evaluation and the plan accept the spend cap and estimate and both boxes are ticked.

Enter BYOK keys on the Keys screen. The page keeps them in page memory only, never in browser storage or cookies. It sends them, same-origin, only with requests that need them: topic expansion, key check, launch and resume. Reloading or leaving the page forgets them. ZDR self-attestations clear when you edit the research request, change the attested key or successfully launch the request.

The Report screen fetches the report with `format=bundle`. Standard Markdown, HTML and JSON downloads use those bundle members byte for byte. For no-capture and ZDR reports, the page clears the display at the desk’s expiry deadline or when you leave the report screen. Each private download fetches the requested format from the desk again, so a discarded report cannot be downloaded. Report fields are rendered as plain text. Only `http` and `https` source URLs become links.

The page reuses an expansion attempt’s ID in the same tab, even if a retry is refused. Returning to the same topic draft restores edits to its question rows. If the desk plans questions that differ from the frozen questions you reviewed, the page returns to question review. While Launch awaits admission, the page blocks replanning. If you navigate away within the page, it displays an Open admitted run button when the run is accepted. The browser requires tab session storage for launch and saves only the pending confirmation token and admission key for the signed-in owner. After a refused launch retry or a reload, recovery returns the original run or retires the unused confirmation before allowing a new launch. Research content and BYOK keys stay in memory. Use Load more on Runs to open older reports.

### Enroll accounts

```sh
hq-sew rod users add --login "$PROXY_LOGIN" --role admin
hq-sew rod users add --login "$RESEARCHER_LOGIN" --role researcher --monthly-usd 40 --per-run-usd 4
hq-sew rod users set --login "$PROXY_LOGIN" --role admin
```

Run `users add` with the service owner's state-root and bench configuration settings so it opens the same private desk state. The CLI can enroll users before the proxy secret or listener is configured. `--login` matches the identity supplied by the proxy. `--role` takes `admin`, `researcher` or `viewer`. The optional `--monthly-usd` and `--per-run-usd` override `rod.budgets` for that login. Use the CLI for the first admin. `users set` changes the role or caps of a login that is already enrolled, such as one enrolled automatically on first use. An enrolled admin can add or update users over HTTP. A change that would leave no admin is refused. The CLI waits for the desk database before editing users and refuses the change if the database stays busy, so every change has an audit entry.

Researchers can create topic drafts and plans, check keys, launch and manage their own runs, and read standard team-shared runs. Viewers can read standard team-shared runs and cancel runs they own, including runs launched before a role change. Their cancellation response contains only the run state. Admins have researcher access and can manage the deployment. The catalog is available to each enrolled role and includes that login's role and budget. Private runs and topic drafts are owner-only, including when another requester is an admin.

Budgets reserve the requested cap at launch or topic admission. Open reservations reduce the remaining limit even across a UTC month boundary and stay open while a run is held or resumable. Settlement applies to the UTC month when the reservation closes. Host spend is labelled `host_list_price` and BYOK spend `byok_metered`. If any call has unknown cost, remains in flight, or its budget receipt is unreadable, settlement charges the reservation. Otherwise it charges recorded costs, including zero for a queued run cancelled before its first call.

### HTTP API

Send JSON for every `POST`, `PATCH` and `DELETE`, with `{}` if the route takes no fields. Send a configured `Origin`, or let the browser send `Sec-Fetch-Site: same-origin` without an Origin. The desk rejects `cross-site` writes in every authentication mode. Reads are side-effect free. For no-capture and ZDR reads, including reports and topics, the owner must use same-origin or omit fetch metadata in a trusted API client. Responses carry `Cache-Control: no-store`.

| Method and route | Request and response |
| --- | --- |
| `GET /healthz` | Returns `{ "ok": true }`. |
| `GET /` | Returns the [browser page](#use-the-browser-page). It is served before sign-in. |
| `GET /static/{file}` | Returns the page's stylesheet and module scripts. They are served before sign-in. Other names under `/static/` are not served. |
| `GET /v1/catalog` | Returns deployment kits, routes, setups, prices and available choices. `key_providers` lists the provider IDs accepted in `byok` and by the key check. `expansion` gives the topic expansion's `provider`, `model` and default `max_usd`. In proxy modes, `user` shows the role, budget, `spent_usd`, `reserved_usd` and `remaining_monthly_usd`. |
| `POST /v1/options/evaluate` | Pass `{ "request": … }` to evaluate a tentative research request. Returns option availability and reasons without making provider calls or writing state. |
| `POST /v1/topics` | Pass a TRP `topic` object or YAML string and optional `request` settings (`retention`, `keys`, `sharing`, `max_usd`). Also accepts these settings beside `topic`. The expansion cap defaults to `$0.25`. Send `byok`, `zdr_self_attested` and the two acknowledgements beside the request when applicable. Team-mode host-key expansion requires a work-unit kernel. A new admission returns a topic ID in `expanding`. Optionally send an `idempotency_key` UUID beside `topic`. Reusing the key under the same owner returns the first admitted draft’s current record without reserving again. Use a fresh key for a new expansion. |
| `GET /v1/topics/{id}` | Returns the owner's draft, proposals, expansion receipt and state. Poll for `awaiting_review` or an expansion failure reason. |
| `POST /v1/topics/{id}/questions` | Send `{}` to accept proposed questions, or `{ "questions": […] }` to replace them. The optional integer `expected_revision` matches the `revision` returned by `GET /v1/topics/{id}`. A stale revision returns 409 and preserves the current questions. A successful freeze returns the frozen set in `frozen_set` and invalidates earlier confirmations for this topic. |
| `POST /v1/keys/check` | Pass `provider` and `key`. Returns `ok` and a sanitized `reason` for key acceptance. Provider ZDR is evaluated separately. |
| `POST /v1/plans` | Pass `{ "request": … }`. Returns `state`, `plan`, `estimate`, `plan_digest`, `confirm_token` and `key_providers`. For a BYOK plan, `key_providers` lists the provider IDs whose keys launch needs; otherwise it is empty. A topic-based request requires a frozen draft. The token is owner-bound, expires after an hour or a restart, and can admit one run. |
| `POST /v1/runs` | Pass `confirm_token` and, for BYOK, a `byok` object mapping provider IDs to keys. An optional `plan` is compared with the confirmed digest. Under no capture or ZDR, set `acknowledged_no_retention` and `acknowledged_non_reproducible` to JSON `true`. Returns a queued job after compatibility and admission checks. For response-loss recovery, include an `idempotency_key` UUID in the original request and resend it with the same token under the same owner. Once admitted, the retry returns the job’s current record without reserving again or requiring the original BYOK keys. |
| `POST /v1/runs/recover` | Send the original `confirm_token` and `idempotency_key` as the same owner after losing the launch response. Returns `{ "run": ... }` with the existing record, or `{ "run": null }` and retires the unused confirmation so a delayed launch cannot admit it. |
| `GET /v1/runs` | Returns `runs` visible to the requester. Each receipt omits its per-call `calls` rows, which the single-run and report routes keep. Use `limit` from 1 to 100 (default 100) and pass the returned `next_cursor` as `before` to fetch the next page. |
| `GET /v1/runs/{id}` | Returns the job state, progress, spend, receipt, `pool_cost` and `can_write`. A team-mode run that failed with `unit_refused` also carries `detail`, the host's refusal reason. Only the owner with write access receives `can_write: true`. For the owner of a held BYOK run with a saved plan, `key_providers` lists the providers whose credentials resume needs. If a saved setup is missing, `resume_unavailable` explains why resume is unavailable. The receipt and cancellation are still available to the owner. |
| `POST /v1/runs/{id}/cancel` | The owner sends `{}`. Queued jobs cancel immediately. Active jobs stop between calls. |
| `POST /v1/runs/{id}/resume` | The owner resumes a job held for keys, provider availability, collection, model replies or SDK pacing. BYOK runs require a fresh `byok` object. An expired hold is settled as failed with `deadline_exceeded`, and resume returns 409. |
| `PATCH /v1/runs/{id}/sharing` | The owner sends `sharing` as `private` or `team` for a standard run. |
| `GET /v1/runs/{id}/report?format=md\|html\|json\|bundle` | Returns the finished report in kit order. The default is `md`. HTML is standalone and print-ready. JSON uses `rod-report/v1`. `bundle` contains the same `md` and `html` strings plus the `json` report object. No-capture and ZDR bundles include `expires_in_ms`, the time remaining on the desk’s in-memory report at read time. Repeated reads are allowed while the report is available. |
| `POST /v1/runs/{id}/discard` | The owner sends `{}` to wipe a finished no-capture or ZDR report immediately. |
| `GET /v1/runs/{id}/evidence` | Returns the pinned run manifest and captured pages with digests for a finished standard publication-grade run. The manifest indexes those page digests. |

### Read the report and receipt

The [report schema](../../lib/python/sew/rod/rod-report-v1.schema.json) defines the JSON contract. `template.sections` gives the kit order. `briefs` holds the checked synthesis and citation markers, `questions` holds each setup's answer, and `sources` maps citation URLs to source details. The grade card reports which diligence checks reached a result, setup completion, publication rubric results and judge vendors, and the evidence status. A page check's negative verdict means the page did not support the claim. The verifier uses the same outcome for a contradiction and a page that does not address the claim. Conflicting pairs of verified findings are shown separately. Legal reports print the jurisdiction, as-of date and research notice in a repeating page header. Printed setup answers render headings, lists and emphasis from escaped text; other Markdown, such as tables, stays as text. Each source prints its snippet once, shortened to about 300 characters, while the JSON keeps the full text.

`cost_receipt` shows collection and model list prices, direct provider bills where reported, and host pool spend from the job's `pool_cost`. These amounts cover the finished run. A topic expansion has its own earlier receipt. Provider bills can combine tool charges and token charges. Host pool spend is shown separately. A pool unit supplied with spend and token counts alone appears as unpriced at list rates until its list pricing is available. Reasoning is priced at output rates and token breakdowns are shown where the provider reports them. Token counts keep reasoning out of `output` and show cache writes as part of `input`, so the job receipt and `cost_receipt` add up to the same totals.

A null `usd` total signals incomplete data. `known_usd` shows the subtotal with a usable price. `unpriced_calls` points to the affected call rows, including attempts with missing meters. Where a model has enough usage for an estimate only, the row shows the estimate and the reason. Preflight probes appear as collection fees. The estimate from planning remains available for comparison.

For standard runs the grade card includes a SHA-256 manifest digest. It prints the run as reproducible only when pages were captured; otherwise it notes that the desk retains the manifest. In the publication evidence response, hash each `page` object and the `manifest` object as sorted-key compact JSON encoded in UTF-8 with non-ASCII characters escaped, using no trailing newline. Under no capture or ZDR the report warns that the run cannot be reproduced or re-graded. The authenticated owner can download each format repeatedly for one hour after completion or until discard. The ZDR card and receipt record the basis by provider and route.

The publication grade lists the vendors and models that produced its verdicts. The JSON report includes the route of each verdict in `verdict_routes`. Each setup row identifies the provider that collected its evidence and whether all recorded verdicts for each judge role came from other vendors.

### Job progress and costs

Private runs skip cells with transient collection outages and can finish if another cell supplies usable evidence. Reports include a `collection_status` for skipped cells. HTTP 401, 403 and 429 responses on model and directly metered collection calls, including topic expansion, count as attempts with zero spend. Ambiguous responses retain their reserved charge.

Job states include `planned`, `queued`, `collecting`, `grading`, `writing`, `held`, `succeeded`, `failed` and `cancelled`. A held job carries `reason` and `retry_at`, which may be null. The desk reopens interrupted standard host-key jobs from their checkpoints after restart and holds interrupted standard BYOK jobs for fresh keys. For model requests, the Local runner retries HTTP 408, 429, 5xx and failures that return no HTTP response up to twice. Attempts count against the model-call and spend caps unless the transport confirms the request failed before dispatch. With the default call cap, each subscription agent cell has one retry allowance. If retries run out, a standard run holds for owner resume and a private run fails. Both record `model_temporarily_unavailable`. A transient collection outage with no usable material holds a standard run for owner resume. Completed cells are reused. When a provider accepts a polled task, the desk saves its handle with the standard run checkpoints and polls that task on resume. Uncertain spend retains its reserved charge. A standard run also holds when model replies remain unusable after retries or when a required host credential cannot be resolved. Empty and refused cells are skipped, and partial cells can contribute usable results. The original deadline includes queue and held time. Restart settles expired holds. Topic expansions use a separate worker pool. No-capture and ZDR runs retain a content-free receipt and become `failed` with reason `not_resumable` if interrupted. Private draft content expires after an hour. Generated reports for standard runs are saved under the host's private desk state directory.

`pool_cost` is empty on Local runs. In team mode the desk writes one entry per work unit from the unit's `Result.cost`: `unit`, `role`, `worker_class`, `usd` (the list-price equivalent) and `tokens` by kind (`input`, `output`, `reasoning`, `cache_read`, `cache_write`). Token kinds the unit does not report are omitted. The job store owns budget admission and settlement and exposes operation-scoped hooks. Proxy-authenticated requests use the same user cap check in evaluation, planning and admission. Single-user mode applies the request's own caps. Polled collection reserves once per accepted provider task. If an outage leaves spend unknown, the original charge remains reserved while the desk polls the task on resume. The resumed poll records recovered usage and pricing in the same receipt row for that task. If the original charge was uncertain, the run receipt retains that uncertainty and budget settlement still uses the reservation.

### Admin API

These routes require an enrolled admin. Use the same JSON and origin checks for every change.

| Method and route | Request and response |
| --- | --- |
| `GET /v1/admin/users` | Returns `users` with roles, caps, current-month spend by key mode and open reservations. |
| `POST /v1/admin/users` | Pass `login`, `role` and optional `monthly_usd` and `per_run_usd`. Returns the new user. |
| `PATCH /v1/admin/users/{login}` | URL-encode the proxy login. Pass any of `role`, `monthly_usd` and `per_run_usd`. Returns the updated user. |
| `GET /v1/admin/providers` | Returns a mapping of provider IDs to availability booleans. |
| `PATCH /v1/admin/providers` | Pass a mapping of provider IDs to booleans to change. Returns the effective availability. |
| `GET /v1/admin/zdr-attestations` | Returns `attestations` and the read-only `byok_self_attestation` setting. |
| `POST /v1/admin/zdr-attestations` | Pass `provider`, `account` and `note` for a configured host API credential. Optional `credential` defaults to the provider ID, with `parallel-web` for Parallel. Returns the current statements and self-attestation setting. |
| `DELETE /v1/admin/zdr-attestations` | Pass `provider` and `account` as JSON to revoke the statement. Returns the updated statements and self-attestation setting. |
| `GET /v1/admin/models` | Returns model defaults as a mapping from role to worker class to model ID. |
| `PATCH /v1/admin/models` | Pass changes in the same nested format. Each pair must be in `rod.worker_classes`, with a non-empty model ID. Team mode reads the default when it builds each unit, so a change applies from the next unit. Local runs keep the setup and existing model defaults. |
| `GET /v1/admin/audit` | Returns the 50 most recent `audit` entries, newest first, with the user, action, plan digest, cost, timestamp and `target`. Launch cost starts at zero and cancel records the settled cost. Admin changes have no run digest or cost. Their `target` names the changed login, the sorted provider IDs or model roles, or `provider/account` for an attestation. First-use enrollment records `enroll` with the new login. |

## Public deployment

`hq-sew rod serve --profile public` selects the public profile. In an installed environment, use `sew rod serve --profile public`. The flag takes `team` or `public` and overrides `rod.profile` for that invocation. Set `rod.profile: public` in the desk config as well so offline commands such as `sew rod users add` select the same standalone state. Use `SEW_CONFIG` for the config and `SEW_STATE_ROOT` for a dedicated, private state root. Keep the public desk's state separate from any existing team desk. [Config reference](#deployment-settings-and-python-interfaces)

JSON uploads are capped at 1 MiB. Public response bodies, including reports and evidence packs, are capped at 32 MiB. A body over either cap gets a `413` with a short error. If a report bundle is too large, individual report formats use the same cap and may fit separately. Each proxy-authenticated identity gets 180 API requests per fixed minute window. The desk returns `429` with `Retry-After` when an identity exhausts its quota or the process is tracking 10,000 identities in the window. These counters are in memory and reset on restart. `/healthz` and the static UI shell bypass desk authentication and rate counting. Research APIs require proxy credentials.

### Container recipe

The [Compose recipe](../../deploy/rod/compose.yaml) uses the proxy's network namespace. Copy the [sample desk config](../../deploy/rod/desk.example.yaml) to private storage, replace the example origin with your proxy's HTTPS origin, and set `ROD_DESK_CONFIG` to the config file. Set `ROD_PROXY_IMAGE` to the chosen identity-aware proxy image and supply a private Compose override for its TLS, sign-in and ingress configuration.

- Point the proxy upstream at `http://127.0.0.1:8765` inside that shared namespace. Only the proxy's TLS listener belongs in any ingress or port mapping. Keep the desk's `network_mode: service:proxy` and recreate the desk if the proxy container is replaced.
- Use the `desk-state` volume for persistent data. The image runs as UID and GID `10001`. Keep the volume writable by that identity and outside the proxy container. With a Unix-socket deployment, share only the private socket directory with the trusted proxy and verify it can connect with the required ownership and modes.
- Inject the shared secret into both services at runtime. Supply the proxy's upstream header rules through its private configuration. Keep rendered configuration, environment dumps and request capture out of operational logs.
- Create the first admin from the desk environment with `sew rod users add --login "$ROD_ADMIN_LOGIN" --role admin`. In Compose, run that command via `docker compose exec desk`. Use the exact identity the proxy sends. Admins can then manage roles, budgets and provider availability from the UI.
- Before enabling ingress, verify `/healthz` through the proxy, verify a write with the secret missing returns `401`, and verify a write with valid proxy auth and a foreign `Origin` returns `403`. Check key entry, a capped quick run and an ineligible ZDR selection using approved accounts. Audit the proxy and state storage for unintended retention before admitting users.

### Threat model

| Threat | Control and operator responsibility |
| --- | --- |
| Identity spoofing or bypassing sign-in | Bind only to loopback in the proxy namespace or a private Unix socket. Strip all client-supplied copies of both trust headers at the proxy and inject the identity and shared secret after authenticating the user. Treat any process that can read the shared secret as trusted. |
| Cross-origin requests | All writes require JSON and an allowlisted `Origin`, or `Sec-Fetch-Site: same-origin` when `Origin` is absent. Cross-site writes are refused. Preserve these headers through the proxy. No-capture and ZDR reads also refuse cross-site and same-site fetch metadata. |
| Untrusted source or model output | The UI renders text and uses a same-origin CSP without inline script. Report HTML escapes content, accepts HTTP(S) links and has a script-free CSP. Content is served with no-store and framing protections. Source capture resolves public addresses and checks redirect targets. Keep private network and metadata services out of the desk's egress. |
| Key or research content leaks | Disable proxy body logging, tracing, caching and disk spooling for requests and responses. Keep provider keys out of the desk environment and config. Restrict access to the state volume, its backups and any exported reports. Limit process dumps and swap according to your retention commitments. |
| Excessive traffic or spend | Desk limits apply per identity and budgets apply per run and month. Set connection, request size, timeout and aggregate traffic limits at the proxy, including for unauthenticated requests. Apply enrollment rules at the proxy when identity creation needs a bound across windows. |
| Retention or sharing mistakes | Standard reports can be shared with enrolled users. No capture and ZDR are owner-only, expire in memory and require two acknowledgements. Use provider controls and account evidence for ZDR and review any external downloads separately. |

## Deployment settings and Python interfaces

The commands read the bench's own `SEW_CONFIG` file. Use the following keys in the `rod` section. The desk rejects unknown keys, including nested keys.

| Key | Behavior |
| --- | --- |
| `rod.profile` | `team` by default. `public` forces standalone mode, requires BYOK, and disables the agent route. |
| `rod.listen.socket` | Unix socket path for proxy authentication. Its parent must be desk-owned with mode `0700`. The socket is created with mode `0600`. |
| `rod.listen.loopback_port` | IPv4 loopback port. Defaults to `8765`. Configure either this key or `socket`. |
| `rod.allowed_origins` | Exact HTTP origins, required for proxy authentication. Single-user TCP defaults to its configured loopback origin. TCP requests must also carry the bound loopback authority or an authority from this list in `Host`. |
| `rod.auth.mode` | `single-user` on TCP loopback, `proxy-header` on a private Unix socket, or `proxy-header+secret` for an authenticated proxy over either listener type. The public profile requires and defaults to `proxy-header+secret`. |
| `rod.auth.unknown_identity` | Defaults to `refuse` in `team` and `researcher` in `public`. With `refuse`, an admin must enroll the login. With `researcher`, a new login receives the configured researcher caps and is enrolled on its first plan or expansion submission. Public deployments require BYOK for every login. |
| `rod.auth.identity_header` | Trusted identity header, defaults to `Tailscale-User-Login`. The proxy replaces client-supplied copies. |
| `rod.auth.secret_header` | Trusted secret header, defaults to `X-Rod-Proxy-Secret`. The proxy replaces client-supplied copies. |
| `rod.auth.secret_env` | Environment variable name, defaults to `ROD_PROXY_SECRET`. In `proxy-header+secret` mode the value must be at least 32 UTF-8 bytes. |
| `rod.kernel` | `local` by default and required by the public profile. `host` runs standard host-key runs in team mode on the host's work-unit kernel. See [Team mode](#team-mode). `command` needs an embedding caller that passes the kernel client to `Desk(kernel=...)`. Without one, team-mode launches are refused with `kernel_unavailable`. No capture, ZDR and BYOK runs use direct Local API routes. |
| `rod.worker_classes` | Maps `query_writer`, `writer`, `extraction`, `verification`, `brief`, `judge` and `agent` to lists of `{ class, vendor }` entries for team mode. The admin sets them. `vendor` must be a provider ID from the setup catalog, and the desk refuses to start with an unknown vendor or key. Every worker class must use the same vendor across roles. |
| `rod.budgets.monthly_usd` | Default monthly enrollment cap in USD. Defaults to `50`. |
| `rod.budgets.per_run_usd` | Default per-run or expansion enrollment cap in USD. Defaults to `5`. |
| `rod.retention_modes` | List of exposed retention modes, with all three enabled by default. |
| `rod.byok_self_attestation` | Defaults to `true`. The catalog, compatibility and admin attestation responses expose the setting as read-only. |

Use `sew.rod.request.load_request` to load the schema-validated request and `sew.rod.options.evaluate` to get availability and reasons. `sew.rod.planner.plan` uses that same decision. Pass a draft resolver to `plan` and the frozen question count to `evaluate` when evaluating a frozen draft without compiling it. Both accept the same optional `BudgetContext` from `sew.rod.budget`.

The `Deployment` input supplies kits, provider availability, model choices, ZDR route rules and account attestations. A missing ZDR rule is refused. The standalone configuration loads the shipped registry. `sew.rod.drafts.expand` takes an injected model adapter and operation-scoped `BudgetHooks`. The adapter receives the retention controls and output bound. The hooks admit the cap and meter the call with a matching ID on success or failure. The caller owns settlement, and the default `NO_BUDGET` holds and charges nothing.

Desk callers pass BYOK secrets as a separate `byok` mapping to `expand()` or `run_private()`. `run_private()` keeps the plan and checkpoints in process and runs collection, direct model calls and page capture through `LocalRun`. Private setups require a finite collection reservation, so setups without a priced bound are unavailable. ZDR OpenAI research runs synchronously with the research timeout capped by the remaining run deadline. Page capture runs in a disposable worker under the same deadline and checks redirects in the desk process before following them. Pipelines return a report bundle to the owner-scoped artifact store. The same in-memory store can hold pending plans, confirm tokens and drafts for the desk service. `check_key(provider, key)` uses a model listing, an account usage endpoint or a minimal search and returns a sanitized credential verdict. A key check establishes credential acceptance. Provider ZDR is evaluated separately when launching a run.

## Team mode

Team mode runs on a host. Select the bench's host mode with `SEW_MODE` (see the [bench README](../../README.md)) and set `rod.kernel: host`. The desk finds the host with `sew.host.resolve_host()`. Model work then runs as work units on the host's kernel. HTTP collection arms (endpoint and search APIs) stay in the desk process. Their vendor keys come from the host's credential service.

Only standard runs with host keys use team mode. No capture and ZDR runs keep their content in the desk process, so they use the Local kernel with direct API keys, even in a team deployment. BYOK runs do the same, because their keys never leave the desk. These runs use the setup and the existing Local model defaults. Admin model defaults do not apply to them. `evaluate` reports the kernel a request will use in `kernel`.

Each model call becomes one work unit on one worker class from `rod.worker_classes`:

| Role | Pipeline work | Worker class |
| --- | --- | --- |
| `query_writer` | Search queries and topic expansion | First entry |
| `writer` | Search-writer reports | First entry |
| `extraction` | Claim extraction | First entry |
| `verification` | Clustering, page verification, agreement and source grading, and citation support | First entry |
| `brief` | Briefs | First entry |
| `judge` | Publication-grade rubric | The primary judge uses the first entry. The agreement judge uses the first entry with a different vendor. |
| `agent` | Native agent setups (Claude, Codex and Grok) | The entry whose vendor matches the setup |

A unit's model is the admin default for its role and worker class (`PATCH /v1/admin/models`), read when the unit is built. With no admin default, the unit uses the worker class's default model. For an agent unit that is the setup's pinned model. For any other role it is the desk's own model from the worker class's vendor. If a vendor has no such model, set an admin default. Units never let the host change the model. A definitive submission refusal fails the run with reason `unit_refused`, and the job's `detail` field gives the host's reason. The desk charges nothing for that submission. If a prior admission reply was lost, the desk checks the original unit ID and collects any result it can recover. A definitive missing unit after an uncertain submission settles as unknown spend. Terminal host failures while reading an admitted unit fail the run with `kernel_unavailable` and settle unknown spend. The desk retries transient state and result read errors during the initial wait or reattachment, including when it checks for a saved unit after an uncertain resubmission. If retries run out on those reads, the run holds for owner resume with the original unit ID and reservation intact. If the first submission itself is uncertain and the recovery read exhausts its retries before admission is confirmed, the run fails with `kernel_unavailable` and settles unknown spend.

`evaluate` greys out options that team mode cannot run, and gives the reason:

- if no distinct judge classes come from two different vendors, publication grade shows "Publication grade in team mode needs judge worker classes from two vendors.";
- if no `agent` entry matches an agent setup's vendor, the setup shows "Team mode needs an agent worker class for <vendor>.";
- if a role has no entry, its steps show "Team mode needs a <role> worker class.".

Run launch and team-mode topic admission require a kernel before queueing. If the kernel cannot be acquired when a queued expansion starts, the draft records `kernel_unavailable`. A settings read failure during expansion setup records `expansion_failed` and releases the unused reservation.

A held unit puts the job in `held`, with the unit's reason (`provider_quota_exhausted`, `sign_in_required`, `window_pacing`, `worker_unavailable` or `unit_held`) and its `retry_at`. When the host resumes the unit, the job returns to its working stage. If the desk deadline expires first, the desk requests cancellation of active units and keeps uncertain spend for settlement. On replay, the desk uses the kernel selected at admission and reuses the original unit specification and its existing reservation or receipt without charging a second call slot. If that kernel or local scratch space is unavailable during replay, the run holds with its pending reservation intact. Scratch failures while collecting or reading an admitted unit’s result or cleaning up its local files also hold during the initial wait. If a succeeded unit’s materialized output is missing when the desk reads it, the run fails with `model_call_failed`. The desk can collect existing work for a disabled provider. A missing unit can be submitted again only when its saved vendor is enabled. The desk reattaches using the saved unit specification even if its worker class was removed from the current configuration. Fresh model attempts use the current route and price estimate within any pinned judge vendor assignment. The desk saves both judge vendor assignments before rubric calls. When a primary verdict has already been saved, fresh agreement uses the other assigned vendor. The grade card labels comparisons with overlapping vendors or an unavailable counterpart as same-vendor and excludes them from cross-vendor agreement. Any paid verdict remains available. The desk settles known usage from a terminal result collected after the deadline before failing the run. Restart and resume also request cancellation for expired holds. The desk saves cancellation intent before contacting the kernel and records acknowledgements separately. On restart it retries unconfirmed cancellations on a dedicated worker. Shutdown skips queued cancellations and stops between units, leaving unacknowledged intent saved for the next restart. It advances past previously metered terminal `provider_unavailable` and `deadline_exceeded` results and successful native units whose cell reports a transient outage, without using a fresh retry for each cached failure. Owner resume uses fresh units for those failed calls within the remaining call and spend caps and the original deadline. The desk records each unit's list-price equivalent and token counts in `pool_cost` and the run receipt. The host list-price equivalent covers the whole unit. When the host omits it, the desk adds known native search fees to the locally priced model usage for settlement. Planning and dispatch price native agent cells using the selected worker class model. Routed pipeline and topic-expansion model units pass the desk's requested output limit to the provider, bounded by the unit token budget and any explicit host cap. Capped model units require a host model API route that can enforce the ceiling. Harness-only routes refuse these calls before model execution. An attempted native cell with missing usage keeps its reservation. Capped replies that reach the output limit retain provider-reported usage. A deadline-failed single model call also retains its price when the unit returns committed usage for that call. Topic expansion bounds kernel admission and holds by its deadline, records its unit before submission, and retries unconfirmed cancellations on restart using its admitting kernel. Older topics fall back to the configured kernel. If terminal collection returns after the deadline, the desk records known usage and settles the expansion without publishing the proposal.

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
