// Drive a topic expansion through the page's own client and form modules
// against a fixture desk. Reads {base, headers, key, topic} as JSON on stdin.

import { readFileSync } from "node:fs";

import { createClient } from "../../lib/python/sew/rod/static/api.mjs";
import * as F from "../../lib/python/sew/rod/static/form.mjs";

const input = JSON.parse(readFileSync(0, "utf8"));
// The fixture proxy's headers stand in for the browser's same-origin metadata.
const client = createClient({ fetch, base: input.base, headers: input.headers });
const catalog = await client.get("/v1/catalog");
let form = F.initialForm(catalog);
form = F.changed(catalog, form, "topic", null, true);
form = F.changed(catalog, form, "question", input.topic);
// Keys live in page memory, as on the Keys screen.
const keys = new Map([[catalog.expansion.provider, input.key]]);
const created = await client.post("/v1/topics", F.expansionBody(catalog, form, keys, {}));
let draft = created;
for (let attempt = 0; attempt < 100 && draft.state === "expanding" && !draft.reason; attempt += 1) {
  await new Promise((resolve) => setTimeout(resolve, 50));
  draft = await client.get(`/v1/topics/${created.id}`);
}
const proposals = F.proposals(draft);
const frozen = await client.post(`/v1/topics/${created.id}/questions`, { questions: F.keptQuestions(proposals) });
const reloaded = await client.get(`/v1/topics/${created.id}`);
process.stdout.write(
  JSON.stringify({ keys: form.keys, provider: catalog.expansion.provider, created, state: draft.state, reason: draft.reason, proposals, frozen, reloaded }),
);
