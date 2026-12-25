import assert from "node:assert/strict";
import test from "node:test";

import {
  ACKNOWLEDGEMENTS,
  acknowledgementFields,
  acknowledgementsRequired,
  expansionGate,
  launchGate,
} from "../../lib/python/sew/rod/static/gating.mjs";
import { accepted, evaluation, planned } from "./fixtures.mjs";

const BOTH = { acknowledged_no_retention: true, acknowledged_non_reproducible: true };

test("the two checkboxes map one-to-one onto the two launch booleans", () => {
  assert.deepEqual(
    ACKNOWLEDGEMENTS.map(({ field }) => field),
    ["acknowledged_no_retention", "acknowledged_non_reproducible"],
  );
  assert.deepEqual(acknowledgementFields({}), { acknowledged_no_retention: false, acknowledged_non_reproducible: false });
  assert.deepEqual(acknowledgementFields({ acknowledged_no_retention: true }), {
    acknowledged_no_retention: true,
    acknowledged_non_reproducible: false,
  });
  assert.deepEqual(acknowledgementFields({ acknowledged_non_reproducible: true }), {
    acknowledged_no_retention: false,
    acknowledged_non_reproducible: true,
  });
  // Only a literal true ticks a box.
  assert.deepEqual(acknowledgementFields({ acknowledged_no_retention: "true", acknowledged_non_reproducible: 1 }), {
    acknowledged_no_retention: false,
    acknowledged_non_reproducible: false,
  });
  assert.equal(acknowledgementsRequired("standard"), false);
  assert.equal(acknowledgementsRequired("no_capture"), true);
  assert.equal(acknowledgementsRequired("zdr"), true);
});

test("launch waits for evaluate and the plan to accept the cap and estimate", () => {
  const ready = { evaluation: accepted(), planned: planned(), retention: "zdr", ticked: BOTH };
  assert.deepEqual(launchGate(ready), { enabled: true, reasons: [] });

  assert.equal(launchGate({ ...ready, evaluation: null }).enabled, false);
  assert.equal(launchGate({ ...ready, planned: null }).enabled, false);

  const refused = launchGate({ ...ready, evaluation: evaluation() });
  assert.equal(refused.enabled, false);
  assert.ok(refused.reasons.includes("The estimated cost exceeds budget.max_usd."));

  const budget = { available: false, reason: "The requested cap exceeds your per-run cap." };
  const capped = launchGate({ ...ready, planned: planned({}, { compatibility: accepted({ budget }) }) });
  assert.equal(capped.enabled, false);
  assert.ok(capped.reasons.includes(budget.reason));
  assert.ok(capped.reasons.length >= 1);

  assert.equal(launchGate({ ...ready, planned: planned({ estimate: null }) }).enabled, false);
  assert.equal(launchGate({ ...ready, planned: planned({}, { compatibility: undefined }) }).enabled, false);
  assert.equal(launchGate({ ...ready, errors: ["The desk could not be reached."] }).enabled, false);
  assert.equal(launchGate({ ...ready, busy: true }).enabled, false);
});

test("launch needs both acknowledgements for no capture and ZDR only", () => {
  const base = { evaluation: accepted(), planned: planned() };
  for (const retention of ["no_capture", "zdr"]) {
    assert.equal(launchGate({ ...base, retention, ticked: {} }).enabled, false);
    assert.equal(launchGate({ ...base, retention, ticked: { acknowledged_no_retention: true } }).enabled, false);
    assert.equal(launchGate({ ...base, retention, ticked: { acknowledged_non_reproducible: true } }).enabled, false);
    assert.equal(launchGate({ ...base, retention, ticked: BOTH }).enabled, true);
  }
  assert.equal(launchGate({ ...base, retention: "standard", ticked: {} }).enabled, true);
});

test("launch and expansion wait for the BYOK keys they name", () => {
  const gate = launchGate({ evaluation: accepted(), planned: planned(), retention: "standard", missing: ["exa"] });
  assert.equal(gate.enabled, false);
  assert.match(gate.reasons.join(" "), /exa/);

  assert.equal(expansionGate({ topic: "CRM pricing", retention: "standard" }).enabled, true);
  assert.equal(expansionGate({ topic: "   ", retention: "standard" }).enabled, false);
  assert.equal(expansionGate({ topic: "CRM pricing", retention: "zdr", ticked: {} }).enabled, false);
  assert.equal(expansionGate({ topic: "CRM pricing", retention: "zdr", ticked: BOTH }).enabled, true);
  assert.equal(expansionGate({ topic: "CRM pricing", retention: "no_capture", ticked: BOTH, missing: ["openai"] }).enabled, false);
  assert.equal(expansionGate({ topic: "CRM pricing", retention: "standard", busy: true }).enabled, false);
});
