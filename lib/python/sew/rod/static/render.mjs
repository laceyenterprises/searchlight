// DOM builders for each screen. They take the document as an argument, set
// text with text nodes only, and mark buttons with data-action for app.mjs.

import { h, link } from "./dom.mjs";
import { ACKNOWLEDGEMENTS } from "./gating.mjs";
import { label, money } from "./options.mjs";

export function optionId(row) {
  return `opt-${row.group}-${row.value}`;
}

export function optionRow(doc, row) {
  const id = optionId(row);
  const reasonId = `${id}-reason`;
  return h(
    doc,
    "div",
    {
      class: row.available ? "option" : "option unavailable",
      "data-option": `${row.group}:${row.value}`,
      "data-available": String(row.available),
    },
    h(doc, "input", {
      type: row.kind,
      id,
      name: row.group,
      value: row.value,
      checked: row.checked,
      disabled: row.disabled,
      "aria-describedby": row.available ? null : reasonId,
    }),
    h(
      doc,
      "label",
      { for: id },
      h(doc, "span", { class: "option-label", text: row.label }),
      row.detail ? h(doc, "span", { class: "detail", text: row.detail }) : null,
    ),
    row.basis ? h(doc, "span", { class: "basis", text: `ZDR basis: ${row.basis}` }) : null,
    row.available ? null : h(doc, "span", { class: "reason", id: reasonId, text: row.reason }),
  );
}

function group(doc, legend, rows, ...extra) {
  return h(doc, "fieldset", { class: "options" }, h(doc, "legend", { text: legend }), rows.map((row) => optionRow(doc, row)), extra);
}

export function formSections(doc, view) {
  return {
    "kit-options": group(doc, "Kit", view.kits),
    "route-options": group(doc, "Research types", view.routes),
    "provider-options": h(
      doc,
      "fieldset",
      { class: "options" },
      h(doc, "legend", { text: "Providers" }),
      h(doc, "p", { class: "hint", text: "Greyed rows say why they are unavailable." }),
      view.providers.map((providers) =>
        h(
          doc,
          "div",
          { class: "provider-group", role: "group", "aria-label": providers.label },
          h(doc, "p", { class: "group-label", text: providers.label }),
          providers.rows.length ? providers.rows.map((row) => optionRow(doc, row)) : h(doc, "p", { class: "hint", text: "None offered by this kit." }),
        ),
      ),
      view.data.length
        ? h(doc, "div", { class: "provider-group", role: "group", "aria-label": "Data" }, h(doc, "p", { class: "group-label", text: "Data" }), view.data.map((row) => optionRow(doc, row)))
        : null,
    ),
    "diligence-options": group(doc, "Due diligence", view.diligence, optionRow(doc, view.publication)),
    "retention-options": group(doc, "Retention", view.retention),
    "key-options": group(doc, "Keys", view.keys),
    "sharing-options": group(doc, "Sharing", view.sharing),
  };
}

export function intakeFields(doc, view) {
  return view.intake.map((field) =>
    h(
      doc,
      "div",
      { class: "field" },
      h(doc, "label", { for: `field-${field.key}`, text: field.required ? `${field.label} (required)` : field.label }),
      h(doc, "input", {
        id: `field-${field.key}`,
        type: field.type,
        "data-field": `field:${field.key}`,
        value: field.value,
        required: field.required,
        autocomplete: "off",
      }),
    ),
  );
}

export function reasonList(doc, reasons, id = null) {
  if (!reasons.length) return null;
  return h(doc, "ul", { class: "reasons", id }, reasons.map((reason) => h(doc, "li", { text: reason })));
}

export function estimateNode(doc, estimate, waiting) {
  if (!estimate) return h(doc, "p", { class: "estimate", text: waiting });
  return h(
    doc,
    "div",
    { class: "estimate" },
    h(doc, "p", {}, h(doc, "strong", { text: "Estimate " }), estimate.range),
    estimate.notes.length ? h(doc, "p", { class: "hint", text: estimate.notes.join("; ") }) : null,
  );
}

export function acknowledgementBoxes(doc, prefix, ticked) {
  return h(
    doc,
    "fieldset",
    { class: "acknowledgements" },
    h(doc, "legend", { text: "Acknowledgements" }),
    ACKNOWLEDGEMENTS.map(({ field, label: text }) =>
      h(
        doc,
        "div",
        { class: "option" },
        h(doc, "input", { type: "checkbox", id: `${prefix}-${field}`, name: field, "data-ack": field, checked: ticked[field] === true }),
        h(doc, "label", { for: `${prefix}-${field}`, text }),
      ),
    ),
  );
}

export function warningList(doc, warnings) {
  if (!warnings.length) return null;
  return h(doc, "ul", { class: "warnings", role: "note" }, warnings.map((warning) => h(doc, "li", { text: `⚠ ${warning}` })));
}

