import assert from "node:assert/strict";
import test from "node:test";

import { h } from "../../lib/python/sew/rod/static/dom.mjs";
import { reportNodes } from "../../lib/python/sew/rod/static/render.mjs";
import { bundleDownloads, rawMember, reportView } from "../../lib/python/sew/rod/static/report.mjs";
import { createDocument, elements } from "./fake_dom.mjs";

const SCRIPT = "<script>alert(1)</script>";
const ONERROR = '<img src=x onerror="alert(1)">';
const SAFE = "https://example.org/page";
const UNSAFE = 'javascript:alert("x")';

function report() {
  return {
    schema: "rod-report/v1",
    title: `Fixture ${SCRIPT}`,
    retention: "zdr",
    kit: "legal",
    kit_label: "Legal",
    kit_fields: { jurisdiction: `State ${ONERROR}` },
    field_labels: { jurisdiction: "Jurisdiction" },
    template: { sections: [], required_fields: [], disclaimers: ["Research, not legal advice."], every_page: true },
    questions: [{ id: "q1", question: `Question ${SCRIPT}`, setup: "exa.search", answer: `Answer ${ONERROR}`, sources: [SAFE, UNSAFE] }],
    briefs: [
      {
        id: "q1",
        question: "Question?",
        strength: "supported",
        answer: [`Checked ${SCRIPT} [c:k1]`],
        gaps: [ONERROR],
        for_an_expert: [],
        unanswered_reason: null,
        citations: { k1: [SAFE] },
        sources: [SAFE, UNSAFE],
        conflicts: [],
      },
    ],
    sources: {
      [SAFE]: { title: `Title ${SCRIPT}`, domain: "example.org", tier: "primary", capture_status: "captured" },
      [UNSAFE]: { title: `Bad ${ONERROR}`, domain: "", tier: "other" },
    },
    grade_card: {
      diligence_requested: "verified",
      diligence_reached: "verified",
      setups: [{ id: "exa.search", status: "completed" }],
      claims: { extracted: 4, page_verified: 3, unsupported: 1, uncaptured: 0, uncited: 0 },
      contested_pairs: 1,
      rubric: {
        version: "report-quality-v1",
        sha256: "0".repeat(64),
        judges: { primary: "anthropic", agreement: "openai" },
        rows: [],
        skipped_cells: [],
        binary_agreement: { coverage: { exact_agreement: 0.81 } },
        pairwise: { all: {} },
      },
      zdr_basis: { exa: { search: "self-attested by the user" } },
      evidence: { reproducible: false, reason: "zdr", manifest_digest: null, captured_pages: null, pack_available: false },
    },
    cost_receipt: {
      collection_list: { usd: 0.42, known_usd: 0.42 },
      model_list: { usd: 1.12, known_usd: 1.12 },
      total_list: { usd: 1.54, known_usd: 1.54 },
      total_billed: { usd: null, known_usd: null },
      unpriced_calls: [{ call: 0, components: ["model_list_usd"] }],
      pool_cost: [],
      pool_spend: { usd: 0, known_usd: 0 },
    },
    estimate: {},
    receipt: {},
  };
}

// The desk encodes with sorted keys, compact separators and ASCII escapes.
function encode(value) {
  if (Array.isArray(value)) return `[${value.map(encode).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value).sort().map((key) => `${encode(key)}:${encode(value[key])}`).join(",")}}`;
  }
  if (typeof value === "string") {
    return JSON.stringify(value).replace(/[\u007f-\uffff]/g, (char) => `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`);
  }
  return JSON.stringify(value);
}

test("raw members are the exact bytes the desk sent", () => {
  const text = '{ "a" : {"x": [1, "}\\"]"]} ,"b":"line\\nnext\\u00e9","c":1.50e0, "d":null}';
  assert.equal(rawMember(text, "a"), '{"x": [1, "}\\"]"]}');
  assert.equal(rawMember(text, "b"), '"line\\nnext\\u00e9"');
  assert.equal(rawMember(text, "c"), "1.50e0");
  assert.equal(rawMember(text, "d"), "null");
  assert.equal(rawMember(text, "missing"), null);
  assert.throws(() => rawMember("{broken", "a"), SyntaxError);
});

