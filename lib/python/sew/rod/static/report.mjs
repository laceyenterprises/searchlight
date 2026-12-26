// Screen 5 data: the rod-report/v1 grade card and answers as plain text, and
// downloads cut from the bundle response without re-encoding anything.

import { linkParts } from "./links.mjs";
import { money } from "./options.mjs";

function skipString(text, start) {
  let index = start + 1;
  while (index < text.length) {
    const char = text[index];
    if (char === "\\") index += 2;
    else if (char === '"') return index + 1;
    else index += 1;
  }
  throw new SyntaxError("Unterminated JSON string.");
}

function skipValue(text, start) {
  const first = text[start];
  if (first === '"') return skipString(text, start);
  if (first === "{" || first === "[") {
    let depth = 0;
    let index = start;
    while (index < text.length) {
      const char = text[index];
      if (char === '"') {
        index = skipString(text, index);
        continue;
      }
      if (char === "{" || char === "[") depth += 1;
      else if (char === "}" || char === "]") {
        depth -= 1;
        if (depth === 0) return index + 1;
      }
      index += 1;
    }
    throw new SyntaxError("Unterminated JSON value.");
  }
  let index = start;
  while (index < text.length && !",}] \t\n\r".includes(text[index])) index += 1;
  return index;
}

// Return the exact source text of the requested top-level members.
function rawMembers(text, keys) {
  JSON.parse(text);
  const members = new Map();
  const space = (index) => {
    while (index < text.length && " \t\n\r".includes(text[index])) index += 1;
    return index;
  };
  let index = space(0);
  if (text[index] !== "{") throw new SyntaxError("Expected a JSON object.");
  index = space(index + 1);
  while (text[index] !== "}") {
    const end = skipString(text, index);
    const name = JSON.parse(text.slice(index, end));
    index = space(end) + 1;
    const start = space(index);
    index = skipValue(text, start);
    if (keys.has(name) && !members.has(name)) members.set(name, text.slice(start, index));
    index = space(index);
    if (text[index] === ",") index = space(index + 1);
  }
  return members;
}

export function rawMember(text, key) {
  return rawMembers(text, new Set([key])).get(key) ?? null;
}

// The Markdown and HTML strings and the JSON report, exactly as the desk sent them.
export function bundleDownloads(text, name = "report") {
  const members = rawMembers(text, new Set(["md", "html", "json"]));
  const member = (key) => {
    const raw = members.get(key);
    if (raw === undefined) throw new SyntaxError(`The report bundle has no ${key}.`);
    return raw;
  };
  return [
    { format: "md", label: "Markdown", type: "text/markdown;charset=utf-8", filename: `${name}.md`, content: JSON.parse(member("md")) },
    { format: "html", label: "HTML / print to PDF", type: "text/html;charset=utf-8", filename: `${name}.html`, content: JSON.parse(member("html")) },
    { format: "json", label: "JSON", type: "application/json", filename: `${name}.json`, content: member("json") },
  ];
}

const words = (value) => String(value).replace(/_/g, " ");
const percent = (value) => (typeof value === "number" ? `${(value * 100).toFixed(1)}%` : "unavailable");

function costLine(receipt) {
  if (!receipt) return null;
  const parts = [
    `collection ${money(receipt.collection_list?.usd)}`,
    `models ${money(receipt.model_list?.usd)} (list)`,
    `total ${money(receipt.total_list?.usd)}`,
  ];
  if (typeof receipt.total_billed?.usd === "number") parts.push(`billed ${money(receipt.total_billed.usd)}`);
  if (typeof receipt.pool_spend?.usd === "number" && receipt.pool_cost?.length) parts.push(`pool ${money(receipt.pool_spend.usd)}`);
  if (receipt.unpriced_calls?.length) parts.push(`${receipt.unpriced_calls.length} unpriced call${receipt.unpriced_calls.length === 1 ? "" : "s"} listed in the JSON`);
  return parts.join(" · ");
}

