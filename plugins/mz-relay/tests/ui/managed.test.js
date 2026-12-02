import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { createServer } from "node:http";
import { once } from "node:events";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { setImmediate, setTimeout } from "node:timers/promises";

// Import in the test body so test discovery can run before the implementation exists.
const managed = () => import("../../src/mz_relay/ui/managed.js");
const projects = (ids, next_cursor = null, watch_seq = 20) => ({
  projects: ids.map((project_id) => ({ project_id, title: title(project_id), archived: false, repo_alias: "local", revision: 7 })),
  next_cursor,
  watch_seq,
});
const title = (id) => ({ atlas: "Atlas Search", harbor: "Harbor CLI", tundra: "Tundra Docs" })[id];
const snapshot = (project_id, fields = {}) => ({
  project_id, slug: project_id, title: title(project_id), repo_alias: "local", revision: 7, watch_seq: 20,
  workers: [], attempts: [], tickets: [], reports: [], dispatches: [], next_cursor: null, ...fields,
});
const worker = (worker_id) => ({ worker_id, slot_key: worker_id, profile_id: "local", harness: "codex", role: "builder" });
const messageId = "79efdda323ca44a486cbe02dedc4aca1";
const ticket = { id: "atlas-3", title: "Review index migration", state: "review", priority: 4, assignee: "mz-worker-a", designated_worker: null };
const boardProject = (name) => ({ name, title: title(name), default_access: "read", grants: {}, archived: false });

async function controller() {
  const { createManagedDashboard } = await managed();
  const requests = [];
  const view = createManagedDashboard({
    api(path) {
      const pending = Promise.withResolvers();
      requests.push({ url: new URL(path, "http://fixture"), ...pending });
      return pending.promise;
    },
  });
  async function request({ project = null, after = null } = {}) {
    await setImmediate();
    const pending = requests.shift();
    assert.ok(pending, `expected a managed GET for ${project ?? "the project list"}`);
    assert.equal(pending.url.pathname, "/api/managed");
    assert.equal(pending.url.searchParams.get("project"), project);
    assert.equal(pending.url.searchParams.get("after"), after);
    return pending;
  }
  return { view, request, requests };
}

async function started(initial = snapshot("atlas")) {
  const rig = await controller();
  const ready = rig.view.start();
  (await rig.request()).resolve(projects(["atlas", "harbor"]));
  (await rig.request({ project: "atlas" })).resolve(initial);
  await ready;
  return rig;
}

test("loads projects and uses the project cursor without changing the selection", async () => {
  const { view, request, requests } = await controller();
  const starting = view.start();
  const first = await request();
  assert.equal(view.getState().status, "loading");
  assert.equal(view.getState().snapshot, null);
  first.resolve(projects(["atlas"], "atlas"));
  (await request({ project: "atlas" })).resolve(snapshot("atlas"));
  await starting;
  const more = view.loadMoreProjects();
  (await request({ after: "atlas" })).resolve(projects(["harbor", "tundra"]));
  await more;
  assert.deepEqual(view.getState().projects.map(({ project_id }) => project_id), ["atlas", "harbor", "tundra"]);
  assert.equal(view.getState().projectId, "atlas");
  assert.equal(view.getState().snapshot.project_id, "atlas");
  await view.loadMoreProjects();
  assert.equal(requests.length, 0, "a null cursor ends pagination");
});

test("settles an empty project list and recovers a failed list on refresh", async () => {
  const { view, request, requests } = await controller();
  const starting = view.start();
  (await request()).reject(new Error("Relay fixture offline"));
  await starting;
  assert.equal(view.getState().status, "error");
  assert.match(String(view.getState().error), /Relay fixture offline/);
  const refresh = view.refresh();
  (await request()).resolve(projects([]));
  await refresh;
  assert.equal(view.getState().status, "empty");
  assert.equal(view.getState().error, null);
  assert.equal(view.getState().projectId, null);
  assert.equal(requests.length, 0);
});

