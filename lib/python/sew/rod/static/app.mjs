// Browser wiring for the research desk. BYOK keys and research content stay
// in memory. Only the pending launch identifiers survive a reload.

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
const TOPIC_POLL_MS = 1000;
const RUN_POLL_MS = 2000;
const MAX_POLL_RETRY_MS = 10000;
const CHECKING_KEYS = "Checking keys…";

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
  draftRevision: 0,
  freezePending: false,
  expansionPending: false,
  expansionAdmissions: new Map(),
  expansionNotice: "",
  topicTimer: null,
  expansionTicked: {},
  confirmTicked: {},
  confirmSequence: 0,
  planning: false,
  planned: null,
  confirmEvaluation: null,
  confirmErrors: [],
  busy: false,
  launchAttempt: null,
  pendingRecovery: null,
  launchStorageReady: false,
  run: null,
  runTimer: null,
  runPollSequence: 0,
  runSelection: 0,
  runCaps: new Map(),
  runsSequence: 0,
  reportSequence: 0,
  reportTimer: null,
  researchRevision: 0,
  attestationRevision: 0,
  admin: { providers: {}, changed: {} },
  adminRefreshSequence: 0,
  errorSource: null,
};

function say(text) {
  $("status").textContent = text;
}

function fail(error, source = null) {
  state.errorSource = source;
  $("error").textContent = error instanceof Error ? error.message : String(error);
}

function clearError(source = null) {
  if (source && state.errorSource !== source) return;
  state.errorSource = null;
  $("error").textContent = "";
}

const words = (value) => String(value ?? "").replace(/_/g, " ");

function retryablePollError(error) {
  if (error instanceof SyntaxError) return true;
  // A failed response body read can throw a TypeError after fetch has resolved.
  return error instanceof TypeError || error.status === 0 || (error.status >= 500 && error.status < 600);
}

function admissionKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)),
    (byte) => byte.toString(16).padStart(2, "0")).join("");
}

// Re-rendered controls keep keyboard focus when their id survives.
function keepFocus(render) {
  const id = doc.activeElement?.id;
  render();
  if (id && doc.activeElement?.id !== id) $(id)?.focus();
}

