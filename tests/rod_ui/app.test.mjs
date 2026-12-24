import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { setImmediate } from "node:timers/promises";
import test from "node:test";

import { byId, createDocument, elements } from "./fake_dom.mjs";
import { accepted, catalog, evaluation, planned } from "./fixtures.mjs";

const page = readFileSync(new URL("../../lib/python/sew/rod/static/index.html", import.meta.url), "utf8");
let pageNumber = 0;
const reply = (body, status = 200) => new Response(JSON.stringify(body), { status });
const deferred = () => {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
};

async function browser(t, route, listing = catalog()) {
  const doc = createDocument();
  const createElement = doc.createElement;
  doc.createElement = (tag) => {
    const node = createElement(tag);
    Object.defineProperty(node, "nextElementSibling", {
      get: () => node.parentNode?.children[node.parentNode.children.indexOf(node) + 1],
    });
    return node;
  };
  const root = doc.createElement("main");
  const get = (id) => byId(root, id);
  const listeners = new Map();
  const windowEvents = new Map();
  const timers = new Map();
  const requests = [];
  let timerNumber = 0;
  for (const [, tag, attrs] of page.matchAll(/<(\w+)([^<>]*\b(?:id|data-action)="[^"]+"[^<>]*)>/g)) {
    const node = doc.createElement(tag);
    for (const [, name, value] of attrs.matchAll(/([\w-]+)="([^"]*)"/g)) {
      node.setAttribute(name, value);
    }
    node.hidden = /\bhidden\b/.test(attrs);
    node.disabled = /\bdisabled\b/.test(attrs);
    node.dataset = { screen: node.getAttribute("data-screen") };
    node.querySelector = () => null;
    root.appendChild(node);
  }
  doc.getElementById = get;
  doc.querySelectorAll = (selector) => {
    if (selector === "[data-screen]") return elements(root).filter((node) => node.getAttribute("data-screen") !== null);
    assert.equal(selector, "#key-rows input[data-key]");
    return elements(get("key-rows")).filter((node) => node.getAttribute("data-key") !== null);
  };
  doc.addEventListener = (type, handler) => listeners.set(type, handler);
  const click = (button, inRun = false) => {
    button.dataset = {
      action: button.getAttribute("data-action"),
      screen: button.getAttribute("data-screen"),
    };
    button.closest = (selector) => selector === "button" ? button : inRun ? get("run-body") : null;
    for (const handler of button.listeners.click ?? []) handler({ target: button });
    listeners.get("click")({ target: button });
  };
  t.mock.method(globalThis, "setTimeout", (fn, delay) => {
    timers.set(++timerNumber, { fn, delay });
    return timerNumber;
  });
  t.mock.method(globalThis, "clearTimeout", (id) => timers.delete(id));
  globalThis.document = doc;
  globalThis.window = {
    addEventListener: (type, handler) => windowEvents.set(type, handler),
    fetch: async (path, { method, body }) => {
      const data = body && JSON.parse(body);
      requests.push([method, path, data]);
      const result = route(method, path, data);
      if (result !== undefined) return result;
      if (path === "/v1/catalog") return reply(listing);
      if (path === "/v1/options/evaluate") return reply(accepted());
      assert.fail(`Unexpected ${method} ${path}`);
    },
  };
  t.after(() => {
    delete globalThis.document;
    delete globalThis.window;
  });
  await import(`../../lib/python/sew/rod/static/app.mjs?page=${++pageNumber}`);
  await setImmediate();
  return {
    get,
    requests,
    click,
    action(name) {
      const button = elements(root).find((node) => node.getAttribute("data-action") === name);
      assert.ok(button, name);
      click(button);
    },
    input(id, value) {
      const target = get(id);
      target.value = value;
      target.dataset = { field: target.getAttribute("data-field") };
      get("new-form").listeners.input[0]({ target });
    },
    emit(id, type, target) {
      get(id).listeners[type][0]({ target });
    },
    pagehide: () => windowEvents.get("pagehide")(),
    nextPoll() {
      const entry = [...timers].find(([, timer]) => timer.delay >= 1000);
      assert.ok(entry, "expected a scheduled poll");
      const [id, timer] = entry;
      timers.delete(id);
      timer.fn();
      return timer.delay;
    },
    hasPoll: () => [...timers.values()].some(({ delay }) => delay >= 1000),
  };
}