test("keeps a newer project selection when prior success and failure arrive late", async () => {
  const { view, request } = await started();
  const older = view.refresh();
  const lateError = await request({ project: "atlas" });
  const choosing = view.selectProject("harbor");
  const lateSuccess = await request({ project: "harbor" });
  assert.equal(view.getState().projectId, "harbor");
  assert.equal(view.getState().snapshot, null, "Atlas must not display under Harbor");
  const returning = view.selectProject("atlas");
  (await request({ project: "atlas" })).resolve(snapshot("atlas", { revision: 8, watch_seq: 32 }));
  await returning;
  lateSuccess.resolve(snapshot("harbor", { revision: 30, watch_seq: 100 }));
  lateError.reject(new Error("Stale request"));
  await Promise.all([older, choosing]);
  assert.equal(view.getState().projectId, "atlas");
  assert.equal(view.getState().snapshot.revision, 8);
  assert.equal(view.getState().error, null);
});

test("appends matching worker pages and starts over on a revision conflict", async () => {
  const workerA = worker("mz-worker-a");
  const workerB = worker("mz-worker-b");
  const workerC = worker("mz-worker-c");
  const { view, request } = await started(snapshot("atlas", { workers: [workerA], next_cursor: "7:mz-worker-a" }));
  const append = view.loadMoreWorkers();
  (await request({ project: "atlas", after: "7:mz-worker-a" })).resolve(
    snapshot("atlas", { workers: [workerB], next_cursor: "7:mz-worker-b" }),
  );
  await append;
  assert.deepEqual(view.getState().snapshot.workers, [workerA, workerB]);
  const restart = view.loadMoreWorkers();
  (await request({ project: "atlas", after: "7:mz-worker-b" })).reject(
    Object.assign(new Error("project revision changed; restart pagination"), { code: "conflict", status: 409 }),
  );
  (await request({ project: "atlas" })).resolve(snapshot("atlas", { revision: 8, workers: [workerC] }));
  await restart;
  assert.deepEqual(view.getState().snapshot.workers, [workerC]);
  assert.equal(view.getState().snapshot.revision, 8);
  assert.equal(view.getState().snapshot.next_cursor, null);
});

const streamEvent = (type, seq, data = { last_seq: seq }) => ({
  type, lastEventId: String(seq), data: JSON.stringify(data),
});

test("reloads on reconnect and reset and discards a response from before the gap", async () => {
  const { view, request } = await started();
  await view.handleStreamEvent({ type: "error" });
  assert.equal(view.getState().stream, "reconnecting");
  const reconnect = view.handleStreamEvent(streamEvent("hello", 20));
  const old = await request({ project: "atlas" });
  // A daemon restart can move the event head backwards.
  const reset = view.handleStreamEvent(streamEvent("reset", 3));
  (await request({ project: "atlas" })).resolve(snapshot("atlas", { revision: 8, watch_seq: 3 }));
  await reset;
  old.resolve(snapshot("atlas", { revision: 7, watch_seq: 25 }));
  await reconnect;
  assert.equal(view.getState().snapshot.revision, 8);
  assert.equal(view.getState().snapshot.watch_seq, 3);
  assert.equal(view.getState().stream, "live");
  const change = view.handleStreamEvent(streamEvent("ext", 4, { seq: 4, kind: "ext", ext: "managed", agent: "orchestrator" }));
  (await request({ project: "atlas" })).resolve(snapshot("atlas", { revision: 9, watch_seq: 4 }));
  await change;
  assert.equal(view.getState().snapshot.revision, 9);
});

