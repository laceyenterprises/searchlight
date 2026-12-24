// Option rendering as plain data. Which options exist comes from /v1/catalog;
// whether each one is available, and why not, comes from evaluate. The page
// adds labels and display order only.

import { diligenceLevels } from "./form.mjs";

export const TEXT = Object.freeze({
  routes: {
    endpoint: ["Research endpoint", "vendor research APIs write the report"],
    search_writer: ["Search + writer", "search APIs, then our writer model"],
    agent: ["Agent", "a vendor agent searches and writes (slowest)"],
  },
  diligence: {
    quick: ["Quick answer", "cited answer, no checking"],
    cited: ["Cited report", "a second model checks each citation"],
    verified: ["Verified report", "claims page-verified; agreement graded"],
  },
  retention: { standard: "Standard", no_capture: "No capture", zdr: "Zero data retention" },
  keys: { host: "Team accounts", byok: "My own keys" },
  sharing: { private: "Only me", team: "My team" },
});

// Display order for request-schema values; the desk sends sorted keys.
const ORDER = { retention: ["standard", "no_capture", "zdr"], keys: ["host", "byok"], sharing: ["private", "team"] };

function ordered(group, values) {
  const order = ORDER[group] ?? [];
  const rank = (value) => (order.includes(value) ? order.indexOf(value) : order.length);
  return [...values].sort((a, b) => rank(a) - rank(b));
}

export function label(group, value) {
  const text = TEXT[group]?.[value];
  return Array.isArray(text) ? text[0] : text ?? value;
}

const small = (value) => typeof value === "number" && value > 0 && value < 0.01;

export function money(value, places = small(value) ? 4 : 2) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "unpriced";
  return `$${value.toFixed(places)}`;
}

export function moneyRange(low, high) {
  const places = small(low) || small(high) ? 4 : 2;
  const [from, to] = [money(low, places), money(high, places)];
  return from === to ? from : `${from} – ${to}`;
}

function setupCount(min, max) {
  if (min === max) return `exactly ${min} setup${min === 1 ? "" : "s"}`;
  return `${min}–${max} setups`;
}

// Every distinct provider ZDR basis label evaluate returned for an option.
export function basisLabel(option) {
  if (!option) return null;
  const labels = [option.zdr?.label, ...Object.values(option.zdr_routes ?? {}).map((route) => route?.label)];
  const distinct = [...new Set(labels.filter((value) => typeof value === "string" && value))];
  return distinct.length ? distinct.join(" · ") : null;
}

export function row({ group, value, text, detail = null, checked = false, option = null, kind = "checkbox" }) {
  const available = option ? option.available === true : true;
  return {
    group,
    value,
    label: text,
    detail,
    checked,
    kind,
    available,
    reason: available ? null : option.reason ?? "Unavailable.",
    // A selected option stays enabled so that it can be cleared.
    disabled: !available && !checked,
    basis: basisLabel(option),
  };
}

function price(setup) {
  if (!setup) return null;
  if (!setup.priced) return "unpriced";
  return `${moneyRange(setup.collection_low_usd, setup.collection_high_usd)} per question`;
}

function kitRoutes(catalog, kit, route) {
  const offered = kit?.routes?.[route];
  const setups = offered
    ? offered.setups ?? []
    : Object.keys(catalog.setups).filter((id) => catalog.setups[id].route === route && (kit?.setups ?? [id]).includes(id));
  const data = Object.values(offered?.data_sources ?? {});
  return { setups, data };
}

function setupOption(catalog, evaluation, id) {
  return evaluation?.setups?.[id] ?? catalog.setups[id] ?? { available: false, reason: "This setup is not offered by the deployment." };
}

