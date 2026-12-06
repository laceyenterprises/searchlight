# PRB-03 — add source-checked persona search arms

The persona bench now has seven request profiles for Exa Search and Agent,
Firecrawl Search, Parallel Search, Brave LLM Context, Tavily Search, and
Perplexity. The profiles reuse the insight loader, vendor response adapters,
and credential slots. Each profile lists fields the vendor documentation left
unverified. The Perplexity profile keeps the study identifier `perplexity.sonar`
and uses the documented migration to the Agent API.

Each task prepares one shared retrieval question and, when a profile asks for
it, one keyword rewrite. The executor accepts the study's pinned extractor
and caller-supplied transport. The extractor proposes observations and checks
each one against the passage from its own cited URL. The executor returns
professional records, fixed drop reasons, vendor cost and latency. An undated
observation carries a null date. Answer citations without returned page text
lose credit, which can reduce coverage. Raw responses remain transient.

The executor screens the task and vendor query rewrites for opted-out creators
before making a vendor request. It filters returned URLs, text and claims for
opted-out identities, including bare creator subdomains and Bluesky handles.
It matches citations and passages on public URLs after normalizing host case
and removing recognized tracking keys and fragments. It skips duplicate
passages and caps merged text at 20,000 characters per page.
Unknown query keys are refused because their values can carry private data or
change which page a URL identifies. Failed enrichment requests fail the arm.
If polling returns without a response, the arm reports failure and uses the
accepted request's response for cost accounting. An invalid extractor claim
list fails the arm and preserves recorded vendor cost and elapsed latency.
The cost estimate includes transport errors and server errors as potentially
billable calls.

Synthetic offline tests exercise every arm against all five task families,
along with citation-only answers, mismatched fetch URLs, unsupported values,
name-alikes, year-like counts, opt-outs and contact fields.