const attempt = {
  worker_id: "mz-worker-a", attempt_id: "attempt-a", revision: 7,
  process_state: "running", native_state: "bound", native_session_id: "fixture-session",
  workspace_path: "/fixture/atlas", job_id: "job-a", job: "succeeded", stage: "handed_off",
  reason: null, probe: "unsupported", ready: false, presence: "offline", activity: [{ kind: "item/completed", tool: "fixture-read" }],
};
const dispatch = (delivery_status, delivered = false, acknowledged = false) => ({
  project_id: "atlas", ticket_id: ticket.id, worker_id: attempt.worker_id, attempt_id: attempt.attempt_id,
  message_id: messageId, state: "processed", retry_at: null, reason: null, delivery_status, delivered, acknowledged,
});
const logRow = (extra = {}) => ({
  id: messageId, source: "orchestrator", to: attempt.worker_id, kind: "request", status: "delivered",
  reason: null, time: "2026-12-02T10:00:00Z", preview: `Ticket: ${ticket.id}`, ...extra,
});

test("projects process, presence, job and ticket states independently and retains only approved activity", async () => {
  const { projectActivity } = await managed();
  const result = projectActivity(snapshot("atlas", {
    workers: [worker(attempt.worker_id)], attempts: [attempt], tickets: [ticket],
    reports: [{ ticket_id: ticket.id, at: 1796205600, actor: attempt.worker_id, text: "Index verified locally" }],
  }), []);
  const [member] = result.workers;
  assert.deepEqual([member.process, member.presence, member.job], ["running", "offline", "succeeded"]);
  assert.equal(result.tickets[0].state, "review");
  assert.equal(result.reports[0].text, "Index verified locally");
  assert.deepEqual(member.activity, [{ kind: "item/completed", tool: "fixture-read" }]);
  assert.equal(member.changedFiles, null);
  assert.equal(member.probe, "unsupported");
});

test("uses dispatch transitions for delivery and ACK without inventing a sender or pull receipt", async () => {
  const { projectActivity } = await managed();
  const read = (row, messages) => {
    const { messages: items } = projectActivity(snapshot("atlas", { tickets: [ticket], dispatches: [row] }), messages);
    assert.equal(items.length, 1, "the unrelated relay log must stay out of scoped activity");
    assert.equal(items[0].recipient, attempt.worker_id);
    return items[0];
  };
  for (const [status, delivered, acknowledged] of [
    ["queued", false, false],
    ["handed_off", false, false],
    ["delivered", true, false],
    ["acked", true, true],
    ["acked", false, true],
  ]) {
    const result = read(dispatch(status, delivered, acknowledged), [logRow(), logRow({ id: "unrelated" })]);
    assert.deepEqual([result.status, result.delivered, result.acknowledged], [status, delivered, acknowledged]);
    assert.equal(result.source, "orchestrator");
    assert.equal(result.pullReceived, null, "the wire status does not identify the delivery method");
  }
  assert.equal(read(dispatch("delivered", true), []).source, null);
  assert.equal(read(dispatch("delivered", true), [logRow(), logRow({ source: "other" })]).source, null);
});

const chromeNames = process.env.MZ_RELAY_LIVE_CHROME?.trim()
  ? [process.env.MZ_RELAY_LIVE_CHROME]
  : ["google-chrome", "chromium", "chromium-browser"];
const chrome = chromeNames
  .flatMap((name) => name.includes("/") ? [name] : (process.env.PATH ?? "").split(":").map((part) => join(part, name)))
  .find(existsSync);

async function until(probe, description) {
  const deadline = performance.now() + 3000;
  while (!(await probe())) {
    assert.ok(performance.now() < deadline, `timed out waiting for ${description}`);
    await setTimeout(20);
  }
}

