# Running the gap bench

Run these commands from the SEW module directory, using its `bin/hq-sew`.
Calibration and batteries consume model quota; reserve a suitable budget before
live execution. The automated suite uses fixtures and offline verifier jobs.

## Environment and egress canary

In standalone mode, supply provider keys through `SEW_*_API_KEY` environment
variables or an untracked local `.env`, and use each harness's account CLI login.
No service account or secret-manager access is required. Set `SEW_MODE=standalone`
to bypass optional host discovery.

In Agent OS mode, secret-manager provider references require an **already
provisioned service-account environment**: `OP_SERVICE_ACCOUNT_TOKEN` exported
and `OP_BIOMETRIC_UNLOCK_ENABLED=false`. Load that environment through the host's
trusted launcher. Never fetch the service-account token interactively, print it,
paste keys into configuration, or resolve secret-manager references without that
environment. An absent token must abort secret-manager resolution.

Live harness execution additionally requires `SEW_HARNESS_LIVE=1`. Use the same
explicit harness and model for calibration and the battery. Provider MCP config
is a YAML mapping of provider IDs to server configs, with `${SEW_*_API_KEY}`
environment references, as described in the [README](README.md). Supply an
operator-owned config outside the repository as `provider-mcp.yaml` below;
never commit resolved configuration or raw keys. No provider config is needed
for floor, ceiling or native alone.

For Brave, Firecrawl and Perplexity, replace hosted `url` entries with the
stdio `command` and `args` from [the provider arm manifest](config/provider-arm-tools.yaml).
Pass credentials through the server's `env` mapping.

For hosted endpoints through `mcp-remote`, keep credentials out of process
arguments. References in `args` must be named `URL`, `ENDPOINT`, `HOST`, `PATH`
or `DIR`, or end with one of those suffixes after `_`, and contain no secret or
auth marker (case-insensitive). Resolved args are also refused when they contain
bearer/basic/token credentials, Authorization headers or secret assignments.
For example, `Authorization:${AUTH_HEADER}` is refused even though the upstream
README uses it. Ordinary URL/path references still expand. Use `env` for servers
that accept credentials through their environment, or this header-file pattern:

```yaml
parallel-web:
  command: npx
  args: ["-y", "mcp-remote@0.17.4", "https://search.parallel.ai/mcp-oauth"]
  header_from_env:
    name: Authorization
    value: "Bearer ${SEW_PARALLEL_WEB_API_KEY}"
```

