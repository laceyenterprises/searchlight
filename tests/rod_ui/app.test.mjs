import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { setImmediate, setTimeout as delay } from "node:timers/promises";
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

async function browser(t, route, listing = catalog(), storage = new Map()) {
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
    sessionStorage: {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    },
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
    async evaluate() {
      const entry = [...timers].find(([, timer]) => timer.delay === 250);
      assert.ok(entry, "expected a scheduled evaluation");
      const [id, timer] = entry;
      timers.delete(id);
      await timer.fn();
    },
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
  await app.evaluate();
  app.action("review");
  app.action("back-new");
  app.input("question", "Second?");
  await app.evaluate();
  app.action("review");
  const plan = { retention: "standard", keys: "host" };
  second.resolve(reply(planned({ confirm_token: "second", key_providers: [] }, plan)));
  await setImmediate();
  first.resolve(reply(planned({ confirm_token: "first", key_providers: [] }, plan)));
  await setImmediate();
  app.action("launch");
  assert.equal(launchBodies.length, 1);
  assert.equal(launchBodies[0].confirm_token, "second");
  assert.match(launchBodies[0].idempotency_key, /^[0-9a-f]{32}$/);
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
      if (reads === 3) return new Response("<html>temporary proxy page</html>");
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
  assert.equal(app.nextPoll(), 4000);
  await setImmediate();
  assert.equal(app.get("error").textContent, "");
  assert.equal(app.get("proposals").hidden, false);
  assert.equal(app.hasPoll(), false);
});

function beginTopic(app, retention = "standard") {
  app.emit("new-form", "change", { type: "checkbox", name: "topic", checked: true });
  app.input("question", "Museum lighting");
  app.emit("new-form", "change", { type: "radio", name: "retention", value: retention, checked: true });
  app.action("review");
  for (const box of elements(app.get("expansion-acks"))) {
    const ack = box.getAttribute("data-ack");
    if (ack !== null) app.emit("expansion-acks", "change", { dataset: { ack }, checked: true });
  }
  app.action("expand");
}

const proposal = { id: "draft", state: "awaiting_review", reviewed: { questions: ["Which standard applies?"] } };
const frozen = (questions = proposal.reviewed.questions) => ({
  ...proposal, state: "frozen", reviewed: { questions }, frozen_set: { questions: questions.map((text) => ({ text })) },
});

test("a stale frozen response cannot approve questions that differ from the editor", async (t) => {
  const pending = deferred();
  const original = proposal.reviewed.questions[0];
  const revised = "Which revision applies?";
  let saved = proposal;
  let plannedQuestions;
  let writes = 0;
  const app = await browser(t, (_, path, body) => {
    if (path === "/v1/topics") return reply({ id: "draft", state: "expanding" });
    if (path === "/v1/topics/draft") return reply(saved);
    if (path === "/v1/topics/draft/questions") {
      saved = frozen(body.questions);
      return ++writes === 2 ? pending.promise : reply(saved);
    }
    if (path === "/v1/plans" && body.request.input.topic_draft === saved.id) {
      plannedQuestions = saved.frozen_set.questions;
      return reply(planned({}, { frozen_set: { questions: plannedQuestions } }));
    }
  });
  const editQuestion = (value) => app.emit("proposal-table", "input", { dataset: { question: "0" }, value });
  beginTopic(app);
  await setImmediate();
  app.action("freeze");
  await setImmediate();
  assert.equal(app.get("review-next").disabled, false);
  editQuestion(revised);
  app.action("freeze");
  editQuestion(original);
  pending.resolve(reply(saved));
  await setImmediate();
  assert.equal(app.get("review-next").disabled, true);
  app.action("freeze");
  await setImmediate();
  assert.equal(app.get("review-next").disabled, false);
  app.action("confirm");
  await setImmediate();
  assert.deepEqual(plannedQuestions, [{ text: original }]);
  assert.equal(app.requests.filter(([, path]) => path === "/v1/plans").length, 1);
});

test("re-freeze submits reverted edits with the current revision and surfaces desk refusals", async (t) => {
  const original = proposal.reviewed.questions[0];
  const edited = "Which revision applies?";
  let saved = { ...proposal, revision: 1 };
  let rejection;
  const writes = [];
  const app = await browser(t, (_, path, body) => {
    if (path === "/v1/topics") return reply({ id: "draft", state: "expanding" });
    if (path === "/v1/topics/draft") return reply(saved);
    if (path === "/v1/topics/draft/questions") {
      writes.push(body);
      if (rejection) return reply({ error: rejection === 400 ? "Invalid questions." : "Draft revision changed." }, rejection);
      saved = { ...frozen(body.questions), reviewed: proposal.reviewed, revision: saved.revision + 1 };
      return reply(saved);
    }
  });
  const edit = (value) => app.emit("proposal-table", "input", { dataset: { question: "0" }, value });
  beginTopic(app);
  await setImmediate();
  edit(edited);
  app.action("freeze");
  await setImmediate();
  assert.equal(app.get("review-next").disabled, false);
  assert.deepEqual(writes[0], { expected_revision: 1, questions: [edited] });
  edit(original);
  for (const [status, message] of [[400, /Invalid questions/], [409, /Draft revision changed/]]) {
    rejection = status;
    app.action("freeze");
    await setImmediate();
    assert.match(app.get("error").textContent, message);
    assert.equal(app.get("review-next").disabled, true);
    assert.deepEqual(writes.at(-1), { expected_revision: 2, questions: [original] });
  }
  rejection = null;
  app.action("freeze");
  await setImmediate();
  assert.deepEqual(writes.at(-1), { expected_revision: 2, questions: [original] });
  assert.equal(app.get("review-next").disabled, false);
});