async function openChrome(t, binary) {
  const profile = await mkdtemp(join(tmpdir(), "mzr-dashboard-"));
  const chrome = spawn(binary, [
    "--headless=new", "--remote-debugging-pipe", `--user-data-dir=${profile}`,
    "--no-first-run", "--no-default-browser-check", "--disable-background-networking", "about:blank",
  ], { stdio: ["ignore", "ignore", "inherit", "pipe", "pipe"] });
  const exited = once(chrome, "close");
  const pending = new Map();
  t.after(async () => {
    chrome.kill();
    await exited;
    await rm(profile, { recursive: true, force: true });
  });
  const input = chrome.stdio[3];
  const output = chrome.stdio[4];
  let buffer = "";
  let id = 0;
  output.setEncoding("utf8").on("data", (chunk) => {
    buffer += chunk;
    const frames = buffer.split("\0");
    buffer = frames.pop();
    for (const frame of frames) {
      const reply = JSON.parse(frame);
      const resolve = pending.get(reply.id);
      if (resolve) resolve(reply);
    }
  });
  const closed = exited.then(([code]) => { throw new Error(`Chrome closed unexpectedly (${code})`); });
  closed.catch(() => {}); // A normal test teardown also closes the pipe.
  async function call(method, params = {}, sessionId) {
    const commandId = ++id;
    const { promise, resolve } = Promise.withResolvers();
    pending.set(commandId, resolve);
    try {
      input.write(JSON.stringify({ id: commandId, method, params, sessionId }) + "\0");
      const reply = await Promise.race([promise, closed]);
      assert.ok(!reply.error, `${method}: ${reply.error?.message}`);
      return reply.result;
    } finally {
      pending.delete(commandId);
    }
  }
  const { targetInfos } = await call("Target.getTargets");
  const page = targetInfos.find(({ type }) => type === "page");
  assert.ok(page, "expected a Chrome page");
  const { sessionId } = await call("Target.attachToTarget", { targetId: page.targetId, flatten: true });
  const evaluate = async (expression) => {
    const reply = await call("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true }, sessionId);
    assert.ok(!reply.exceptionDetails, reply.exceptionDetails?.exception?.description);
    return reply.result.value;
  };
  return {
    navigate: (url) => call("Page.navigate", { url }, sessionId),
    evaluate,
    until: (expression) => until(() => evaluate(expression), expression),
  };
}

const held = { ...logRow(), id: "held-message", status: "held", source_label: "personal", to_label: "personal", preview: "Held fixture" };
const inbox = { ...logRow(), id: "inbox-message", status: "delivered", to: "user", body: "Inbox fixture" };

async function serveUi(t) {
  const streams = new Set();
  const requestedProjects = [];
  const tickets = [
    { ...ticket, project: "atlas", ready: false, creator: "user", acceptance: "Atlas criterion", body: "Atlas ticket fixture" },
    { ...ticket, id: "harbor-2", title: "Add help examples", assignee: null, project: "harbor", ready: false, creator: "user", acceptance: "Harbor criterion", body: "Harbor ticket fixture" },
  ];
  const mime = { html: "text/html", js: "text/javascript", css: "text/css" };
  const server = createServer(async (req, res) => {
    const url = new URL(req.url, "http://fixture");
    const json = (data) => res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(data));
    if (url.pathname === "/api/managed" && req.method === "GET") {
      const id = url.searchParams.get("project");
      if (!id) return json(projects(["atlas", "harbor"]));
      requestedProjects.push(id);
      return json(snapshot(id, { tickets: tickets.filter((item) => item.project === id) }));
    }
    if (url.pathname === "/api/events") {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.write('id: 20\nevent: hello\ndata: {"last_seq":20}\n\n');
      streams.add(res);
      res.on("close", () => streams.delete(res));
      return;
    }
    if (url.pathname === "/api/state") {
      return json({
        status: { agents: [], extensions: ["board", "notes"], pid: 42, version: "fixture" },
        peers: { agents: [] }, log: { messages: [] }, held: { messages: [held] }, head: 20,
      });
    }
    if (url.pathname === "/api/inbox") return json({ messages: [], awaiting_ack: [inbox] });
    if (url.pathname === "/api/ext/board/overview") return json({ projects: ["atlas", "harbor"].map(boardProject), tasks: tickets });
    if (url.pathname === "/api/ext/board/task") {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const { id } = JSON.parse(Buffer.concat(chunks));
      return json({ task: tickets.find((item) => item.id === id), deps: [], events: [] });
    }
    if (url.pathname === "/api/ext/notes/list") return json({ projects: ["atlas", "harbor"], notes: [] });
    const file = url.pathname === "/" ? "index.html" : /^\/static\/([\w.-]+)$/.exec(url.pathname)?.[1];
    const type = file && mime[file.split(".").at(-1)];
    if (!type) return res.writeHead(404).end();
    try {
      const bytes = await readFile(new URL(`../../src/mz_relay/ui/${file}`, import.meta.url));
      return res.writeHead(200, { "Content-Type": type }).end(bytes);
    } catch (error) {
      if (error.code === "ENOENT") return res.writeHead(404).end();
      return res.writeHead(500).end(error.message);
    }
  });
  server.listen(0, "127.0.0.1");
  t.after(() => new Promise((resolve) => {
    server.close(resolve);
    server.closeAllConnections();
  }));
  await once(server, "listening");
  return { url: `http://127.0.0.1:${server.address().port}/`, streams, requestedProjects };
}

