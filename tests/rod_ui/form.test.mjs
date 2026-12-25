import assert from "node:assert/strict";
import test from "node:test";

import * as F from "../../lib/python/sew/rod/static/form.mjs";
import { catalog, planned } from "./fixtures.mjs";

const KEY = "fixture-key-for-tests-only";

test("the initial form takes kit defaults and options from the catalog", () => {
  const form = F.initialForm(catalog({ user: { per_run_usd: 4 } }));
  assert.equal(form.kit, "gtm");
  assert.equal(form.diligence, "quick");
  assert.deepEqual(form.setups, ["brave.search"]);
  assert.deepEqual(form.routes, ["search_writer"]);
  assert.equal(form.retention, "standard");
  assert.equal(form.keys, "host");
  assert.equal(form.maxUsd, "4");
  const publicForm = F.initialForm(catalog({ keys: ["byok"] }));
  assert.equal(publicForm.keys, "byok");
});

test("control changes update form state without deciding availability", () => {
  const cat = catalog();
  let form = F.initialForm(cat);
  form = F.changed(cat, form, "routes", "endpoint", true);
  assert.deepEqual(form.routes, ["endpoint", "search_writer"]);
  form = F.changed(cat, form, "setups", "perplexity.research", true);
  assert.deepEqual(form.setups, ["brave.search", "perplexity.research"]);
  form = F.changed(cat, form, "setups", "brave.search", false);
  assert.deepEqual(form.setups, ["perplexity.research"]);
  form = F.changed(cat, form, "kit", "legal");
  assert.deepEqual(form.setups, ["parallel.research.pro"]);
  assert.deepEqual(form.routes, ["endpoint"]);
  form = F.changed(cat, form, "field:jurisdiction", "  Fixture State ");
  assert.deepEqual(F.kitFields(cat, form), { jurisdiction: "Fixture State" });
});

test("the request document follows rod-request/v1", () => {
  const cat = catalog();
  let form = F.initialForm(cat);
  form = { ...form, question: "First question?\n\n  Second question?  ", neverSend: "codename-x, other\nthird", maxUsd: "3.50" };
  let request = F.requestFromForm(cat, form);
  assert.deepEqual(request.input, { questions: ["First question?", "Second question?"], kit_fields: {} });
  assert.deepEqual(request.never_send, ["codename-x", "other", "third"]);
  assert.deepEqual(request.budget, { max_usd: 3.5 });
  assert.equal("zdr_self_attested" in request, false);

  form = { ...form, keys: "byok", retention: "zdr", selfAttested: ["exa"] };
  request = F.requestFromForm(cat, form);
  assert.deepEqual(request.zdr_self_attested, ["exa"]);
  // Self-attestation is a BYOK-only request field.
  assert.equal("zdr_self_attested" in F.requestFromForm(cat, { ...form, keys: "host" }), false);

  assert.equal(F.requestFromForm(cat, { ...form, maxUsd: "lots" }).budget.max_usd, null);
  assert.deepEqual(F.requestFromForm(cat, { ...form, topic: true }).input.questions, []);
  assert.deepEqual(F.requestFromForm(cat, { ...form, topic: true, draftId: "crm-pricing" }).input, {
    topic_draft: "crm-pricing",
    kit_fields: {},
  });
});

test("keys stay out of request and topic documents", () => {
  const cat = catalog();
  const keys = new Map([["openai", KEY], ["exa", "another-fixture-key"]]);
  const form = {
    ...F.initialForm(cat),
    keys: "byok",
    retention: "zdr",
    topic: true,
    question: "CRM pricing in 2026\nUsage-based pricing changes",
    selfAttested: ["openai"],
    neverSend: "codename-x",
  };
  const body = F.expansionBody(cat, form, keys, { acknowledged_no_retention: true });
  // Only the expansion model's provider key travels, beside the request.
  assert.deepEqual(body.byok, { openai: KEY });
  assert.deepEqual(body.zdr_self_attested, ["openai"]);
  assert.equal(body.acknowledged_no_retention, true);
  assert.equal(body.acknowledged_non_reproducible, false);
  assert.deepEqual(body.request, { retention: "zdr", keys: "byok", sharing: "private", max_usd: 0.25 });
  assert.deepEqual(body.topic, {
    topic: "crm-pricing-in-2026",
    title: "CRM pricing in 2026",
    context: "CRM pricing in 2026\nUsage-based pricing changes",
    never_send: ["codename-x"],
  });
  assert.equal(JSON.stringify(body.topic).includes(KEY), false);
  assert.equal(JSON.stringify(body.request).includes(KEY), false);

  const hostBody = F.expansionBody(cat, { ...form, keys: "host", retention: "standard" }, keys);
  assert.equal("byok" in hostBody, false);
  assert.equal("zdr_self_attested" in hostBody, false);
  assert.equal("acknowledged_no_retention" in hostBody, false);
});

test("launch and resume send only the plan's providers", () => {
  const keys = new Map([["anthropic", KEY], ["openai", "unused-fixture-key"]]);
  const body = F.launchBody(planned(), keys, { acknowledged_non_reproducible: true });
  assert.deepEqual(body, {
    confirm_token: "a".repeat(32),
    byok: { anthropic: KEY },
    acknowledged_no_retention: false,
    acknowledged_non_reproducible: true,
  });
  assert.equal("plan" in body, false);
  assert.deepEqual(F.missingKeys(["anthropic", "exa"], keys), ["exa"]);
  const standard = F.launchBody(planned({}, { retention: "standard", keys: "host" }), keys);
  assert.deepEqual(standard, { confirm_token: "a".repeat(32) });
  assert.deepEqual(F.resumeBody({ keys: "byok" }, ["anthropic"], keys), { byok: { anthropic: KEY } });
  assert.deepEqual(F.resumeBody({ keys: "host" }, ["anthropic"], keys), {});
});

test("topic slugs and proposals", () => {
  assert.equal(F.slug("Which CRM vendors?  Usage pricing!"), "which-crm-vendors-usage-pricing");
  assert.equal(F.slug("!!!"), "topic");
  assert.equal(F.slug("x".repeat(60)).length, 48);
  const rows = F.proposals({
    reviewed: {
      questions: [{ text: "Existing question?" }],
      clusters: [{ id: "draft0", label: "pricing", questions: [{ text: "Proposed one?" }, "Proposed two?"] }],
    },
  });
  assert.deepEqual(rows, [
    { text: "Existing question?", cluster: "", keep: true },
    { text: "Proposed one?", cluster: "pricing", keep: true },
    { text: "Proposed two?", cluster: "pricing", keep: true },
  ]);
  rows[1].keep = false;
  rows.push({ text: "  Added?  ", cluster: "", keep: true }, { text: "   ", cluster: "", keep: true });
  assert.deepEqual(F.keptQuestions(rows), ["Existing question?", "Proposed two?", "Added?"]);
});
