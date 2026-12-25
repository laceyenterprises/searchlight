import assert from "node:assert/strict";
import test from "node:test";

import { initialForm } from "../../lib/python/sew/rod/static/form.mjs";
import { allRows, confirmView, estimateText, formView, money, moneyRange } from "../../lib/python/sew/rod/static/options.mjs";
import { confirmNodes, formSections, optionId } from "../../lib/python/sew/rod/static/render.mjs";
import { byId, createDocument, elements } from "./fake_dom.mjs";
import { accepted, catalog, evaluation, planned } from "./fixtures.mjs";

function form(overrides = {}) {
  return {
    ...initialForm(catalog()),
    routes: ["endpoint", "search_writer"],
    setups: ["brave.search", "exa.search"],
    diligence: "cited",
    retention: "zdr",
    keys: "byok",
    ...overrides,
  };
}

test("rows take availability and reasons from evaluate", () => {
  const view = formView(catalog(), evaluation(), form());
  const rows = Object.fromEntries(allRows(view).map((row) => [`${row.group}:${row.value}`, row]));
  assert.equal(rows["setups:perplexity.research"].available, false);
  assert.equal(rows["setups:perplexity.research"].reason, "This provider route has no ZDR basis.");
  assert.equal(rows["setups:perplexity.research"].disabled, true);
  // A selected row that became unavailable stays enabled so it can be cleared.
  assert.equal(rows["setups:brave.search"].available, false);
  assert.equal(rows["setups:brave.search"].checked, true);
  assert.equal(rows["setups:brave.search"].disabled, false);
  assert.equal(rows["routes:agent"].reason, "Subscription agent setups require host keys.");
  assert.equal(rows["sharing:team"].reason, "Only standard runs can be shared with the team.");
  assert.equal(rows["diligence:quick"].reason, "Quick diligence requires exactly one setup.");
  assert.equal(rows["publication_grade:publication_grade"].available, false);
  assert.equal(rows["setups:exa.search"].basis, "self-attested by the user");
  // Another kit's intake answer is about the current fields, not that kit.
  assert.equal(rows["kit:legal"].available, true);
  assert.equal(view.intakeReason, null);
  assert.equal(formView(catalog(), evaluation(), form({ kit: "legal" })).intakeReason, "Enter a non-empty value for jurisdiction.");
});

test("kit data sources render apart from search setups", () => {
  const view = formView(catalog(), evaluation(), form());
  const search = view.providers.find((group) => group.route === "search_writer");
  assert.deepEqual(search.rows.map((row) => row.value), ["brave.search", "exa.search"]);
  assert.deepEqual(view.data.map((row) => [row.value, row.label]), [["exa.search.company", "Company lookups (kit)"]]);
});

test("without an answer from evaluate, setups show the catalog's own reasons", () => {
  const view = formView(catalog(), null, form());
  const agent = view.providers.find((group) => group.route === "agent").rows[0];
  assert.equal(agent.available, false);
  assert.equal(agent.reason, "Subscription agent setups require host keys.");
  assert.deepEqual(view.retention.map((row) => row.value), ["standard", "no_capture", "zdr"]);
  assert.deepEqual(view.keys.map((row) => row.value), ["host", "byok"]);
});

test("options keep their meaningful order although the desk sorts keys", () => {
  const view = formView(catalog(), evaluation(), form());
  assert.deepEqual(view.diligence.map((row) => row.value), ["quick", "cited", "verified"]);
  assert.deepEqual(view.retention.map((row) => row.value), ["standard", "no_capture", "zdr"]);
  assert.deepEqual(view.keys.map((row) => row.value), ["host", "byok"]);
  assert.deepEqual(view.sharing.map((row) => row.value), ["private", "team"]);
  assert.equal(view.diligence[0].detail, "exactly 1 setup; cited answer, no checking");
});

test("rendered rows show every reason and ZDR basis as text", () => {
  const doc = createDocument();
  const view = formView(catalog(), evaluation(), form());
  const sections = Object.values(formSections(doc, view));
  for (const row of allRows(view)) {
    const input = byId(sections, optionId(row));
    assert.ok(input, optionId(row));
    assert.equal(input.disabled, row.disabled);
    assert.equal(input.checked, row.checked);
    const container = input.parentNode;
    if (!row.available) {
      const reason = byId(sections, `${optionId(row)}-reason`);
      assert.equal(reason.textContent, row.reason);
      assert.equal(input.getAttribute("aria-describedby"), `${optionId(row)}-reason`);
      assert.equal(container.getAttribute("data-available"), "false");
    }
    if (row.basis) assert.ok(container.textContent.includes(row.basis));
    const label = elements(container).find((node) => node.tagName === "LABEL");
    assert.equal(label.getAttribute("for"), optionId(row));
  }
});

test("estimates read as ranges and say what is unpriced", () => {
  assert.deepEqual(estimateText(accepted().estimate, 9), { range: "$0.74 – $3.62", notes: ["model calls ≤ 9"] });
  const partial = estimateText({
    low_usd: null,
    high_usd: null,
    known_low_usd: 0.2,
    known_high_usd: 0.5,
    high_is_modeled_upper_bound: true,
    unpriced_setups: ["perplexity.research"],
    unpriced_steps: [],
  });
  assert.equal(partial.range, "$0.20 – $0.50 for priced work");
  assert.equal(partial.notes.length, 2);
  assert.equal(estimateText(null), null);
  assert.equal(money(0.005), "$0.0050");
  assert.equal(money(null), "unpriced");
  assert.equal(moneyRange(0.007, 0.02), "$0.0070 – $0.0200");
  assert.equal(moneyRange(0.1, 0.1), "$0.10");
});

test("the confirm screen lists each provider's ZDR basis from evaluate", () => {
  const view = confirmView(catalog(), accepted(), planned(), form());
  assert.equal(view.summary, "GTM · Cited report · 1 question · 1 setup · My own keys");
  assert.deepEqual(view.providers, [
    { name: "exa.search", basis: "self-attested by the user" },
    { name: "report_writer: claude-fixture (anthropic)", basis: "self-attested by the user" },
  ]);
  assert.equal(view.warnings.length, 4);
  assert.ok(view.byokNote);
  assert.deepEqual(view.keyProviders, ["anthropic", "exa"]);
  const unavailable = Object.fromEntries(view.unavailable.map((item) => [item.reason, item.setups]));
  assert.deepEqual(unavailable["This provider route has no ZDR basis."], ["perplexity.research"]);
  const doc = createDocument();
  const text = confirmNodes(doc, view).filter(Boolean).map((node) => node.textContent).join("\n");
  assert.match(text, /self-attested by the user/);
  assert.match(text, /perplexity\.research: unavailable\. This provider route has no ZDR basis\./);
  assert.match(text, /Searchlight will keep no copy/);
  const standard = confirmView(catalog(), accepted(), planned({}, { retention: "standard", keys: "host" }), form());
  assert.deepEqual(standard.warnings, []);
  assert.equal(standard.zdr, false);
});