test("wires live App, scoped Board tickets, Notes, Relay and the managed action slot", {
  skip: chrome ? false : "Chrome or Chromium is required for the browser integration case",
}, async (t) => {
  const { url, streams, requestedProjects } = await serveUi(t);
  const browser = await openChrome(t, chrome);
  await browser.navigate(url);
  const nav = (label) => `[...document.querySelectorAll('nav[aria-label="Views"] button')].find(button => button.textContent.trim().toLowerCase() === "${label}")`;
  await browser.until(`!!${nav("dashboard")}`);
  await browser.evaluate(`${nav("dashboard")}.click()`);
  const picker = `document.querySelector('main:not([hidden]) select[aria-label="Project"]')`;
  await browser.until(`${picker}?.value === 'atlas'`);
  await browser.evaluate(`(() => {
    const select = ${picker};
    select.value = 'harbor';
    select.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
  const harborLink = `[...document.querySelectorAll('main:not([hidden]) a, main:not([hidden]) button')]
    .find(control => control.textContent.includes('Add help examples'))`;
  await browser.until(`!!(${harborLink})`);
  const requestsFor = (id) => requestedProjects.filter((project) => project === id).length;
  const before = requestsFor("harbor");
  assert.ok(streams.size, "the App must use its existing SSE endpoint");
  for (const stream of streams) stream.write('id: 2\nevent: reset\ndata: {"last_seq":2}\n\n');
  await until(() => requestsFor("harbor") > before, "the live App to refresh Harbor after reset");
  await browser.until(`!!(${harborLink})`);
  await browser.evaluate(`(${harborLink}).click()`);
  await browser.until(`document.querySelector('aside[aria-label="Task harbor-2"]')?.innerText.includes('Harbor criterion')`);
  assert.equal(await browser.evaluate(`${picker}.value`), "harbor");
  await browser.evaluate(`${nav("notes")}.click()`);
  await browser.until(`!!document.querySelector('[aria-label="Search notes"]')`);
  await browser.evaluate(`${nav("relay")}.click()`);
  await browser.until(`document.body.innerText.includes('Held fixture') && document.body.innerText.includes('Inbox fixture')`);
  await browser.evaluate(`(async () => {
    const { ManagedView } = await import('/static/managed.js');
    const { h, render } = await import('/static/preact-htm.module.js');
    const slot = document.body.appendChild(document.createElement('div'));
    slot.id = 'fixture-managed-slot';
    render(h(ManagedView, {
      api: async (path) => (await fetch(path)).json(),
      onProjectChange: (id) => { slot.dataset.project = id; },
      renderActions: ({ projectId, refresh }) =>
        h('button', { onClick: refresh }, 'Fixture action for ' + projectId),
    }), slot);
  })()`);
  const action = `[...document.querySelectorAll('#fixture-managed-slot button')]
    .find(button => button.textContent === 'Fixture action for atlas')`;
  await browser.until(`!!(${action}) && document.querySelector('#fixture-managed-slot').dataset.project === 'atlas' && document.querySelector('#fixture-managed-slot').innerText.includes('Review index migration')`);
  const count = requestsFor("atlas");
  await browser.evaluate(`(${action}).click()`);
  await until(() => requestsFor("atlas") > count, "the action slot to refresh its selected project");
});