test("a different frozen question in the plan sends the user back to review", async (t) => {
  let saved = proposal;
  const app = await browser(t, (_, path, body) => {
    if (path === "/v1/topics") return reply({ id: "draft", state: "expanding" });
    if (path === "/v1/topics/draft") return reply(saved);
    if (path === "/v1/topics/draft/questions") return reply(saved = frozen(body.questions));
    if (path === "/v1/plans") return reply(planned({}, { frozen_set: saved.frozen_set }));
  });
  beginTopic(app);
  await setImmediate();
  app.action("freeze");
  await setImmediate();
  assert.equal(app.get("review-next").disabled, false);
  saved = frozen(["Which replacement standard applies?"]);
  app.action("confirm");
  await setImmediate();
  assert.equal(app.get("screen-review").hidden, false);
  assert.equal(app.get("review-next").disabled, true);
  assert.equal(app.get("launch").disabled, true);
  assert.match(app.get("error").textContent, /planned different questions/);
  app.action("launch");
  assert.equal(app.requests.some(([method, path]) => method === "POST" && path === "/v1/runs"), false);
  app.action("freeze");
  await setImmediate();
  assert.deepEqual(saved.frozen_set.questions, [{ text: proposal.reviewed.questions[0] }]);
  assert.equal(app.get("review-next").disabled, false);
});

test("a lost expansion response retries with the same idempotency key", async (t) => {
  const keys = [];
  const app = await browser(t, (_, path, body) => {
    if (path === "/v1/topics") {
      keys.push(body.idempotency_key);
      if (keys.length === 1) throw new TypeError("Original request delayed upstream");
      if (keys.length === 2) return reply({ error: "Invalid API key" }, 400);
      return reply({ id: "draft", state: "expanding" });
    }
    if (path === "/v1/topics/draft") return reply(proposal);
  });
  beginTopic(app);
  await setImmediate();
  assert.equal(app.get("expand").disabled, false);
  app.action("expand");
  await setImmediate();
  app.action("expand");
  await setImmediate();
  assert.match(keys[0], /^[0-9a-f]{32}$/);
  assert.deepEqual(keys, [keys[0], keys[0], keys[0]]);
  assert.equal(app.get("proposals").hidden, false);
});

test("an older Runs response cannot replace the refreshed list", async (t) => {
  const first = deferred();
  let reads = 0;
  const app = await browser(t, (_, path) => {
    if (path === "/v1/runs") return ++reads === 1 ? first.promise : reply({ runs: [{ id: "current", state: "queued" }] });
  });
  app.click(app.get("nav-runs"));
  app.action("refresh-runs");
  await setImmediate();
  first.resolve(reply({ runs: [{ id: "older", state: "queued" }] }));
  await setImmediate();
  assert.match(app.get("runs-body").textContent, /current/);
  assert.doesNotMatch(app.get("runs-body").textContent, /older/);
});

test("a lost freeze response recovers the saved proposals without replacing them", async (t) => {
  let saved = proposal;
  const app = await browser(t, (_, path, body) => {
    if (path === "/v1/topics") return reply({ id: "draft", state: "expanding" });
    if (path === "/v1/topics/draft") return reply(saved);
    if (path === "/v1/topics/draft/questions") {
      assert.deepEqual(body, {});
      saved = frozen();
      throw new TypeError("Response lost after commit");
    }
  });
  beginTopic(app);
  await setImmediate();
  app.action("freeze");
  await setImmediate();
  assert.equal(app.get("review-next").disabled, false);
  assert.equal(app.requests.filter(([, path]) => path.endsWith("/questions")).length, 1);
});

