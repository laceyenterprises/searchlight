# PRB-04 — add structured persona research arms

The persona bench can run Exa people search, Firecrawl Alexandria, and Parallel
Task through `StructuredArms.execute`. Exa reuses the domain bench's people
category and extracts JSON from result summaries. Firecrawl executes the LinkedIn
and X profile and post tools through `/v2/scrape` with `alexandria` and reads the
credit receipt. Parallel submits a task-specific JSON schema and checks each
result's citation against its public URL. The executors use the existing key
slots and record dollar spend and reported credits by arm in the ledger.

The shared evidence filter requires the requested account for metrics. It drops
reposts, quotes, posts by other authors, and posts without enough evidence to
classify them. A mismatched profile or a count in the range 1900–2099 becomes a
trap hit. Profiles and posts are projected to canonical public links, dates and
allowed fields. Raw post text and unsolicited contacts are discarded. Post
formats are retained when a provider supplies a supported label. Parallel's
community records currently cover public Reddit communities, and its opening
records use the target organization's declared job boards.

The Firecrawl adapter takes reviewed `AlexandriaTool` contracts keyed by
`(platform, "profiles" or "posts")`. Populate the provider and capability from
the team catalogue, and pin the identity option, response paths and maximum
charge for the chosen input. A live study must supply the reviewed catalogue
contracts. [Find Tools](https://docs.firecrawl.dev/features/alexandria#find-tools)

Synthetic tests exercise both platforms and both tool roles against the
documented request and receipt envelopes. The study run layer handles approval,
durable reservations and cell persistence.

Offline tests cover mixed feeds, name-alikes, year-like counts, cited org
signals, opt-outs, budget refusal and persisted per-arm credit costs.