export function formView(catalog, evaluation, form) {
  const kit = catalog.kits[form.kit];
  const ev = evaluation ?? {};
  const choices = (group, fallback) =>
    ordered(group, Object.keys(ev[group] ?? Object.fromEntries(fallback.map((value) => [value, null]))));
  const providers = [];
  const data = [];
  const seen = new Set();
  for (const route of catalog.routes) {
    const offered = kitRoutes(catalog, kit, route);
    const dataProfiles = new Set(offered.data.map((source) => source.profile));
    const rows = [];
    for (const id of offered.setups) {
      if (dataProfiles.has(id) || seen.has(id)) continue;
      seen.add(id);
      rows.push(
        row({
          group: "setups",
          value: id,
          text: id,
          detail: [catalog.setups[id]?.provider, price(catalog.setups[id])].filter(Boolean).join(" · "),
          checked: form.setups.includes(id),
          option: setupOption(catalog, evaluation, id),
        }),
      );
    }
    for (const source of offered.data) {
      if (seen.has(source.profile)) continue;
      seen.add(source.profile);
      data.push(
        row({
          group: "setups",
          value: source.profile,
          text: `${source.label} (kit)`,
          detail: [source.profile, price(catalog.setups[source.profile])].filter(Boolean).join(" · "),
          checked: form.setups.includes(source.profile),
          option: setupOption(catalog, evaluation, source.profile),
        }),
      );
    }
    providers.push({ route, label: label("routes", route), rows });
  }
  const publication = ev.publication_grade;
  const kitDecision = ev.kits?.[form.kit];
  return {
    kits: Object.entries(catalog.kits).map(([id, spec]) =>
      // Evaluate checks the entered intake fields against every kit; only
      // the selected kit's answer is about this form.
      row({ group: "kit", value: id, text: spec.label ?? id, checked: id === form.kit, kind: "radio" }),
    ),
    intake: Object.entries(kit?.intake ?? {}).map(([key, spec]) => ({
      key,
      label: spec.label ?? key,
      type: spec.type === "date" ? "date" : "text",
      required: spec.required === true,
      value: form.kitFields[key] ?? "",
    })),
    intakeReason: kitDecision && kitDecision.available !== true ? kitDecision.reason : null,
    inputReason: ev.input && ev.input.available !== true ? ev.input.reason : null,
    routes: catalog.routes.map((route) =>
      row({
        group: "routes",
        value: route,
        text: label("routes", route),
        detail: TEXT.routes[route]?.[1] ?? null,
        checked: form.routes.includes(route),
        option: ev.routes?.[route],
      }),
    ),
    providers,
    data,
    diligence: diligenceLevels(catalog).map((level) => {
      const limits = catalog.diligence[level];
      return row({
        group: "diligence",
        value: level,
        text: label("diligence", level),
        detail: [setupCount(limits.min_setups, limits.max_setups), TEXT.diligence[level]?.[1]].filter(Boolean).join("; "),
        checked: form.diligence === level,
        option: ev.diligence?.[level],
        kind: "radio",
      });
    }),
    publication: row({
      group: "publication_grade",
      value: "publication_grade",
      text: "Publication grade",
      detail: ["two-judge rubric, evidence pack, receipt", publication?.grade_card].filter(Boolean).join("; "),
      checked: form.publication,
      option: publication,
    }),
    retention: choices("retention", catalog.retention).map((mode) =>
      row({ group: "retention", value: mode, text: label("retention", mode), checked: form.retention === mode, option: ev.retention?.[mode], kind: "radio" }),
    ),
    keys: choices("keys", catalog.keys).map((mode) =>
      row({ group: "keys", value: mode, text: label("keys", mode), checked: form.keys === mode, option: ev.keys?.[mode], kind: "radio" }),
    ),
    sharing: choices("sharing", ["private", "team"]).map((mode) =>
      row({ group: "sharing", value: mode, text: label("sharing", mode), checked: form.sharing === mode, option: ev.sharing?.[mode], kind: "radio" }),
    ),
    estimate: estimateText(ev.estimate, ev.planned_model_calls),
    budgetReason: ev.budget && ev.budget.available !== true ? ev.budget.reason : null,
    reasons: ev.reasons ?? [],
    available: ev.available === true,
  };
}