test("a revision conflict refreshes the draft after a lost freeze response and failed read", async (t) => {
  let saved = { ...proposal, revision: 1 };
  let failRead = false;
  const writes = [];
  const app = await browser(t, (_, path, body) => {
    if (path === "/v1/topics") return reply({ id: "draft", state: "expanding" });
    if (path === "/v1/topics/draft") {
      if (failRead) {
        failRead = false;
        return reply({ error: "Desk unavailable." }, 503);
      }
      return reply(saved);
    }
    if (path === "/v1/topics/draft/questions") {
      writes.push(body);
      if (body.expected_revision !== saved.revision) {
        return reply({ error: "The topic draft changed. Review its current revision." }, 409);
      }
      saved = { ...frozen(body.questions), revision: saved.revision + 1 };
      if (writes.length === 1) {
        failRead = true;
        throw new TypeError("Response lost after commit");
      }
      return reply(saved);
    }
  });
  beginTopic(app);
  await setImmediate();
  app.action("freeze");
  await setImmediate();
  assert.match(app.get("error").textContent, /Desk unavailable/);
  const edited = "Which revision applies?";
  app.emit("proposal-table", "input", { dataset: { question: "0" }, value: edited });
  app.action("freeze");
  await setImmediate();
  assert.match(app.get("error").textContent, /draft changed/);
  assert.equal(app.get("review-next").disabled, true);
  app.action("freeze");
  await setImmediate();
  assert.deepEqual(writes.map(({ expected_revision }) => expected_revision), [1, 1, 2]);
  assert.deepEqual(saved.frozen_set.questions, [{ text: edited }]);
  assert.equal(app.get("review-next").disabled, false);
  assert.equal(app.requests.filter(([, path]) => path === "/v1/topics").length, 1);
});

for (const edit of ["topic", "row"]) {
  test(`a delayed freeze cannot confirm a superseded ${edit}`, async (t) => {
    const pending = deferred();
    const reevaluation = deferred();
    let writes = 0;
    let saved = { ...proposal, revision: 1 };
    const app = await browser(t, (_, path, body) => {
      if (path === "/v1/topics") return reply({ id: "draft", state: "expanding" });
      if (path === "/v1/topics/draft") return reply(saved);
      if (path === "/v1/topics/draft/questions") {
        if (body.expected_revision !== saved.revision) return reply({ error: "Draft revision changed." }, 409);
        saved = { ...frozen(body.questions), revision: saved.revision + 1 };
        return ++writes === 1 ? pending.promise : reply(saved);
      }
      if (path === "/v1/options/evaluate" && body.request.input.topic_draft) return reevaluation.promise;
    });
    beginTopic(app);
    await setImmediate();
    app.action("freeze");
    assert.deepEqual(app.requests.findLast(([, path]) => path.endsWith("/questions"))[2], { expected_revision: 1 });
    if (edit === "topic") {
      app.action("back-new");
      app.input("question", "A different topic");
      app.action("review");
    } else {
      app.emit("proposal-table", "input", { dataset: { question: "0" }, value: "Which revision applies?" });
      assert.equal(app.get("freeze-questions").disabled, true);
    }
    pending.resolve(reply(saved));
    await setImmediate();
    assert.equal(app.get("review-next").disabled, true);
    assert.ok(!app.requests.some(([, path, body]) => path === "/v1/options/evaluate" && body.request.input.topic_draft));
    if (edit === "topic") {
      assert.match(app.get("topic-summary").textContent, /A different topic/);
      assert.equal(app.get("expand").disabled, false);
    } else {
      app.action("freeze");
      await setImmediate();
      assert.deepEqual(app.requests.findLast(([, path]) => path.endsWith("/questions"))[2], {
        expected_revision: 2,
        questions: ["Which revision applies?"],
      });
      assert.equal(app.get("review-next").disabled, true);
      reevaluation.resolve(reply(accepted()));
      await setImmediate();
      assert.equal(app.get("review-next").disabled, false);
    }
  });
}

for (const outcome of ["missing", "expansion_failed"]) {
  test(`a private topic with ${outcome} can be expanded again with fresh acknowledgements`, async (t) => {
    let reads = 0;
    const app = await browser(t, (_, path) => {
      if (path === "/v1/topics") return reply({ id: "draft", state: "expanding" });
      if (path === "/v1/topics/draft") {
        if (++reads === 1) return reply({ id: "draft", state: "expanding" });
        return outcome === "missing" ? reply({ error: "Missing." }, 404)
          : reply({ id: "draft", state: "expanding", reason: outcome });
      }
    });
    beginTopic(app, "no_capture");
    await setImmediate();
    app.nextPoll();
    await setImmediate();
    assert.equal(app.hasPoll(), false);
    assert.equal(app.get("status").textContent, "");
    assert.match(app.get("topic-summary").textContent, /Museum lighting/);
    if (outcome === "missing") assert.match(app.get("expansion-reasons").textContent, /Expand the topic again/);
    else assert.match(app.get("error").textContent, /expansion failed/);
    assert.equal(app.get("expand").disabled, true);
    const boxes = elements(app.get("expansion-acks")).filter((node) => node.getAttribute("data-ack") !== null);
    assert.deepEqual(boxes.map((box) => box.checked), [false, false]);
    for (const box of boxes) {
      app.emit("expansion-acks", "change", { dataset: { ack: box.getAttribute("data-ack") }, checked: true });
    }
    app.action("expand");
    const expansions = app.requests.filter(([, path]) => path === "/v1/topics");
    assert.equal(expansions.length, 2);
    const [first, second] = expansions.map(([method, path, body]) => {
      const { idempotency_key: key, ...settings } = body;
      assert.match(key, /^[0-9a-f]{32}$/);
      return { method, path, key, settings };
    });
    assert.notEqual(second.key, first.key);
    assert.deepEqual(second, { ...first, key: second.key });
    await setImmediate();
  });
}

