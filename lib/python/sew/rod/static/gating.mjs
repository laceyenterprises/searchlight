// Acknowledgement gating for launch and topic expansion. The desk decides
// compatibility and budget; these functions only combine its answers with the
// two checkboxes and the keys held in the page.

// Each checkbox maps to exactly one launch boolean.
export const ACKNOWLEDGEMENTS = Object.freeze([
  Object.freeze({
    field: "acknowledged_no_retention",
    label: "I understand Searchlight will keep no evidence or report.",
  }),
  Object.freeze({
    field: "acknowledged_non_reproducible",
    label: "I understand this run cannot be reproduced or re-graded.",
  }),
]);

export function acknowledgementsRequired(retention) {
  return retention !== "standard";
}

export function acknowledgementFields(ticked = {}) {
  return Object.fromEntries(
    ACKNOWLEDGEMENTS.map(({ field }) => [field, ticked[field] === true]),
  );
}

function unique(values) {
  return [...new Set(values.filter((value) => typeof value === "string" && value))];
}

function acknowledgementReasons(retention, ticked) {
  if (!acknowledgementsRequired(retention)) return [];
  return ACKNOWLEDGEMENTS.filter(({ field }) => ticked[field] !== true).map(
    ({ label }) => `Tick “${label}”`,
  );
}

function keyReasons(missing) {
  return missing.length ? [`Enter your key for ${missing.join(", ")} on the Keys screen.`] : [];
}

function accepted(decision, waiting) {
  if (!decision) return [waiting];
  if (decision.available !== true) {
    const reasons = unique([...(decision.reasons ?? []), decision.reason]);
    return reasons.length ? reasons : ["The desk did not accept this request."];
  }
  if (decision.budget && decision.budget.available !== true) {
    return [decision.budget.reason || "The desk did not accept the spend cap."];
  }
  return [];
}

// Launch needs evaluate and the plan to accept the cap and the estimate, the
// required acknowledgements, and every BYOK key the plan names.
export function launchGate({
  evaluation = null,
  planned = null,
  retention = "standard",
  ticked = {},
  missing = [],
  errors = [],
  busy = false,
} = {}) {
  const reasons = [
    ...errors,
    ...accepted(evaluation, "Waiting for the desk to evaluate this request."),
    ...accepted(planned?.plan?.compatibility ?? (planned ? {} : null), "Waiting for the plan."),
  ];
  if (planned && !planned.estimate) reasons.push("The plan has no estimate.");
  if (planned && !planned.confirm_token) reasons.push("The plan has no confirmation token.");
  reasons.push(...acknowledgementReasons(retention, ticked), ...keyReasons(missing));
  if (busy) reasons.push("The desk is working on the last request.");
  const all = unique(reasons);
  return { enabled: all.length === 0, reasons: all };
}

// A topic expansion is the run's first provider call, so it takes the same
// acknowledgements. The desk checks the expansion cap and retention itself.
export function expansionGate({
  topic = "",
  retention = "standard",
  ticked = {},
  missing = [],
  busy = false,
} = {}) {
  const reasons = [];
  if (!topic.trim()) reasons.push("Describe the topic first.");
  reasons.push(...acknowledgementReasons(retention, ticked), ...keyReasons(missing));
  if (busy) reasons.push("The desk is working on the last request.");
  const all = unique(reasons);
  return { enabled: all.length === 0, reasons: all };
}
