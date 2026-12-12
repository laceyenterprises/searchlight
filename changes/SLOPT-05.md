# SLOPT-05 — Per-question native arms and Gemini vendor terms

- Claude Messages runs Opus or Sonnet with streamed web search and fetch, high effort, and up to five
  `pause_turn` continuations. Each cell records raw messages, usage, tool counts and the terminal stop reason.
- Claude Code and Codex run as isolated, per-question harness arms. Claude Code records its JSON cost receipt.
  Codex records the configured search context and uses the published OpenAI API search fee as its spend proxy.
- OpenAI Responses and xAI Responses use the shared research brief, native web tools, and raw cites and sources.
- Gemini Deep Research, Max, Carbon grounding and Flash with URL Context are visible as `not run: vendor terms`
  while permission is pending. Plans and manifests record each gate without scheduling cells or reserving spend.
  The permitted profiles can select the Gemini platform, and the Cloud Deep Research route is marked unverified.
- Focused tests use synthetic response streams and fake subprocess captures. Frozen profiles and report evidence
  remain byte-identical.