test("editing an expansion after response loss preserves admission for the normalized topic", async (t) => {
  let calls = 0;
  const app = await browser(t, (_, path) => {
    if (path === "/v1/topics") {
      if (++calls === 1) throw new TypeError("Response lost.");
      return reply(proposal);
    }
    if (path === "/v1/topics/draft") return reply(proposal);
  });
  beginTopic(app);
  await setImmediate();
  app.action("back-new");
  app.input("question", "Museum lighting ");
  app.action("review");
  app.action("expand");
  await setImmediate();
  const requests = app.requests.filter(([, path]) => path === "/v1/topics");
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[0][2], requests[1][2]);
  assert.equal(app.get("proposals").hidden, false);
});

test("a delivered expansion remains attached after a whitespace-only edit", async (t) => {
  const app = await browser(t, (_, path) => {
    if (path === "/v1/topics") return reply({ id: "draft", state: "expanding" });
    if (path === "/v1/topics/draft") return reply(proposal);
  });
  beginTopic(app);
  await setImmediate();
  app.action("back-new");
  app.input("question", "Museum lighting ");
  app.action("review");
  assert.equal(app.get("proposals").hidden, false);
  assert.equal(app.get("expand").disabled, true);
  app.action("expand");
  assert.equal(app.requests.filter(([, path]) => path === "/v1/topics").length, 1);
});

for (const [name, value] of [["retention", "no_capture"], ["keys", "byok"]]) {
  test(`changing ${name} detaches a frozen draft and preserves the topic`, async (t) => {
    const app = await browser(t, (_, path, body) => {
      if (path === "/v1/topics") return reply({ id: "draft", state: "expanding" });
      if (path === "/v1/topics/draft") return reply(proposal);
      if (path === "/v1/topics/draft/questions") return reply(frozen(body.questions));
    });
    beginTopic(app);
    await setImmediate();
    app.action("freeze");
    await setImmediate();
    assert.equal(app.get("review-next").disabled, false);
    app.action("back-new");
    app.emit("new-form", "change", { type: "radio", name, value, checked: true });
    await app.evaluate();
    assert.deepEqual(app.requests.at(-1)[2].request.input.questions, []);
    app.action("review");
    assert.equal(app.get("proposals").hidden, true);
    assert.match(app.get("topic-summary").textContent, /Museum lighting/);
    assert.match(app.get("expansion-reasons").textContent, /Expand this topic again/);
  });
}

function openRun(app) {
  const row = elements(app.get("runs-body")).find((node) => node.tagName === "BUTTON");
  app.click(row);
}

for (const [action, endpoint] of [["cancel-run", "cancel"], ["resume-run", "resume"], ["toggle-sharing", "sharing"]]) {
  test(`a late ${action} response leaves the next run selected`, async (t) => {
    const pending = deferred();
    const runs = [
      { id: "first", state: "held", retention: "standard", can_write: true },
      { id: "second", state: "succeeded" },
    ];
    const app = await browser(t, (_, path) => {
      if (path === "/v1/runs") return reply({ runs });
      if (path === "/v1/runs/first") return reply(runs[0]);
      if (path === "/v1/runs/second") return reply(runs[1]);
      if (path === `/v1/runs/first/${endpoint}`) return pending.promise;
    }, catalog({ user: { role: "researcher" } }));
    app.click(app.get("nav-runs"));
    await setImmediate();
    const rows = () => elements(app.get("runs-body")).filter((node) => node.tagName === "BUTTON");
    app.click(rows()[0]);
    await setImmediate();
    const button = elements(app.get("run-body")).find((node) => node.getAttribute("data-action") === action);
    assert.ok(button);
    app.click(button, true);
    app.click(app.get("nav-runs"));
    await setImmediate();
    app.click(rows()[1]);
    await setImmediate();
    pending.resolve(reply(runs[0]));
    await setImmediate();
    assert.equal(app.get("run-heading").textContent, "Run second");
    assert.equal(app.requests.filter(([, path]) => path === "/v1/runs/first").length, 1);
  });
}

