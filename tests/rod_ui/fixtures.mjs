// Small catalog and evaluate answers in the shapes the desk returns.

const ok = { available: true, reason: "Available." };
const no = (reason) => ({ available: false, reason });

export function catalog(overrides = {}) {
  return {
    kits: {
      gtm: {
        label: "GTM",
        intake: { company_market: { label: "Company or market", type: "string", required: false } },
        routes: {
          endpoint: { setups: ["parallel.research.pro", "perplexity.research"], data_sources: {} },
          search_writer: {
            setups: ["brave.search", "exa.search", "exa.search.company"],
            data_sources: { company: { label: "Company lookups", profile: "exa.search.company" } },
          },
          agent: { setups: ["grok-native.research"], data_sources: {} },
        },
        defaults: { quick: ["brave.search"], cited: ["brave.search", "parallel.research.pro"], verified: ["parallel.research.pro", "exa.search"] },
        default_sharing: "private",
        setups: ["brave.search", "exa.search", "exa.search.company", "grok-native.research", "parallel.research.pro", "perplexity.research"],
      },
      legal: {
        label: "Legal",
        intake: {
          jurisdiction: { label: "Jurisdiction", type: "string", required: true },
          as_of: { label: "As-of date", type: "date", required: true },
        },
        routes: { endpoint: { setups: ["parallel.research.pro"], data_sources: {} } },
        defaults: { quick: ["parallel.research.pro"] },
        default_sharing: "private",
        setups: ["parallel.research.pro"],
      },
    },
    routes: ["endpoint", "search_writer", "agent"],
    setups: {
      "parallel.research.pro": { ...ok, route: "endpoint", provider: "parallel", priced: true, collection_low_usd: 0.1, collection_high_usd: 0.3 },
      "perplexity.research": { ...ok, route: "endpoint", provider: "perplexity", priced: false, collection_low_usd: null, collection_high_usd: null },
      "brave.search": { ...ok, route: "search_writer", provider: "brave", priced: true, collection_low_usd: 0.005, collection_high_usd: 0.005 },
      "exa.search": { ...ok, route: "search_writer", provider: "exa", priced: true, collection_low_usd: 0.01, collection_high_usd: 0.01 },
      "exa.search.company": { ...ok, route: "search_writer", provider: "exa", priced: true, collection_low_usd: 0.01, collection_high_usd: 0.01 },
      "grok-native.research": { ...no("Subscription agent setups require host keys."), route: "agent", provider: "xai", priced: false },
    },
    // The desk encodes with sorted keys.
    diligence: {
      cited: { min_setups: 1, max_setups: 2 },
      quick: { min_setups: 1, max_setups: 1 },
      verified: { min_setups: 2, max_setups: 4 },
    },
    retention: ["standard", "no_capture", "zdr"],
    keys: ["host", "byok"],
    byok_self_attestation: true,
    key_providers: ["anthropic", "brave", "exa", "openai", "parallel"],
    expansion: { provider: "openai", model: "gpt-fixture", max_usd: 0.25 },
    ...overrides,
  };
}

export const SELF = { basis: "account_attested", label: "self-attested by the user", controls: {}, disabled_features: [] };

export function evaluation(overrides = {}) {
  return {
    available: false,
    reason: "Your key needs a ZDR self-attestation for this run.",
    reasons: ["Your key needs a ZDR self-attestation for this run.", "The estimated cost exceeds budget.max_usd."],
    keys: { byok: ok, host: ok },
    sharing: { private: ok, team: no("Only standard runs can be shared with the team.") },
    retention: { no_capture: ok, standard: ok, zdr: ok },
    input: ok,
    kits: { gtm: ok, legal: no("Enter a non-empty value for jurisdiction.") },
    routes: { endpoint: ok, search_writer: ok, agent: no("Subscription agent setups require host keys.") },
    setups: {
      "parallel.research.pro": { ...no("Your key needs a ZDR self-attestation for this run."), route: "endpoint", provider: "parallel" },
      "perplexity.research": { ...no("This provider route has no ZDR basis."), route: "endpoint", provider: "perplexity" },
      "brave.search": { ...no("Your key needs a ZDR self-attestation for this run."), route: "search_writer", provider: "brave" },
      "exa.search": { ...ok, zdr: SELF, zdr_routes: { search: SELF }, route: "search_writer", provider: "exa" },
      "exa.search.company": { ...ok, zdr: SELF, route: "search_writer", provider: "exa" },
      "grok-native.research": { ...no("Subscription agent setups require host keys."), route: "agent", provider: "xai" },
    },
    diligence: { quick: no("Quick diligence requires exactly one setup."), cited: ok, verified: ok },
    publication_grade: no("Publication grade requires verified diligence and at least two setups."),
    models: { report_writer: { ...ok, zdr: SELF } },
    budget: no("The estimated cost exceeds budget.max_usd."),
    estimate: {
      low_usd: 0.74,
      high_usd: 3.62,
      known_low_usd: 0.74,
      known_high_usd: 3.62,
      high_is_modeled_upper_bound: false,
      unpriced_setups: [],
      unpriced_steps: [],
    },
    planned_model_calls: 12,
    ...overrides,
  };
}

export function accepted(overrides = {}) {
  return evaluation({ available: true, reason: "Available.", reasons: [], budget: ok, ...overrides });
}

export function planned(overrides = {}, plan = {}) {
  return {
    state: "planned",
    plan_digest: "f".repeat(64),
    confirm_token: "a".repeat(32),
    key_providers: ["anthropic", "exa"],
    estimate: accepted().estimate,
    plan: {
      kit: "gtm",
      diligence: "cited",
      publication_grade: false,
      retention: "zdr",
      keys: "byok",
      sharing: "private",
      frozen_set: { questions: [{ id: "q1", text: "Which vendors?" }] },
      cells: [{ question_id: "q1", arm_id: "exa.search" }],
      steps: [{ id: "report_writer", provider: "anthropic", model: "claude-fixture" }, { id: "collect" }],
      caps: { max_usd: 3, max_model_calls: 12 },
      planned_model_calls: 12,
      compatibility: accepted(),
      ...plan,
    },
    ...overrides,
  };
}
