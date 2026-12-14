# GROKMODEL-01 — Pin the Grok CLI arms to `grok-4.6`

The current Grok CLI rejects the pinned model id `grok-build` on a subscription login
(`Couldn't set model 'grok-build': Invalid params: "unknown model id"`, exit 1, zero turns), so
`grok-native.search` and `grok-native.research` could produce no cells. `grok-4.6` completes normally on the
same login (probed 2026-12-14 on the agent-os side, GROKMODELID-01).

Both profiles now set `params.model` to `grok-4.6`, and `config/locks/grok.json` sets `requestedModel` to
`grok-4.6`. Nothing else in either profile changed: tools, turn, search and fetch limits, briefs and estimates
are as before. `provider-best-practices.md` and the tests that pin the Grok model use the new id. The test
that deliberately covers an unknown model on the `xai-grok` arm still uses `grok-build`.

The change is recorded under a new "Amendments during data collection" section of
`preregistration-2026-12.md`, with the operator's approval of 2026-12-14 at 14:58Z. No Grok cell had been
collected or graded. No bench code changed.