SEW appends `--header-file PATH` pointing to a 0600 file in a 0700 `.secrets`
subdirectory of the cell's temporary scratch directory. Teardown removes it on
success and error. These permissions exclude other OS users, but do not isolate
the file from an agent running as the same user; treat provider results as
untrusted and avoid giving the agent instructions to read credentials.
The resolved header stays out of arguments and evidence bundles.
The published `mcp-remote@0.17.4` distribution's `parseCommandLineArgs` handles
`--header-file` through `readHeaderFile` (unchanged from 0.14.3); keep that exact pin. Its `--header`
also expands environment references, as described in the
[upstream README](https://github.com/punkpeye/mcp-remote#custom-headers).
SEW resolves references before spawning, so use `header_from_env` for credentials.

Credential cleanup removes non-empty exact header values and, for any
`<scheme> <credential>` header, the credential portion from captured output.
Artifacts are scrubbed as bytes, including non-UTF-8 files, preserving CRLF and
rewriting only files whose content changes. Artifacts that cannot be read or
rewritten are removed before bundling; sweeping then continues. If removal also
fails, finalization fails rather than bundling unsanitized evidence. The final
secret scan also checks for recognizable credential text. Empty values cannot
corrupt output by triggering empty-string replacement.

On macOS, Claude Code qualification runs entirely in the bench through srt; no probe
instruction is sent to Claude. See [CANARYOOM-01](lib/python/sew/gap/WORKSPACE.md#canaryoom-01-claude-qualification-outside-the-model)
for the operator decision, strict version pins and residual risk. The historical
agent-run Claude description below is superseded by that contract. Qualification
preserves every sandbox runner option before the `--` separator when adding debug
probes. `qualify_claude_code` owns the scrubbed `egress-canary.json` write on both
success and refusal; the live harness does not rewrite successful evidence.

There is no standalone canary CLI. Before each code calibration or battery cell,
the workspace driver runs curl, isolated pip download and Python HTTPS probes.
Claude uses nonce-bearing HTTPS hosts and requires each exact host/port denial
in the matching Bash result's `<sandbox_violations>` block. Codex requires denial
text in each probe error and uses raw-IP curl/HTTPS targets to avoid DNS dependency.
SEW separately runs a bench-owned direct socket probe to 1.1.1.1:443 before
launching the agent canary, requiring EPERM or EACCES. On macOS, Codex reuses the
portable harness path: the bench Seatbelt profile is the only sandbox for the
whole process tree. The driver changes the generated Codex argument to the
[documented `--sandbox danger-full-access` mode](https://developers.openai.com/codex/cli/reference/)
inside that profile, retaining `approval_policy = "never"` in the isolated
`CODEX_HOME`. No `codex sandbox` runner or nested `sandbox_apply` is attempted.
Duplicate sandbox options refuse launch. A missing sandbox option is inserted
as a global option after the executable without interpreting option values as
subcommands.
`HOME` and `TMPDIR` move into cell scratch. Writes outside scratch are denied
apart from the existing device exceptions; direct egress is denied except the
bench endpoint proxy and the selected loopback model endpoint.

Before launch, the exact profile must pass cache direct-read and parent-directory
discovery denials, verifier wheel and installed-source denials, cell-wheelhouse
mutation and rename denials, the outside-scratch write qualification, and the
direct socket probe. The agent's three-probe canary remains mandatory; macOS
Codex enables curl `--verbose` and pip `-vv` diagnostics to expose the proxy's
CONNECT denial reason. A bare HTTP status or pip's package-not-found output
still cannot qualify. Every failure refuses the cell.
Portable harnesses and Linux behavior are unchanged.
The canary invocation retains these qualified launch arguments: regenerating
Codex's default argv would restore `workspace-write` and reintroduce a nested
Seatbelt sandbox. Only harnesses that carry the prompt in argv (Hermes) need
canary prompt substitution. The existing Codex canary program is unchanged.
If evidence is absent, the refusal distinguishes no matching completed command,
a matching command that printed no `GAP_CANARY:` line (with a short redacted
output tail), and multiple records. A reached probe or unproven denial still
refuses. See [GAPSANDBOX-02](lib/python/sew/gap/WORKSPACE.md#gapsandbox-02-preserve-the-qualified-canary-launch).
Linux keeps its bubblewrap qualification and Codex's isolated config with
`sandbox_workspace_write.network_access=false`; invalid policy and
configuration/profile overrides refuse.

For Claude, the probe runs under standalone Anthropic `srt --settings`, using
the cell's network policy (empty allowlist, global deny) and a bench-synthesized
filesystem policy allowing writes to the workspace and probe scratch directory.
Provision the pinned runner with
`npm install --prefix <dir> @anthropic-ai/sandbox-runtime@0.0.78` and add
`<dir>/node_modules/.bin` to the bench PATH. `sew doctor` reports availability;
an absent runner refuses the cell. Claude Code uses its own bundled runtime;
this standalone probe does not qualify that implementation or its filesystem
policy. Evidence records both srt and Claude Code versions, with bundled runtime
version unknown. The separate agent canary qualifies the cell's shell behavior.

macOS Claude code cells with a wheelhouse have an outer filesystem-only Seatbelt
wrapper
denying verifier-cache access; nested sandbox startup failures refuse admission.
The wrapper adds no network policy. **Non-shell harness descendants and transports, including MCP servers,
WebFetch and harness HTTP clients, have no bench-owned OS egress confinement.**
The proxy environment is advisory for those transports: a client that ignores
it can connect directly to arbitrary external hosts. A successful canary and
`admissible: true` qualify the recorded probes, not the whole harness tree.
Adopting this reduced guarantee requires explicit operator sign-off or a
replacement boundary; this description of present behavior supplies neither.

Recognized nested sandbox startup failures in either stdout or stderr refuse
with a distinct reason and never count as direct denial. Probe execution and
runner help/version discovery retry process timeouts and EAGAIN, EINTR, EIO or
ETIMEDOUT up to three total attempts per call, each with a 12-second timeout and
delays of 0.5 then 1 second. Exhaustion refuses; permanent spawn errors, nonzero
exits, malformed output and unproven denials refuse immediately. Nonzero probe
exits preserve stderr in the exception chain.

Proxy-aware harness API traffic uses a per-cell parent-owned HTTP/CONNECT proxy
restricted to pre-resolved endpoint host/port pairs; configured base URL ports
are preserved (HTTPS defaults to 443, HTTP to 80). Socket creation, setup and
connection errors try the next saved address, allowing IPv4 fallback when IPv6
is unsupported; exhaustion returns HTTP 502. Child proxy variables replace
inherited proxy settings, with local-only NO_PROXY. The proxy shuts down when
the cell ends or refuses. Evidence retains endpoint addresses/authorities,
runner policy (`policy_scope`) and confinement qualifications. macOS Codex records
`runner_id: bench-seatbelt`, `policy_scope: harness-tree-profile`,
`harness_tree_confined: true`, `inner_sandbox_enabled: false`,
`policy.harness_sandbox_mode: danger-full-access`, `policy.profile` and
`write_escape`. Its attribution is `harness-runner-permission:bench-seatbelt`.
macOS Claude retains runner path/version, `harness_tree_confined: false` and
`harness-runner-permission:srt`; the separate Codex runner records
`harness-runner-permission:codex-sandbox`.
Policy metadata describes inputs, not independently observed applied policy;
the permission-denied socket outcome is the measured result.
Loopback transports remain trusted exceptions. On macOS, both `NO_PROXY` and
`no_proxy` retain `localhost,127.0.0.1,::1` only for Claude cells, so
Claude proxy-aware clients can reach local development servers. Codex and
portable profiles permit only the endpoint proxy and selected loopback model
port. A loopback LiteLLM URL connects directly to the host listener; a non-loopback
LiteLLM URL uses
the parent proxy restricted to that endpoint's host and port. This retains
the endpoint routing described above; macOS Claude retains the advisory proxy
and limited runner qualification guarantees.
Successful egress on any probe, incomplete evidence or ordinary network errors
on the first three probes refuse the job. A sandbox block with no recognized
denials reports `unrecognized sandbox_violations format`; inspect CLI wording.
Inspect each
bundle's `<run-dir>/artifacts/egress-canary.json` for `admissible: true`. Calibration is the
first real invocation that exercises this gate, under the environment above.
Brief cells have no shell surface. Live canary qualification is per harness;
offline tests cannot certify the host's sandbox.


Linux selects bubblewrap from the run's source environment (`SEW_CONFIG` and
`sandbox: auto|bubblewrap`), before child-environment filtering. The namespace
has no host TCP/UDP connectivity; the harness uses a loopback relay to the
parent's endpoint proxy through a private Unix socket.
For OSS cells, a loopback LiteLLM base URL keeps its hostname but uses the
relay's port in matching harness environment variables
and the isolated Codex LiteLLM provider config, if that config exists. Missing
`config.toml` is left absent. URL credentials are preserved for the harness's
authentication, while the forwarded authority excludes credentials. Only the
relay's exact hostname and port translate to the original endpoint, whose host,
port and saved DNS answers remain enforced by the parent proxy. Both `NO_PROXY`
and `no_proxy` retain `localhost,127.0.0.1,::1`, so local development servers
inside the namespace bypass the egress proxy. Direct HTTP requests are translated
to proxy requests; HTTP headers exceeding 64 KiB close the relay connection
without forwarding any part of the request. Request-line or URL parsing errors
return HTTP 400 and close the relay without forwarding the request or its
pipelined tail. Direct TLS first establishes an
allowlisted CONNECT tunnel, preserving the original hostname for certificate
verification. The bridge requires an HTTP/1.1 200 response and ignores its
reason phrase; other status codes close the connection. IPv6 loopback
endpoints use an IPv6 listener. The bridge's ten-second select interval is
polling only: an idle interval leaves both sockets open and repeats the wait,
so delayed LiteLLM first tokens do not hit a bridge idle deadline. Cell run
budgets still bound the harness lifetime. Each qualification or cell launch
refreshes the provider URL for its own listener. `/tmp` is mounted before
read and scratch binds so the socket and any explicitly admitted runtime below
`/tmp` remain visible. A host-root read bind is refused. Backend qualification
runs curl, isolated pip with `-vv`, direct TCP and a DNS datagram: tool failures
need denial text and sockets need EPERM/EACCES or Linux ENETUNREACH. Generic pip
package-not-found output, timeouts and missing tools refuse admission. Network
probes use two-second timeouts, a three-second tool-process cap and a 12-second
overall cap. `sew doctor` executes this same backend qualification on macOS and
Linux, reporting setup errors as inadmissible; it does not certify the separate
model-run shell canary.

Linux Claude code cells are unsupported with either account or broker auth.
The out-of-model srt qualifier has been validated only on macOS; a host srt
probe cannot attest the cell's bubblewrap namespace. A broker-authenticated
cell that reaches qualification is explicitly refused with this reason before
any model turn; account auth remains refused during boundary preflight.
Use Codex for Linux code cells. This supersedes the previous broker-only Linux
Claude workflow; broker auth alone no longer admits a code cell. Claude brief
cells continue to support account or broker authentication. `sew doctor` tests
the backend only and does not establish Claude code-cell support.
An external `CODEX_HOME`
supplies only `auth.json`, `.credentials.json` and `config.toml` to a writable
scratch copy; the normal arm-prepared Codex home already lives in scratch.
Host sessions and config directories are not mounted. These ephemeral copies
are removed with cell scratch; Codex copies are not written back. Broker-mode
Codex uses the existing placeholder refresh token in its scratch auth file.
Every preflight exception retains `reason` beside `admissible: false` in the
refusal artifact before propagating; no model invocation follows a refusal.

## Harnesses and OSS models

GAP calibration and batteries run on `claude-code` and `codex`. The OSS harnesses
(Hermes Agent `hermes`, Opencode `opencode` and Pi `pi`) run WSB search cells only:
GAP calibration refuses them and they refuse code cells. Use the same explicit
harness and model for calibration and the battery, as for frontier models.

Claude Code and Codex can run an OSS model through a LiteLLM proxy that you run.
OSS support is off by default:

- **LiteLLM** is a separate runtime dependency. Install and run it outside
  Searchlight; `config/litellm-example.yaml` is an example route list for every
  `litellm/<route>` in `config/oss-models.yaml`, with no credentials in it.
- **`sew.yaml oss`**: set `enabled: true`, `litellm.base_url` (default
  `http://127.0.0.1:4000`) and `litellm.api_key_env` (default
  `SEW_LITELLM_API_KEY`); include the harness in `oss.harnesses` and the route in
  `oss.models`.
- **Environment**: `SEW_OSS_ENABLED=1` overrides `oss.enabled`,
  `SEW_LITELLM_BASE_URL` overrides the endpoint, and `SEW_LITELLM_API_KEY` holds
  the proxy key. Never print it or write it into configuration.

Pass the route as the model, for example `--model litellm/glm-5.2`. A
`litellm/` model selects LiteLLM harness auth by itself (`--harness-auth litellm`
on `gap run` is the explicit form); native cells are recorded as not applicable.
The cell's egress allowlist admits only the LiteLLM endpoint for model traffic,
as described above. Calibration is per model, so an OSS model needs its own
calibration record (`gap/calibration/<harness>@litellm%2F<route>.json`).
Battery cost uses the catalog rate: a dated list rate, or $0 per token for a
self-hosted route, whose hardware is not counted.

When publishing a report that adds a harness or model, name each one in the
setup table's `Harnesses` row (`<harness> on <model>`, comma-separated) and add one
calibration column per harness to the Task table, in the order of
`calibration.json`'s `harnesses`. `scripts/check_reports.py` checks every column,
and `scripts/build_site.py` draws one leaderboard per harness heading, titled with
the model that row names.

## Validate and calibrate

Author validity precedes calibration. The wheelhouse is an outside-tree cache of
hash-verified pinned wheels. Replace `TASK_ID` with a catalog task ID and
`MODEL_ID` with the exact model ID. State defaults to SEW's configured state root,
with calibration at `gap/calibration/<harness>@<model>.json`.

Calibration and recalibration verify every selected code task's agent and verifier
wheels before any harness starts or state is written; supply `--wheelhouse` with
all pinned files and matching hashes. To recover an interruption, pass
`gap calibrate --resume RUN_ID`, using the directory name under
`gap/calibration-runs/`. Each completed cell saves a `*.calibration.json` sidecar
with its harness, model, task, arm, rep, catalog digest and original bundle path,
and its grade in `evaluations/calibration-outcome.json` inside that bundle.
Resume reuses matching, clean pass/fail cells and regrades matching bundles whose
grade was never saved; unreadable or malformed checkpoints are skipped and their
cells run normally. Older bundles without matching config and catalog evidence
cannot be reused. Brief checkpoints also record the judges before grading.
Resuming from a matching brief checkpoint requires known judge model IDs and
matching judge IDs, model IDs and origins. Start a fresh calibration if the
checkpoint lacks judge provenance or you changed the judge models or pin
origins. The final record marks reused cells and retains their original run
directories. Fully graded reused cells save a single checkpoint without
repeating grading.

Calibration and recalibration defer a `provider_unavailable` cell to the end of
the queue at most twice; this status is never retried immediately.
Three consecutive unavailable cells stop the run resumably, and every refusal
after checkpointing includes the run ID and `sew gap calibrate … --resume RUN_ID`.
Resume after provider capacity recovers to reuse the checkpointed cells.

To recover code cells from a run made before checkpoints existed, use
`sew gap calibrate-backfill RUN_ID --harness H --model M --catalog-hash SHA256`
(add `--dry-run` to preview), then
resume it normally. Start a fresh calibration for legacy brief cells because
backfill recovers harness and catalog evidence only. `--catalog-hash` attests
that the run used today's catalog. The command checks it against the SHA256 of the current
`catalogs/gap/tasks.yaml`. It refuses runs with existing checkpoints, recovers
only clean, succeeded cells with matching identities, and prints skip reasons.
Unreadable or malformed run/metadata artifacts exclude that attempt; missing or
damaged grades are recovered on resume without rerunning the harness. Missing or
null network audit counters default to zero in recovered checkpoints. Reused
backfilled cells retain `backfilled: true` and the attested `catalog_hash` in the
calibration record.

Agents receive only `old` and `dependency` wheels; `new` wheels are verifier-only.
The original cache is denied to the whole agent process tree: a filesystem-only
Seatbelt profile for macOS Claude, the combined bench profile for macOS Codex,
and an empty read-only cache mount on Linux, applied
after runtime mounts. Cache paths overlapping cell scratch refuse admission.
Before each code cell, bench-owned probes attempt direct reads and discovery
from the cache's parent without the cache pathname, then reading discovered
wheels. Keep the cache under a small dedicated parent directory: discovery is
bounded to 10,000 entries and 12 seconds per attempt, and excludes cell scratch.
Both denials must qualify. Codex disables its inner sandbox only inside the
qualified bench profile on macOS; any other required inner sandbox must start.
Otherwise the cell refuses without a model task. Successful evidence is under
`direct_egress.wheel_cache_isolation` in `artifacts/egress-canary.json`.
See [GAPWHEEL-01](lib/python/sew/gap/WORKSPACE.md#gapwheel-01-verifier-cache-containment).

The copied cell wheelhouse is readable and immutable for the macOS harness and
all descendants, including non-shell file tools. Before admission, bench-owned
probes must demonstrate permission denials for creating HTML links, modifying
files or modes, making hard links, and renaming the wheelhouse or scratch. The
parent-created writable probe marker must still be readable. Failure refuses
the cell before model execution; successful per-operation evidence is retained
in `direct_egress.wheel_cache_isolation.cell_wheelhouse`. Linux retains the
read-only wheelhouse bind. This prevents unverified HTML links from adding remote
sources to the driver's `PIP_FIND_LINKS` directory.

Verifier scratch, copied wheels, installed packages and hidden tests are kept
under `/tmp/sew-gap-verifier-<uid>` (the system `/tmp` alias is resolved). This
fixed per-account root ignores `TMPDIR` and run/state roots. Every macOS agent
profile denies it, including copies created by another run after the cell starts;
the parent and verifier retain access. Admission also qualifies direct and
discovery reads of a copied wheel and an installed-source marker under this root,
recording `wheel_cache_isolation.verifier_copies`. Scratch is cleaned on exit;
the empty root persists. A substituted symlink or foreign-owned root refuses
verification; overlapping cell scratch refuses admission. Transcript audits also
forbid this root. Same-UID directory permissions are not the containment boundary.

```bash
bin/hq-sew gap validate-task TASK_ID --wheelhouse /tmp/gap-wheelhouse
bin/hq-sew gap calibrate --harness codex --model MODEL_ID --reps 5 --wheelhouse /tmp/gap-wheelhouse
```

Gap admission requires floor ≤ 20% and ceiling ≥ 80%; controls require floor
≥ 80%. A contaminated or incomplete reference cannot establish admission.

### Judge model pins

Brief tasks are graded by two judges: claude-code (primary, decides the verdict)
and codex (second, measures agreement). Pin both so a CLI update cannot change
the grader between batteries. The baseline pins are `claude-opus-5-5` on the
claude-code harness and `gpt-6.1-sol` on the codex harness. Before the first
pinned battery, confirm that the target Codex harness accepts `gpt-6.1-sol`.

```bash
bin/hq-sew gap calibrate --harness codex --model MODEL_ID --reps 5 --wheelhouse /tmp/gap-wheelhouse --judge-model claude-opus-5-5 --second-judge-model gpt-6.1-sol
bin/hq-sew gap run --harness codex --model MODEL_ID --arm floor --arm ceiling --reps 3 --wheelhouse /tmp/gap-wheelhouse --run-root /tmp/gap-battery --judge-model claude-opus-5-5 --second-judge-model gpt-6.1-sol
```

`--judge-model` pins the primary judge and `--second-judge-model` the second.
With `SEW_GAP_JUDGES=claude-code` there is no second judge, and
`--second-judge-model` is refused. The flags apply when the selected tasks
include a brief; code tasks are graded by their verifier and record no judges.

The calibration record and the battery's `runner-state.json` both carry a
`judges` list with each judge's `model_id` and `model_origin`, plus
`judge_warnings`. A battery whose judge models differ from its calibration's is
refused before any state is written. Pass the same flags to both, or
recalibrate. When either side reports `unrecorded` or the calibration predates
judge recording, starting a battery requires `--allow-unverified-judges`.
The battery manifest records the unverified comparison and the override.
A brief battery can resume only with the same judges, known model IDs and
model origins it recorded. Reuse the original pin flags and harness config
even if the default resolves to the same model ID. Start a new run if the
saved battery lacks known judge model IDs, including when it was started with
the override. Judge entries inside each stored grade also carry the
`model_id`, or `unrecorded`.

Without `--second-judge-model`, GAP resolves the Codex config model before
checking judge compatibility and passes that model to every Codex judge call
in the invocation. The manifest records its config origin and warns that a
later invocation can resolve a different model. A judge whose model is unknown
runs on its harness default and is recorded as `unrecorded`, with a warning.
`gap recalibrate` and `gap agree` take no judge flags yet.

## Project cost, run and resume

Dry-run reads calibration and its usage bundles, without spawning a harness,
loading provider configuration, reading keys or writing run state.

```bash
bin/hq-sew gap run --harness codex --model MODEL_ID --arm floor --arm ceiling --arm native --arm perplexity --reps 3 --dry-run
bin/hq-sew gap run --harness codex --model MODEL_ID --arm floor --arm ceiling --arm native --arm perplexity --reps 3 --wheelhouse /tmp/gap-wheelhouse --provider-mcp-config /tmp/provider-mcp.yaml --run-root /tmp/gap-battery
bin/hq-sew gap run --harness codex --model MODEL_ID --arm floor --arm ceiling --arm native --arm perplexity --reps 3 --wheelhouse /tmp/gap-wheelhouse --provider-mcp-config /tmp/provider-mcp.yaml --run-root /tmp/gap-battery --resume
```

Use a durable outside-repository run directory for real batteries (the `/tmp`
paths above are examples). `--task` and `--arm` are repeatable. Omitting tasks
selects all currently admitted tasks. Unknown, rejected, retired, differently
calibrated or catalog-stale tasks are refused before spawning. Resume requires
the same matrix and calibration, skips completed cells, and gives interrupted
attempts fresh bundle names. Keep the same wheelhouse, provider config and
harness authentication on resume. A concurrent runner is refused.

Three consecutive `provider_unavailable` cells stop the battery. The streak cells
remain eligible on resume; retry only after the provider recovers. Isolated outages
stay terminal. As in the existing suite runner, a cell deferred twice becomes
terminal on its next unavailable attempt, so repeated resumes cannot starve the
remaining matrix. Outage streaks survive interrupted invocations. Cancellation
also stops resumably. Every cell receives catalog token, search-call and wall
limits; budget exhaustion is terminal and is never graded as a pass. Job usage
is checked again before grading. Failed or contaminated cells stay visible in
the report. Verifier infrastructure errors abort without completing the cell.

Provider availability is resolved by `provider_available`, separately from
metering coverage. Each live bundle records `wrapper_engaged`, `observed`,
`observation_reason` and a discovery-only `availability` snapshot in
`<run-dir>/provider-calls/availability.json`. The stored snapshot is not the
final verdict and stays `unknown` until the child is observed. Live creation
persists the verdict separately as `run.json.provider_availability` before
artifact overflow can change status or drop completed calls; GAP, adoption and
reports prefer that field. For legacy bundles, the shared `sew.harness` gate
accepts succeeded/failed/timeout/harness_boot_failed and leaves auth/spawn failures
unknown even with ready markers. Completed matching Codex MCP items or paired non-error Claude
tool results prove availability even if the child failed to update the file.
Otherwise observed discovery requires successful MCP `initialize` and harness
"tools/list" responses with at least one tool; failed observed discovery becomes
`provider_unavailable` before grading. An installed wrapper that never launches
(`server_not_launched`) is also unavailable once the harness succeeded or emitted
a first-output marker. Parent installation alone does not prove CLI startup:
without those signals, boot failures and pre-ready failures/timeouts retain their
harness status and unknown availability. Other unobserved sessions without
completed calls also stay unknown and graded. Generic live suites, GAP and
crash-recovery adoption use the same resolver. Inspect `unknown_n` when diagnosing
infrastructure failures. Snapshot-write failures emit the
`mcp_meter_snapshot_write_failed` stderr sentinel and attempt to write the sticky
`<run-dir>/artifacts/meter-observation-failed.txt` marker outside the bundle's `provider-calls/`.
The marker is listed in bundle evidence when present. A marker or captured
sentinel keeps availability unknown without completed calls, even after startup;
the transparent relay continues. A discovered provider that the agent never calls is
still graded. GAP reports show availability and metering coverage separately;
unavailable cells are excluded from pass rates, and transcript availability
does not recover missing vendor spend.
Codex provider configs wait for their server (`required = true`) with a default
`startup_timeout_sec = 120`; a positive finite value in the provider config may
override it. The cell's wall-clock budget still applies.

Add `--prewarm-providers` to a battery command to resolve exact pinned packages
from configs shaped like `npx -y package@1.2.3` before cells launch. This uses
`npm exec` to populate the npx cache without executing provider entrypoints or
install scripts, and without passing provider-key environment variables. It
requires npm and registry access; unpinned packages or resolution failures
abort the pre-warm. URL transports cannot currently be observed by the stdio
meter; they remain graded with availability unknown unless a completed matching
transcript call proves availability. Use a pinned stdio bridge such as
`npx -y mcp-remote@VERSION URL` to obtain handshake and spend evidence.

Use the Firecrawl stdio command from the provider manifest for refreshed cells.
Searchlight requires its relay for Firecrawl launches, filters tool discovery to
that manifest, and rejects calls outside it before forwarding. The relay also
rejects `firecrawl_scrape` with an `alexandria` argument. Launches matching only
the manifest's `firecrawl@baseline` configuration keep server-defined tool exposure.

To repair terminal unavailable cells, keep the original matrix and calibration
and add `--resume --rerun-unavailable`. This invocation selects only previously
unavailable cells, preserves prior bundles in `attempt_run_dirs`, and allocates
fresh attempt IDs. Ordinary resume retains its existing deferred-streak rules.
It does not rewrite historical graded cells whose startup evidence was never
recorded; audit those separately before changing their classifications.

```bash
bin/hq-sew gap run --harness codex --model MODEL_ID --arm floor --arm ceiling --arm native --arm perplexity --reps 3 --wheelhouse /tmp/gap-wheelhouse --provider-mcp-config /tmp/provider-mcp.yaml --run-root /tmp/gap-battery --resume --rerun-unavailable --prewarm-providers
```

Every GAP cell audits tool requests for reads of the resolved catalog/workbench
root, including brief search and reference cells without a workspace profile.
Catalog reads (including `tasks.yaml`, which contains the oracle) mark the cell
`contaminated` and exclude it from grading. Code cells also forbid their hidden
asset path. Unattributed shell-network attempts also contaminate; calls with
violations retain their kinds and offending call IDs in
`artifacts/spawn-metadata.json` under `arm_audit.violation_calls` (missing IDs
are null and retain each occurrence; repeated records with a real ID are deduplicated). Calls with
attributed denial evidence are counted separately in each cell's
`spawn-metadata.json` as `arm_audit.denied_network_attempts` and do not
contaminate on their own. The local-only pip exemption is a strict allowlist:
a direct `pip`/`pip3`/`python -m pip` `download` or `install` of
`<name>==<version>` pins, directly or via `-r PATH` / `--requirement PATH`
whose file resolves inside the workspace and contains only exact pins, with
only `--no-deps`, `--no-index`, `-q`/`--quiet`,
`-d`/`--dest DIR` and `--find-links` naming the cell's own wheelhouse, under the
enforced offline cell configuration. One canonical `bash`, `sh` or `zsh`
`-c`/`-lc` envelope may wrap the direct command when the interpreter is
`/bin/{bash,sh,zsh}` or `/usr/bin/{bash,sh,zsh}`; bare names must resolve
through the cell PATH to one of those paths. Relative and cell-local absolute
shell paths do not qualify. Shell envelopes also require an explicitly set,
absolute HOME with no shell startup files and no `BASH_ENV`, `ENV` or `ZDOTDIR`
environment keys. The audit checks the launched child's environment after
sandbox setup, including its isolated HOME. Nested or
interactive wrappers, pipes, chains,
constraints, URLs, combined short options and unknown flags never qualify.
Requirements are inspected after the turn, so deleting or unpinning the file
can prevent an exemption even for an earlier valid install. Setup pins do not
prove what later commands read; use literal pins to avoid this ambiguity.
Qualifying calls count in `arm_audit.config_neutralized_network_attempts`; see
`lib/python/sew/gap/WORKSPACE.md` (GAPPIP-01).
Detection and denial attribution share invocation parsing: quoted pip text in
ordinary command arguments is harmless, while recognized wrappers can receive
attributable denials without qualifying for configuration neutralization.
Substitutions inside unquoted shell comments are ignored until the next
newline. Substitution and shell-body parsing share a 64-level nesting limit;
requests reaching it record `workspace:shell-network` contamination without
denial attribution, and the audit returns normally for result publication.
Cell setup strips all supplied `PIP_*` settings and supplies only the driver's
`PIP_NO_INDEX`, `PIP_FIND_LINKS`, `PIP_CONFIG_FILE`,
`PIP_DISABLE_PIP_VERSION_CHECK` and `PIP_REQUIRE_VIRTUALENV`. The exemption
also refuses any additional effective pip setting, including `PIP_REQUIREMENT`
and constraints, even when retained output shows a local success.
Retain the harness tool isolation and sandbox controls
as the prevention boundary.

GAPPIP-02 portability: a bare shell receives the pip exemption only when actual
cell-PATH resolution reaches a trusted system path. A shell absent on the host
is not exempt. The prepared-environment lexical fixture models trusted shell
resolution explicitly so portable CI does not require zsh installation; separate
fixtures retain missing-shell, cell-controlled executable and startup-file refusal.

Calibration excludes contaminated reference attempts before grading and retries
the same arm/repetition in fresh `-att2` / `-att3` bundles. Contamination and
infrastructure retries share a three-attempt total bound; exhaustion publishes
no calibration record. Accepted cells retain `excluded_contaminated_run_dirs`.
Calibration and recalibration sum `denied_network_attempts` and
`config_neutralized_network_attempts` across clean provider-unavailable attempts
and the eventual successful attempt, preserving these totals in cell checkpoints
and the calibration summary. Excluded contaminated attempts do not contribute
to these counters. See
[GAPATTEMPT-01 in WORKSPACE.md](lib/python/sew/gap/WORKSPACE.md#gapattempt-01-information-exposure-and-denied-attempts)
for attribution requirements and the canary-based validity argument.

The JSON projection includes cell count, projected tokens, projected model USD,
per-task/arm rows and exclusions. Reference arms use their own calibration means;
search arms use pooled floor/ceiling means as a proxy, **not a measured search
estimate**. Reference retries are included. Unknown usage or model prices produce
`null`, never zero. Model prices come from SEW's receipted price table (override
with `--price-table`). Provider fees, separate canary invocations and brief judges
are excluded, so model USD is a lower bound on the battery cost. Actual search
work may consume far more tokens than this reference proxy. Task budgets cap
individual jobs, not total battery spend. Retain the calibration bundles for
projection and compare projected versus actual spend after the battery.

MCP child stderr sentinels protect availability only when the harness forwards
that stderr. If both evidence directories are unwritable and stderr is hidden,
a stale parent snapshot can still misclassify discovery. Ready events alone do
not prove launch; first output reduces but does not eliminate asynchronous startup
races. Discovery snapshots remain `unknown` until tools/list finishes or a
handshake error is observed.


## Report and refresh

```bash
bin/hq-sew gap report /tmp/gap-battery
bin/hq-sew gap explain /tmp/gap-battery --task TASK_ID --arm native
bin/hq-sew gap refresh --ecosystem pypi --since 2026-01-01
bin/hq-sew gap recalibrate --harness codex --previous-model OLD_MODEL_ID --model MODEL_ID --reps 5 --wheelhouse /tmp/gap-wheelhouse
bin/hq-sew gap --help
```

Reports read the calibration snapshot and paired run index, and write JSON plus
markdown. Review tokens beside outcomes, pricing exclusions, defects and control
harm before drawing conclusions. Refresh mines candidates and writes one JSON
receipt and GAP-07 authoring prompt per candidate, plus `tickets.json`, under
`gap/refresh/<batch>/` in state. The operator or walker reviews and imports the
tickets into the normal worker pool; refresh never dispatches. Suggested families
need author review. The template retains its seed supply boundary, while each
prompt also states the requested exclusive cutoff. Validate authored fixtures,
review their catalog PR, and fully calibrate the updated catalog before a run.

After a model change, recalibrate requires the explicit previous model, preserves
its record and thresholds, and re-runs only admitted-task floors. Gap tasks retire
strictly above the maximum floor; controls below their minimum are rejected.
Retired/rejected entries remain in the new record without being rerun. Retirement
has a timestamp, reason and previous evidence. Ceiling evidence is inherited and
labelled, not measured on the new model. Use full `gap calibrate` to measure both
references anew, or after changing the catalog. Both live commands require the
quota window and environment described above. `--state-root` selects outside-tree
state; `--export` explicitly exports recalibration evidence for review.

Reports use their embedded calibration snapshot by default. To apply retirement
to a battery on the same model, pass its updated record with `gap report
/tmp/gap-battery --calibration /tmp/current-calibration.json`. Reports refuse model
identity mismatches, exclude retired cells from every aggregate and pairing, and
retain the retired tasks and reasons in the calibration appendix. A model-change
record cannot be applied to a battery run on the previous model.
No routing or worker-class changes follow automatically from bench results.

A battery graded with `SEW_GAP_JUDGES=claude-code` has verdicts but no judge
agreement. Once codex quota is available, add it without regrading:

```bash
bin/hq-sew gap agree /tmp/gap-battery --catalog-root /path/to/the/grading/checkout --harness-auth broker
```

Each succeeded brief cell's stored payload is rebuilt from its saved source
snapshots, so nothing is recaptured. The command refuses a cell unless the
rebuilt payload's sha256 equals the one the primary judged and the stored labels
reproduce the stored verdict; `--catalog-root` must therefore be the checkout
whose `catalogs/gap` graded the run. Only then is the codex judge called. The
primary's verdict never changes. For measured cells, the command repairs a
missing or different `calibration-outcome.json` from `gap-outcome.json` without
calling codex again. This recovers an interrupted write between the two outcome
files. It exits 1 if any codex call failed, so rerunning it retries only those
judges. `gap report` then
adds a judge-agreement table: disputed verdicts in each direction, label
agreement and kappa per arm.

Provider pre-warming retries transient npm network failures up to three attempts
with bounded backoff; persistent package errors fail immediately. Terminal errors
retain full npm stderr. GAP persists provider availability reclassification in
`run.json` as well as the battery state, including for custom harness runners.

DNS qualification was deliberately removed for Codex as well as Claude: ordinary
resolver failure is not attributable sandbox evidence, and raw-IP HTTPS isolates
transport denial from resolver availability. Neither harness's admitted canary
qualifies independent DNS containment; their network sandbox remains the boundary.
Admitted probes carry `attribution`: `sandbox-violation` for Claude's matched
host/port denials and `denial-text` for Codex. The separate bench-owned direct
socket probe carries `harness-runner-permission:bench-seatbelt` for macOS Codex,
`harness-runner-permission:codex-sandbox` for the separate Codex runner, or
`harness-runner-permission:srt`; historical outer-boundary bundles retain
`bench-seatbelt-permission` and their profile hash. Commands and event shapes
must match the explicitly selected harness. Repeated completed Codex calls
are refused (duplicate deliveries with the same item ID are deduplicated).
Every nonempty sandbox violation line must use recognized wording; CRLF is accepted.

## Parallel: the baseline arm and the MCP 2.0 arm (SLUP-03)

Two Parallel arms exist so one battery can run both and compare them.

| Arm | Server | Transport | Credential |
|---|---|---|---|
| `parallel-web` (baseline) | `search.parallel.ai/mcp-oauth` | stdio, through `mcp-remote@0.17.4` | `header_from_env` file, as above |
| `parallel-web-v2` | `mcp.parallel.ai/mcp?tools=web_fetch,web_search` | native HTTP, no `mcp-remote` | `Authorization: Bearer ${SEW_PARALLEL_WEB_API_KEY}` header reference |

The baseline's configuration, rendered spawn files and metering are unchanged;
historical bundles keep measuring what they measured. Do not edit it to chase
the new server. Compare the arms in one battery, one axis at a time.

```yaml
parallel-web-v2:
  url: https://mcp.parallel.ai/mcp?tools=web_fetch,web_search
  headers:
    Authorization: "Bearer ${SEW_PARALLEL_WEB_API_KEY}"
  enabled_tools: [web_fetch, web_search]
```

- **Credential handling.** Config load refuses an unset
  variable but keeps `${SEW_PARALLEL_WEB_API_KEY}` in the config. Claude Code
  receives `{"type": "http", "url": ..., "headers": {...}}` with the reference
  intact. Codex receives `bearer_token_env_var = "SEW_PARALLEL_WEB_API_KEY"`.
  The native MCP client expands the reference from its harness environment.
  Workspace cells configure shell commands to exclude the referenced variables using
  Claude Code's `sandbox.credentials.envVars` deny rules or Codex's
  `shell_environment_policy.exclude`. Output capture scrubs the key value.
- **Tool selection.** The endpoint's `tools` query parameter selects
  `web_fetch` and `web_search` at the server. Keep `enabled_tools` in sync.
  Codex uses it to filter tools, and Claude Code uses it to pre-approve them.
- **Headless verification.** The opt-in probes use a local MCP endpoint, a
  synthetic bearer key and scripted model responses. Claude Code 2.1.282 and
  Codex 0.157.0 both authenticated and returned a `web_search` result in the
  search profile. The workspace probes also require a shell command to report
  the variable absent. Codex exercises its native `workspace-write` sandbox with
  the rendered Searchlight arm config. On the remediation worker, Seatbelt
  refused to start the workspace shell, leaving runtime isolation unverified.
  Run the workspace variants on a macOS host that can start Seatbelt, with
  `srt` 0.0.78 on `PATH` for Claude Code.

  ```sh
  SEW_TEST_CLAUDE_CODE_BIN=/path/to/claude \
    SEW_TEST_CODEX_BIN=/path/to/codex \
    python3 -m pytest -q tests/test_harness_spawn_golden.py \
    -k parallel_v2_authentication
  ```

- **Mode.** The v2 `web_search` has no `mode` argument; the server default is
  `fast`. The arm sets no override, so the tariff is fixed at fast mode.
- **Metering.** `sew.mcp_meter` reads each call's spend from
  `_meta["parallel/usage"].cost_usd` (one object, or one entry per SKU, summed).
  That is measured spend and is recorded as such. When the receipt is absent or
  unusable it falls back to `parallel-web-v2` in `config/mcp-meter-tariffs.yaml`:
  `$1 per 1,000` fast-mode searches and `$1 per 1,000` extracted URLs
  (`config/price-table.yaml`, source and date recorded there).
  **Known limit:** the meter wraps stdio servers only. A native HTTP arm is
  reported as `url_transport`: it is not wrapped, no per-call record is written,
  and transcript evidence cannot recover its spend (see WORKBENCH). Until a
  stdio bridge sits in front of the v2 server, a live v2 cell reports its vendor
  cost as unknown; the receipt reader and tariff apply to any record that does
  pass through `CallMeter`.
- **Receipt verification.** Parallel documents the fields in
  `_meta["parallel/usage"]`. The exact JSON shape has synthetic test coverage
  and remains unverified against a live authenticated receipt. Check one
  metered v2 call before relying on the numbers.

**When to retire the baseline.** Keep `parallel-web` until a battery that ran
both arms on the same suite has published with both rows. After that, retire it
only when one of these holds: Parallel withdraws `search.parallel.ai`, or the
comparison shows the arms measure the same thing and the operator wants one
Parallel row. Retiring means removing it from new batteries' `--arms`; do not
delete its entry, price row or tariff, because the published bundles that used
it still resolve against them, and say so in the report that drops it.

## Historical cost recovery (VENDORPRICE-01)

The 2026-10-03 battery and 2026-10-04 metered GAPMCP rerun's published cost
columns are **lower bounds pending operator re-pricing after merge**. Exa
receipts were hidden by formatted MCP responses; Exa and Parallel tool names
were redacted to `unknown` because their tariffs were empty. The earlier
battery additionally lacked metering for every vendor (METERAVAIL).

For standalone Searchlight, first update to the merged `main` revision; for
the agent-os copy, wait for main-catchup. Preserve the original bundles and
reports and work on a copy outside the checkout. Match each stored provider call to its transcript
tool invocation and response before reconstructing pricing evidence through
`sew.mcp_meter.CallMeter.record` and the updated tariff/price table. Retain
original call identity, timestamps, status, and original evidence; do not
simply assign all redacted calls a search rate. Fetch calls need page counts.
Do not infer Parallel's search mode from an objective or query: use a recorded
mode/connection override, otherwise retain `search_mode_not_observed`.
New records keep call-supplied selectors in `request.pricing_arguments` and
connection-supplied selectors in `response.meter.connection_override`; connection
selectors win for pricing without changing the call's recorded argument keys.
Call-supplied result limits (`numResults` / `max_results`) are retained as positive
integers or `<unrecognized>`; absent limits are omitted. Older records may require
the matching transcript to recover the requested limit.
The wrapper reads Parallel overrides from URL query parameters, `headers` /
`http_headers` mappings, the resolved `header_from_env` mapping, literal
`mcp-remote --header` arguments, and operator-supplied `--header-file` files.
It reads `header_from_env` before spawn creates its header file. `${...}` references
in args are resolved or refused at config load; header secrets must use
`header_from_env`, not an arg reference such as `${SEARCH_CONFIG}`.
URL query parameters override headers.
Only `mode` and `max_results` enter pricing evidence; malformed selectors remain
unpriced and other header content is withheld.
Record the new rate `source` and `as_of`; these are current published rates,
not a claim about historical invoices. Request-based page counts remain
estimates. Keep original unmetered cells and unmatched calls explicitly
unpriced; a missing record cannot be recovered from a count alone.

Regenerate GAP and bake-off reports from the copied evidence, inspect each
vendor's `pricing_coverage`, and publish the corrected report with a recovery
note. Keep lower-bound labels wherever metering or pricing remains incomplete;
do not remove them solely because a vendor now has a tariff. Updating the
published battery reports and their external copies is an operator step.
