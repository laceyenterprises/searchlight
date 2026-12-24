// Form state and request bodies. Nothing here decides whether an option is
// allowed: the desk's catalog and POST /v1/options/evaluate do that.

import { acknowledgementFields, acknowledgementsRequired } from "./gating.mjs";

// The desk's default per-run cap (rod.budgets.per_run_usd) when no user cap is known.
const DEFAULT_CAP_USD = 5;

function inOrder(order, values) {
  const chosen = new Set(values);
  return order.filter((value) => chosen.has(value));
}

// The desk's JSON has sorted keys; order levels by their setup counts.
export function diligenceLevels(catalog) {
  return Object.entries(catalog.diligence)
    .sort(([, a], [, b]) => a.min_setups - b.min_setups || a.max_setups - b.max_setups)
    .map(([level]) => level);
}

export function kitDefaults(catalog, form) {
  const kit = catalog.kits[form.kit] ?? {};
  const setups = [...(kit.defaults?.[form.diligence] ?? [])];
  const routes = setups.map((id) => catalog.setups[id]?.route).filter(Boolean);
  return {
    ...form,
    setups,
    routes: inOrder(catalog.routes, routes),
    sharing: kit.default_sharing ?? form.sharing,
    kitFields: {},
  };
}

export function initialForm(catalog) {
  const kit = Object.keys(catalog.kits)[0] ?? "";
  const cap = catalog.user?.per_run_usd ?? DEFAULT_CAP_USD;
  return kitDefaults(catalog, {
    kit,
    question: "",
    topic: false,
    topicId: "",
    kitFields: {},
    neverSend: "",
    routes: [],
    setups: [],
    diligence: diligenceLevels(catalog)[0] ?? "quick",
    publication: false,
    retention: catalog.retention[0] ?? "standard",
    keys: catalog.keys[0] ?? "host",
    sharing: "private",
    selfAttested: [],
    maxUsd: String(cap),
    draftId: null,
  });
}

export function toggled(values, value, on) {
  const rest = values.filter((item) => item !== value);
  return on ? [...rest, value] : rest;
}

// Apply one control change and return the next form state.
export function changed(catalog, form, name, value, on = true) {
  switch (name) {
    case "kit":
      return kitDefaults(catalog, { ...form, kit: value });
    case "routes":
      return { ...form, routes: inOrder(catalog.routes, toggled(form.routes, value, on)) };
    case "setups":
      return { ...form, setups: toggled(form.setups, value, on) };
    case "self_attested":
      return { ...form, selfAttested: toggled(form.selfAttested, value, on).sort() };
    case "publication_grade":
      return { ...form, publication: on };
    case "topic":
      return { ...form, topic: on, draftId: null };
    case "question":
      return { ...form, question: value, draftId: null };
    case "diligence":
    case "retention":
    case "keys":
    case "sharing":
      return { ...form, [name]: value };
    case "never_send":
      return { ...form, neverSend: value };
    case "max_usd":
      return { ...form, maxUsd: value };
    case "topic_id":
      return { ...form, topicId: value };
    default:
      if (name.startsWith("field:")) {
        return { ...form, kitFields: { ...form.kitFields, [name.slice(6)]: value } };
      }
      return form;
  }
}

export function lines(text) {
  return String(text)
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
}

export function terms(text) {
  return String(text)
    .split(/[\n,]/)
    .map((term) => term.trim())
    .filter(Boolean);
}

// An unreadable amount is sent as null so that the desk names the problem.
export function amount(text) {
  const value = String(text).trim().replace(/^\$/, "");
  return /^[0-9]+(\.[0-9]+)?$/.test(value) ? Number(value) : null;
}

export function kitFields(catalog, form) {
  const intake = catalog.kits[form.kit]?.intake ?? {};
  const fields = {};
  for (const key of Object.keys(intake)) {
    const value = String(form.kitFields[key] ?? "").trim();
    if (value) fields[key] = value;
  }
  return fields;
}

export function requestFromForm(catalog, form) {
  const fields = kitFields(catalog, form);
  const request = {
    schema: "rod-request/v1",
    kit: form.kit,
    input: form.draftId
      ? { topic_draft: form.draftId, kit_fields: fields }
      : { questions: form.topic ? [] : lines(form.question), kit_fields: fields },
    routes: [...form.routes],
    setups: [...form.setups],
    diligence: form.diligence,
    publication_grade: form.publication,
    retention: form.retention,
    keys: form.keys,
    sharing: form.sharing,
    never_send: terms(form.neverSend),
    budget: { max_usd: amount(form.maxUsd) },
  };
  if (form.keys === "byok" && form.retention === "zdr") {
    request.zdr_self_attested = [...form.selfAttested];
  }
  return request;
}

export function slug(text) {
  const value = String(text)
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+/, "")
    .slice(0, 48)
    .replace(/-+$/, "");
  return value || "topic";
}

export function topicDocument(form) {
  const context = String(form.question).trim();
  const title = context.split(/\r?\n/)[0].trim();
  return {
    topic: String(form.topicId).trim() || slug(title),
    title,
    context,
    never_send: terms(form.neverSend),
  };
}

// Keys travel only beside a request, only for the providers it names.
export function keysFor(providers, keys) {
  const chosen = {};
  for (const provider of providers) {
    const key = keys.get(provider);
    if (key) chosen[provider] = key;
  }
  return chosen;
}

export function missingKeys(providers, keys) {
  return providers.filter((provider) => !keys.get(provider));
}

export function expansionProviders(catalog, form) {
  return form.keys === "byok" && catalog.expansion ? [catalog.expansion.provider] : [];
}

export function expansionBody(catalog, form, keys, ticked = {}) {
  const body = {
    topic: topicDocument(form),
    request: {
      retention: form.retention,
      keys: form.keys,
      sharing: form.sharing,
      max_usd: catalog.expansion?.max_usd,
    },
  };
  if (form.keys === "byok") {
    body.byok = keysFor(expansionProviders(catalog, form), keys);
    if (form.retention === "zdr") body.zdr_self_attested = [...form.selfAttested];
  }
  if (acknowledgementsRequired(form.retention)) Object.assign(body, acknowledgementFields(ticked));
  return body;
}

// The confirm token is bound to the plan digest on the desk, so the plan
// itself is not echoed back.
export function launchBody(planned, keys, ticked = {}) {
  const plan = planned.plan;
  const body = { confirm_token: planned.confirm_token };
  if (plan.keys === "byok") body.byok = keysFor(planned.key_providers ?? [], keys);
  if (acknowledgementsRequired(plan.retention)) Object.assign(body, acknowledgementFields(ticked));
  return body;
}

export function resumeBody(record, providers, keys) {
  return record.keys === "byok" ? { byok: keysFor(providers, keys) } : {};
}

// Proposed questions from a topic draft awaiting review.
export function proposals(draft) {
  const reviewed = draft?.reviewed ?? draft?.topic;
  if (!reviewed) return [];
  const text = (question) => (typeof question === "string" ? question : question.text);
  return [
    ...(reviewed.questions ?? []).map((question) => ({ text: text(question), cluster: "", keep: true })),
    ...(reviewed.clusters ?? []).flatMap((cluster) =>
      (cluster.questions ?? []).map((question) => ({
        text: text(question),
        cluster: cluster.label ?? cluster.id ?? "",
        keep: true,
      })),
    ),
  ];
}

export function keptQuestions(rows) {
  return rows.filter((row) => row.keep).map((row) => String(row.text).trim()).filter(Boolean);
}
