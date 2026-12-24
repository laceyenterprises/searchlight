// Browser wiring for the research desk. State, BYOK keys included, lives in
// this module's memory only: nothing goes to browser storage or cookies.

import { createClient } from "./api.mjs";
import { h, replace } from "./dom.mjs";
import * as F from "./form.mjs";
import { acknowledgementsRequired, expansionGate, launchGate } from "./gating.mjs";
import { confirmView, formView, label, money, RETENTION_WARNINGS } from "./options.mjs";
import {
  acknowledgementBoxes,
  confirmNodes,
  estimateNode,
  formSections,
  intakeFields,
  isTerminal,
  keyRows,
  proposalTable,
  reasonList,
  reportNodes,
  runNodes,
  table,
  warningList,
} from "./render.mjs";
import { bundleDownloads, reportView } from "./report.mjs";

const doc = document;
const api = createClient({ fetch: (...args) => window.fetch(...args) });
const $ = (id) => doc.getElementById(id);
const SCREENS = ["new", "review", "confirm", "run", "report", "runs", "keys", "admin"];
const ROLES = ["researcher", "viewer", "admin"];

const state = {
  catalog: null,
  form: null,
  evaluation: null,
  evaluationError: null,
  sequence: 0,
  timer: null,
  // BYOK keys, by provider, in this tab's memory only.
  keys: new Map(),
  checks: new Map(),
  draft: null,
  rows: [],
  frozen: false,
  topicTimer: null,
  expansionTicked: {},
  confirmTicked: {},
  planned: null,
  confirmEvaluation: null,
  confirmErrors: [],
  busy: false,
  run: null,
  runTimer: null,
  runProviders: new Map(),
  runCaps: new Map(),
  admin: { providers: {}, changed: {} },
};

function say(text) {
  $("status").textContent = text;
}

function fail(error) {
  $("error").textContent = error instanceof Error ? error.message : String(error);
}

function clearError() {
  $("error").textContent = "";
}

const words = (value) => String(value ?? "").replace(/_/g, " ");

// Re-rendered controls keep keyboard focus when their id survives.
function keepFocus(render) {
  const id = doc.activeElement?.id;
  render();
  if (id && doc.activeElement?.id !== id) $(id)?.focus();
}

