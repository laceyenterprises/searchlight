// Render desk catalog fixtures with the page's own modules and report each
// option row as shown. Reads fixtures as JSON on stdin; writes JSON rows.

import { readFileSync } from "node:fs";

import { formView } from "../../lib/python/sew/rod/static/options.mjs";
import { formSections } from "../../lib/python/sew/rod/static/render.mjs";
import { createDocument, elements } from "./fake_dom.mjs";

const fixtures = JSON.parse(readFileSync(0, "utf8"));
const results = fixtures.map(({ name, catalog, evaluation, form }) => {
  const doc = createDocument();
  const sections = Object.values(formSections(doc, formView(catalog, evaluation, form)));
  const all = elements(sections);
  const rows = all
    .filter((node) => node.getAttribute("data-option") !== null)
    .map((node) => {
      const input = elements(node).find((child) => child.tagName === "INPUT");
      const described = input.getAttribute("aria-describedby");
      return {
        option: node.getAttribute("data-option"),
        available: node.getAttribute("data-available") === "true",
        text: node.textContent,
        disabled: input.disabled,
        checked: input.checked,
        labelled: elements(node).some((child) => child.tagName === "LABEL" && child.getAttribute("for") === input.getAttribute("id")),
        description: described ? all.find((child) => child.getAttribute("id") === described)?.textContent ?? null : null,
      };
    });
  return { name, rows };
});
process.stdout.write(JSON.stringify(results));