test("a superseded confirmation cannot replace the active launch token", async (t) => {
  const first = deferred();
  const second = deferred();
  const launchBodies = [];
  const app = await browser(t, (method, path, body) => {
    if (path === "/v1/plans") return body.request.input.questions[0] === "First?" ? first.promise : second.promise;
    if (path === "/v1/runs" && method === "POST") {
      launchBodies.push(body);
      return reply({ id: "sample", state: "succeeded" });
    }
    if (path === "/v1/runs/sample") return reply({ id: "sample", state: "succeeded" });
  });
  app.input("question", "First?");
  app.action("review");
  app.action("back-new");
  app.input("question", "Second?");
  app.action("review");
  const plan = { retention: "standard", keys: "host" };
  second.resolve(reply(planned({ confirm_token: "second", key_providers: [] }, plan)));
  await setImmediate();
  first.resolve(reply(planned({ confirm_token: "first", key_providers: [] }, plan)));
  await setImmediate();
  app.action("launch");
  assert.deepEqual(launchBodies, [{ confirm_token: "second" }]);
});

test("leaving confirmation discards a late planning failure", async (t) => {
  const pending = deferred();
  const app = await browser(t, (_, path) => {
    if (path === "/v1/plans") return pending.promise;
  });
  app.action("review");
  app.action("back-new");
  pending.resolve(reply({ error: "Old plan failed." }, 400));
  await setImmediate();
  assert.doesNotMatch(app.get("launch-reasons").textContent, /Old plan failed/);
  assert.equal(app.get("status").textContent, "");
});

test("topic polling backs off on temporary errors and clears its error after recovery", async (t) => {
  const id = "draft";
  let reads = 0;
  const app = await browser(t, (_, path) => {
    if (path === "/v1/topics") return reply({ id, state: "expanding" });
    if (path === `/v1/topics/${id}`) {
      reads += 1;
      if (reads === 1) throw new TypeError("Offline");
      if (reads === 2) return reply({ error: "Unavailable." }, 503);
      return reply({ id, state: "awaiting_review", reviewed: { questions: ["Which standard applies?"] } });
    }
  });
  app.emit("new-form", "change", { type: "checkbox", name: "topic", checked: true });
  app.input("question", "Museum lighting");
  app.action("review");
  app.action("expand");
  await setImmediate();
  assert.match(app.get("error").textContent, /could not be reached/);
  assert.equal(app.nextPoll(), 1000);
  await setImmediate();
  assert.equal(app.get("error").textContent, "Unavailable.");
  assert.equal(app.nextPoll(), 2000);
  await setImmediate();
  assert.equal(app.get("error").textContent, "");
  assert.equal(app.get("proposals").hidden, false);
  assert.equal(app.hasPoll(), false);
});

function openRun(app) {
  const row = elements(app.get("runs-body")).find((node) => node.tagName === "BUTTON");
  app.click(row);
}

test("run polling recovers from a server error and stops when the run finishes", async (t) => {
  const id = "sample";
  let reads = 0;
  const app = await browser(t, (_, path) => {
    if (path === "/v1/runs") return reply({ runs: [{ id }] });
    if (path === `/v1/runs/${id}`) {
      if (++reads === 1) return reply({ error: "Unavailable." }, 503);
      return reply({ id, state: "succeeded" });
    }
  });
  app.click(app.get("nav-runs"));
  await setImmediate();
  openRun(app);
  await setImmediate();
  assert.equal(app.get("error").textContent, "Unavailable.");
  assert.equal(app.nextPoll(), 2000);
  await setImmediate();
  assert.equal(app.get("error").textContent, "");
  assert.match(app.get("run-body").textContent, /succeeded/);
  assert.equal(app.hasPoll(), false);
});

test("a run poll that fails after navigation cannot schedule a retry", async (t) => {
  const pending = deferred();
  const id = "sample";
  const app = await browser(t, (_, path) => {
    if (path === "/v1/runs") return reply({ runs: [{ id }] });
    if (path === `/v1/runs/${id}`) return pending.promise;
  });
  app.click(app.get("nav-runs"));
  await setImmediate();
  openRun(app);
  app.click(app.get("nav-new"));
  pending.resolve(reply({ error: "Unavailable." }, 503));
  await setImmediate();
  assert.equal(app.get("error").textContent, "");
  assert.equal(app.hasPoll(), false);
});

test("a late report response cannot replace a newer report", async (t) => {
  const first = deferred();
  let reads = 0;
  const id = "sample";
  const app = await browser(t, (_, path) => {
    if (path === "/v1/runs") return reply({ runs: [{ id }] });
    if (path === `/v1/runs/${id}`) return reply({ id, state: "succeeded" });
    if (path === `/v1/runs/${id}/report?format=bundle`) {
      if (++reads === 1) return first.promise;
      return reply({ json: { title: "Current report" }, md: "", html: "" });
    }
  });
  for (let attempt = 0; attempt < 2; attempt += 1) {
    app.click(app.get("nav-runs"));
    await setImmediate();
    openRun(app);
    await setImmediate();
    const report = elements(app.get("run-body")).find((node) => node.getAttribute("data-action") === "open-report");
    app.click(report, true);
  }
  await setImmediate();
  first.resolve(reply({ json: { title: "Old report" }, md: "", html: "" }));
  await setImmediate();
  assert.match(app.get("report-body").textContent, /Current report/);
});