function evidenceLine(evidence) {
  if (!evidence) return null;
  if (!evidence.reproducible) {
    if (evidence.reason === "zdr") return "not reproducible: retention was ZDR";
    if (evidence.reason === "no_capture") return "not reproducible: retention was no capture";
    return evidence.reason ? `not reproducible: ${words(evidence.reason)}` : "not reproducible";
  }
  const digest = String(evidence.manifest_digest ?? "").replace(/^sha256:/, "").slice(0, 8);
  return evidence.captured_pages
    ? `${evidence.captured_pages} pages captured · manifest sha ${digest} · reproducible`
    : `no pages captured · manifest sha ${digest} kept by the desk`;
}

function sourceView(report, url) {
  const source = report.sources?.[url] ?? {};
  return {
    link: linkParts(url),
    title: source.title ?? null,
    detail: [source.domain, source.tier, source.capture_status].filter(Boolean).map(words).join(" · "),
  };
}

export function reportView(report) {
  const card = report.grade_card ?? {};
  const rubric = card.rubric;
  const rows = [
    ["Diligence", `${words(card.diligence_reached)} reached · ${words(card.diligence_requested)} requested`],
    ["Kit", report.kit_label ?? report.kit],
    ["Setups", (card.setups ?? []).map((setup) => `${setup.id} (${setup.status})`).join(" · ")],
    ["Claims", Object.entries(card.claims ?? {}).map(([name, count]) => `${count} ${words(name)}`).join(" · ")],
    ["Conflicts", `${card.contested_pairs ?? 0} contested pairs`],
  ];
  if (rubric) {
    const routes = new Set((rubric.verdict_routes ?? []).map(
      ({ role, vendor, model }) => `${role} judge ${vendor || "unknown vendor"} (${model})`,
    ));
    const judges = (routes.size
      ? [...routes]
      : Object.entries(rubric.judges ?? {}).map(([role, vendor]) => `${role} judge ${vendor}`)
    ).join(", ");
    const agreement = Object.entries(rubric.binary_agreement ?? {})
      .map(([name, stats]) => `${name} agreement ${percent(stats?.exact_agreement)}`)
      .join(" · ");
    const excluded = rubric.same_vendor?.length;
    const sameVendor = excluded ? `${excluded} same-vendor comparisons excluded` : null;
    rows.push(["Rubric", [rubric.version, judges, agreement, sameVendor].filter(Boolean).join(" · ")]);
  }
  for (const [provider, routes] of Object.entries(card.zdr_basis ?? {})) {
    for (const [route, basis] of Object.entries(routes ?? {})) rows.push(["Provider ZDR", `${provider} / ${route} · ${basis}`]);
  }
  rows.push(["Evidence", evidenceLine(card.evidence)]);
  rows.push(["Cost", costLine(report.cost_receipt)]);
  return {
    title: report.title ?? "Report",
    banner: card.evidence && !card.evidence.reproducible ? "This run cannot be reproduced or re-graded. Searchlight kept no evidence." : null,
    fields: Object.entries(report.kit_fields ?? {}).map(([key, value]) => [report.field_labels?.[key] ?? key, String(value)]),
    disclaimers: report.template?.disclaimers ?? [],
    card: rows.filter(([, value]) => value),
    evidencePack: card.evidence?.pack_available === true,
    briefs: (report.briefs ?? []).map((brief) => ({
      heading: `${brief.id} · ${brief.question}`,
      strength: words(brief.strength ?? "").toUpperCase(),
      paragraphs: brief.answer ?? [],
      gaps: brief.gaps ?? [],
      expert: brief.for_an_expert ?? [],
      unanswered: brief.unanswered_reason ?? null,
      sources: (brief.sources ?? []).map((url) => sourceView(report, url)),
    })),
    answers: (report.questions ?? []).map((answer) => ({
      heading: `${answer.id} · ${answer.question}`,
      setup: answer.setup,
      status: answer.collection_status ? words(answer.collection_status) : null,
      text: answer.answer ?? "",
      sources: (answer.sources ?? []).map((url) => sourceView(report, url)),
    })),
  };
}