test("run polling recovers from a server error and stops when the run finishes", async (t) => {
  const id = "sample";
  let reads = 0;
  const app = await browser(t, (_, path) => {
    if (path === "/v1/runs") return reply({ runs: [{ id }] });
    if (path === `/v1/runs/${id}`) {
      if (++reads === 1) return reply({ error: "Unavailable." }, 503);
      if (reads === 2) return new Response("<html>temporary proxy page</html>");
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
  assert.equal(app.nextPoll(), 4000);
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

test("changing the effective topic ID clears the ZDR attestation but keeps the expansion key", async (t) => {
  const app = await browser(t, (_, path, body) => {
    if (path === "/v1/topics" && body.zdr_self_attested.includes("openai")) {
      return reply({ id: "draft", state: "expanding" });
    }
    if (path === "/v1/topics") return reply({ error: "The key needs a ZDR self-attestation." }, 400);
    if (path === "/v1/topics/draft") return reply(proposal);
  });
  const acknowledge = () => {
    for (const box of elements(app.get("expansion-acks"))) {
      const ack = box.getAttribute("data-ack");
      if (ack !== null) app.emit("expansion-acks", "change", { dataset: { ack }, checked: true });
    }
  };
  app.emit("new-form", "change", { type: "checkbox", name: "topic", checked: true });
  app.input("question", "Museum lighting");
  for (const [name, value] of [["keys", "byok"], ["retention", "zdr"]]) {
    app.emit("new-form", "change", { type: "radio", name, value, checked: true });
  }
  app.click(app.get("nav-keys"));
  enterKey(app, "openai");
  app.emit("key-rows", "change", { name: "self_attested", value: "openai", checked: true });
  app.click(app.get("nav-new"));
  app.action("review");
  acknowledge();
  app.action("expand");
  await setImmediate();
  app.emit("topic-id", "input", { value: "revised-topic" });
  acknowledge();
  app.action("expand");
  await setImmediate();
  const bodies = app.requests.filter(([, path]) => path === "/v1/topics").map(([, , body]) => body);
  assert.deepEqual(bodies.map((body) => body.topic.topic), ["museum-lighting", "revised-topic"]);
  assert.deepEqual(bodies.map((body) => body.zdr_self_attested), [["openai"], []]);
  assert.deepEqual(bodies[1].byok, bodies[0].byok);
  assert.match(app.get("error").textContent, /needs a ZDR self-attestation/);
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

for (const change of ["replace", "remove", "forget", "pagehide"]) {
  test(`${change} clears the ZDR attestation for the previous key`, async (t) => {
    const app = await browser(t, () => undefined);
    for (const [name, value] of [["keys", "byok"], ["retention", "zdr"]]) {
      app.emit("new-form", "change", { type: "radio", name, value, checked: true });
    }
    app.click(app.get("nav-keys"));
    const key = app.get("key-openai");
    key.dataset = { key: "openai" };
    key.value = "first-key";
    app.emit("key-rows", "input", key);
    app.emit("key-rows", "change", { name: "self_attested", value: "openai", checked: true });
    await app.evaluate();
    assert.deepEqual(app.requests.at(-1)[2].request.zdr_self_attested, ["openai"]);

    if (change === "forget") app.action("forget-keys");
    else if (change === "pagehide") app.pagehide();
    else {
      key.value = change === "replace" ? "second-key" : "";
      app.emit("key-rows", "input", key);
    }
    assert.equal(app.get("attest-openai").checked, false);
    assert.equal(app.get("attest-openai").disabled, change !== "replace");
    await app.evaluate();
    assert.deepEqual(app.requests.at(-1)[2].request.zdr_self_attested, []);
  });
}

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

function enterKey(app, provider, value = `${provider}-test-key`) {
  const key = app.get(`key-${provider}`);
  key.dataset = { key: provider };
  key.value = value;
  app.emit("key-rows", "input", key);
}

test("a lost launch response can be recovered without planning a second run", async (t) => {
  let posted = 0;
  const app = await browser(t, (method, path) => {
    if (path === "/v1/plans") return reply(planned({ key_providers: [] }, { retention: "standard", keys: "host" }));
    if (method === "POST" && path === "/v1/runs") {
      if (++posted === 1) throw new TypeError("Response lost after commit.");
      return reply({ id: "admitted", state: "succeeded" });
    }
    if (path === "/v1/runs/admitted") return reply({ id: "admitted", state: "succeeded" });
  });
  app.input("question", "First?");
  await app.evaluate();
  app.action("review");
  await setImmediate();
  app.action("launch");
  await setImmediate();
  assert.equal(app.get("plan-again").disabled, true);
  assert.equal(app.get("launch").textContent, "Retry launch");
  app.action("back-new");
  app.input("question", "Second?");
  await app.evaluate();
  app.action("review");
  app.action("launch");
  await setImmediate();
  assert.equal(app.get("screen-run").hidden, false);
  assert.equal(app.requests.filter(([, path]) => path === "/v1/plans").length, 1);
  const requests = app.requests.filter(([method, path]) => method === "POST" && path === "/v1/runs");
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[0][2], requests[1][2]);
});

test("empty launch recovery restores the inline planning control", async (t) => {
  let launches = 0;
  const app = await browser(t, (_, path) => {
    if (path === "/v1/plans") return reply(planned({ key_providers: [] }, { retention: "standard", keys: "host" }));
    if (path === "/v1/runs") {
      if (++launches === 1) throw new TypeError("Response lost.");
      return reply({ error: "Confirmation expired." }, 409);
    }
    if (path === "/v1/runs/recover") return reply({ run: null });
  });
  app.input("question", "First?");
  await app.evaluate();
  app.action("review");
  await setImmediate();
  app.action("launch");
  await setImmediate();
  app.action("launch");
  await setImmediate();
  assert.equal(app.get("plan-again").disabled, true);
  app.click(elements(app.get("admitted-run")).find((node) => node.tagName === "BUTTON" && node.textContent === "Recover launch"));
  await setImmediate();
  assert.match(app.get("status").textContent, /can start a new plan/);
  assert.equal(app.get("plan-again").disabled, false);
  assert.doesNotMatch(app.get("confirm-body").textContent, /Planning/);
});

for (const timing of ["before starting the next request", "after leaving confirmation", "after replacing the key"]) {
  const expectation = timing === "after replacing the key" ? "preserves the new attestation" : "clears its attestation";
  test(`a ZDR launch ${expectation} ${timing}`, async (t) => {
    const firstLaunch = deferred();
    const app = await browser(t, (method, path, body) => {
      if (path === "/v1/plans") {
        const token = body.request.input.questions[0];
        return reply(planned({ confirm_token: token, key_providers: ["openai"] }, { retention: "zdr", keys: "byok" }));
      }
      if (method === "POST" && path === "/v1/runs") return firstLaunch.promise;
      if (path === "/v1/runs/first") return reply({ id: "first", state: "succeeded" });
    });
    app.emit("new-form", "change", { type: "radio", name: "keys", value: "byok", checked: true });
    app.emit("new-form", "change", { type: "radio", name: "retention", value: "zdr", checked: true });
    app.input("question", "First?");
    app.click(app.get("nav-keys"));
    enterKey(app, "openai");
    app.emit("key-rows", "change", { name: "self_attested", value: "openai", checked: true });
    app.click(app.get("nav-new"));
    await app.evaluate();
    app.action("review");
    await setImmediate();
    for (const box of elements(app.get("confirm-acks"))) {
      const ack = box.getAttribute("data-ack");
      if (ack !== null) app.emit("confirm-acks", "change", { dataset: { ack }, checked: true });
    }
    app.action("launch");
    assert.deepEqual(app.requests.find(([method, path]) => method === "POST" && path === "/v1/runs")[2].byok, { openai: "openai-test-key" });
    assert.equal(app.get("plan-again").disabled, true);
    app.click(app.get("plan-again"));
    assert.equal(app.requests.filter(([, path]) => path === "/v1/plans").length, 1);
    if (timing === "after replacing the key") {
      app.click(app.get("nav-keys"));
      enterKey(app, "openai", "replacement-key");
      app.emit("key-rows", "change", { name: "self_attested", value: "openai", checked: true });
      firstLaunch.resolve(reply({ id: "first", state: "succeeded" }));
      await setImmediate();
      app.click(app.get("nav-keys"));
      assert.equal(app.get("attest-openai").checked, true);
      assert.match(app.get("admitted-run").textContent, /Open admitted run first/);
      return;
    }
    if (timing === "before starting the next request") {
      firstLaunch.resolve(reply({ id: "first", state: "succeeded" }));
      await setImmediate();
      assert.equal(app.get("screen-run").hidden, false);
      app.click(app.get("nav-keys"));
      assert.equal(app.get("attest-openai").checked, false);
      app.click(app.get("nav-new"));
    } else {
      app.action("back-new");
    }
    app.input("question", "Second?");
    await app.evaluate();
    app.action("review");
    await setImmediate();
    if (timing === "after leaving confirmation") {
      assert.equal(app.requests.filter(([, path]) => path === "/v1/plans").length, 1);
      firstLaunch.resolve(reply({ id: "first", state: "succeeded" }));
      await setImmediate();
      assert.match(app.get("admitted-run").textContent, /Open admitted run first/);
      app.action("review");
      await setImmediate();
    }
    const plans = app.requests.filter(([, path]) => path === "/v1/plans");
    assert.deepEqual(plans.map(([, , body]) => body.request.zdr_self_attested), [["openai"], []]);
    assert.equal(app.get("screen-confirm").hidden, false);
    assert.equal(app.get("screen-run").hidden, true);
    app.click(app.get("nav-keys"));
    assert.equal(app.get("key-openai").value, "openai-test-key");
    assert.equal(app.get("attest-openai").checked, false);
  });
}

test("a held BYOK run opened in a fresh page sends only its required keys", async (t) => {
  const run = { id: "held", state: "held", keys: "byok", retention: "standard", can_write: true, key_providers: ["anthropic"] };
  const app = await browser(t, (_, path) => {
    if (path === "/v1/runs") return reply({ runs: [{ id: run.id }] });
    if (path === "/v1/runs/held") return reply(run);
    if (path === "/v1/runs/held/resume") return reply({ ...run, state: "queued" });
  });
  app.click(app.get("nav-keys"));
  enterKey(app, "openai");
  enterKey(app, "anthropic");
  app.click(app.get("nav-runs"));
  await setImmediate();
  openRun(app);
  await setImmediate();
  const button = elements(app.get("run-body")).find((node) => node.getAttribute("data-action") === "resume-run");
  app.click(button, true);
  assert.deepEqual(app.requests.find(([, path]) => path.endsWith("/resume"))[2], { byok: { anthropic: "anthropic-test-key" } });
  await setImmediate();
});

for (const end of ["expiry", "discard", "navigation"]) {
  test(`private report clears its display and downloads after ${end}`, async (t) => {
    const run = { id: "private", state: "succeeded", retention: "zdr", can_write: true };
    const app = await browser(t, (_, path) => {
      if (path === "/v1/runs") return reply({ runs: [run] });
      if (path === "/v1/runs/private") return reply(run);
      if (path.endsWith("format=bundle")) return reply({ json: { title: "Private content" }, md: "Private markdown", html: "Private HTML", expires_in_ms: 60000 });
      if (path.endsWith("format=md") && end === "discard") return reply({ error: "Missing." }, 404);
    });
    app.click(app.get("nav-runs"));
    await setImmediate();
    openRun(app);
    await setImmediate();
    app.click(elements(app.get("run-body")).find((node) => node.getAttribute("data-action") === "open-report"), true);
    await setImmediate();
    assert.match(app.get("report-body").textContent, /Private content/);
    const download = elements(app.get("downloads")).find((node) => node.tagName === "BUTTON");
    if (end === "expiry") app.nextPoll();
    if (end === "navigation") app.click(app.get("nav-runs"));
    app.click(download);
    await setImmediate();
    assert.doesNotMatch(app.get("report-body").textContent, /Private content/);
    assert.equal(elements(app.get("downloads")).filter((node) => node.tagName === "BUTTON").length, 0);
    assert.equal(app.requests.filter(([, path]) => path.endsWith("format=md")).length, end === "discard" ? 1 : 0);
  });
}


test("reload recovers a committed launch before allowing another plan", async (t) => {
  const storage = new Map();
  let admission;
  const app = await browser(t, (_, path, body) => {
    if (path === "/v1/plans") {
      return reply(planned({ confirm_token: "0123456789abcdef0123456789abcdef", key_providers: [] }, { retention: "standard", keys: "host" }));
    }
    if (path === "/v1/runs") {
      admission = body;
      throw new TypeError("Response lost.");
    }
  }, catalog(), storage);
  app.input("question", "Museum lighting");
  await app.evaluate();
  app.action("review");
  await setImmediate();
  assert.equal(app.get("launch").disabled, false, app.get("launch-reasons").textContent);
  app.action("launch");
  await setImmediate();
  assert.ok(admission, "the browser sent the launch before its response was lost");
  assert.equal(storage.size, 1);
  const persisted = JSON.parse([...storage.values()][0]);
  assert.deepEqual(persisted, {
    confirm_token: admission.confirm_token,
    idempotency_key: admission.idempotency_key,
  });
  const run = { id: "original-run", state: "succeeded" };
  let recoveries = 0;
  const reloaded = await browser(t, (_, path, body) => {
    if (path === "/v1/runs/recover") {
      assert.deepEqual(body, persisted);
      if (++recoveries === 1) return reply({ error: "Unavailable." }, 503);
      return reply({ run });
    }
    if (path === "/v1/runs/original-run") return reply(run);
  }, catalog(), storage);
  assert.equal(storage.size, 1);
  reloaded.action("review");
  await setImmediate();
  assert.equal(storage.size, 0);
  assert.equal(reloaded.get("screen-run").hidden, false);
  assert.equal(reloaded.requests.some(([, path]) => path === "/v1/plans" || path === "/v1/runs"), false);
});

const liveDesk = process.env.ROD_UI_LIVE_DESK;

test("browser recovers a real committed launch using only session storage", { skip: !liveDesk }, async (t) => {
  const { base, headers, request } = JSON.parse(liveDesk);
  const send = (method, path, body) => fetch(`${base}${path}`, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
  const catalogResponse = await send("GET", "/v1/catalog");
  assert.equal(catalogResponse.status, 200);
  const listing = await catalogResponse.json();
  const storage = new Map();
  let originalLaunch;
  const app = await browser(t, async (method, path, body) => {
    if (path === "/v1/runs") {
      if (!originalLaunch) {
        originalLaunch = body;
        throw new TypeError("Original launch delayed upstream.");
      }
    }
    if (path === "/v1/catalog") return reply(listing);
    return send(method, path, body);
  }, listing, storage);
  app.input("question", request.input.questions[0]);
  app.input("max-usd", `${request.budget.max_usd}`);
  const change = (type, name, value, checked = true) =>
    app.emit("new-form", "change", { type, name, value, checked });
  change("radio", "kit", request.kit);
  change("radio", "diligence", request.diligence);
  change("radio", "keys", request.keys);
  for (const route of listing.routes) {
    change("checkbox", "routes", route, request.routes.includes(route));
  }
  for (const setup of Object.keys(listing.setups)) {
    change("checkbox", "setups", setup, request.setups.includes(setup));
  }
  app.click(app.get("nav-keys"));
  enterKey(app, "xai");
  app.click(app.get("nav-new"));
  await app.evaluate();
  app.action("review");
  await waitFor(() => !app.get("launch").disabled, () => app.get("launch-reasons").textContent);
  const [, , plannedBody] = app.requests.find(([, path]) => path === "/v1/plans");
  for (const field of ["kit", "diligence", "routes", "setups", "keys", "budget"]) {
    assert.deepEqual(plannedBody.request[field], request[field], field);
  }
  app.action("launch");
  await waitFor(() => app.get("launch").textContent === "Retry launch");
  app.click(app.get("nav-keys"));
  app.action("forget-keys");
  app.action("review");
  app.action("launch");
  await waitFor(() => app.get("admitted-run").textContent === "Recover launch");
  assert.equal(app.get("launch").textContent, "Launch");
  assert.equal(app.get("launch").disabled, true);
  assert.equal(storage.size, 1);
  assert.equal(app.get("plan-again").disabled, true);
  const response = await send("POST", "/v1/runs", originalLaunch);
  assert.equal(response.status, 202, await response.clone().text());
  const admitted = await response.json();

  let recovered;
  const reloaded = await browser(t, (method, path, body) => {
    if (path === "/v1/runs/recover") {
      return send(method, path, body).then(async (response) => {
        recovered = await response.clone().json();
        return response;
      });
    }
    if (path.startsWith("/v1/runs/")) return send(method, path, body);
  }, listing, storage);
  await waitFor(() => !reloaded.get("screen-run").hidden);
  assert.equal(recovered.run.id, admitted.id);
  assert.equal(storage.size, 0);
  assert.equal(reloaded.requests.some(([, path]) => path === "/v1/plans" || path === "/v1/runs"), false);
});

async function waitFor(predicate, message = () => "Timed out waiting for the browser") {
  for (let attempt = 0; attempt < 100; attempt += 1) {
    if (predicate()) return;
    await delay(20);
  }
  assert.fail(message());
}

test("topic edit and undo restores the delivered question review", async (t) => {
  const reopened = deferred();
  let reads = 0;
  const app = await browser(t, (_, path) => {
    if (path === "/v1/topics") return reply({ id: "draft", state: "expanding" });
    if (path === "/v1/topics/draft") return ++reads === 1 ? reply(proposal) : reopened.promise;
  });
  beginTopic(app);
  await setImmediate();
  assert.equal(app.get("question-0").value, proposal.reviewed.questions[0]);
  assert.equal(app.get("question-1"), null);
  app.emit("proposal-table", "input", { dataset: { question: "0" }, value: "Which new standard applies?" });
  app.action("add-question");
  const added = app.get("question-1");
  assert.equal(added.value, "");
  assert.equal(added.ownerDocument.activeElement, added);
  app.emit("proposal-table", "input", { dataset: { question: "1" }, value: "Which areas need lighting?" });
  app.action("back-new");
  app.input("question", "Museum lighting specifications");
  app.input("question", "Museum lighting");
  app.action("review");
  assert.equal(reads, 2);
  assert.equal(app.get("proposals").hidden, true);
  reopened.resolve(reply(proposal));
  await setImmediate();
  assert.equal(app.get("proposals").hidden, false);
  assert.equal(app.get("expand").disabled, true);
  assert.equal(app.get("question-0").value, "Which new standard applies?");
  assert.equal(app.get("question-1").value, "Which areas need lighting?");
  assert.equal(app.requests.filter(([, path]) => path === "/v1/topics").length, 1);
});

test("browser reopens a real expansion after editing and undoing the topic", { skip: !liveDesk }, async (t) => {
  const { base, headers, question } = JSON.parse(liveDesk);
  const catalogResponse = await fetch(`${base}/v1/catalog`, { headers });
  assert.equal(catalogResponse.status, 200);
  const { expansion } = await catalogResponse.json();
  const listing = catalog({ expansion, key_providers: [expansion.provider] });
  const app = await browser(t, (method, path, body) => {
    if (path.startsWith("/v1/topics")) {
      return fetch(`${base}${path}`, {
        method, headers, body: body === undefined ? undefined : JSON.stringify(body),
      });
    }
  }, listing);
  app.emit("new-form", "change", { type: "radio", name: "keys", value: "byok", checked: true });
  app.click(app.get("nav-keys"));
  enterKey(app, expansion.provider);
  app.click(app.get("nav-new"));
  beginTopic(app);
  await waitFor(() => !app.get("proposals").hidden || app.hasPoll());
  for (let poll = 0; app.get("proposals").hidden && poll < 10; poll += 1) {
    app.nextPoll();
    await waitFor(() => !app.get("proposals").hidden || app.hasPoll());
  }
  assert.equal(app.get("question-0").value, question);
  app.action("back-new");
  app.input("question", "Museum lighting specifications");
  app.input("question", "Museum lighting");
  app.action("review");
  await waitFor(() => !app.get("proposals").hidden);
  assert.equal(app.get("question-0").value, question);
  assert.equal(app.requests.filter(([, path]) => path === "/v1/topics").length, 1);
});