test("admin saves refresh the catalog, budget and form evaluation", async (t) => {
  const user = { role: "admin", monthly_usd: 20, remaining_monthly_usd: 20, per_run_usd: 5 };
  let saved = false;
  const reason = "The provider was disabled.";
  const setups = catalog().setups;
  const setup = catalog().kits.gtm.defaults.quick[0];
  const disabled = { ...setups, [setup]: { ...setups[setup], available: false, reason } };
  const app = await browser(t, (method, path) => {
    if (path === "/v1/catalog" && saved) return reply(catalog({ user: { ...user, remaining_monthly_usd: 10 }, setups: disabled }));
    if (path === "/v1/options/evaluate") {
      return reply(saved ? evaluation({ reasons: [reason], setups: {} }) : accepted({ setups: {} }));
    }
    if (path === "/v1/admin/providers" && method === "PATCH") {
      saved = true;
      return reply({});
    }
    if (path === "/v1/admin/users") return reply({ users: [] });
    if (path === "/v1/admin/zdr-attestations") return reply({ attestations: [] });
    if (path === "/v1/admin/audit") return reply({ audit: [] });
    if (path.startsWith("/v1/admin/")) return reply({});
  }, catalog({ user }));
  app.click(app.get("nav-admin"));
  await setImmediate();
  app.action("save-providers");
  await setImmediate();
  app.click(app.get("nav-new"));
  assert.match(app.get("budget").textContent, /\$10\.00 of \$20\.00/);
  assert.match(app.get("provider-options").textContent, /The provider was disabled/);
  assert.match(app.get("new-reasons").textContent, /The provider was disabled/);
  assert.equal(app.get("review").disabled, true);
});

for (const change of ["topic", "topic ID", "retention"]) {
  test(`changing ${change} requires new expansion acknowledgements`, async (t) => {
    const app = await browser(t, () => undefined);
    const selectRetention = (value) => app.emit("new-form", "change", { type: "radio", name: "retention", value, checked: true });
    const boxes = () => elements(app.get("expansion-acks")).filter((node) => node.getAttribute("data-ack") !== null);
    app.emit("new-form", "change", { type: "checkbox", name: "topic", checked: true });
    app.input("question", "Original topic");
    selectRetention("no_capture");
    app.action("review");
    for (const box of boxes()) {
      app.emit("expansion-acks", "change", { dataset: { ack: box.getAttribute("data-ack") }, checked: true });
    }
    assert.equal(app.get("expand").disabled, false);
    if (change === "topic ID") {
      app.emit("topic-id", "input", { value: "revised-topic" });
    } else {
      app.action("back-new");
      if (change === "topic") app.input("question", "Revised topic");
      else selectRetention("zdr");
      app.action("review");
    }
    assert.deepEqual(boxes().map((box) => box.checked), [false, false]);
    assert.equal(app.get("expand").disabled, true);
  });
}

test("pagehide wipes password values and check state even with a check in flight", async (t) => {
  const pending = deferred();
  let checks = 0;
  const app = await browser(t, (_, path) => {
    if (path === "/v1/keys/check") return ++checks === 1 ? reply({ ok: true }) : pending.promise;
  }, catalog({ key_providers: catalog().key_providers.slice(0, 1) }));
  app.click(app.get("nav-keys"));
  const input = () => elements(app.get("key-rows")).find((node) => node.getAttribute("data-key") !== null);
  input().value = "test-key";
  input().dataset = { key: input().getAttribute("data-key") };
  app.emit("key-rows", "input", input());
  app.action("check-keys");
  await setImmediate();
  assert.match(app.get("key-rows").textContent, /✓ checked/);
  const password = input();
  app.action("check-keys");
  app.pagehide();
  assert.equal(password.value, "");
  assert.match(app.get("key-rows").textContent, /not set/);
  pending.resolve(reply({ ok: true }));
  await setImmediate();
  app.click(app.get("nav-keys"));
  assert.equal(input().value, "");
  assert.match(app.get("key-rows").textContent, /not set/);
});

test("viewer startup opens Runs without evaluating the research form", async (t) => {
  const app = await browser(t, (_, path) => {
    if (path === "/v1/runs") return reply({ runs: [] });
  }, catalog({ user: { role: "viewer" } }));
  assert.equal(app.get("screen-runs").hidden, false);
  assert.equal(app.get("nav-new").hidden, true);
  assert.deepEqual(app.requests.map(([method, path]) => [method, path]), [
    ["GET", "/v1/catalog"],
    ["GET", "/v1/runs"],
  ]);
});