function show(name) {
  for (const screen of SCREENS) $(`screen-${screen}`).hidden = screen !== name;
  for (const button of doc.querySelectorAll("[data-screen]")) {
    if (button.dataset.screen === name) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (name !== "run") {
    clearTimeout(state.runTimer);
    state.runTimer = null;
  }
  $(`screen-${name}`).querySelector("h2")?.focus();
}

// Screen 1: new research.

function renderWho() {
  const user = state.catalog.user;
  $("who").textContent = user ? `Signed in: ${user.login} (${user.role})` : "Single-user desk";
  $("budget").textContent = user
    ? `Budget left: ${money(user.remaining_monthly_usd)} of ${money(user.monthly_usd)} this month · per-run cap ${money(user.per_run_usd)}`
    : "";
  $("nav-keys").hidden = !state.catalog.keys.includes("byok");
  $("nav-admin").hidden = user?.role !== "admin";
  $("nav-new").hidden = user?.role === "viewer";
}

function renderIntake() {
  replace(doc, $("intake"), intakeFields(doc, formView(state.catalog, null, state.form)));
}

function syncInputs() {
  const form = state.form;
  $("question").value = form.question;
  $("topic").checked = form.topic;
  $("never-send").value = form.neverSend;
  $("max-usd").value = form.maxUsd;
  $("topic-id").value = form.topicId;
}

function renderForm() {
  const form = state.form;
  const view = formView(state.catalog, state.evaluation, form);
  keepFocus(() => {
    for (const [id, node] of Object.entries(formSections(doc, view))) replace(doc, $(id), node);
  });
  $("question-reason").textContent = form.topic ? "" : view.inputReason ?? "";
  $("intake-reason").textContent = view.intakeReason ?? "";
  replace(
    doc,
    $("estimate"),
    form.topic && !form.draftId
      ? h(doc, "p", { class: "estimate", text: "The estimate follows once the questions are reviewed and frozen." })
      : estimateNode(doc, view.estimate, "Estimate pending."),
  );
  const reasons = state.evaluationError ? [state.evaluationError] : view.reasons;
  replace(doc, $("new-reasons"), reasonList(doc, reasons));
  const button = $("review");
  button.textContent = form.topic ? "Review questions →" : "Review →";
  button.disabled = form.topic ? !form.question.trim() : !(view.available && !state.evaluationError);
}

function scheduleEvaluate(delay = 250) {
  clearTimeout(state.timer);
  state.timer = setTimeout(evaluateNow, delay);
}

async function evaluateNow() {
  clearTimeout(state.timer);
  const sequence = ++state.sequence;
  const request = F.requestFromForm(state.catalog, state.form);
  try {
    const result = await api.post("/v1/options/evaluate", { request });
    if (sequence !== state.sequence) return;
    state.evaluation = result;
    state.evaluationError = null;
  } catch (error) {
    if (sequence !== state.sequence) return;
    state.evaluationError = error.message;
  }
  renderForm();
  if (!$("screen-review").hidden) renderReview();
}

function update(next) {
  state.form = next;
  renderForm();
  scheduleEvaluate();
}

function clearDraft() {
  clearTimeout(state.topicTimer);
  state.draft = null;
  state.rows = [];
  state.frozen = false;
  state.form = { ...state.form, draftId: null };
}

$("new-form").addEventListener("change", (event) => {
  const target = event.target;
  if (target.type !== "checkbox" && target.type !== "radio") return;
  if (target.name === "topic") {
    clearDraft();
    update(F.changed(state.catalog, state.form, "topic", null, target.checked));
    return;
  }
  update(F.changed(state.catalog, state.form, target.name, target.value, target.checked));
  if (target.name === "kit") renderIntake();
});

$("new-form").addEventListener("input", (event) => {
  const field = event.target.dataset?.field;
  if (!field) return;
  if (field === "question") clearDraft();
  update(F.changed(state.catalog, state.form, field, event.target.value));
});

// Screen 2: topic expansion and question review.

function renderReview() {
  const form = state.form;
  const topic = F.topicDocument(form);
  const record = state.draft?.record;
  $("topic-summary").textContent = `Topic: ${topic.title || "(empty)"}`;
  $("topic-id").placeholder = F.slug(topic.title);
  const provider = state.catalog.expansion?.provider;
  $("expansion-cap").textContent =
    `Expansion is one capped call before any plan or estimate: cap ${money(state.catalog.expansion?.max_usd)}, charged to your budget` +
    (form.keys === "byok" && provider ? ` and billed to your ${provider} key.` : ".");
  keepFocus(() =>
    replace(
      doc,
      $("expansion-acks"),
      acknowledgementsRequired(form.retention)
        ? [warningList(doc, RETENTION_WARNINGS), acknowledgementBoxes(doc, "expansion-ack", state.expansionTicked)]
        : null,
    ),
  );
  renderExpansionGate();
  const ready = Boolean(record && !record.reason && record.state !== "expanding");
  $("proposals").hidden = !ready;
  if (ready) renderReviewStatus();
}

function renderExpansionGate() {
  const form = state.form;
  const record = state.draft?.record;
  const gate = expansionGate({
    topic: form.question,
    retention: form.retention,
    ticked: state.expansionTicked,
    missing: F.missingKeys(F.expansionProviders(state.catalog, form), state.keys),
    busy: state.busy || record?.state === "expanding",
  });
  const expanded = Boolean(record && !record.reason);
  $("expand").disabled = !gate.enabled || expanded;
  replace(doc, $("expansion-reasons"), reasonList(doc, expanded ? [] : gate.reasons));
}

function renderProposalTable() {
  keepFocus(() => replace(doc, $("proposal-table"), proposalTable(doc, state.rows)));
}

function renderReviewStatus() {
  const record = state.draft.record;
  $("expansion-cost").textContent = `Expansion cost ${money(record.receipt?.cost_usd)} (charged)`;
  const evaluation = state.evaluation;
  const reasons = [];
  const estimate = [];
  if (!state.frozen) reasons.push("Freeze the questions to see the estimate.");
  else if (state.evaluationError) reasons.push(state.evaluationError);
  else if (evaluation) {
    const count = state.draft.document?.frozen_set?.questions?.length ?? 0;
    const setups = state.form.setups.length;
    estimate.push(
      h(doc, "p", { class: "summary", text: `${count} questions × ${setups} setups = ${count * setups} cells` }),
      estimateNode(doc, formView(state.catalog, evaluation, state.form).estimate, "Estimate pending."),
    );
    if (!evaluation.available) reasons.push(...evaluation.reasons);
  }
  replace(doc, $("frozen-estimate"), estimate);
  replace(doc, $("review-reasons"), reasonList(doc, reasons));
  $("review-next").disabled = !(state.frozen && evaluation?.available && !state.evaluationError);
}

async function expandTopic() {
  clearError();
  state.busy = true;
  renderExpansionGate();
  try {
    const record = await api.post(
      "/v1/topics",
      F.expansionBody(state.catalog, state.form, state.keys, state.expansionTicked),
    );
    state.draft = { record, document: null };
    say("Expanding the topic…");
    pollTopic(record.id);
  } catch (error) {
    fail(error);
  } finally {
    state.busy = false;
    renderReview();
  }
}

async function pollTopic(id) {
  clearTimeout(state.topicTimer);
  try {
    const result = await api.get(`/v1/topics/${id}`);
    if (state.draft?.record.id !== id) return;
    state.draft = { record: result, document: result };
    if (result.reason) {
      say("");
      fail(`The topic expansion failed (${words(result.reason)}).`);
    } else if (result.state === "expanding") {
      state.topicTimer = setTimeout(() => pollTopic(id), 1000);
    } else {
      state.rows = F.proposals(result);
      state.frozen = result.state === "frozen";
      say("Review the proposed questions.");
      renderProposalTable();
    }
  } catch (error) {
    fail(error);
  }
  renderReview();
}

async function freezeQuestions() {
  clearError();
  const id = state.draft.record.id;
  try {
    const result = await api.post(`/v1/topics/${id}/questions`, { questions: F.keptQuestions(state.rows) });
    state.draft = { record: result, document: result };
    state.frozen = true;
    state.form = { ...state.form, draftId: id };
    say(`Frozen ${result.frozen_set?.questions?.length ?? 0} questions.`);
    await evaluateNow();
  } catch (error) {
    fail(error);
  }
  renderReview();
}

$("proposal-table").addEventListener("input", (event) => {
  const index = event.target.dataset?.question;
  if (index === undefined) return;
  state.rows[Number(index)].text = event.target.value;
  state.frozen = false;
  renderReviewStatus();
});

$("proposal-table").addEventListener("change", (event) => {
  const index = event.target.dataset?.keep;
  if (index === undefined) return;
  state.rows[Number(index)].keep = event.target.checked;
  state.frozen = false;
  renderReviewStatus();
});

$("expansion-acks").addEventListener("change", (event) => {
  const field = event.target.dataset?.ack;
  if (!field) return;
  state.expansionTicked = { ...state.expansionTicked, [field]: event.target.checked };
  renderExpansionGate();
});

$("topic-id").addEventListener("input", (event) => {
  state.form = F.changed(state.catalog, state.form, "topic_id", event.target.value);
});

// Screen 3: confirm and launch.

async function openConfirm() {
  clearError();
  state.planned = null;
  state.confirmEvaluation = null;
  state.confirmErrors = [];
  state.confirmTicked = {};
  show("confirm");
  renderConfirm();
  say("Planning…");
  const request = F.requestFromForm(state.catalog, state.form);
  const [planned, evaluation] = await Promise.allSettled([
    api.post("/v1/plans", { request }),
    api.post("/v1/options/evaluate", { request }),
  ]);
  if (planned.status === "fulfilled") state.planned = planned.value;
  else state.confirmErrors.push(planned.reason.message);
  if (evaluation.status === "fulfilled") state.confirmEvaluation = evaluation.value;
  else state.confirmErrors.push(evaluation.reason.message);
  say("");
  renderConfirm();
}

function renderConfirm() {
  const planned = state.planned;
  replace(
    doc,
    $("confirm-body"),
    planned
      ? confirmNodes(doc, confirmView(state.catalog, state.confirmEvaluation, planned, state.form))
      : h(doc, "p", { text: state.confirmErrors.length ? "The desk did not plan this request." : "Planning…" }),
  );
  replace(
    doc,
    $("confirm-acks"),
    planned && acknowledgementsRequired(planned.plan.retention)
      ? acknowledgementBoxes(doc, "launch-ack", state.confirmTicked)
      : null,
  );
  renderLaunchGate();
}

function renderLaunchGate() {
  const planned = state.planned;
  const gate = launchGate({
    evaluation: state.confirmEvaluation,
    planned,
    retention: planned?.plan.retention ?? state.form.retention,
    ticked: state.confirmTicked,
    missing: planned ? F.missingKeys(planned.key_providers ?? [], state.keys) : [],
    errors: state.confirmErrors,
    busy: state.busy,
  });
  $("launch").disabled = !gate.enabled;
  replace(doc, $("launch-reasons"), reasonList(doc, gate.reasons));
}

$("confirm-acks").addEventListener("change", (event) => {
  const field = event.target.dataset?.ack;
  if (!field) return;
  state.confirmTicked = { ...state.confirmTicked, [field]: event.target.checked };
  renderLaunchGate();
});

async function launch() {
  const planned = state.planned;
  if (!planned) return;
  clearError();
  state.busy = true;
  renderLaunchGate();
  try {
    const record = await api.post("/v1/runs", F.launchBody(planned, state.keys, state.confirmTicked));
    state.runProviders.set(record.id, planned.key_providers ?? []);
    state.runCaps.set(record.id, planned.plan.caps.max_usd);
    // The confirmation admits one run.
    state.planned = null;
    state.busy = false;
    openRun(record.id, record);
  } catch (error) {
    state.busy = false;
    fail(error);
    renderLaunchGate();
  }
}

// Screen 4: run progress.

function openRun(id, record = null) {
  clearError();
  state.run = record ?? { id };
  show("run");
  renderRun();
  pollRun(id);
}

async function pollRun(id) {
  clearTimeout(state.runTimer);
  try {
    const record = await api.get(`/v1/runs/${id}`);
    if (state.run?.id !== id) return;
    state.run = record;
    renderRun();
    if (!isTerminal(record) && !$("screen-run").hidden) {
      state.runTimer = setTimeout(() => pollRun(id), 2000);
    }
  } catch (error) {
    fail(error);
  }
}

function renderRun() {
  const record = state.run;
  $("run-heading").textContent = `Run ${record.id.slice(0, 8)}${record.publication_grade ? " · Publication grade" : ""}`;
  keepFocus(() =>
    replace(
      doc,
      $("run-body"),
      record.state ? runNodes(doc, record, { cap: state.runCaps.get(record.id) ?? null }) : h(doc, "p", { text: "Loading…" }),
    ),
  );
}

async function runAction(action) {
  const record = state.run;
  const path = `/v1/runs/${record.id}`;
  clearError();
  try {
    if (action === "cancel-run") state.run = await api.post(`${path}/cancel`, {});
    else if (action === "resume-run") {
      const providers = state.runProviders.get(record.id) ?? [...state.keys.keys()];
      if (record.keys === "byok" && (!providers.length || F.missingKeys(providers, state.keys).length)) {
        fail("Enter your keys on the Keys screen, then resume the run.");
        return;
      }
      state.run = await api.post(`${path}/resume`, F.resumeBody(record, providers, state.keys));
    } else if (action === "toggle-sharing") {
      state.run = await api.patch(`${path}/sharing`, { sharing: record.sharing === "team" ? "private" : "team" });
    } else if (action === "discard-report") {
      await api.post(`${path}/discard`, {});
      say("The report was discarded.");
    } else if (action === "open-report") {
      openReport(record.id);
      return;
    }
    renderRun();
    pollRun(record.id);
  } catch (error) {
    fail(error);
  }
}

// Screen 5: report and grade card.

function save(content, type, filename) {
  const url = URL.createObjectURL(new Blob([content], { type }));
  const anchor = doc.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  doc.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

async function openReport(id) {
  clearError();
  show("report");
  replace(doc, $("downloads"));
  replace(doc, $("report-body"), h(doc, "p", { text: "Loading…" }));
  try {
    // One read: every download below is cut from these bytes.
    const text = await api.get(`/v1/runs/${id}/report?format=bundle`, { text: true });
    const view = reportView(JSON.parse(text).json);
    const name = `report-${id.slice(0, 8)}`;
    replace(
      doc,
      $("downloads"),
      bundleDownloads(text, name).map((file) =>
        h(doc, "button", { type: "button", text: file.label, on: { click: () => save(file.content, file.type, file.filename) } }),
      ),
      view.evidencePack
        ? h(doc, "button", { type: "button", text: "Evidence pack", on: { click: () => evidencePack(id) } })
        : null,
    );
    replace(doc, $("report-body"), reportNodes(doc, view));
  } catch (error) {
    replace(doc, $("report-body"));
    fail(error);
  }
}

async function evidencePack(id) {
  try {
    const text = await api.get(`/v1/runs/${id}/evidence`, { text: true });
    save(text, "application/json", `evidence-${id.slice(0, 8)}.json`);
  } catch (error) {
    fail(error);
  }
}

// Runs list.

async function openRuns() {
  clearError();
  show("runs");
  try {
    const { runs } = await api.get("/v1/runs");
    replace(
      doc,
      $("runs-body"),
      runs.length
        ? table(
            doc,
            ["Created", "Run", "State", "Retention", "Sharing", "Setups", "Spend", ""],
            runs.map((record) => [
              record.created_at ?? "",
              record.id.slice(0, 8),
              [record.state, record.reason ? `(${words(record.reason)})` : ""].join(" "),
              label("retention", record.retention),
              label("sharing", record.sharing),
              (record.receipt?.setups ?? []).join(", "),
              money(record.spend_usd),
              h(doc, "button", { type: "button", text: "Open", "aria-label": `Open run ${record.id.slice(0, 8)}`, on: { click: () => openRun(record.id) } }),
            ]),
          )
        : h(doc, "p", { text: "No runs yet." }),
    );
  } catch (error) {
    fail(error);
  }
}

// Screen 6: keys.

function renderKeys() {
  const allow = state.catalog.byok_self_attestation === true;
  keepFocus(() =>
    replace(
      doc,
      $("key-rows"),
      keyRows(doc, state.catalog.key_providers ?? [], {
        entered: state.keys,
        checks: state.checks,
        selfAttested: state.form.selfAttested,
        allowSelfAttestation: allow,
      }),
    ),
  );
  $("self-attest-note").hidden = !allow;
}

$("key-rows").addEventListener("input", (event) => {
  const provider = event.target.dataset?.key;
  if (!provider) return;
  const value = event.target.value;
  if (value) state.keys.set(provider, value);
  else state.keys.delete(provider);
  state.checks.delete(provider);
  const status = event.target.nextElementSibling;
  if (status) status.textContent = value ? "not checked" : "not set";
});

$("key-rows").addEventListener("change", (event) => {
  if (event.target.name !== "self_attested") return;
  update(F.changed(state.catalog, state.form, "self_attested", event.target.value, event.target.checked));
});

async function checkKeys() {
  clearError();
  say("Checking keys…");
  for (const [provider, key] of state.keys) {
    try {
      const result = await api.post("/v1/keys/check", { provider, key });
      state.checks.set(provider, result.ok ? "✓ checked" : `✗ ${words(result.reason)}`);
    } catch (error) {
      state.checks.set(provider, `✗ ${error.message}`);
    }
  }
  say("");
  renderKeys();
}

function forgetKeys() {
  state.keys.clear();
  state.checks.clear();
  renderKeys();
  say("Keys forgotten.");
}

window.addEventListener("pagehide", () => state.keys.clear());

// Screen 7: admin.

const amountOrNull = (text) => (String(text).trim() ? F.amount(text) : undefined);

async function openAdmin() {
  clearError();
  show("admin");
  const select = $("zdr-provider");
  replace(doc, select, (state.catalog.key_providers ?? []).map((provider) => h(doc, "option", { value: provider, text: provider })));
  const [users, providers, attestations, models, audit] = await Promise.allSettled(
    ["users", "providers", "zdr-attestations", "models", "audit"].map((resource) => api.get(`/v1/admin/${resource}`)),
  );
  for (const result of [users, providers, attestations, models, audit]) {
    if (result.status === "rejected") fail(result.reason);
  }
  if (users.status === "fulfilled") renderUsers(users.value.users);
  if (providers.status === "fulfilled") renderProviders(providers.value);
  if (attestations.status === "fulfilled") renderAttestations(attestations.value);
  if (models.status === "fulfilled") renderModels(models.value);
  if (audit.status === "fulfilled") renderAudit(audit.value.audit);
}

function renderUsers(users) {
  replace(
    doc,
    $("admin-users"),
    table(
      doc,
      ["Login", "Role", "Monthly USD", "Per-run USD", "Spent this month", ""],
      users.map((user, index) => [
        user.login,
        h(
          doc,
          "select",
          { id: `user-role-${index}`, "aria-label": `Role for ${user.login}` },
          ROLES.map((role) => h(doc, "option", { value: role, text: role, selected: role === user.role })),
        ),
        h(doc, "input", { id: `user-monthly-${index}`, type: "text", inputmode: "decimal", value: user.monthly_usd, "aria-label": `Monthly USD for ${user.login}` }),
        h(doc, "input", { id: `user-per-run-${index}`, type: "text", inputmode: "decimal", value: user.per_run_usd, "aria-label": `Per-run USD for ${user.login}` }),
        `${money(user.spent_usd?.host_list_price)} team list price · ${money(user.spent_usd?.byok_metered)} own keys · ${money(user.reserved_usd)} reserved`,
        h(doc, "button", {
          type: "button",
          text: "Save",
          "aria-label": `Save ${user.login}`,
          on: {
            click: () =>
              adminChange(() =>
                api.patch(`/v1/admin/users/${encodeURIComponent(user.login)}`, {
                  role: $(`user-role-${index}`).value,
                  monthly_usd: F.amount($(`user-monthly-${index}`).value),
                  per_run_usd: F.amount($(`user-per-run-${index}`).value),
                }),
              ),
          },
        }),
      ]),
    ),
  );
}

function renderProviders(values) {
  state.admin = { providers: values, changed: {} };
  replace(
    doc,
    $("admin-providers"),
    h(
      doc,
      "div",
      { class: "provider-switches", role: "group", "aria-label": "Provider availability" },
      Object.entries(values).map(([provider, enabled]) =>
        h(
          doc,
          "div",
          { class: "option" },
          h(doc, "input", {
            type: "checkbox",
            id: `provider-${provider}`,
            checked: enabled,
            on: { change: (event) => (state.admin.changed[provider] = event.target.checked) },
          }),
          h(doc, "label", { for: `provider-${provider}`, text: provider }),
        ),
      ),
    ),
  );
}

function renderAttestations(status) {
  replace(
    doc,
    $("admin-zdr"),
    status.attestations.length
      ? table(
          doc,
          ["Provider", "Host account", "Attested", "Note", ""],
          status.attestations.map((row) => [
            row.provider,
            row.account,
            `${row.attested_at} by ${row.attested_by}${row.revoked ? " (revoked)" : ""}`,
            row.note ?? "",
            row.revoked
              ? ""
              : h(doc, "button", {
                  type: "button",
                  text: "Revoke",
                  "aria-label": `Revoke ${row.provider} ${row.account}`,
                  on: { click: () => adminChange(() => api.del("/v1/admin/zdr-attestations", { provider: row.provider, account: row.account })) },
                }),
          ]),
        )
      : h(doc, "p", { text: "No team-account attestations." }),
    h(doc, "p", {
      class: "hint",
      text: `BYOK self-attestation: ${status.byok_self_attestation ? "on" : "off"} (set in the desk config; read only).`,
    }),
  );
}

function renderModels(models) {
  const rows = Object.entries(models).flatMap(([role, classes]) =>
    Object.entries(classes).map(([name, model]) => [role, name, model]),
  );
  replace(
    doc,
    $("admin-models"),
    rows.length ? table(doc, ["Role", "Worker class", "Model"], rows) : h(doc, "p", { text: "No model defaults set." }),
  );
}

function renderAudit(entries) {
  replace(
    doc,
    $("admin-audit"),
    table(
      doc,
      ["When", "User", "Action", "Target", "Plan", "Cost"],
      entries.map((entry) => [
        entry.recorded_at,
        entry.user,
        entry.action,
        entry.target ?? "",
        entry.plan_digest ? entry.plan_digest.slice(0, 8) : "",
        entry.cost_usd === null || entry.cost_usd === undefined ? "" : money(entry.cost_usd),
      ]),
    ),
  );
}

// Clears the named text fields once the desk accepts the change.
async function adminChange(change, cleared = []) {
  clearError();
  try {
    await change();
    for (const id of cleared) $(id).value = "";
    say("Saved.");
    await openAdmin();
  } catch (error) {
    fail(error);
  }
}

function addUser() {
  const body = { login: $("new-login").value.trim(), role: $("new-role").value };
  const monthly = amountOrNull($("new-monthly").value);
  const perRun = amountOrNull($("new-per-run").value);
  if (monthly !== undefined) body.monthly_usd = monthly;
  if (perRun !== undefined) body.per_run_usd = perRun;
  adminChange(() => api.post("/v1/admin/users", body), ["new-login", "new-monthly", "new-per-run"]);
}

function addAttestation() {
  const body = {
    provider: $("zdr-provider").value,
    account: $("zdr-account").value.trim(),
    note: $("zdr-note").value.trim(),
  };
  const credential = $("zdr-credential").value.trim();
  if (credential) body.credential = credential;
  adminChange(() => api.post("/v1/admin/zdr-attestations", body), ["zdr-account", "zdr-credential", "zdr-note"]);
}

function addModel() {
  const role = $("model-role").value.trim();
  const name = $("model-class").value.trim();
  adminChange(
    () => api.patch("/v1/admin/models", { [role]: { [name]: $("model-id").value.trim() } }),
    ["model-role", "model-class", "model-id"],
  );
}

// Navigation and actions.

const ACTIONS = {
  review: () => {
    if (!state.form.topic) return openConfirm();
    show("review");
    return renderReview();
  },
  "back-new": () => show("new"),
  expand: expandTopic,
  "add-question": () => {
    state.rows.push({ text: "", cluster: "", keep: true });
    state.frozen = false;
    renderProposalTable();
    renderReviewStatus();
    $(`question-${state.rows.length - 1}`)?.focus();
  },
  freeze: freezeQuestions,
  confirm: openConfirm,
  launch,
  "refresh-runs": openRuns,
  "check-keys": checkKeys,
  "forget-keys": forgetKeys,
  "save-providers": () => adminChange(() => api.patch("/v1/admin/providers", state.admin.changed)),
  "add-user": addUser,
  "add-attestation": addAttestation,
  "add-model": addModel,
};

const NAVIGATION = {
  new: () => show("new"),
  runs: openRuns,
  keys: () => {
    show("keys");
    renderKeys();
  },
  admin: openAdmin,
};

doc.addEventListener("click", (event) => {
  const button = event.target.closest?.("button");
  if (!button || button.disabled) return;
  if (button.dataset.screen) NAVIGATION[button.dataset.screen]?.();
  else if (button.closest("#run-body") && button.dataset.action) runAction(button.dataset.action);
  else if (button.dataset.action) ACTIONS[button.dataset.action]?.();
});

async function start() {
  try {
    state.catalog = await api.get("/v1/catalog");
  } catch (error) {
    fail(error);
    $("new-form").hidden = true;
    return;
  }
  state.form = F.initialForm(state.catalog);
  renderWho();
  syncInputs();
  renderIntake();
  renderForm();
  if (state.catalog.user?.role === "viewer") openRuns();
  await evaluateNow();
}

start();
