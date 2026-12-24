import assert from "node:assert/strict";
import test from "node:test";

import { runNodes } from "../../lib/python/sew/rod/static/render.mjs";
import { createDocument, elements } from "./fake_dom.mjs";

const NOW = Date.parse("2026-01-01T00:10:00Z");

// The page appends these through dom.mjs, which flattens nested arrays and skips nulls.
function render(record) {
  return runNodes(createDocument(), record, { cap: 5, now: NOW }).flat(Infinity).filter(Boolean);
}

function actions(record) {
  return elements(render(record))
    .filter((node) => node.tagName === "BUTTON")
    .map((node) => node.getAttribute("data-action"));
}

const base = { can_write: true, created_at: "2026-01-01T00:00:00Z", spend_usd: 0.5, progress: { collect: { done: 1, total: 4 } } };

test("a running standard run can be cancelled and shared", () => {
  assert.deepEqual(actions({ ...base, state: "running", retention: "standard", sharing: "private" }), ["cancel-run", "toggle-sharing"]);
});

test("a held run offers resume beside cancel", () => {
  assert.deepEqual(actions({ ...base, state: "held", reason: "keys_required", retention: "zdr" }), ["cancel-run", "resume-run"]);
});

test("a finished no-capture run can be opened and discarded but not cancelled", () => {
  assert.deepEqual(actions({ ...base, state: "succeeded", retention: "none" }), ["open-report", "discard-report"]);
  assert.deepEqual(actions({ ...base, state: "failed", retention: "zdr" }), ["discard-report"]);
});

test("shared read-only runs retain report access without write controls", () => {
  const record = { ...base, can_write: false, retention: "standard", sharing: "team" };
  assert.deepEqual(actions({ ...record, state: "held" }), []);
  assert.deepEqual(actions({ ...record, state: "succeeded" }), ["open-report"]);
});

test("a held run with a missing setup can still be cancelled", () => {
  const record = { ...base, state: "held", retention: "standard", resume_unavailable: "Setup unavailable." };
  assert.deepEqual(actions(record), ["cancel-run", "toggle-sharing"]);
  assert.match(render(record).map((node) => node.textContent).join(" "), /Resume unavailable: Setup unavailable/);
});

test("run status, progress and spend render as text", () => {
  const nodes = render({ ...base, state: "held", reason: "keys_required", retention: "zdr" });
  const text = nodes.map((node) => node.textContent).join("\n");
  assert.match(text, /held · \(keys required\) · 10 min/);
  assert.match(text, /Held: keys required/);
  assert.match(text, /Collect 1\/4/);
  assert.match(text, /Spend so far \$0\.50 of cap \$5\.00/);
  const bar = elements(nodes).find((node) => node.tagName === "PROGRESS");
  assert.equal(bar.getAttribute("max"), "4");
  assert.equal(bar.value, "1");
});