// Every option row in a form view, for rendering checks.
export function allRows(view) {
  return [
    ...view.kits,
    ...view.routes,
    ...view.providers.flatMap((group) => group.rows),
    ...view.data,
    ...view.diligence,
    view.publication,
    ...view.retention,
    ...view.keys,
    ...view.sharing,
  ];
}

export function estimateText(estimate, calls = null) {
  if (!estimate) return null;
  let range;
  if (estimate.low_usd !== null && estimate.low_usd !== undefined && estimate.high_usd !== null && estimate.high_usd !== undefined) {
    range = moneyRange(estimate.low_usd, estimate.high_usd);
  } else if (typeof estimate.known_high_usd === "number") {
    range = `${moneyRange(estimate.known_low_usd, estimate.known_high_usd)} for priced work`;
  } else {
    range = "unpriced";
  }
  const notes = [];
  if (estimate.high_is_modeled_upper_bound) notes.push("the high end is an upper bound where long-context rates may apply");
  if (estimate.unpriced_setups?.length) notes.push(`unpriced setups: ${estimate.unpriced_setups.join(", ")}`);
  if (estimate.unpriced_steps?.length) notes.push(`unpriced steps: ${estimate.unpriced_steps.join(", ")}`);
  if (typeof calls === "number") notes.push(`model calls ≤ ${calls}`);
  return { range, notes };
}

export const RETENTION_WARNINGS = Object.freeze([
  "Searchlight will keep no copy of the pages it reads or the report.",
  "This run cannot be reproduced, re-graded, audited or shared later.",
  "The report is kept for one hour after the run, then wiped.",
  "If the desk restarts during the run, the run is lost.",
]);

// Screen 3. `evaluation` is evaluate's answer for the final request; the plan
// carries its own copy, used when the separate answer is missing.
export function confirmView(catalog, evaluation, planned, form) {
  const plan = planned.plan;
  const decision = evaluation ?? plan.compatibility ?? {};
  const setups = [...new Set(plan.cells.map((cell) => cell.arm_id))];
  const questions = plan.frozen_set?.questions?.length ?? 0;
  const diligence = label("diligence", plan.diligence) + (plan.publication_grade ? " + Publication grade" : "");
  const kit = catalog.kits[plan.kit]?.label ?? plan.kit;
  const providers = [
    ...setups.map((id) => ({ name: id, basis: basisLabel(decision.setups?.[id]) })),
    ...plan.steps
      .filter((step) => step.model)
      .map((step) => ({
        name: `${step.id}: ${step.model} (${step.provider})`,
        basis: basisLabel(decision.models?.[step.id]),
      })),
  ];
  const unavailable = new Map();
  const offered = new Set(form.routes);
  for (const [id, option] of Object.entries(decision.setups ?? {})) {
    const inKit = (catalog.kits[plan.kit]?.setups ?? [id]).includes(id);
    if (!inKit || option.available === true || !offered.has(option.route)) continue;
    unavailable.set(option.reason, [...(unavailable.get(option.reason) ?? []), id]);
  }
  const estimate = estimateText(planned.estimate, plan.planned_model_calls);
  return {
    summary: [kit, diligence, `${questions} question${questions === 1 ? "" : "s"}`, `${setups.length} setup${setups.length === 1 ? "" : "s"}`, label("keys", plan.keys)].join(" · "),
    setups,
    retention: label("retention", plan.retention),
    sharing: label("sharing", plan.sharing),
    warnings: plan.retention === "standard" ? [] : [...RETENTION_WARNINGS],
    zdr: plan.retention === "zdr",
    providers,
    unavailable: [...unavailable].map(([reason, ids]) => ({ reason, setups: ids.sort() })),
    byokNote: plan.retention === "zdr" && plan.keys === "byok" ? "Team-account attestations by an admin never cover your own keys." : null,
    estimate,
    billing: plan.keys === "byok" ? "billed to your keys" : "list price",
    cap: money(plan.caps.max_usd),
    keyProviders: planned.key_providers ?? [],
  };
}