export function confirmNodes(doc, view) {
  return [
    h(doc, "p", { class: "summary", text: view.summary }),
    h(doc, "p", {}, h(doc, "strong", { text: "Setups: " }), view.setups.join(" · ")),
    h(doc, "p", {}, h(doc, "strong", { text: "Retention: " }), view.retention, "   ", h(doc, "strong", { text: "Sharing: " }), view.sharing),
    warningList(doc, view.warnings),
    view.zdr
      ? h(
          doc,
          "section",
          { class: "zdr", "aria-labelledby": "zdr-heading" },
          h(doc, "h3", { id: "zdr-heading", text: "Provider retention for this run (the account that pays for each call)" }),
          h(
            doc,
            "table",
            {},
            h(doc, "thead", {}, h(doc, "tr", {}, h(doc, "th", { scope: "col", text: "Provider route" }), h(doc, "th", { scope: "col", text: "ZDR basis" }))),
            h(
              doc,
              "tbody",
              {},
              view.providers.map((provider) => h(doc, "tr", {}, h(doc, "td", { text: provider.name }), h(doc, "td", { text: provider.basis ?? "none returned" }))),
            ),
          ),
          view.unavailable.length
            ? h(doc, "ul", { class: "reasons" }, view.unavailable.map((item) => h(doc, "li", { text: `${item.setups.join(", ")}: unavailable. ${item.reason}` })))
            : null,
          view.byokNote ? h(doc, "p", { class: "hint", text: view.byokNote }) : null,
        )
      : null,
    view.keyProviders.length ? h(doc, "p", { class: "hint", text: `This run uses your keys for ${view.keyProviders.join(", ")}.` }) : null,
    h(
      doc,
      "p",
      { class: "estimate" },
      h(doc, "strong", { text: "Estimate " }),
      `${view.estimate ? view.estimate.range : "unavailable"} (${view.billing})   cap ${view.cap}`,
    ),
    view.estimate?.notes.length ? h(doc, "p", { class: "hint", text: view.estimate.notes.join("; ") }) : null,
  ];
}

export function proposalTable(doc, rows) {
  return h(
    doc,
    "table",
    { class: "proposals" },
    h(doc, "thead", {}, h(doc, "tr", {}, ["Keep", "Question", "Cluster"].map((text) => h(doc, "th", { scope: "col", text })))),
    h(
      doc,
      "tbody",
      {},
      rows.map((row, index) =>
        h(
          doc,
          "tr",
          {},
          h(doc, "td", {}, h(doc, "input", { type: "checkbox", id: `keep-${index}`, "data-keep": String(index), checked: row.keep, "aria-label": `Keep question ${index + 1}` })),
          h(doc, "td", {}, h(doc, "input", { type: "text", id: `question-${index}`, "data-question": String(index), value: row.text, "aria-label": `Question ${index + 1}`, autocomplete: "off" })),
          h(doc, "td", { text: row.cluster || "—" }),
        ),
      ),
    ),
  );
}

const TERMINAL = new Set(["succeeded", "failed", "cancelled"]);

export function isTerminal(record) {
  return TERMINAL.has(record?.state);
}

function elapsed(created, now) {
  const start = Date.parse(created ?? "");
  if (!Number.isFinite(start)) return null;
  const minutes = Math.max(0, Math.round((now - start) / 60000));
  return `${minutes} min`;
}

export function runNodes(doc, record, { cap = null, now = Date.now() } = {}) {
  const status = [label("retention", record.retention), record.state, record.reason ? `(${record.reason.replace(/_/g, " ")})` : null, elapsed(record.created_at, now)];
  return [
    h(doc, "p", { class: "summary", text: status.filter(Boolean).join(" · ") }),
    record.state === "held"
      ? h(doc, "p", { class: "held", text: `Held: ${String(record.reason ?? "").replace(/_/g, " ")}${record.retry_at ? ` · retry after ${record.retry_at}` : ""}` })
      : null,
    record.resume_unavailable ? h(doc, "p", { text: `Resume unavailable: ${record.resume_unavailable}` }) : null,
    Object.entries(record.progress ?? {}).map(([stage, step]) =>
      h(
        doc,
        "div",
        { class: "stage" },
        h(doc, "label", { for: `progress-${stage}`, text: `${stage[0].toUpperCase()}${stage.slice(1)} ${step.done}/${step.total}` }),
        h(doc, "progress", { id: `progress-${stage}`, max: String(Math.max(1, step.total)), value: String(step.done) }),
      ),
    ),
    h(doc, "p", { text: `Spend so far ${money(record.spend_usd)}${cap === null ? "" : ` of cap ${money(cap)}`}` }),
    h(
      doc,
      "div",
      { class: "actions" },
      record.can_write && !isTerminal(record) ? h(doc, "button", { type: "button", "data-action": "cancel-run", text: "Cancel run" }) : null,
      record.can_write && record.state === "held" && !record.resume_unavailable
        ? h(doc, "button", { type: "button", "data-action": "resume-run", text: "Resume run" })
        : null,
      record.state === "succeeded" ? h(doc, "button", { type: "button", class: "primary", "data-action": "open-report", text: "Open report" }) : null,
      record.can_write && record.retention === "standard"
        ? h(doc, "button", { type: "button", "data-action": "toggle-sharing", text: record.sharing === "team" ? "Make private" : "Share with my team" })
        : null,
      record.can_write && record.retention !== "standard" && isTerminal(record)
        ? h(doc, "button", { type: "button", "data-action": "discard-report", text: "Discard report now" })
        : null,
    ),
  ];
}

