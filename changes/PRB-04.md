# PRB-04 — add structured persona research arms

The persona bench can run Exa people search, Firecrawl Alexandria, and Parallel
Task through `StructuredArms.execute`. Exa reuses the domain bench's people
category, searches by account URL or subject, and sends extraction instructions
in the result summary request. Firecrawl executes the LinkedIn
and X profile and post tools through `/v2/scrape` with `alexandria` and reads the
credit receipt. Parallel submits a task-specific JSON schema and checks each
result's citation against its public URL. Parallel documents dotted list-element
paths such as `profiles.0` alongside parent entries. The arm also accepts
descendant paths such as `profiles.0.source_url`. Each row needs a citation on
its own element path or one of its descendants. [Research Basis](https://docs.parallel.ai/task-api/guides/access-research-basis#per-element-basis)

The arms skip a name-opted-out subject before requesting credentials or making a
provider call. Exa traps an extracted profile URL that conflicts with the search
result's profile URL. Parallel canonicalizes supported profile and job-board
paths before matching citations. The shared evidence filter requires the
requested account for metrics. It drops
reposts, quotes, known replies, posts by other authors, and posts without enough
evidence to classify them. A mismatched profile or a follower count in the range
1900–2099 becomes a trap hit. An authorless X permalink needs a matching author
handle or profile URL. Profiles and posts are projected to canonical public
links, dates and allowed fields. Raw post text and unsolicited contacts are
discarded. Post formats are retained when a provider supplies a supported
label. Parallel's community records currently cover public Reddit communities,
and its opening records use the target organization's declared job boards.

The Firecrawl adapter takes reviewed `AlexandriaTool` contracts keyed by
`(platform, "profiles" or "posts")`. Populate the provider and capability from
the team catalogue, and pin the identity option, response paths and maximum
charge for the chosen input. Post contracts must map `is_quote` and can map
`is_reply` or `in_reply_to` where the provider exposes them. A live study must
supply the reviewed catalogue contracts. [Find Tools](https://docs.firecrawl.dev/features/alexandria#find-tools)

Synthetic tests exercise both platforms and both tool roles against the
documented request and receipt envelopes. The study run layer handles approval
and cell persistence. The executors reserve spend in memory before each paid
request, settle the reservation on success or failure, and persist spend and
reported credits by arm. They use the configured bound when billing is uncertain
and no receipt is available, including a timed-out Parallel task. A rejected
submission with no receipt releases the reservation at zero cost.

Parallel keeps polling while a task is queued, running or cancelling, and
fetches results only after completion. Free status and result GETs retry
transient HTTP and transport failures within the same five-minute deadline.
Every paid POST is attempted once. The arms use the public provider request
builder, HTTP request sender and async run handle validator. The state-machine
source inventory tracks the polling checks and the HTTP rejection check used
for settlement.

Offline tests cover mixed feeds, name-alikes, year-like counts, cited org
signals, opt-outs, budget refusal and persisted per-arm credit costs.
