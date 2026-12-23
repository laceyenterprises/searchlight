# ROD-01 — Plan research desk requests and freeze reviewed questions

Added a versioned request schema, one compatibility decision for desk options, and offline `rod catalog` and `rod plan` commands. Plans compile explicit questions or a frozen draft into TRP artifacts, pinned cells, diligence steps, estimated list-price ranges and caps. Unpriced components stay visible.

Added a one-call TRP draft expansion and freeze flow. Expansion checks the outbound guard, retention, acknowledgements and budget before calling the adapter, and records spend through operation-scoped hooks. TRP's existing prompts, validation and frozen-set format are reused.

Offline tests use socket guards and fake model and HTTP adapters. They cover schema round-trip, all compatibility rules, account-scoped ZDR, explicit and reviewed freeze, unknown prices, admission refusal and matched call hooks after both success and failure.

The standalone adapter uses one direct API model with a request-size and output bound. Content for a no-capture or ZDR CLI draft lasts for the current process. A caller embedding the expansion and freeze functions can retain that draft in memory through review.