function sourceItems(doc, sources) {
  if (!sources.length) return null;
  return h(
    doc,
    "ol",
    { class: "sources" },
    sources.map((source) =>
      h(doc, "li", {}, link(doc, source.link.text, source.title || null), source.title && source.link.anchor === false ? ` (${source.link.text})` : null, source.detail ? h(doc, "span", { class: "detail", text: source.detail }) : null),
    ),
  );
}

export function reportNodes(doc, view) {
  return [
    h(doc, "h3", { text: view.title }),
    view.banner ? h(doc, "p", { class: "banner", role: "note", text: `⚠ ${view.banner}` }) : null,
    view.fields.length ? h(doc, "dl", { class: "fields" }, view.fields.map(([name, value]) => [h(doc, "dt", { text: name }), h(doc, "dd", { text: value })])) : null,
    view.disclaimers.map((text) => h(doc, "p", { class: "notice", text })),
    h(
      doc,
      "section",
      { class: "card", "aria-labelledby": "grade-card-heading" },
      h(doc, "h3", { id: "grade-card-heading", text: "Grade card" }),
      h(doc, "dl", {}, view.card.map(([name, value]) => [h(doc, "dt", { text: name }), h(doc, "dd", { text: value })])),
    ),
    view.briefs.map((brief) =>
      h(
        doc,
        "article",
        { class: "answer" },
        h(doc, "h3", { text: brief.heading }),
        brief.strength ? h(doc, "p", { class: "strength", text: brief.strength }) : null,
        brief.unanswered ? h(doc, "p", { class: "hint", text: brief.unanswered }) : null,
        brief.paragraphs.map((text) => h(doc, "p", { class: "prose", text })),
        brief.gaps.length ? [h(doc, "h4", { text: "Gaps" }), h(doc, "ul", {}, brief.gaps.map((text) => h(doc, "li", { text })))] : null,
        brief.expert.length ? [h(doc, "h4", { text: "For an expert" }), h(doc, "ul", {}, brief.expert.map((text) => h(doc, "li", { text })))] : null,
        sourceItems(doc, brief.sources),
      ),
    ),
    view.answers.length ? h(doc, "h3", { text: "Setup answers" }) : null,
    view.answers.map((answer) =>
      h(
        doc,
        "article",
        { class: "answer" },
        h(doc, "h4", { text: `${answer.heading} · ${answer.setup}` }),
        answer.status ? h(doc, "p", { class: "hint", text: answer.status }) : null,
        h(doc, "p", { class: "prose", text: answer.text }),
        sourceItems(doc, answer.sources),
      ),
    ),
  ];
}

export function keyRows(doc, providers, { entered, checks, selfAttested, allowSelfAttestation }) {
  return providers.map((provider) =>
    h(
      doc,
      "div",
      { class: "key-row" },
      h(doc, "label", { for: `key-${provider}`, text: provider }),
      h(doc, "input", {
        type: "password",
        id: `key-${provider}`,
        "data-key": provider,
        autocomplete: "off",
        spellcheck: "false",
        value: entered.has(provider) ? entered.get(provider) : "",
      }),
      h(doc, "span", { class: "detail", role: "status", text: checks.get(provider) ?? (entered.has(provider) ? "not checked" : "not set") }),
      allowSelfAttestation
        ? h(
            doc,
            "span",
            { class: "attest" },
            h(doc, "input", { type: "checkbox", id: `attest-${provider}`, name: "self_attested", value: provider, checked: selfAttested.includes(provider), disabled: !entered.has(provider) }),
            h(doc, "label", { for: `attest-${provider}`, text: "My account has ZDR" }),
          )
        : null,
    ),
  );
}

export function table(doc, headings, rows, caption = null) {
  return h(
    doc,
    "table",
    {},
    caption ? h(doc, "caption", { text: caption }) : null,
    h(doc, "thead", {}, h(doc, "tr", {}, headings.map((text) => h(doc, "th", { scope: "col", text })))),
    h(doc, "tbody", {}, rows.map((cells) => h(doc, "tr", {}, cells.map((cell) => h(doc, "td", {}, cell))))),
  );
}