test("downloads come from the bundle's bytes, unchanged", () => {
  const json = { ...report(), title: "Café 1.0 – “quoted”" };
  const bundle = { html: '<!doctype html><meta charset="utf-8"><p>é</p>\n', json, md: "# Café\n\n- item\n" };
  const text = encode(bundle);
  const files = Object.fromEntries(bundleDownloads(text, "report-x").map((file) => [file.format, file]));
  assert.equal(files.md.content, bundle.md);
  assert.equal(files.html.content, bundle.html);
  // The JSON download is the desk's encoding of the report object, as sent.
  assert.equal(files.json.content, encode(json));
  assert.equal(files.json.content, text.slice(text.indexOf('"json":') + 7, text.lastIndexOf(',"md":')));
  assert.deepEqual(Object.values(files).map((file) => file.filename), ["report-x.md", "report-x.html", "report-x.json"]);
});

test("every report field renders as text, and only http links become anchors", () => {
  const doc = createDocument();
  const view = reportView(report());
  const nodes = reportNodes(doc, view).flat(Infinity).filter(Boolean);
  const all = elements(nodes);
  const tags = new Set(all.map((node) => node.tagName));
  assert.equal(tags.has("SCRIPT"), false);
  assert.equal(tags.has("IMG"), false);
  for (const node of all) {
    for (const name of node.attributes.keys()) assert.equal(/^on/i.test(name), false, name);
  }
  const anchors = all.filter((node) => node.tagName === "A");
  assert.ok(anchors.length >= 2);
  for (const anchor of anchors) {
    assert.equal(anchor.getAttribute("href"), SAFE);
    assert.equal(anchor.getAttribute("rel"), "noopener noreferrer");
  }
  const text = nodes.map((node) => node.textContent).join("\n");
  assert.ok(text.includes(SCRIPT));
  assert.ok(text.includes(ONERROR));
  assert.ok(text.includes(UNSAFE));
  assert.ok(text.includes("Research, not legal advice."));
  assert.ok(text.includes("not reproducible: retention was ZDR"));
  assert.ok(text.includes("exa / search · self-attested by the user"));
  assert.ok(text.includes("coverage agreement 81.0%"));
  assert.ok(text.includes("1 unpriced call"));
  assert.ok(view.banner);
  assert.equal(view.evidencePack, false);
});

test("the grade card describes unrecognized evidence reasons without inferring retention", () => {
  const fixture = report();
  const evidence = () => reportView(fixture).card.find(([name]) => name === "Evidence")[1];
  fixture.grade_card.evidence.reason = "missing_manifest";
  assert.equal(evidence(), "not reproducible: missing manifest");
  delete fixture.grade_card.evidence.reason;
  assert.equal(evidence(), "not reproducible");
});

test("the grade card lists distinct verdict routes and supports older reports", () => {
  const fixture = report();
  const rubric = fixture.grade_card.rubric;
  const rubricRow = () => reportView(fixture).card.find(([name]) => name === "Rubric")[1];
  assert.match(rubricRow(), /primary judge anthropic, agreement judge openai/);
  rubric.verdict_routes = [
    { role: "primary", vendor: "vendor-a", model: "model-a" },
    { role: "primary", vendor: "vendor-a", model: "model-a" },
    { role: "primary", vendor: "vendor-a", model: "model-b" },
    { role: "primary", vendor: "vendor-b", model: "model-a" },
    { role: "agreement", vendor: "vendor-a", model: "model-a" },
  ];
  assert.equal(
    rubricRow().split(" · ")[1],
    "primary judge vendor-a (model-a), primary judge vendor-a (model-b), primary judge vendor-b (model-a), agreement judge vendor-a (model-a)",
  );
});

test("the markup helper refuses event, style and URL attributes", () => {
  const doc = createDocument();
  for (const name of ["onclick", "onerror", "style", "href", "src", "srcdoc", "formaction"]) {
    assert.throws(() => h(doc, "a", { [name]: "x" }), /Refusing/);
  }
  const node = h(doc, "p", { class: "x", text: SCRIPT });
  assert.equal(node.textContent, SCRIPT);
  assert.equal(node.children.length, 0);
});