function show(name) {
  if (name !== "confirm" && !$("screen-confirm").hidden) {
    state.confirmSequence += 1;
    state.planning = false;
    if ($("status").textContent === "Planning…") say("");
  }
  if (name !== "runs" && !$("screen-runs").hidden) state.runsSequence += 1;
  if (name !== "report" && !$("screen-report").hidden) clearReport();
  for (const screen of SCREENS) $(`screen-${screen}`).hidden = screen !== name;
  for (const button of doc.querySelectorAll("[data-screen]")) {
    if (button.dataset.screen === name) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (name !== "run") {
    clearTimeout(state.runTimer);
    state.runTimer = null;
    clearError("run-poll");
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

function invalidateEvaluation() {
  state.sequence += 1;
  state.evaluation = null;
  state.evaluationError = null;
}

async function evaluateNow() {
  clearTimeout(state.timer);
  if (state.catalog.user?.role === "viewer") return;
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

function expansionIdentity(form) {
  const { topic, request } = F.expansionBody(state.catalog, form, new Map());
  return JSON.stringify([topic, request]);
}

function update(next) {
  if (state.form.retention !== next.retention || state.form.keys !== next.keys) {
    state.expansionTicked = {};
    if (state.draft || state.expansionPending) {
      clearDraft("Expand this topic again with the selected retention and key settings.");
      next = { ...next, draftId: null };
    }
  } else if ((state.draft || state.expansionPending || Object.keys(state.expansionTicked).length) &&
      expansionIdentity(state.form) !== expansionIdentity(next)) {
    clearDraft();
    next = { ...next, draftId: null };
  }
  state.form = next;
  researchEdited();
  invalidateEvaluation();
  renderForm();
  scheduleEvaluate();
}

function researchEdited() {
  state.researchRevision += 1;
  if (state.form.selfAttested.length) state.form = { ...state.form, selfAttested: [] };
}

function invalidateFreeze() {
  state.draftRevision += 1;
  state.form = { ...state.form, draftId: null };
  invalidateEvaluation();
}

function clearDraft(notice = "") {
  clearTimeout(state.topicTimer);
  clearError("topic-poll");
  if (state.draft || state.expansionPending) say("");
  state.draft = null;
  state.rows = [];
  state.freezePending = false;
  state.expansionPending = false;
  state.expansionNotice = notice;
  state.expansionTicked = {};
  invalidateFreeze();
}

function expireDraft() {
  state.expansionAdmissions.delete(expansionIdentity(state.form));
  clearDraft("This topic draft expired or is unavailable. Expand the topic again.");
  renderForm();
  renderReview();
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
    busy: state.expansionPending || (record?.state === "expanding" && !record.reason),
  });
  const expanded = Boolean(record && !record.reason);
  $("expand").disabled = !gate.enabled || expanded;
  const reasons = state.expansionNotice ? [state.expansionNotice, ...gate.reasons] : gate.reasons;
  replace(doc, $("expansion-reasons"), reasonList(doc, expanded ? [] : reasons));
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
  const frozen = Boolean(state.form.draftId);
  if (state.freezePending) reasons.push("Freezing the questions…");
  else if (!frozen) reasons.push("Freeze the questions to see the estimate.");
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
  $("freeze-questions").disabled = state.freezePending;
  $("review-next").disabled = !(frozen && evaluation?.available && !state.evaluationError);
}

function attachDraft(record) {
  state.draft = { record, document: null };
  say("Expanding the topic…");
  pollTopic(record.id);
}

async function expandTopic() {
  if (state.expansionPending || (state.draft && !state.draft.record.reason)) return;
  clearError();
  const body = F.expansionBody(state.catalog, state.form, state.keys, state.expansionTicked);
  const identity = expansionIdentity(state.form);
  const admission = state.expansionAdmissions.get(identity) ?? { key: admissionKey() };
  state.expansionAdmissions.set(identity, admission);
  const revision = state.draftRevision;
  state.expansionNotice = "";
  state.expansionPending = true;
  renderExpansionGate();
  try {
    const record = admission.id
      ? { id: admission.id, state: "expanding" }
      : await api.post("/v1/topics", { ...body, idempotency_key: admission.key });
    if (!record?.id) throw new Error("The desk did not return a topic ID. Retry the expansion.");
    admission.id = record.id;
    if (revision !== state.draftRevision) return;
    attachDraft(record);
  } catch (error) {
    if (revision === state.draftRevision) {
      fail(error);
    }
  } finally {
    if (revision === state.draftRevision) {
      state.expansionPending = false;
      renderReview();
    }
  }
}

async function pollTopic(id, retryDelay = TOPIC_POLL_MS) {
  clearTimeout(state.topicTimer);
  const draft = state.draft;
  let result;
  try {
    result = await api.get(`/v1/topics/${id}`);
  } catch (error) {
    if (state.draft !== draft) return;
    if (error.status === 404 || error.status === 410) {
      expireDraft();
      return;
    }
    fail(error, "topic-poll");
    if (retryablePollError(error)) {
      state.topicTimer = setTimeout(() => pollTopic(id, Math.min(retryDelay * 2, MAX_POLL_RETRY_MS)), retryDelay);
    }
    return;
  }
  if (state.draft !== draft) return;
  clearError("topic-poll");
  state.draft = { record: result, document: result };
  if (result.reason) {
    state.expansionAdmissions.delete(expansionIdentity(state.form));
    state.expansionTicked = {};
    say("");
    fail(`The topic expansion failed (${words(result.reason)}).`);
  } else if (result.state === "expanding") {
    state.topicTimer = setTimeout(() => pollTopic(id), TOPIC_POLL_MS);
  } else {
    const admission = state.expansionAdmissions.get(expansionIdentity(state.form));
    state.rows = admission?.rows ?? F.proposals(result);
    if (admission) admission.rows = state.rows;
    say("Review the proposed questions.");
    renderProposalTable();
  }
  renderReview();
}

async function freezeQuestions() {
  clearError();
  const draft = state.draft;
  const id = draft.record.id;
  invalidateFreeze();
  const revision = state.draftRevision;
  state.freezePending = true;
  renderForm();
  renderReviewStatus();
  try {
    const { record, document } = draft;
    const proposed = F.proposals(document);
    const unchanged = !draft.replaceQuestions && proposed.length === state.rows.length && proposed.every(
      (row, index) => state.rows[index].keep && state.rows[index].text === row.text,
    );
    const questions = unchanged ? proposed.map((row) => row.text) : F.keptQuestions(state.rows);
    const path = `/v1/topics/${id}`;
    const matches = (candidate) => candidate?.length === questions.length &&
      candidate.every((question, index) => question.text === questions[index]);
    const alreadyFrozen = record.state === "frozen";
    let result;
    let conflict;
    if (unchanged && alreadyFrozen && matches(record.frozen_set?.questions)) {
      result = await api.get(path);
    } else {
      try {
        result = await api.post(`${path}/questions`, {
          expected_revision: record.revision,
          ...(unchanged && !alreadyFrozen ? {} : { questions }),
        });
      } catch (error) {
        if (state.draft !== draft || (error.status !== 409 && !retryablePollError(error))) throw error;
        if (error.status === 409) conflict = error;
        // Read the current revision after a conflict or a potentially lost commit response.
        result = await api.get(path);
        if (!conflict && result.state !== "frozen") throw error;
      }
    }
    if (state.draft !== draft) return;
    draft.record = result;
    draft.document = result;
    if (revision !== state.draftRevision) return;
    if (conflict) throw conflict;
    if (result.state !== "frozen" || !matches(result.frozen_set?.questions)) {
      throw new Error("The desk has different frozen questions. Freeze the questions shown here again before continuing.");
    }
    draft.replaceQuestions = false;
    state.form = { ...state.form, draftId: id };
    say(`Frozen ${result.frozen_set?.questions?.length ?? 0} questions.`);
    evaluateNow();
  } catch (error) {
    if (revision !== state.draftRevision || state.draft !== draft) return;
    if (error.status === 404 || error.status === 410) expireDraft();
    else fail(error);
  } finally {
    if (state.draft === draft) {
      state.freezePending = false;
      renderReview();
    }
  }
}

$("proposal-table").addEventListener("input", (event) => {
  const index = event.target.dataset?.question;
  if (index === undefined) return;
  state.rows[Number(index)].text = event.target.value;
  researchEdited();
  invalidateFreeze();
  renderReviewStatus();
});

$("proposal-table").addEventListener("change", (event) => {
  const index = event.target.dataset?.keep;
  if (index === undefined) return;
  state.rows[Number(index)].keep = event.target.checked;
  researchEdited();
  invalidateFreeze();
  renderReviewStatus();
});

$("expansion-acks").addEventListener("change", (event) => {
  const field = event.target.dataset?.ack;
  if (!field) return;
  state.expansionTicked = { ...state.expansionTicked, [field]: event.target.checked };
  renderExpansionGate();
});

$("topic-id").addEventListener("input", (event) => {
  const next = F.changed(state.catalog, state.form, "topic_id", event.target.value);
  const changed = F.topicDocument(state.form).topic !== F.topicDocument(next).topic;
  state.form = next;
  if (changed) {
    researchEdited();
    clearDraft();
    renderForm();
    renderReview();
  }
});

// Screen 3: confirm and launch.

async function openConfirm() {
  if (state.pendingRecovery) return recoverLaunch();
  if (state.busy) {
    say("Waiting for the desk to admit the run…");
    return;
  }
  if (state.launchAttempt) {
    show("confirm");
    renderConfirm();
    return;
  }
  const sequence = ++state.confirmSequence;
  clearError();
  state.planned = null;
  state.confirmEvaluation = null;
  state.confirmErrors = [];
  state.confirmTicked = {};
  state.planning = true;
  show("confirm");
  renderConfirm();
  say("Planning…");
  const request = F.requestFromForm(state.catalog, state.form);
  const reviewed = request.input.topic_draft ? state.draft?.document?.frozen_set?.questions : null;
  const [planned, evaluation] = await Promise.allSettled([
    api.post("/v1/plans", { request }),
    api.post("/v1/options/evaluate", { request }),
  ]);
  if (sequence !== state.confirmSequence) return;
  state.planning = false;
  if (planned.status === "fulfilled") {
    const frozen = planned.value.plan?.frozen_set?.questions;
    if (request.input.topic_draft && (!reviewed || !frozen || frozen.length !== reviewed.length ||
        !frozen.every((question, index) => question.text === reviewed[index].text))) {
      state.draft.replaceQuestions = true;
      invalidateFreeze();
      say("");
      show("review");
      renderReview();
      fail("The desk planned different questions. Freeze the questions shown here again before continuing.");
      return;
    }
    state.planned = planned.value;
  } else state.confirmErrors.push(planned.reason.message);
  if (evaluation.status === "fulfilled") state.confirmEvaluation = evaluation.value;
  else state.confirmErrors.push(evaluation.reason.message);
  say("");
  renderConfirm();
}

function renderConfirm() {
  const planned = state.launchAttempt?.planned ?? state.planned;
  replace(
    doc,
    $("confirm-body"),
    planned
      ? confirmNodes(doc, confirmView(state.catalog, state.confirmEvaluation, planned, state.form))
      : h(doc, "p", { text: state.planning ? "Planning…" : "The desk did not plan this request." }),
  );
  replace(
    doc,
    $("confirm-acks"),
    !state.launchAttempt && planned && acknowledgementsRequired(planned.plan.retention)
      ? acknowledgementBoxes(doc, "launch-ack", state.confirmTicked)
      : null,
  );
  renderLaunchGate();
}

function renderLaunchGate() {
  const retry = Boolean(state.launchAttempt);
  $("launch").textContent = retry && !state.busy ? "Retry launch" : "Launch";
  $("plan-again").disabled = state.busy || retry || Boolean(state.pendingRecovery);
  if (retry) {
    $("launch").disabled = state.busy;
    const notice = state.busy ? "Waiting for the desk to admit the run…"
      : "Launch confirmation was interrupted. Retry to recover the original admission.";
    replace(doc, $("launch-reasons"), reasonList(doc, [notice]));
    return;
  }
  const planned = state.planned;
  const gate = launchGate({
    evaluation: state.confirmEvaluation,
    planned,
    retention: planned?.plan.retention ?? state.form.retention,
    ticked: state.confirmTicked,
    missing: planned ? F.missingKeys(planned.key_providers ?? [], state.keys) : [],
    errors: state.confirmErrors,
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

function launchStorageKey() {
  return `sew.rod.launch:${JSON.stringify(state.catalog.user?.login ?? null)}`;
}

async function recoverLaunch() {
  if (state.busy) return;
  state.busy = true;
  try {
    const result = await api.post("/v1/runs/recover", state.pendingRecovery);
    if (result?.run !== null && !result?.run?.id) throw new Error("Invalid recovery response.");
    window.sessionStorage.removeItem(launchStorageKey());
    state.pendingRecovery = null;
    replace(doc, $("admitted-run"));
    clearError();
    if (result.run) openRun(result.run.id, result.run);
    else say("The interrupted launch did not admit a run. You can start a new plan.");
  } catch {
    fail("The desk could not recover the interrupted launch.");
    replace(doc, $("admitted-run"), h(doc, "button", {
      type: "button",
      text: "Recover launch",
      on: { click: recoverLaunch },
    }));
  } finally {
    state.busy = false;
    if (!$("screen-confirm").hidden) renderConfirm();
  }
}

async function launch() {
  const planned = state.planned;
  if ($("launch").disabled || state.busy || state.pendingRecovery || (!planned && !state.launchAttempt)) return;
  const retry = Boolean(state.launchAttempt);
  const attempt = state.launchAttempt ?? {
    planned,
    ticked: state.confirmTicked,
    key: admissionKey(),
    researchRevision: state.researchRevision,
    attestationRevision: state.attestationRevision,
  };
  if (!retry) {
    if (!state.launchStorageReady) {
      fail("Reload with session storage enabled before launching a run.");
      return;
    }
    try {
      window.sessionStorage.setItem(launchStorageKey(), JSON.stringify({
        confirm_token: attempt.planned.confirm_token,
        idempotency_key: attempt.key,
      }));
    } catch {
      fail("Enable session storage to recover interrupted launches before launching a run.");
      return;
    }
  }
  state.launchAttempt = attempt;
  const sequence = ++state.confirmSequence;
  const active = () => sequence === state.confirmSequence && !$("screen-confirm").hidden;
  clearError();
  state.busy = true;
  replace(doc, $("admitted-run"));
  renderLaunchGate();
  try {
    const sameKeys = attempt.attestationRevision === state.attestationRevision;
    const keys = sameKeys ? state.keys : new Map();
    const body = F.launchBody(attempt.planned, keys, attempt.ticked);
    const record = await api.post("/v1/runs", { ...body, idempotency_key: attempt.key });
    if (!record?.id) throw new Error("The desk did not return a run ID.");
    window.sessionStorage.removeItem(launchStorageKey());
    state.launchAttempt = null;
    state.runCaps.set(record.id, attempt.planned.plan.caps.max_usd);
    const admittedHere = active();
    if (attempt.researchRevision === state.researchRevision &&
        attempt.attestationRevision === state.attestationRevision && state.form.selfAttested.length) {
      updateKeyAttestations([]);
      if (!$("screen-keys").hidden) renderKeys();
    }
    state.planned = null;
    if (admittedHere) openRun(record.id, record);
    else {
      replace(doc, $("admitted-run"), h(doc, "button", {
        type: "button",
        text: `Open admitted run ${record.id}`,
        on: { click: () => openRun(record.id, record) },
      }));
    }
  } catch (error) {
    const refused = [400, 401, 403, 404, 409, 413, 415, 422].includes(error.status);
    if (!retry && refused) {
      try {
        window.sessionStorage.removeItem(launchStorageKey());
        state.launchAttempt = null;
      } catch {
        fail("Could not clear launch recovery. Reload to reconcile the attempt.");
        return;
      }
      if (active()) fail(error);
    } else {
      if (refused) {
        state.pendingRecovery = {
          confirm_token: attempt.planned.confirm_token,
          idempotency_key: attempt.key,
        };
        state.launchAttempt = null;
        state.planned = null;
      }
      fail("Launch confirmation was interrupted.");
      replace(doc, $("admitted-run"), h(doc, "button", {
        type: "button",
        text: "Recover launch",
        on: { click: openConfirm },
      }));
    }
  } finally {
    state.busy = false;
    if ($("status").textContent === "Waiting for the desk to admit the run…") say("");
    if (!$("screen-confirm").hidden) renderConfirm();
  }
}

// Screen 4: run progress.

function openRun(id, record = null) {
  state.runSelection += 1;
  clearError();
  state.run = record ?? { id };
  show("run");
  renderRun();
  pollRun(id);
}

async function pollRun(id, retryDelay = RUN_POLL_MS) {
  clearTimeout(state.runTimer);
  const sequence = ++state.runPollSequence;
  const active = () => sequence === state.runPollSequence && state.run?.id === id && !$("screen-run").hidden;
  let record;
  try {
    record = await api.get(`/v1/runs/${id}`);
  } catch (error) {
    if (!active()) return;
    fail(error, "run-poll");
    if (retryablePollError(error)) {
      state.runTimer = setTimeout(() => pollRun(id, Math.min(retryDelay * 2, MAX_POLL_RETRY_MS)), retryDelay);
    }
    return;
  }
  if (!active()) return;
  clearError("run-poll");
  state.run = record;
  renderRun();
  if (!isTerminal(record)) {
    state.runTimer = setTimeout(() => pollRun(id), RUN_POLL_MS);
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
  const selection = state.runSelection;
  const active = () => selection === state.runSelection && !$("screen-run").hidden;
  const path = `/v1/runs/${record.id}`;
  clearError();
  try {
    let updated;
    if (action === "cancel-run") updated = await api.post(`${path}/cancel`, {});
    else if (action === "resume-run") {
      const providers = record.key_providers ?? [];
      if (record.keys === "byok" && !providers.length) {
        fail("The desk did not report which keys this run needs.");
        return;
      }
      if (record.keys === "byok" && F.missingKeys(providers, state.keys).length) {
        fail("Enter your keys on the Keys screen, then resume the run.");
        return;
      }
      updated = await api.post(`${path}/resume`, F.resumeBody(record, providers, state.keys));
    } else if (action === "toggle-sharing") {
      updated = await api.patch(`${path}/sharing`, { sharing: record.sharing === "team" ? "private" : "team" });
    } else if (action === "discard-report") {
      await api.post(`${path}/discard`, {});
    } else if (action === "open-report") {
      openReport(record.id);
      return;
    }
    if (!active()) return;
    if (updated) state.run = { ...updated, can_write: record.can_write };
    if (action === "discard-report") say("The report was discarded.");
    renderRun();
    pollRun(record.id);
  } catch (error) {
    if (active()) fail(error);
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

function clearReport(message = "") {
  state.reportSequence += 1;
  clearTimeout(state.reportTimer);
  state.reportTimer = null;
  replace(doc, $("downloads"));
  replace(doc, $("report-body"), message ? h(doc, "p", { text: message }) : null);
}

const expiredReport = () => clearReport("This report expired or is unavailable.");

async function openReport(id) {
  clearReport("Loading…");
  const sequence = state.reportSequence;
  const active = () => sequence === state.reportSequence;
  const path = `/v1/runs/${id}/report?format=bundle`;
  const started = Date.now();
  clearError();
  show("report");
  try {
    const text = await api.get(path, { text: true });
    if (!active()) return;
    const bundle = JSON.parse(text);
    const deadline = bundle.expires_in_ms === undefined ? Infinity : started + bundle.expires_in_ms;
    const available = () => {
      if (!active()) return false;
      if (Date.now() < deadline) return true;
      expiredReport();
      return false;
    };
    if (!available()) return;
    const privateReport = deadline !== Infinity;
    if (privateReport) state.reportTimer = setTimeout(expiredReport, deadline - Date.now());
    const view = reportView(bundle.json);
    const name = `report-${id.slice(0, 8)}`;
    replace(
      doc,
      $("downloads"),
      bundleDownloads(text, name).map(({ label, format, type, filename, content }) =>
        h(doc, "button", {
          type: "button", text: label, on: { click: privateReport
            ? () => downloadPrivateReport(id, format, type, filename, available)
            : () => { if (active()) save(content, type, filename); },
          },
        }),
      ),
      view.evidencePack
        ? h(doc, "button", { type: "button", text: "Evidence pack", on: { click: () => evidencePack(id) } })
        : null,
    );
    replace(doc, $("report-body"), reportNodes(doc, view));
  } catch (error) {
    if (!active()) return;
    clearReport();
    fail(error);
  }
}

async function downloadPrivateReport(id, format, type, filename, available) {
  if (!available()) return;
  try {
    const content = await api.get(`/v1/runs/${id}/report?format=${format}`, { text: true });
    if (available()) save(content, type, filename);
  } catch (error) {
    if (!available()) return;
    if (error.status === 404) expiredReport();
    else fail(error);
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
  const sequence = ++state.runsSequence;
  const active = () => sequence === state.runsSequence && !$("screen-runs").hidden;
  clearError();
  show("runs");
  replace(doc, $("runs-body"));
  const runs = [];
  async function loadPage(cursor, button) {
    clearError();
    if (button) button.disabled = true;
    try {
      const path = cursor ? `/v1/runs?before=${encodeURIComponent(cursor)}` : "/v1/runs";
      const page = await api.get(path);
      if (!active()) return;
      runs.push(...page.runs);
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
      if (page.next_cursor) {
        const more = h(doc, "button", {
          type: "button",
          text: "Load more",
          on: { click: () => loadPage(page.next_cursor, more) },
        });
        $("runs-body").appendChild(more);
      }
    } catch (error) {
      if (!active()) return;
      if (button) button.disabled = false;
      fail(error);
    }
  }
  await loadPage();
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
  if (value === (state.keys.get(provider) ?? "")) return;
  if (value) state.keys.set(provider, value);
  else state.keys.delete(provider);
  state.checks.delete(provider);
  const attestation = $(`attest-${provider}`);
  if (attestation) {
    attestation.checked = false;
    attestation.disabled = !value;
  }
  updateKeyAttestations(state.form.selfAttested.filter((item) => item !== provider));
  const status = event.target.nextElementSibling;
  if (status) status.textContent = value ? "not checked" : "not set";
});

$("key-rows").addEventListener("change", (event) => {
  if (event.target.name !== "self_attested") return;
  if (!state.keys.has(event.target.value)) return;
  const next = F.changed(state.catalog, state.form, "self_attested", event.target.value, event.target.checked);
  updateKeyAttestations(next.selfAttested);
});

function updateKeyAttestations(selfAttested) {
  state.attestationRevision += 1;
  state.form = { ...state.form, selfAttested };
  invalidateEvaluation();
  state.confirmSequence += 1;
  state.planning = false;
  state.planned = null;
  state.confirmEvaluation = null;
  if (!$("screen-confirm").hidden) {
    say("");
    state.confirmErrors = ["Keys changed. Review the request again before launching."];
    renderConfirm();
  }
  renderForm();
  if (!$("screen-review").hidden) renderReview();
  scheduleEvaluate();
}

async function checkKeys() {
  clearError();
  say(CHECKING_KEYS);
  const checks = state.checks;
  for (const [provider, key] of state.keys) {
    let message;
    try {
      const result = await api.post("/v1/keys/check", { provider, key });
      message = result.ok ? "✓ checked" : `✗ ${words(result.reason)}`;
    } catch (error) {
      message = `✗ ${error.message}`;
    }
    if (checks !== state.checks) return;
    if (state.keys.get(provider) === key) checks.set(provider, message);
  }
  say("");
  renderKeys();
}

function clearKeys() {
  state.keys.clear();
  state.checks = new Map();
  for (const input of doc.querySelectorAll("#key-rows input[data-key]")) {
    input.value = "";
    input.nextElementSibling.textContent = "not set";
  }
  if (state.form) {
    updateKeyAttestations([]);
    renderKeys();
  }
  if ($("status").textContent === CHECKING_KEYS) say("");
}

function forgetKeys() {
  clearKeys();
  say("Keys forgotten.");
}

window.addEventListener("pagehide", () => {
  clearKeys();
  if (!$("screen-report").hidden) clearReport("Reopen this report from Runs.");
});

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
    const sequence = ++state.adminRefreshSequence;
    clearTimeout(state.timer);
    state.sequence += 1;
    state.evaluation = null;
    state.evaluationError = null;
    renderForm();
    const catalog = await api.get("/v1/catalog");
    if (sequence !== state.adminRefreshSequence) return;
    state.catalog = catalog;
    renderWho();
    renderForm();
    if (catalog.user?.role === "viewer") {
      await openRuns();
      return;
    }
    if (!$("screen-admin").hidden && catalog.user?.role !== "admin") show("new");
    await evaluateNow();
    if (sequence === state.adminRefreshSequence && !$("screen-admin").hidden) await openAdmin();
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
    if (!state.form.topic || state.launchAttempt || state.pendingRecovery) return openConfirm();
    show("review");
    if (!state.draft) {
      const admission = state.expansionAdmissions.get(expansionIdentity(state.form));
      if (admission?.id) attachDraft({ id: admission.id, state: "expanding" });
    }
    return renderReview();
  },
  "back-new": () => show("new"),
  expand: expandTopic,
  "add-question": () => {
    state.rows.push({ text: "", cluster: "", keep: true });
    researchEdited();
    invalidateFreeze();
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
  if (state.catalog.user?.role === "viewer") return openRuns();
  try {
    state.pendingRecovery = JSON.parse(window.sessionStorage.getItem(launchStorageKey()));
    state.launchStorageReady = true;
  } catch {
    fail("Session storage is unavailable. Launch requires session storage.");
  }
  if (state.pendingRecovery) await recoverLaunch();
  await evaluateNow();
}

start();
