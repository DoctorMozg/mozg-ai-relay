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
  project_id, slug: project_id, title: title(project_id), repo_alias: "local", zone: "personal", revision: 7, watch_seq: 20,
  workers: [], attempts: [], tickets: [], reports: [], dispatches: [], next_cursor: null, ...fields,
});
const worker = (worker_id) => ({ worker_id, slot_key: worker_id, profile_id: "local", harness: "codex", role: "builder" });
const messageId = "79efdda323ca44a486cbe02dedc4aca1";
const ticket = { id: "atlas-3", title: "Review index migration", state: "review", priority: 4, assignee: "mz-worker-a", designated_worker: null };
const boardProject = (name) => ({ name, title: title(name), zone: "personal", archived: false });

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
  assert.match(view.getState().error.message, /Relay fixture offline/);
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

test("restarts at page one if a loaded worker range conflicts during refresh", async () => {
  const first = worker("mz-worker-a");
  const second = worker("mz-worker-b");
  const replacement = worker("mz-worker-c");
  const cursor = "7:mz-worker-a";
  const pageOne = snapshot("atlas", { workers: [first], next_cursor: cursor });
  const { view, request } = await started(pageOne);
  const append = view.loadMoreWorkers();
  (await request({ project: "atlas", after: cursor })).resolve(snapshot("atlas", { workers: [second] }));
  await append;
  const refresh = view.refresh();
  (await request({ project: "atlas" })).resolve(pageOne);
  const replay = await request({ project: "atlas", after: cursor });
  assert.deepEqual(view.getState().snapshot.workers, [first, second], "refresh keeps the visible range intact");
  replay.reject(Object.assign(new Error("project revision changed; restart pagination"), { status: 409 }));
  (await request({ project: "atlas" })).resolve(snapshot("atlas", { revision: 8, workers: [replacement] }));
  await refresh;
  assert.equal(view.getState().snapshot.revision, 8);
  assert.deepEqual(view.getState().snapshot.workers, [replacement]);
});

const streamEvent = (type, seq, data = { last_seq: seq }) => ({
  type, lastEventId: String(seq), data: JSON.stringify(data),
});
const eventTime = "2026-12-02T10:00:00Z";
const managedChange = (seq) => ({
  seq, time: eventTime, kind: "ext", ext: "managed", agent: "orchestrator",
});

test("reconciles the catalog on mutations, gaps and reconnect while retaining a later selection", async () => {
  const { view, request } = await controller();
  const start = view.start();
  (await request()).resolve(projects(["atlas"], "atlas"));
  (await request({ project: "atlas" })).resolve(snapshot("atlas"));
  await start;
  const more = view.loadMoreProjects();
  (await request({ after: "atlas" })).resolve(projects(["tundra"]));
  await more;
  const select = view.selectProject("tundra");
  (await request({ project: "tundra" })).resolve(snapshot("tundra"));
  await select;

  const mutate = view.handleStreamEvent(streamEvent("ext", 21, managedChange(21)));
  (await request()).resolve(projects(["atlas", "harbor"], "harbor", 21));
  assert.equal(view.getState().projectId, "tundra");
  const archived = projects(["tundra"], null, 21);
  archived.projects[0].archived = true;
  (await request({ after: "harbor" })).resolve(archived);
  (await request({ project: "tundra" })).resolve(snapshot("tundra", { watch_seq: 21 }));
  await mutate;
  assert.deepEqual(view.getState().projects.map(({ project_id }) => project_id), ["atlas", "harbor", "tundra"]);
  assert.equal(view.getState().projects.find(({ project_id }) => project_id === "tundra").archived, true);
  assert.equal(view.getState().projectId, "tundra");

  const gap = view.handleStreamEvent(streamEvent("reset", 3));
  (await request()).resolve(projects(["atlas", "tundra"], null, 3));
  (await request({ project: "tundra" })).resolve(snapshot("tundra", { watch_seq: 3 }));
  await gap;
  assert.deepEqual(view.getState().projects.map(({ project_id }) => project_id), ["atlas", "tundra"]);
  assert.equal(view.getState().projects[1].archived, false);
  await view.handleStreamEvent({ type: "error" });
  const reconnect = view.handleStreamEvent(streamEvent("hello", 3));
  (await request()).resolve(projects(["atlas"], null, 4));
  (await request({ project: "atlas" })).resolve(snapshot("atlas", { watch_seq: 4 }));
  await reconnect;
  assert.equal(view.getState().projectId, "atlas");
  assert.equal(view.getState().snapshot.project_id, "atlas");
  assert.equal(view.getState().missingProjectId, "tundra");
});

test("clears the missing-project notice when the project returns to the catalog", async () => {
  for (const laterPage of [false, true]) {
    const { view, request } = await controller();
    const start = view.start();
    (await request()).resolve(projects(["tundra"]));
    (await request({ project: "tundra" })).resolve(snapshot("tundra"));
    await start;

    const gone = view.refreshProjects();
    (await request()).resolve(projects([]));
    await gone;
    assert.equal(view.getState().missingProjectId, "tundra");

    const refresh = view.refreshProjects();
    (await request()).resolve(laterPage ? projects(["harbor"], "harbor") : projects(["tundra"]));
    const selected = laterPage ? "harbor" : "tundra";
    (await request({ project: selected })).resolve(snapshot(selected));
    await refresh;

    if (laterPage) {
      assert.equal(view.getState().missingProjectId, "tundra");
      const append = view.loadMoreProjects();
      (await request({ after: "harbor" })).resolve(projects(["tundra"]));
      await append;
    }
    assert.equal(view.getState().missingProjectId, null);
    assert.equal(view.getState().projectId, selected);
  }
});

test("continues a requested project page from the fresh cursor after reconciliation", async () => {
  const { view, request } = await controller();
  const start = view.start();
  (await request()).resolve(projects(["atlas"], "atlas"));
  (await request({ project: "atlas" })).resolve(snapshot("atlas"));
  await start;

  const more = view.loadMoreProjects();
  const stalePage = await request({ after: "atlas" });
  const refresh = view.handleStreamEvent(streamEvent("ext", 21, managedChange(21)));
  (await request()).resolve(projects(["atlas", "harbor"], "harbor", 21));
  (await request({ after: "harbor" })).resolve(projects(["tundra"], null, 21));
  (await request({ project: "atlas" })).resolve(snapshot("atlas"));
  await refresh;
  stalePage.resolve(projects(["atlas"], null));
  await more;

  assert.deepEqual(view.getState().projects.map(({ project_id }) => project_id), ["atlas", "harbor", "tundra"]);
  assert.equal(view.getState().projectCursor, null);
  assert.equal(view.getState().loadingProjects, false);
});

test("discards a selected project response when managed setup is removed", async () => {
  const { view, request, requests } = await started();
  const refresh = view.refreshProjects();
  const catalog = await request();
  const select = view.selectProject("harbor");
  const project = await request({ project: "harbor" });

  catalog.reject(Object.assign(new Error("missing managed.toml"), { status: 404, code: "managed_setup_required" }));
  await refresh;
  assert.equal(view.getState().status, "setup");
  project.resolve(snapshot("harbor", { workers: [worker("mz-worker-harbor")] }));
  await select;

  const state = view.getState();
  assert.equal(state.status, "setup");
  assert.equal(state.projectId, null);
  assert.equal(state.snapshot, null);
  assert.deepEqual(state.projects, []);
  assert.equal(state.loadingWorkers, false);
  assert.equal(requests.length, 0);
});

test("reconciles a first hello newer than a loaded or in-flight dashboard baseline", async () => {
  for (const pending of [false, true]) {
    const { view, request } = await controller();
    const start = view.start();
    (await request()).resolve(projects(["atlas"]));
    const old = await request({ project: "atlas" });
    if (!pending) {
      old.resolve(snapshot("atlas"));
      await start;
    }
    const hello = view.handleStreamEvent(streamEvent("hello", 21));
    (await request()).resolve(projects(["atlas", "harbor"], null, 21));
    (await request({ project: "atlas" })).resolve(snapshot("atlas", { revision: 8, watch_seq: 21 }));
    await hello;
    if (pending) old.resolve(snapshot("atlas", { watch_seq: 20 }));
    await start;
    assert.equal(view.getState().snapshot.watch_seq, 21);
    assert.equal(view.getState().snapshot.revision, 8);
    assert.equal(view.getState().projects.length, 2);
  }
});

test("revalidates a started dashboard even when the first hello has the same watermark", async () => {
  const { view, request } = await started();
  // GET can assemble older rows, then sample the same head announced by hello.
  const hello = view.handleStreamEvent(streamEvent("hello", 20));
  (await request()).resolve(projects(["atlas", "harbor", "tundra"], null, 20));
  (await request({ project: "atlas" })).resolve(snapshot("atlas", { revision: 8, watch_seq: 20 }));
  await hello;
  assert.equal(view.getState().snapshot.revision, 8);
  assert.equal(view.getState().projects.at(-1).project_id, "tundra");
});

test("waits for Dashboard to start when the first hello comes before any reads", async () => {
  const { view, request, requests } = await controller();
  await view.handleStreamEvent(streamEvent("hello", 20));
  assert.deepEqual(requests, []);
  const start = view.start();
  (await request()).resolve(projects(["atlas"]));
  (await request({ project: "atlas" })).resolve(snapshot("atlas"));
  await start;
  assert.equal(view.getState().stream, "live");
  assert.deepEqual(requests, []);
});

test("reloads on reconnect and reset and discards a response from before the gap", async () => {
  const { view, request } = await started();
  await view.handleStreamEvent({ type: "error" });
  assert.equal(view.getState().stream, "reconnecting");
  const reconnect = view.handleStreamEvent(streamEvent("hello", 20));
  (await request()).resolve(projects(["atlas", "harbor"]));
  const old = await request({ project: "atlas" });
  // A daemon restart can move the event head backwards.
  const reset = view.handleStreamEvent(streamEvent("reset", 3));
  (await request()).resolve(projects(["atlas", "harbor"], null, 3));
  (await request({ project: "atlas" })).resolve(snapshot("atlas", { revision: 8, watch_seq: 3 }));
  await reset;
  old.resolve(snapshot("atlas", { revision: 7, watch_seq: 25 }));
  await reconnect;
  assert.equal(view.getState().snapshot.revision, 8);
  assert.equal(view.getState().snapshot.watch_seq, 3);
  assert.equal(view.getState().stream, "live");
  const change = view.handleStreamEvent(streamEvent("ext", 4, managedChange(4)));
  (await request()).resolve(projects(["atlas", "harbor"], null, 4));
  (await request({ project: "atlas" })).resolve(snapshot("atlas", { revision: 9, watch_seq: 4 }));
  await change;
  assert.equal(view.getState().snapshot.revision, 9);
});

test("discards outstanding worker pages after a project switch or stream reset", async () => {
  const first = worker("mz-worker-a");
  const stale = worker("mz-worker-stale");
  const cursor = "7:mz-worker-a";
  for (const project of ["harbor", "atlas"]) {
    const { view, request } = await started(snapshot("atlas", {
      workers: [first], next_cursor: cursor,
    }));
    const append = view.loadMoreWorkers();
    const oldPage = await request({ project: "atlas", after: cursor });
    const replace = project === "harbor"
      ? view.selectProject(project)
      : view.handleStreamEvent(streamEvent("reset", 3));
    if (project === "atlas") (await request()).resolve(projects(["atlas", "harbor"], null, 3));
    const fresh = project === "atlas" ? { ...first, role: "reviewer" } : worker("mz-worker-harbor");
    // Atlas can keep its cursor and revision across a stream reset.
    const currentCursor = `7:${fresh.worker_id}`;
    const current = snapshot(project, {
      revision: 7, watch_seq: project === "atlas" ? 3 : 21, workers: [fresh], next_cursor: currentCursor,
    });
    (await request({ project })).resolve(current);
    await replace;
    oldPage.resolve(snapshot("atlas", {
      workers: [stale], watch_seq: 25, next_cursor: "7:mz-worker-stale",
    }));
    await append;
    const state = view.getState();
    assert.equal(state.projectId, project);
    assert.deepEqual(state.snapshot.workers, [fresh]);
    assert.equal(state.snapshot.revision, 7);
    assert.equal(state.snapshot.watch_seq, current.watch_seq);
    assert.equal(state.snapshot.next_cursor, currentCursor);
  }
});

test("retains a managed change that arrives during a same-project refresh", async () => {
  const { view, request, requests } = await started();
  const refresh = view.refresh();
  const old = await request({ project: "atlas" });
  const change = view.handleStreamEvent(streamEvent("ext", 21, managedChange(21)));
  (await request()).resolve(projects(["atlas", "harbor"], null, 21));
  await setImmediate();
  const current = snapshot("atlas", { revision: 8, watch_seq: 21, workers: [worker("mz-worker-new")] });
  const stale = snapshot("atlas", { watch_seq: 20, workers: [worker("mz-worker-stale")] });
  if (requests.length) {
    // If refreshes overlap, make the earlier response arrive last.
    (await request({ project: "atlas" })).resolve(current);
    await until(() => view.getState().snapshot?.watch_seq === 21, "the newer snapshot to commit");
    old.resolve(stale);
  } else {
    // Serial refresh is also valid if it remembers the event and catches up.
    old.resolve(stale);
    await until(() => requests.length > 0, "the remembered change to request a fresh snapshot");
    (await request({ project: "atlas" })).resolve(current);
  }
  await Promise.all([refresh, change]);
  assert.equal(view.getState().snapshot.watch_seq, 21);
  assert.equal(view.getState().snapshot.revision, 8);
  assert.deepEqual(view.getState().snapshot.workers, current.workers);
});

const attempt = {
  worker_id: "mz-worker-a", attempt_id: "attempt-a", revision: 7,
  process_state: "running", native_state: "bound", native_session_id: "fixture-session",
  workspace_path: "/fixture/atlas", job_id: "job-a", job: "succeeded", stage: "handed_off",
  reason: null, probe: "unsupported", ready: false, presence: "offline", activity: [{ kind: "item/completed", tool: "fixture-read" }],
};

test("does not start another activity poll after a foreground refresh overtakes one", async () => {
  const initial = snapshot("atlas", { workers: [worker(attempt.worker_id)], attempts: [attempt] });
  const { view, request, requests } = await started(initial);
  const poll = view.refreshActivity();
  const held = await request({ project: "atlas" });
  const foreground = view.refresh();
  const current = { ...initial, watch_seq: 21 };
  (await request({ project: "atlas" })).resolve(current);
  await foreground;
  const duplicate = view.refreshActivity();
  await setImmediate();
  assert.equal(requests.length, 0, "a superseded poll still counts as in flight");
  held.resolve(initial);
  await Promise.all([poll, duplicate]);
  assert.equal(view.getState().snapshot.watch_seq, 21);

  const next = view.refreshActivity();
  (await request({ project: "atlas" })).resolve(current);
  await next;
});

test("retries a transient activity poll failure on the next tick", async () => {
  const initial = snapshot("atlas", { workers: [worker(attempt.worker_id)], attempts: [attempt] });
  const { view, request } = await started(initial);
  const failed = view.refreshActivity();
  (await request({ project: "atlas" })).reject(Object.assign(new Error("unavailable"), { status: 503 }));
  await failed;
  assert.equal(view.getState().snapshot, initial);

  const current = { ...initial, watch_seq: 21 };
  const next = view.refreshActivity();
  (await request({ project: "atlas" })).resolve(current);
  await next;
  assert.equal(view.getState().status, "ready");
  assert.equal(view.getState().snapshot, current);
});

for (const pollFails of [true, false]) {
  test(`preserves the catalog retry after a late ${pollFails ? "failed" : "successful"} activity poll`, async () => {
    const { view, request } = await controller();
    const initial = snapshot("atlas", { workers: [worker(attempt.worker_id)], attempts: [attempt] });
    const start = view.start();
    (await request()).resolve(projects(["atlas"], "atlas"));
    (await request({ project: "atlas" })).resolve(initial);
    await start;

    const poll = view.refreshActivity();
    const pending = await request({ project: "atlas" });
    const more = view.loadMoreProjects();
    (await request({ after: "atlas" })).reject(Object.assign(new Error("catalog unavailable"), { status: 503 }));
    await more;
    assert.equal(view.getState().status, "error");
    if (pollFails) pending.reject(Object.assign(new Error("activity unavailable"), { status: 503 }));
    else pending.resolve({ ...initial, watch_seq: 21 });
    await poll;
    assert.equal(view.getState().status, "error");
    assert.equal(view.getState().error.message, "catalog unavailable");

    const retry = view.retry();
    (await request({ after: "atlas" })).resolve(projects(["harbor"]));
    await retry;
    assert.deepEqual(view.getState().projects.map(({ project_id }) => project_id), ["atlas", "harbor"]);
    assert.equal(view.getState().status, "ready");
    assert.equal(view.getState().error, null);
  });
}

test("keeps the selected-project retry when a catalog page succeeds", async () => {
  const { view, request } = await controller();
  const start = view.start();
  (await request()).resolve(projects(["atlas"], "atlas"));
  const initial = snapshot("atlas");
  (await request({ project: "atlas" })).resolve(initial);
  await start;

  const refresh = view.refresh();
  (await request({ project: "atlas" })).reject(Object.assign(new Error("project unavailable"), { status: 403 }));
  await refresh;
  assert.equal(view.getState().status, "error");
  const more = view.loadMoreProjects();
  (await request({ after: "atlas" })).resolve(projects(["harbor"]));
  await more;

  assert.deepEqual(view.getState().projects.map(({ project_id }) => project_id), ["atlas", "harbor"]);
  assert.equal(view.getState().status, "error");
  assert.equal(view.getState().error.message, "project unavailable");
  assert.equal(view.getState().snapshot, initial);

  const retry = view.retry();
  const current = snapshot("atlas", { watch_seq: 21 });
  (await request({ project: "atlas" })).resolve(current);
  await retry;
  assert.equal(view.getState().status, "ready");
  assert.equal(view.getState().snapshot, current);
});

test("coalesces repeated Retry clicks while a catalog read is pending", async () => {
  const { view, request, requests } = await controller();
  const start = view.start();
  (await request()).reject(Object.assign(new Error("catalog unavailable"), { status: 503 }));
  await start;
  const retry = view.retry();
  const pending = await request();
  const duplicate = view.retry();
  await setImmediate();
  assert.equal(requests.length, 0);
  assert.equal(view.getState().retrying, true);
  pending.resolve(projects([]));
  await Promise.all([retry, duplicate]);
  assert.equal(view.getState().retrying, false);
  assert.equal(view.getState().status, "empty");
});

test("worker pagination remains usable after a failed rebuild cancels a refresh", async () => {
  const firstWorker = worker("mz-worker-a");
  const after = "7:mz-worker-a";
  const initial = snapshot("atlas", { workers: [firstWorker], next_cursor: after });
  const { view, request } = await started(initial);
  const refresh = view.refresh();
  const pending = await request({ project: "atlas" });
  const rebuild = view.refreshProjects();
  (await request()).reject(Object.assign(new Error("catalog unavailable"), { status: 503 }));
  await rebuild;
  pending.resolve(initial);
  await refresh;

  const page = view.loadMoreWorkers();
  const secondWorker = worker("mz-worker-b");
  (await request({ project: "atlas", after })).resolve(snapshot("atlas", { workers: [secondWorker] }));
  await page;
  assert.deepEqual(view.getState().snapshot.workers, [firstWorker, secondWorker]);
  assert.equal(view.getState().error.message, "catalog unavailable");
});

test("keeps catalog rebuild retry after an unrelated page succeeds", async () => {
  const { view, request } = await controller();
  const start = view.start();
  (await request()).resolve(projects(["atlas"], "atlas"));
  (await request({ project: "atlas" })).resolve(snapshot("atlas"));
  await start;

  const rebuild = view.handleStreamEvent(streamEvent("ext", 21, { ...managedChange(21), ext: "board" }));
  (await request()).reject(Object.assign(new Error("catalog rebuild unavailable"), { status: 503 }));
  await rebuild;
  const failedPage = view.loadMoreProjects();
  (await request({ after: "atlas" })).reject(Object.assign(new Error("catalog page unavailable"), { status: 502 }));
  await failedPage;
  assert.equal(view.getState().error.message, "catalog rebuild unavailable");
  const more = view.loadMoreProjects();
  (await request({ after: "atlas" })).resolve(projects(["harbor"]));
  await more;
  assert.equal(view.getState().status, "error");
  assert.equal(view.getState().error.message, "catalog rebuild unavailable");

  const retry = view.retry();
  const archived = projects(["atlas", "harbor"]);
  archived.projects[0].archived = true;
  (await request()).resolve(archived);
  (await request({ project: "atlas" })).resolve(snapshot("atlas"));
  await retry;
  assert.equal(view.getState().projects[0].archived, true);
  assert.equal(view.getState().status, "ready");
  assert.equal(view.getState().error, null);
});

test("reuses the pending project selection after a full catalog retry", async () => {
  const { view, request, requests } = await controller();
  const start = view.start();
  (await request()).resolve(projects(["atlas", "harbor"]));
  (await request({ project: "atlas" })).resolve(snapshot("atlas"));
  await start;

  const rebuild = view.refreshProjects();
  (await request()).reject(Object.assign(new Error("catalog unavailable"), { status: 503 }));
  await rebuild;
  const selection = view.selectProject("harbor");
  const pending = await request({ project: "harbor" });
  const retry = view.retry();
  (await request()).resolve(projects(["atlas", "harbor"]));
  await setImmediate();
  assert.equal(requests.length, 0);
  await retry;
  assert.equal(view.getState().status, "loading");
  const current = snapshot("harbor");
  pending.resolve(current);
  await selection;
  assert.equal(view.getState().status, "ready");
  assert.equal(view.getState().snapshot, current);
});

test("reloads a missing selected snapshot after catalog retry", async () => {
  const { view, request } = await controller();
  const start = view.start();
  (await request()).resolve(projects(["atlas"], "atlas"));
  (await request({ project: "atlas" })).reject(Object.assign(new Error("project unavailable"), { status: 503 }));
  await start;

  const more = view.loadMoreProjects();
  (await request({ after: "atlas" })).reject(Object.assign(new Error("catalog unavailable"), { status: 502 }));
  await more;
  const retry = view.retry();
  (await request({ after: "atlas" })).resolve(projects(["harbor"]));
  const pending = await request({ project: "atlas" });
  assert.equal(view.getState().status, "loading");
  const current = snapshot("atlas");
  pending.resolve(current);
  await retry;
  assert.equal(view.getState().status, "ready");
  assert.equal(view.getState().snapshot, current);
});

for (const switchProject of [true, false]) {
  const read = switchProject ? "selection" : "refresh";
  test(`reuses the pending project ${read} after catalog retry`, async () => {
    const { view, request, requests } = await controller();
    const start = view.start();
    (await request()).resolve(projects(["atlas", "harbor"], "harbor"));
    (await request({ project: "atlas" })).resolve(snapshot("atlas", { attempts: [attempt] }));
    await start;

    const project = switchProject ? "harbor" : "atlas";
    const readProject = switchProject ? view.selectProject(project) : view.refresh();
    const original = await request({ project });
    const more = view.loadMoreProjects();
    (await request({ after: "harbor" })).reject(Object.assign(new Error("catalog unavailable"), { status: 502 }));
    await more;
    const catalogRetry = view.retry();
    (await request({ after: "harbor" })).resolve(projects(["tundra"]));
    await setImmediate();
    assert.equal(requests.length, 0, "catalog retry must not start a duplicate project read");
    await catalogRetry;

    assert.equal(view.getState().status, switchProject ? "loading" : "refreshing");
    await view.refreshActivity();
    assert.equal(requests.length, 0, "activity poll must not overtake the foreground project read");
    const current = snapshot(project, { watch_seq: 21 });
    original.resolve(current);
    await readProject;
    assert.equal(view.getState().snapshot, current);
    assert.equal(view.getState().status, "ready");
  });
}

test("keeps catalog retry after a concurrent selected-project refresh succeeds", async () => {
  const { view, request, requests } = await controller();
  const initial = snapshot("atlas", { attempts: [attempt] });
  const start = view.start();
  (await request()).resolve(projects(["atlas"], "atlas"));
  (await request({ project: "atlas" })).resolve(initial);
  await start;

  const refresh = view.refresh();
  const pending = await request({ project: "atlas" });
  const more = view.loadMoreProjects();
  (await request({ after: "atlas" })).reject(Object.assign(new Error("catalog unavailable"), { status: 502 }));
  await more;
  const current = { ...initial, watch_seq: 21 };
  pending.resolve(current);
  await refresh;
  assert.equal(view.getState().snapshot, current);
  assert.equal(view.getState().status, "error");
  await view.refreshActivity();
  assert.equal(requests.length, 0);
  assert.equal(view.getState().error.message, "catalog unavailable");

  const retry = view.retry();
  (await request({ after: "atlas" })).resolve(projects(["harbor"]));
  await retry;
  assert.equal(view.getState().status, "ready");
  assert.equal(view.getState().snapshot, current);
});

for (const after of ["atlas", null]) {
  const operation = after ? "page" : "rebuild";
  test(`keeps failed catalog ${operation} retry through a later project event`, async () => {
    const { view, request, requests } = await controller();
    const initial = snapshot("atlas", { workers: [worker(attempt.worker_id)], attempts: [attempt] });
    const start = view.start();
    (await request()).resolve(projects(["atlas"], "atlas"));
    (await request({ project: "atlas" })).resolve(initial);
    await start;

    const catalog = after ? view.loadMoreProjects() : view.refreshProjects();
    (await request({ after })).reject(Object.assign(new Error("catalog unavailable"), { status: 503 }));
    await catalog;
    const refresh = view.handleStreamEvent(streamEvent("message", 21, {
      ...managedChange(21), kind: "message", to: attempt.worker_id,
    }));
    const pending = await request({ project: "atlas" });
    assert.equal(view.getState().error.message, "catalog unavailable");
    pending.resolve({ ...initial, watch_seq: 21 });
    await refresh;
    assert.equal(view.getState().status, "error");
    await view.refreshActivity();
    assert.equal(requests.length, 0, "polling must leave visible catalog Retry intact");

    const retry = view.retry();
    (await request({ after })).resolve(projects(after ? ["harbor"] : ["atlas", "harbor"]));
    if (!after) (await request({ project: "atlas" })).resolve(initial);
    await retry;
    assert.equal(view.getState().status, "ready");
    assert.equal(view.getState().error, null);
  });
}

test("keeps a separate project failure after catalog retry succeeds", async () => {
  const { view, request } = await controller();
  const start = view.start();
  (await request()).resolve(projects(["atlas"], "atlas"));
  (await request({ project: "atlas" })).resolve(snapshot("atlas"));
  await start;

  const refresh = view.refresh();
  const pending = await request({ project: "atlas" });
  const more = view.loadMoreProjects();
  (await request({ after: "atlas" })).reject(Object.assign(new Error("catalog unavailable"), { status: 503 }));
  await more;
  pending.reject(Object.assign(new Error("project unavailable"), { status: 503 }));
  await refresh;
  assert.equal(view.getState().error.message, "catalog unavailable");

  const catalogRetry = view.retry();
  (await request({ after: "atlas" })).resolve(projects(["harbor"]));
  await catalogRetry;
  assert.equal(view.getState().error.message, "project unavailable");
  const projectRetry = view.retry();
  (await request({ project: "atlas" })).resolve(snapshot("atlas"));
  await projectRetry;
  assert.equal(view.getState().status, "ready");
  assert.equal(view.getState().error, null);
});

const dispatch = (delivery_status, delivered = false, acknowledged = false) => ({
  project_id: "atlas", ticket_id: ticket.id, worker_id: attempt.worker_id, attempt_id: attempt.attempt_id,
  message_id: messageId, state: "processed", retry_at: null, reason: null, delivery_status, delivered, acknowledged,
  source: "orchestrator", pull_received: null,
});
const logRow = (extra = {}) => ({
  id: messageId, source: "orchestrator", to: attempt.worker_id, kind: "request", status: "delivered",
  reason: null, time: eventTime, preview: `Ticket: ${ticket.id}`, ...extra,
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

test("uses authoritative dispatch sender and pull receipt without deriving delivery or ACK", async () => {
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
    const result = read(dispatch(status, delivered, acknowledged), [logRow({ status }), logRow({ id: "unrelated" })]);
    assert.deepEqual([result.status, result.delivered, result.acknowledged], [status, delivered, acknowledged]);
    assert.equal(result.source, "orchestrator");
    assert.equal(result.pullReceived, null, "the wire status does not identify the delivery method");
  }
  assert.equal(read(dispatch("delivered", true), []).source, "orchestrator");
  const { source, pull_received, ...legacy } = dispatch("delivered", true);
  assert.equal(read(legacy, [logRow()]).source, null);
  assert.equal(read(legacy, [logRow(), logRow({ source: "other" })]).pullReceived, null);
  const pending = read({ ...dispatch(null), state: "pending" }, []);
  assert.deepEqual([pending.status, pending.delivered, pending.acknowledged, pending.source], [null, false, false, "orchestrator"]);
  const pulled = read({ ...dispatch("acked", true, true), pull_received: true }, []);
  assert.deepEqual([pulled.pullReceived, pulled.delivered, pulled.acknowledged], [true, true, true]);
  const otherChannel = read({ ...dispatch("delivered", true), pull_received: false }, []);
  assert.deepEqual([otherChannel.pullReceived, otherChannel.delivered, otherChannel.acknowledged], [false, true, false]);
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
    focusPage: () => call("Emulation.setFocusEmulationEnabled", { enabled: true }, sessionId),
    movePointer: (x, y) => call("Input.dispatchMouseEvent", { type: "mouseMoved", x, y }, sessionId),
    resize: (width, height) => call("Emulation.setDeviceMetricsOverride", {
      width, height, deviceScaleFactor: 1, mobile: false,
    }, sessionId),
    async tab() {
      const key = { key: "Tab", code: "Tab", windowsVirtualKeyCode: 9 };
      await call("Input.dispatchKeyEvent", { ...key, type: "keyDown" }, sessionId);
      await call("Input.dispatchKeyEvent", { ...key, type: "keyUp" }, sessionId);
    },
    async enter() {
      const enter = { key: "Enter", code: "Enter", windowsVirtualKeyCode: 13 };
      await call("Input.dispatchKeyEvent", { ...enter, type: "keyDown", text: "\r", unmodifiedText: "\r" }, sessionId);
      await call("Input.dispatchKeyEvent", { ...enter, type: "keyUp" }, sessionId);
    },
  };
}

const held = { ...logRow(), id: "held-message", status: "held", source_label: "personal", to_label: "personal", preview: "Held fixture" };
const inbox = { ...logRow(), id: "inbox-message", status: "delivered", to: "user", body: "Inbox fixture" };
const harborTicket = { ...ticket, id: "harbor-2", title: "Add help examples", assignee: null };
const report = { ticket_id: ticket.id, at: 1796205600, actor: attempt.worker_id, text: "Index verified locally" };

async function serveUi(t, { paginated = false, catalogError = null, catalogEmpty = false, relayStateError = false, extraBoardTasks = [], boardWorkers = {}, boardHandoffs = {}, watcherCandidates = null, relayState = {}, usageCards = {}, agentDetails = [], notes = [], olderNotes = [], profiles = [], dashboardStats = () => ({ projects: [] }) } = {}) {
  const streams = new Set();
  const requests = [];
  const agentCommands = [];
  const linkCommands = [];
  let head = 20;
  const boards = [
    { ...ticket, project: "atlas", ready: false, creator: "user", acceptance: "Atlas criterion", body: "Atlas ticket fixture" },
    { ...harborTicket, project: "harbor", ready: false, creator: "user", acceptance: "Harbor criterion", body: "Harbor ticket fixture" },
    ...extraBoardTasks,
  ];
  let boardProjects = ["atlas", "harbor"];
  const hiddenDetails = new Set();
  const boardEvents = new Map();
  const boardWatchers = new Map();
  let boardOverviewReads = 0;
  let relayStateReads = 0;
  let usageReads = 0;
  let pool;
  function emit(type, seq, data = { last_seq: seq }) {
    assert.ok(streams.size, "the App must subscribe to the existing SSE endpoint");
    head = seq;
    for (const stream of streams) stream.write(`id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify(data)}\n\n`);
  }
  const atlas = {
    workers: [worker(attempt.worker_id)], attempts: [attempt], tickets: [ticket],
    reports: [report], dispatches: [dispatch("delivered", true)],
    next_cursor: paginated ? "7:mz-worker-a" : null,
  };
  const snapshots = new Map([
    ["atlas", snapshot("atlas", atlas)],
    ["harbor", snapshot("harbor", { tickets: [harborTicket] })],
  ]);
  const workerPages = new Map([["7:mz-worker-a", {
    ...atlas, workers: [worker("mz-worker-b")],
    attempts: [{ ...attempt, worker_id: "mz-worker-b", activity: [{ kind: "item/completed", tool: "second-page-read" }] }],
    next_cursor: "7:mz-worker-b",
  }]]);
  let heldSnapshot;
  const mime = { html: "text/html", js: "text/javascript", css: "text/css", svg: "image/svg+xml", woff2: "font/woff2" };
  const server = createServer(async (req, res) => {
    const url = new URL(req.url, "http://fixture");
    const json = (data, status = 200) => res.writeHead(status, { "Content-Type": "application/json" }).end(JSON.stringify(data));
    if (url.pathname === "/api/managed/profiles") return json({ profiles });
    if (url.pathname === "/api/agents") {
      const id = url.searchParams.get("id");
      const entry = agentDetails.find(({ agent }) => agent.id === id);
      if (id) return entry ? json(entry) : json({ error: { message: "Agent missing" } }, 404);
      return json({ agents: agentDetails.map(({ agent }) => agent) });
    }
    if (url.pathname === "/api/agents/permissions" || url.pathname === "/api/send") {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const payload = JSON.parse(Buffer.concat(chunks));
      agentCommands.push({ path: url.pathname, payload });
      return json(url.pathname === "/api/send" ? { status: "queued" } : { revision: payload.expected_revision + 1 });
    }
    if (url.pathname === "/api/dashboard") return json(dashboardStats(url.searchParams));
    if (url.pathname === "/api/message" && url.searchParams.get("id") === "historical-message") {
      return json({ status: "acked", envelope: {
        source: "roster-agent", to: "user", kind: "done", context_id: "historical-context",
        hop: 0, body: "Historical delivery fixture",
      } });
    }
    if (pool && url.pathname === "/api/managed/pool_list") {
      return json({ project_id: "atlas", pools: [pool], next_cursor: null });
    }
    if (pool && url.pathname === "/api/managed/pool_status") {
      return json({
        project_id: "atlas", revision: 7, pool: pool.name, settings: pool, slots: [],
        availability: { ready: 0, starting: 0, occupied: 0, shortfall: pool.minimum,
          at_capacity: false, recovery_blocked: false },
      });
    }
    if (url.pathname === "/api/managed" && req.method === "GET") {
      const project = url.searchParams.get("project");
      const after = url.searchParams.get("after");
      const request = { project, after, status: 200 };
      requests.push(request);
      if (pool && project === "atlas" && url.searchParams.has("definitions")) {
        return json({ project_id: project, revision: 7, next_cursor: null,
          workers: [{ definition: { slot_key: pool.template_slot, role: pool.role } }] });
      }
      if (!project && !after) {
        if (catalogError) return json({ error: catalogError.error }, catalogError.status);
        if (catalogEmpty) return json(projects([], null, head));
        return json(paginated ? projects(["atlas"], "atlas", head) : projects(["atlas", "harbor"], null, head));
      }
      if (!project && after === "atlas" && paginated) return json(projects(["harbor"], null, head));
      const current = snapshots.get(project);
      if (current && !after) {
        if (heldSnapshot) await heldSnapshot.promise;
        return json(current);
      }
      if (current && after.split(":")[0] !== String(current.revision)) {
        request.status = 409;
        return json({ error: { code: "conflict", message: "project revision changed; restart pagination" } }, 409);
      }
      if (project === "atlas" && workerPages.has(after)) return json(snapshot(project, workerPages.get(after)));
      request.status = 400;
      return json({ error: { code: "invalid_args", message: "unexpected fixture cursor" } }, 400);
    }
    if (url.pathname === "/api/events") {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.write(`id: ${head}\nevent: hello\ndata: ${JSON.stringify({ last_seq: head })}\n\n`);
      streams.add(res);
      res.on("close", () => streams.delete(res));
      return;
    }
    if (url.pathname === "/api/state") {
      relayStateReads++;
      const failure = typeof relayStateError === "function" ? relayStateError() : relayStateError;
      if (failure === true) return json({ error: { message: "Relay state read failed" } }, 503);
      if (failure) return json({ error: failure.error }, failure.status);
      return json({
        status: { agents: [{ name: "roster-agent", online: true }], extensions: ["board", "notes"], pid: 42, version: "fixture" },
        peers: { agents: [{ name: "roster-agent", label: "personal", harness: "codex", role: "builder" }] },
        log: { messages: [logRow()] }, held: { messages: [held] }, ...relayState, head,
      });
    }
    if (url.pathname === "/api/usage") {
      usageReads++;
      const ids = url.searchParams.getAll("worker_id");
      const cards = typeof usageCards === "function" ? await usageCards() : usageCards;
      return json({ usage: Object.fromEntries(ids.filter((id) => Object.hasOwn(cards, id))
        .map((id) => [id, cards[id]])) });
    }
    if (url.pathname === "/api/inbox") return json({ messages: [], awaiting_ack: [inbox] });
    if (url.pathname === "/api/ext/board/projects") {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const { after } = JSON.parse(Buffer.concat(chunks));
      const next = boardProjects.findIndex((name) => !after || name > after);
      const page = next < 0 ? [] : boardProjects.slice(next, next + 1);
      return json({
        projects: page.map(boardProject),
        next_cursor: next >= 0 && next + 1 < boardProjects.length ? page[0] : null,
      });
    }
    if (url.pathname === "/api/ext/board/overview") {
      boardOverviewReads++;
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const { archived = false, project, after } = JSON.parse(Buffer.concat(chunks));
      const tasks = boards.filter((task) => Boolean(task.archived) === archived && (!project || task.project === project));
      const start = after ? tasks.findIndex((task) => task.id === after) + 1 : 0;
      return json({
        projects: boardProjects.map((name) => ({ ...boardProject(name), workers: boardWorkers[name] })),
        tasks: archived ? tasks.slice(start, start + 1) : tasks,
        next_cursor: archived && tasks.length > start + 1 ? tasks[start].id : null,
      });
    }
    if (url.pathname === "/api/ext/board/archive_done") {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const { project } = JSON.parse(Buffer.concat(chunks));
      const done = boards.filter((task) => task.project === project && task.state === "done" && !task.archived);
      for (const task of done) task.archived = true;
      const seq = head + 1;
      emit("ext", seq, { kind: "ext", ext: "board", action: "archive_done", seq });
      return json({ text: `Archived ${done.length} done tickets.`, archived_count: done.length });
    }
    const boardAction = url.pathname.match(/^\/api\/ext\/board\/(task|reprioritize|archive_task|restore_task|add_links|watch|allow_red_exception)$/)?.[1];
    if (boardAction) {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const { id, priority, links, watcher, watching, commit, reason } = JSON.parse(Buffer.concat(chunks));
      const task = boards.find((item) => item.id === id);
      if (!task || hiddenDetails.has(id)) {
        return json({ error: { code: "not_found", message: "Ticket missing" } }, 404);
      }
      if (boardAction === "task") {
        const subscriptions = watcherCandidates === null ? {} : {
          watchers: [...boardWatchers.get(id) ?? []],
          watcher_candidates: watcherCandidates,
        };
        return json({ task, deps: [], events: boardEvents.get(id) ?? [], test_handoff: boardHandoffs[id], ...subscriptions });
      }
      if (boardAction === "add_links") {
        linkCommands.push({ type: "ticket", id, links });
        task.links = [...(task.links ?? []), ...links];
        return json({ id, links: task.links });
      }
      const seq = head + 1;
      if (boardAction === "watch") {
        const watchers = boardWatchers.get(id) ?? new Set();
        if (watching) watchers.add(watcher);
        else watchers.delete(watcher);
        boardWatchers.set(id, watchers);
      }
      if (boardAction === "reprioritize") task.priority = priority;
      if (boardAction === "allow_red_exception") {
        if (commit !== boardHandoffs[id]?.test_report?.commit || !reason?.trim()) {
          return json({ error: { code: "conflict", message: "The RED report changed or needs a reason." } }, 409);
        }
        boardHandoffs[id].red_exception = reason;
      }
      if (boardAction === "archive_task" || boardAction === "restore_task") {
        task.archived = boardAction === "archive_task";
        const events = boardEvents.get(id) ?? [];
        boardEvents.set(id, [...events, { at: seq, actor: "user", kind: boardAction, note: "" }]);
      }
      emit("ext", seq, { kind: "ext", ext: "board", action: boardAction, seq });
      return json({ ok: true });
    }
    if (url.pathname === "/api/ext/notes/list" || url.pathname === "/api/ext/notes/add_links") {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const { id, project, links } = JSON.parse(Buffer.concat(chunks));
      const all = [...notes, ...olderNotes];
      if (links) {
        linkCommands.push({ type: "note", id, links });
        const note = all.find((row) => row.id === id);
        if (!note) return json({ error: { code: "not_found", message: "Note missing" } }, 404);
        note.links = [...(note.links ?? []), ...links];
        return json({ id, links: note.links });
      }
      return json({
        projects: ["atlas", "harbor"],
        notes: id ? all.filter((row) => row.id === id && row.project === project)
          : notes.filter((row) => !project || row.project === project),
      });
    }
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
  return {
    url: `http://127.0.0.1:${server.address().port}/`,
    requests,
    agentCommands,
    linkCommands,
    setPool: (value) => { pool = value; },
    setBoardProjects: (names) => { boardProjects = names; },
    hideBoardDetail: (id) => hiddenDetails.add(id),
    boardOverviewReads: () => boardOverviewReads,
    relayStateReads: () => relayStateReads,
    usageReads: () => usageReads,
    commentOnBoard: (id, note) => {
      const seq = head + 1;
      const events = boardEvents.get(id) ?? [];
      boardEvents.set(id, [...events, { at: seq, actor: "reviewer", kind: "comment", note }]);
      emit("ext", seq, { kind: "ext", ext: "board", action: "comment", seq });
    },
    setSnapshot: (value) => snapshots.set(value.project_id, value),
    setWorkerPage: (cursor, page) => workerPages.set(cursor, page),
    holdSnapshot() {
      const gate = Promise.withResolvers();
      heldSnapshot = gate;
      return () => {
        heldSnapshot = null;
        gate.resolve();
      };
    },
    emit,
  };
}

const browserOnly = {
  skip: chrome ? false : "Chrome or Chromium is required for the browser integration case",
};
const nav = (label) => `[...document.querySelectorAll('nav[aria-label="Views"] button')].find(button => button.textContent.trim().toLowerCase() === "${label}")`;
const picker = `document.querySelector('main:not([hidden]) select[aria-label="Project"]')`;
const dashboard = `document.querySelector('main:not([hidden])')`;
const section = (name) => `[...${dashboard}.querySelectorAll('h2, h3')]
  .find(heading => ${name}.test(heading.textContent.trim()))?.closest('section, [role="region"]')`;
const activity = section(/^(?:recent )?(?:activity|work)\b/i);
const team = section(/^(?:project )?(?:team(?: status)?|workers)\b/i);
const board = section(/^(?:project )?(?:board(?: context)?|tickets)\b/i);

function selectProject(browser, project) {
  return browser.evaluate(`(() => {
    const select = ${picker};
    select.value = ${JSON.stringify(project)};
    select.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
}

function hasText(scope, pattern) {
  return `${pattern}.test((${scope})?.innerText ?? '')`;
}

async function tabTo(browser, focused) {
  for (let count = 0; count < 30; count++) {
    if (await browser.evaluate(focused)) return;
    await browser.tab();
  }
  assert.fail(`Tab did not reach ${focused}`);
}

async function openDashboard(t, url, script) {
  const browser = await openChrome(t, chrome);
  await browser.resize(1280, 800);
  await browser.navigate(url);
  await browser.until(`${nav("dashboard")}?.getAttribute('aria-pressed') === 'true' && !!${nav("board")}`);
  if (script) {
    await browser.evaluate(`${nav("relay")}.click()`);
    await browser.until("!document.querySelector('.managed')");
    await browser.evaluate(script);
    await browser.evaluate(`${nav("dashboard")}.click()`);
  }
  await browser.until(`${picker}?.value === 'atlas'`);
  return browser;
}

test("shows profile details from all zones on the Dashboard", browserOnly, async (t) => {
  const local = { id: "local-coder", harness: "pi", zone: "personal", model: "local-model",
    executable: "/usr/bin/pi", account: "ollama", label: "local", local: true,
    tools: "full", scope: "workspace", keep_alive_s: 3600 };
  const { url } = await serveUi(t, { profiles: [local, { ...local, id: "client-review", zone: "client" }] });
  const browser = await openDashboard(t, url);
  const trigger = "[...document.querySelectorAll('.managed-actions button')].find(button => button.textContent === 'Profiles')";
  const panel = "document.querySelector('[aria-label=\"Agent profiles\"]')";
  await browser.until(`!!(${trigger})`);
  await browser.evaluate(`(${trigger}).click()`);
  await browser.until(`${panel}?.textContent.includes('local-coder') && ${panel}?.textContent.includes('client-review')`);
  const client = `[...${panel}.querySelectorAll('summary')].find(summary => summary.textContent.includes('client-review'))`;
  await browser.evaluate(`(${client}).click()`);
  await browser.until(hasText(panel, /local-model.*\/usr\/bin\/pi.*ollama.*workspace.*3600 s/s));
  await browser.evaluate(`${panel}.querySelector('button').click()`);
  await browser.until(`!${panel} && document.activeElement === (${trigger})`);
});

test("wires live App, scoped Board tickets, Notes, Relay and the managed action slot", browserOnly, async (t) => {
  const { url, requests, setSnapshot, emit } = await serveUi(t);
  const browser = await openDashboard(t, url);
  await selectProject(browser, "harbor");
  const ticketLink = (name) => `[...document.querySelectorAll('main:not([hidden]) a, main:not([hidden]) button')]
    .find(control => control.textContent.includes(${JSON.stringify(name)}))`;
  await browser.until(`!!(${ticketLink(harborTicket.title)})`);
  const requestsFor = (id) => requests.filter(({ project }) => project === id).length;
  const before = requestsFor("harbor");
  const resetTitle = "Refresh help examples";
  setSnapshot(snapshot("harbor", { revision: 8, watch_seq: 2, tickets: [{ ...harborTicket, title: resetTitle }] }));
  emit("reset", 2);
  await until(() => requestsFor("harbor") > before, "the live App to refresh Harbor after reset");
  await browser.until(`!!(${ticketLink(resetTitle)}) && !(${ticketLink(harborTicket.title)})`);
  await browser.evaluate(`(${ticketLink(resetTitle)}).click()`);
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

test("labels Board holders by role and offers only assignable managed workers", browserOnly, async (t) => {
  const researcher = "mzr-researcher";
  const writer = "mzr-writer";
  const { url } = await serveUi(t, {
    boardWorkers: { atlas: [
      { id: researcher, role: "Researcher", slot: "researcher", assignable: true },
      { id: writer, role: "Test Writer", slot: "writer", assignable: false },
    ] },
    extraBoardTasks: [{
      ...ticket, id: "atlas-9", project: "atlas", assignee: null, designated_worker: researcher,
      title: "Check UI labels", creator: "user", acceptance: "Show role names", body: "Check the Board",
    }],
  });
  const browser = await openDashboard(t, url);
  await browser.evaluate(`${nav("board")}.click()`);
  const card = 'document.querySelector(\'[data-ticket="atlas-9"]\')';
  await browser.until(`${card}?.textContent.includes('Researcher')`);
  await browser.evaluate(`${card}.click()`);
  await browser.until(`!!document.querySelector('aside.drawer button[aria-label="Assignment"]')`);
  await browser.evaluate(`document.querySelector('aside.drawer button[aria-label="Assignment"]').click()`);
  const holder = 'document.querySelector(\'select[aria-label="Holder"]\')';
  await browser.until(`${holder}?.value === "${researcher}"`);
  assert.deepEqual(await browser.evaluate(`Array.from(${holder}.options, ({ value, text }) => [value, text])`), [
    ["", "nobody"], [researcher, "Researcher"],
  ]);
});

test("opens a note card in the side panel and restores focus when it closes", browserOnly, async (t) => {
  const ending = "Text that belongs only in the full note.";
  const { url } = await serveUi(t, { notes: [{
    id: 1, title: "Deployment notes", project: "atlas", author: "planner", kind: "note",
    created_at: 1796205600, body: `${"Setup details. ".repeat(20)}\n${ending}`,
  }] });
  const browser = await openDashboard(t, url);
  await browser.evaluate(`${nav("notes")}.click()`);
  const card = `document.querySelector('.note-card')`;
  const panel = `document.querySelector('aside[aria-label="Note Deployment notes"]')`;
  await browser.until(`!!${card}`);
  assert.equal(await browser.evaluate(`${card}.textContent.includes(${JSON.stringify(ending)})`), false);
  await browser.evaluate(`${card}.focus()`);
  await browser.enter();
  await browser.until(`${panel}?.textContent.includes(${JSON.stringify(ending)})`);
  assert.equal(await browser.evaluate(`document.activeElement.tagName`), "H2");
  await browser.resize(1280, 900);
  await browser.until(`${panel}.getBoundingClientRect().left > document.querySelector('.notes-cards').getBoundingClientRect().right`);
  await browser.resize(390, 844);
  await browser.until(`${panel}.getBoundingClientRect().bottom < document.querySelector('.notes-cards').getBoundingClientRect().top`);
  await browser.evaluate(`${panel}.querySelector('button[aria-label="Close"]').click()`);
  await browser.until(`!${panel} && document.activeElement === ${card}`);
});

test("reads, copies, follows, and adds scoped item links in the side panels", browserOnly, async (t) => {
  const file = { kind: "file", path: "src/router.js", line: 14 };
  const issue = { kind: "url", url: "https://example.com/issues/7", label: "Issue tracker" };
  const source = {
    ...ticket, id: "atlas-6", title: "Check routing", project: "atlas", creator: "planner", acceptance: "Tests pass",
    body: "Check the linked routing note.", links: [
      file, { kind: "note", id: 3, label: "Routing notes" },
      { kind: "ticket", id: ticket.id, label: "Migration ticket" },
      { kind: "url", url: "javascript:alert(1)", label: "Unsafe link" },
    ],
  };
  const note = {
    id: 3, title: "Older routing notes", project: "atlas", author: "planner", kind: "note",
    created_at: 1796205600, body: "Only available by its exact ID.",
    links: [{ kind: "ticket", id: source.id, label: "Back to ticket" }],
  };
  const ui = await serveUi(t, { extraBoardTasks: [source], olderNotes: [note] });
  const browser = await openDashboard(t, ui.url);
  await browser.evaluate(`${nav("board")}.click()`);
  const openSource = `document.querySelector('button[data-ticket="atlas-6"]')`;
  await browser.until(`!!${openSource}`);
  await browser.evaluate(`${openSource}.click()`);
  const links = `document.querySelector('aside [aria-label="Links"]')`;
  const button = (label) => `[...${links}.querySelectorAll('button')].find(b => b.textContent.trim() === ${JSON.stringify(label)})`;
  await browser.until(`${links}?.textContent.includes('src/router.js:14')`);
  assert.equal(await browser.evaluate(`${links}.querySelector('a[href^="javascript:"]') === null`), true);
  await browser.evaluate(`Object.defineProperty(navigator, 'clipboard', { value: { writeText: async (path) => { window.copiedPath = path; } } })`);
  await browser.evaluate(`${button("Copy")}.click()`);
  await browser.until(`window.copiedPath === 'src/router.js:14'`);
  await browser.evaluate(`${button("Migration ticket")}.click()`);
  await browser.until(`!!document.querySelector('aside[aria-label="Task ${ticket.id}"]')`);
  await browser.evaluate(`${openSource}.click()`);
  await browser.until(`${links}?.textContent.includes('Routing notes')`);

  const addLink = async () => {
    await browser.evaluate(`document.querySelector('aside [aria-label="Add link"]').click()`);
    const form = "document.querySelector('aside form[aria-label=\"Add link\"]')";
    await browser.evaluate(`(() => {
      const select = ${form}.querySelector('select');
      select.value = 'url';
      select.dispatchEvent(new Event('change', { bubbles: true }));
    })()`);
    await browser.until(`!!${form}.querySelector('input[type="url"]')`);
    await browser.evaluate(`(() => {
      const inputs = Array.from(${form}.querySelectorAll('input'));
      const values = [${JSON.stringify(issue.url)}, ${JSON.stringify(issue.label)}];
      inputs.forEach((input, i) => {
        input.value = values[i];
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
    })()`);
    const submit = `${form}.querySelector('button[type="submit"]')`;
    await browser.until(`!${submit}.disabled`);
    await browser.evaluate(`${submit}.click()`);
    await browser.until(`${links}.querySelector('a[href="${issue.url}"]')?.textContent === '${issue.label}'`);
  };
  await addLink();
  await browser.evaluate(`${button("Routing notes")}.click()`);
  await browser.until(`!!document.querySelector('aside[aria-label="Note Older routing notes"]')`);
  assert.equal(await browser.evaluate(`document.querySelector('select[aria-label="Project"]').value`), "atlas");
  assert.equal(await browser.evaluate(`document.activeElement.tagName`), "H2");
  await addLink();
  assert.deepEqual(ui.linkCommands, [
    { type: "ticket", id: source.id, links: [issue] },
    { type: "note", id: note.id, links: [issue] },
  ]);
  await browser.evaluate(`${button("Back to ticket")}.click()`);
  await browser.until(`!!document.querySelector('aside[aria-label="Task ${source.id}"]')`);
});

test("opens the same agent page from Team status and Relay and keeps wire IDs for actions", browserOnly, async (t) => {
  const id = attempt.worker_id;
  const writer = { id, display_name: "writer#1", role: "Test Writer", harness: "codex",
    zone: "personal", project: "atlas", team: "Atlas", online: true };
  const planner = { id: "planner", display_name: "planner", role: "Planner", harness: "pi",
    zone: "personal", project: null, team: null, online: true, tools: "read_only" };
  const ui = await serveUi(t, { agentDetails: [
    { agent: writer, revision: 7, attempt, permissions: { actions: ["claim"], send_peers: ["planner"], editable: true } },
    { agent: planner, revision: null, attempt: null, permissions: { actions: [], send_peers: [id], editable: false } },
  ] });
  const browser = await openDashboard(t, ui.url);
  const heading = `document.querySelector('#agent-heading')`;
  const back = `[...document.querySelectorAll('.agent-page button')].find(button => button.textContent.startsWith('Back to'))`;
  const agentButton = (scope, value) => `document.querySelector('${scope} [data-agent="${value}"] .agent-link')`;
  const teamWriter = agentButton(".managed-team", id);
  const relayWriter = agentButton("#relay-agents", id);
  await browser.until(`${teamWriter}?.textContent === 'writer#1'`);
  await browser.evaluate(`${teamWriter}.click()`);
  await browser.until(`${heading}?.textContent === 'writer#1' && !!document.querySelector('.agent-permissions input')`);
  assert.equal(await browser.evaluate(`document.activeElement.id`), "agent-heading");
  await browser.evaluate(`(${back}).click()`);
  await browser.until(`document.activeElement === ${teamWriter}`);
  await browser.evaluate(`${nav("relay")}.click()`);
  await browser.until(`${relayWriter}?.textContent === 'writer#1'`);
  await browser.until(`!!document.querySelector('#relay-agents section[aria-label="Standalone · personal"]')`);
  await browser.evaluate(`${relayWriter}.click()`);
  await browser.until(`${heading}?.textContent === 'writer#1' && !!document.querySelector('.agent-permissions input')`);
  await browser.evaluate(`document.querySelector('.agent-permissions input').click()`);
  await browser.evaluate(`document.querySelector('.agent-permissions button[type="submit"]').click()`);
  await until(() => ui.agentCommands.length === 1, "save permissions");
  assert.equal(ui.agentCommands[0].payload.id, id);
  assert.equal(ui.agentCommands[0].payload.expected_revision, 7);
  assert.deepEqual(ui.agentCommands[0].payload.actions, []);
  const send = `document.querySelector('.agent-page .composer button[type="submit"]')`;
  await browser.evaluate(`(() => {
    const textarea = document.querySelector('.agent-page textarea[aria-label="Message"]');
    textarea.value = 'Hello from the agent page';
    textarea.dispatchEvent(new Event('input', { bubbles: true }));
  })()`);
  await browser.until(`!${send}.disabled`);
  await browser.evaluate(`${send}.click()`);
  await until(() => ui.agentCommands.length === 2, "direct message");
  assert.deepEqual(ui.agentCommands[1].payload, { to: id, kind: "request", body: "Hello from the agent page" });
  await browser.resize(390, 844);
  assert.equal(await browser.evaluate("document.documentElement.scrollWidth <= innerWidth"), true);
  await browser.evaluate(`(${back}).click()`);
  await browser.until(`!!${agentButton("#relay-agents", "planner")}`);
  await browser.evaluate(`${agentButton("#relay-agents", "planner")}.click()`);
  await browser.until(`${heading}?.textContent === 'planner' && document.querySelector('.agent-permissions')?.textContent.includes('writer#1')`);
  assert.equal(await browser.evaluate(`!!document.querySelector('.agent-permissions input')`), false);
});

test("renders exact worker usage and last-seen context at desktop and narrow widths", browserOnly, async (t) => {
  const operatorAttempt = { ...attempt, worker_id: "mzr-dashboard-agent" };
  const relayUsage = {
    model: "relay-fixture-model", context_tokens: "0", context_capacity: null,
    input_tokens: "9223372036854775807", output_tokens: null, context_current: true,
  };
  const operatorUsage = {
    attempt_id: operatorAttempt.attempt_id, native_session_id: operatorAttempt.native_session_id,
    model: "operator-fixture-model", context_tokens: null, context_capacity: "200000",
    input_tokens: null, output_tokens: "0", context_current: true,
  };
  const { url, setSnapshot, emit, relayStateReads, usageReads } = await serveUi(t, {
    relayState: {
      status: {
        agents: [{ name: "mzr-roster-agent", online: true }],
        extensions: ["board", "notes"], pid: 42, version: "fixture",
      },
      peers: { agents: [
        { name: "mzr-roster-agent", label: "personal", harness: "codex", role: "builder" },
        { name: "Static", label: "personal", harness: "codex", role: "builder", usage: relayUsage },
      ] },
    },
    usageCards: { "mzr-roster-agent": relayUsage, [operatorAttempt.worker_id]: operatorUsage },
  });
  setSnapshot(snapshot("atlas", {
    workers: [worker(operatorAttempt.worker_id)],
    attempts: [operatorAttempt],
  }));

  const browser = await openDashboard(t, url, `(() => {
    const interval = window.setInterval.bind(window);
    const clear = window.clearInterval.bind(window);
    const scheduled = new Map();
    let next = -1;
    let hidden = false;
    window.setInterval = (callback, delay, ...args) => {
      if (delay !== 5000) return interval(callback, delay, ...args);
      const id = next--;
      scheduled.set(id, () => callback(...args));
      return id;
    };
    window.clearInterval = (id) => { if (!scheduled.delete(id)) clear(id); };
    Object.defineProperty(document, 'visibilityState', { get: () => hidden ? 'hidden' : 'visible' });
    window.usageTimers = () => scheduled.size;
    window.usageTick = async (hide) => {
      hidden = hide;
      await Promise.all([...scheduled.values()].map((tick) => tick()));
    };
  })()`);
  const facts = (scope) => `[...document.querySelectorAll('${scope} .worker-usage > div')]
    .map(row => {
      const label = row.querySelector('dt .worker-usage-hidden').textContent;
      return [label, row.getAttribute('aria-label').slice(label.length + 2)];
    })`;
  const relay = ".relay-view .agents";
  await browser.focusPage();
  const operator = ".managed-agent-graph";
  const fits = (scope) => `(() => {
    const usage = document.querySelector('${scope} .worker-usage');
    return usage.getBoundingClientRect().width > 0 &&
      usage.getBoundingClientRect().right <= innerWidth &&
      [...usage.querySelectorAll('dt svg')].length === 5 &&
      [...usage.children].every(item => item.getBoundingClientRect().right <= innerWidth);
  })()`;

  for (const width of [1280, 390]) {
    await browser.resize(width, 844);
    await browser.evaluate(`${nav("dashboard")}.click()`);
    await browser.until(`${facts(operator)}.length === 5`);
    assert.deepEqual(await browser.evaluate(facts(operator)), [
      ["Last seen model", "operator-fixture-model"],
      ["Context", "Unavailable"],
      ["Last seen capacity", "200,000"],
      ["Lifetime input tokens", "Unavailable"],
      ["Lifetime output tokens", "0"],
    ]);
    assert.ok(await browser.evaluate(fits(operator)));
    await browser.until("usageTimers() === 1");

    await browser.evaluate(`${nav("relay")}.click()`);
    await browser.until(`${facts(relay)}.length === 5`);
    assert.deepEqual(await browser.evaluate(facts(relay)), [
      ["Model", "relay-fixture-model"],
      ["Context", "0"],
      ["Context capacity", "Unavailable"],
      ["Lifetime input tokens", "9,223,372,036,854,775,807"],
      ["Lifetime output tokens", "Unavailable"],
    ]);
    assert.ok(await browser.evaluate(fits(relay)));
    const metric = `document.querySelector('${relay} .worker-usage > div')`;
    const tooltip = `${metric}.querySelector('.worker-usage-tooltip')`;
    const visible = `getComputedStyle(${tooltip}).display !== 'none'`;
    await browser.evaluate(`${metric}.blur()`);
    await browser.movePointer(0, 0);
    assert.equal(await browser.evaluate(visible), false);
    const [x, y] = await browser.evaluate(`(() => {
      const cell = ${metric};
      cell.scrollIntoView({ block: 'center' });
      const {left,top,width,height} = cell.getBoundingClientRect();
      return [left + width / 2, top + height / 2];
    })()`);
    await browser.movePointer(x, y);
    await browser.until(visible);
    assert.equal(await browser.evaluate(`${tooltip}.textContent`), "Model: relay-fixture-model");
    await browser.movePointer(0, 0);
    await browser.evaluate(`${metric}.focus()`);
    await browser.until(visible);
    await browser.until("usageTimers() === 1");
  }

  const before = relayStateReads();
  const beforeUsage = usageReads();
  await browser.evaluate("usageTick(true)");
  assert.equal(relayStateReads(), before);
  assert.equal(usageReads(), beforeUsage);
  for (let seq = 21; seq < 26; seq++) emit("ext", seq, { kind: "ext", ext: "managed", seq });
  await setTimeout(350);
  assert.equal(relayStateReads(), before, "managed events leave the roster poll on its own cadence");
  await browser.evaluate("usageTick(false)");
  assert.equal(relayStateReads(), before);
  assert.equal(usageReads(), beforeUsage + 1);

  emit("presence", 26, { kind: "presence", seq: 26, agent: "mzr-roster-agent", online: false });
  await browser.until(`${facts(relay)}[0]?.[0] === 'Last seen model'`);
  assert.deepEqual((await browser.evaluate(facts(relay)))[1], ["Last seen context", "0"]);
});

for (const panel of ["relay", "dashboard"]) {
  test(`${panel} Agents drops delayed context after the same worker reconnects`, browserOnly, async (t) => {
    const name = "mzr-reconnecting";
    const usage = (model) => ({ [name]: { model, context_current: true, input_tokens: "9" } });
    const delayed = Promise.withResolvers();
    const replacement = Promise.withResolvers();
    t.after(() => { delayed.resolve({}); replacement.resolve({}); });
    let next = usage("original-model");
    const ui = await serveUi(t, {
      catalogEmpty: true,
      relayState: {
        status: { agents: [{ name, online: true }], extensions: ["board"], pid: 42 },
        peers: { agents: [{ name, label: "personal", harness: "codex", role: "builder" }] },
      },
      usageCards: () => next,
    });
    const browser = await openChrome(t, chrome);
    await browser.navigate(ui.url);
    await browser.until(`!!${nav(panel)} && document.querySelector('.stream.live') !== null`);
    if (panel === "dashboard") {
      await browser.evaluate(`${nav("relay")}.click()`);
      await browser.until("!document.querySelector('.managed')");
    }
    await browser.evaluate(`(() => {
      const interval = window.setInterval.bind(window);
      const fetch = window.fetch.bind(window);
      window.usageSignals = [];
      window.fetch = (path, init) => {
        if (typeof path === 'string' && path.startsWith('/api/usage?')) window.usageSignals.push(init.signal);
        return fetch(path, init);
      };
      Object.defineProperty(document, 'visibilityState', { get: () => 'visible' });
      window.setInterval = (callback, delay, ...args) => {
        if (delay === 5000) { window.pollUsage = callback; return -1; }
        return interval(callback, delay, ...args);
      };
    })()`);
    await browser.evaluate(`${nav(panel)}.click()`);
    const agents = panel === "relay" ? ".relay-view .agents" : ".managed-context .agents";
    const facts = `document.querySelector('${agents} .worker-usage')?.textContent`;
    await browser.until(`${facts}?.includes('original-model')`);
    await browser.until("typeof window.pollUsage === 'function'");
    const reads = ui.usageReads();
    next = delayed.promise;
    await browser.evaluate(`(() => {
      window.delayedUsage = window.pollUsage();
      window.heldUsageSignal = window.usageSignals.at(-1);
    })()`);
    await until(() => ui.usageReads() > reads, "the old lifecycle usage request");
    next = replacement.promise;
    if (panel === "relay") {
      const presence = `document.querySelector('${agents} .managed-facts .status')?.textContent.trim()`;
      ui.emit("presence", 21, { kind: "presence", seq: 21, agent: name, online: false });
      await browser.until(`${presence} === 'offline'`);
      await browser.until("window.heldUsageSignal?.aborted === true");
      const offlineReads = ui.usageReads();
      ui.emit("presence", 22, { kind: "presence", seq: 22, agent: name, online: true });
      await browser.until(`${presence} === 'online'`);
      await until(() => ui.usageReads() > offlineReads, "the replacement lifecycle usage request");
    } else {
      ui.emit("reset", 22);
      await browser.until("window.heldUsageSignal?.aborted === true");
      await until(() => ui.usageReads() > reads + 1, "a fresh usage request after the event gap");
    }
    await browser.until(`${facts}?.includes('Unavailable') && ${facts}?.includes('9')`);
    delayed.resolve(usage("delayed-model"));
    await browser.evaluate("window.delayedUsage");
    assert.doesNotMatch(await browser.evaluate(facts), /original-model|delayed-model/);
    replacement.resolve(usage("replacement-model"));
    await browser.until(`${facts}?.includes('replacement-model')`);
    assert.doesNotMatch(await browser.evaluate(facts), /original-model|delayed-model/);
  });
}

test("renders activity first at both widths and opens inline work details from the keyboard", browserOnly, async (t) => {
  const { url, emit, setSnapshot } = await serveUi(t);
  const atlas = {
    workers: [worker(attempt.worker_id)], attempts: [attempt], reports: [report],
    tickets: [{ ...ticket, title: "Atlas search migration" }], dispatches: [dispatch("delivered", true)],
  };
  setSnapshot(snapshot("atlas", atlas));
  const browser = await openDashboard(t, url);
  await browser.until(`!!(${activity}) && !!(${team}) && !!(${board})`);
  await browser.until(hasText("document.querySelector('.managed-overview')", /recent tickets\s+1.*1\s+review.*workers\s+1\s+0\s+online.*recent dispatches\s+1\s+1\s+delivered.*0\s+acknowledged/is));
  assert.equal(await browser.evaluate("document.querySelector('.managed-tool-preview')?.textContent"), "fixture-read");
  await browser.until(hasText("document.querySelector('.managed-agent-graph')", /atlas search migration.*review.*last tool.*fixture-read/is));
  const layout = `Object.fromEntries(Object.entries({
    overview: document.querySelector('.managed-project'),
    actions: document.querySelector('.managed-actions'),
    activity: ${activity},
    team: ${team},
    board: ${board},
    stats: document.querySelector('#dashboard-statistics'),
  }).map(([key, element]) => [key, element.getBoundingClientRect().toJSON()]))`;
  const aligned = (a, b) => Math.abs(a - b) <= 1;
  for (const width of [1440, 1120, 980, 390]) {
    await browser.resize(width, 844);
    const rect = await browser.evaluate(layout);
    for (const key of ["actions", "board", "stats"]) {
      assert.ok(aligned(rect[key].left, rect.overview.left) && aligned(rect[key].right, rect.overview.right), key);
    }
    assert.ok(rect.overview.bottom < rect.actions.top && rect.actions.bottom < rect.activity.top);
    assert.ok(Math.max(rect.activity.bottom, rect.team.bottom) < rect.board.top);
    assert.ok(rect.board.bottom < rect.stats.top);
    assert.ok(aligned(rect.activity.left, rect.overview.left));
    assert.ok(aligned(rect.team.right, rect.overview.right));
    if (width > 1000) {
      assert.ok(aligned(rect.activity.top, rect.team.top));
      assert.ok(aligned(rect.activity.bottom, rect.team.bottom));
      assert.ok(rect.activity.right < rect.team.left);
    } else {
      assert.ok(rect.activity.bottom < rect.team.top);
      assert.ok(aligned(rect.team.left, rect.activity.left));
      assert.ok(aligned(rect.team.right, rect.activity.right));
    }
    assert.equal(await browser.evaluate("document.documentElement.scrollWidth <= innerWidth"), true);
  }
  await browser.until(hasText(team, /process\s*:?\s*running/i));
  await browser.until(hasText(team, /presence\s*:?\s*offline/i));
  await browser.until(hasText(team, /job\s*:?\s*succeeded/i));
  await browser.until(hasText(board, /\breview\b/i));
  assert.equal(await browser.evaluate(`(${team}).querySelectorAll('.managed-facts svg[aria-hidden="true"]').length`), 3);
  assert.ok(await browser.evaluate(`!!(${team}).querySelector('.managed-facts .tone-active svg')`));
  assert.ok(await browser.evaluate(`!!(${activity}).querySelector('.tone-ok svg[aria-hidden="true"]')`));
  await browser.until(hasText(activity, /orchestrator[\s·]*(?:→|->|to:?)[\s·]*mz-worker-a/i));
  await browser.until(hasText(activity, /\bdelivered\b/i));
  const awaitingAcknowledgement = /(?:awaiting|pending|not)\s+ack(?:nowledg\w*)?\b|unacknowledged|ack(?:nowledged|nowledgement)?\s*:\s*(?:no|pending)/i;
  await browser.until(hasText(activity, awaitingAcknowledgement));

  const disclosure = `[...(${activity}).querySelectorAll('button[aria-expanded], details > summary')]
    .find(control => /mz-worker-a|fixture-read|atlas search migration|details|peek/i.test(control.textContent) &&
      control.getClientRects().length > 0 && control.tabIndex >= 0)`;
  await browser.until(`!!(${disclosure})`);
  assert.equal(await browser.evaluate(hasText(activity, /fixture-read.*index verified locally/is)), false, "combined work detail starts closed");
  await browser.evaluate(`(() => {
    window.fixtureDisclosure = ${disclosure};
    window.fixtureDisclosure.focus();
  })()`);
  await browser.enter();
  const inlineDetail = `(window.fixtureDisclosure.closest('details') ??
    document.getElementById(window.fixtureDisclosure.getAttribute('aria-controls')))`;
  await browser.until(`(${activity}).contains(${inlineDetail}) && ${hasText(inlineDetail, /fixture-read/i)}`);
  await browser.until(hasText(activity, /index verified locally/i));
  assert.equal(await browser.evaluate(hasText(inlineDetail, /index verified locally/i)), false);
  await browser.until(hasText(inlineDetail, /changed files\s*:?\s*(?:unavailable|not available|unsupported)/i));
  assert.equal(await browser.evaluate("document.activeElement === window.fixtureDisclosure"), true);
  await browser.enter();
  await browser.until(`window.fixtureDisclosure.closest('details')
    ? !window.fixtureDisclosure.closest('details').open
    : window.fixtureDisclosure.getAttribute('aria-expanded') === 'false'`);
  assert.equal(await browser.evaluate("document.activeElement === window.fixtureDisclosure"), true);

  setSnapshot(snapshot("atlas", { ...atlas, watch_seq: 21, dispatches: [dispatch("acked", true, true)] }));
  emit("message", 21, {
    seq: 21, time: eventTime, kind: "message", source: "orchestrator",
    id: messageId, to: attempt.worker_id, status: "acked",
  });
  await browser.until(`${hasText(activity, /\b(?:acked|acknowledged)\b/i)} &&
    !${hasText(activity, awaitingAcknowledgement)}`);
  await selectProject(browser, "harbor");
  await browser.until(`${picker}.value === 'harbor' && ${hasText(team, /\bno (?:managed )?workers\b/i)}`);
  assert.equal(await browser.evaluate(hasText(dashboard, /fixture-read|index verified locally/i)), false);
});

test("pages project and worker controls through App fetch and applies a normal managed SSE change", browserOnly, async (t) => {
  const { url, requests, setSnapshot, emit } = await serveUi(t, { paginated: true });
  const browser = await openDashboard(t, url);
  const control = (scope, label) => `[...(${scope}).querySelectorAll('button')]
    .find(button => ${label}.test(button.getAttribute('aria-label') ?? button.textContent.trim()) &&
      !button.disabled && button.getClientRects().length > 0)`;
  const projectsMore = control(dashboard, /(?:more|next) projects/i);
  const workersMore = control(team, /(?:more|next)(?: workers)?\s*$/i);
  await browser.until(`!!(${projectsMore}) && !!(${team})`);
  await browser.evaluate(`(${projectsMore}).click()`);
  await browser.until(`[...${picker}.options].some(option => option.value === 'harbor')`);
  assert.equal(await browser.evaluate(`${picker}.value`), "atlas");
  assert.ok(requests.some(({ project, after, status }) => project === null && after === "atlas" && status === 200));
  await browser.until(`!!(${workersMore}) && ${hasText(team, /\bmz-worker-a\b/)}`);
  await browser.evaluate(`(${workersMore}).click()`);
  await browser.until(`${hasText(team, /\bmz-worker-a\b/)} && ${hasText(team, /\bmz-worker-b\b/)}`);
  assert.ok(requests.some(({ project, after, status }) => project === "atlas" && after === "7:mz-worker-a" && status === 200));

  const beforeConflict = requests.length;
  setSnapshot(snapshot("atlas", { revision: 8, workers: [worker("mz-worker-c")], tickets: [ticket] }));
  await browser.until(`!!(${workersMore})`);
  await browser.evaluate(`(${workersMore}).click()`);
  await browser.until(`${hasText(team, /\bmz-worker-c\b/)} && !${hasText(team, /\bmz-worker-[ab]\b/)}`);
  const conflict = requests.slice(beforeConflict).findIndex(({ after, status }) => after === "7:mz-worker-b" && status === 409);
  assert.ok(conflict >= 0, "the App must receive the real worker cursor conflict");
  assert.ok(requests.slice(beforeConflict + conflict + 1).some(({ project, after, status }) =>
    project === "atlas" && after === null && status === 200), "recover with a new first page");
  assert.equal(await browser.evaluate(`!!(${workersMore})`), false);
  assert.equal(await browser.evaluate(`${picker}.value`), "atlas");

  const replacement = worker("mz-worker-d");
  const changed = snapshot("atlas", { revision: 9, watch_seq: 21, workers: [replacement], tickets: [ticket] });
  setSnapshot(changed);
  emit("ext", 21, managedChange(21));
  await browser.until(`${hasText(team, /\bmz-worker-d\b/)} && !${hasText(team, /\bmz-worker-c\b/)}`);
  assert.equal(await browser.evaluate(`${picker}.value`), "atlas");
});

test("watches pool settings without overwriting an unsaved draft", browserOnly, async (t) => {
  const ui = await serveUi(t);
  const original = {
    name: "build", template_slot: "builder", role: "builder",
    minimum: 1, maximum: 4, enabled: true, settings_revision: 1,
  };
  ui.setPool(original);
  const browser = await openDashboard(t, ui.url);
  const panel = `document.querySelector('section[aria-label="Worker pools"]')`;
  const button = (text, scope = dashboard) => `[...(${scope}).querySelectorAll('button')]
    .find(el => el.textContent.trim() === ${JSON.stringify(text)})`;
  const poolSelect = `(${panel})?.querySelector('select')`;
  const maximum = `[...(${panel}).querySelectorAll('label')]
    .find(el => el.textContent.trim() === 'Maximum')?.querySelector('input')`;
  const enabled = `(${panel}).querySelector('input[type="checkbox"]')`;
  await browser.until(`!!(${button("Worker pools")})`);
  await browser.evaluate(`(${button("Worker pools")}).click()`);
  await browser.until(`[...(${poolSelect}?.options ?? [])].some(option => option.value === 'build')`);
  await browser.evaluate(`(() => {
    const select = ${poolSelect};
    select.value = "build";
    select.dispatchEvent(new Event("change", { bubbles: true }));
  })()`);
  await browser.until(`(${maximum})?.value === "4" && (${enabled}).checked`);
  await browser.evaluate(`(() => {
    const input = ${maximum};
    input.value = "5";
    input.dispatchEvent(new Event("input", { bubbles: true }));
  })()`);

  ui.setPool({ ...original, enabled: false, settings_revision: 2 });
  ui.emit("ext", 21, managedChange(21));
  const discard = button("Discard draft and reload settings", panel);
  await browser.until(`!!(${discard})`);
  assert.equal(await browser.evaluate(`(${maximum}).value`), "5");
  assert.equal(await browser.evaluate(`(${button("Save pool", panel)}).disabled`), true);
  assert.equal(await browser.evaluate(`(${button("Scale up", panel)}).disabled`), true);
  await browser.evaluate(`(${discard}).click()`);
  await browser.until(`(${maximum}).value === "4" && !(${enabled}).checked`);
});

test("keeps an expanded later-page disclosure focused through a same-revision SSE refresh", browserOnly, async (t) => {
  const { url, requests, setSnapshot, setWorkerPage, emit } = await serveUi(t, { paginated: true });
  const browser = await openDashboard(t, url);
  const more = `[...document.querySelectorAll('button')].find(x => /load more workers/i.test(x.textContent))`;
  await browser.until(`!!(${more})`);
  await browser.evaluate(`(${more}).click()`);
  const summary = `[...document.querySelectorAll('summary')].find(x => x.textContent.includes('mz-worker-b'))`;
  await browser.until(`!!(${summary})`);
  await browser.evaluate(`(window.laterDisclosure = ${summary}).focus()`);
  await browser.enter();
  await browser.until(hasText(activity, /second-page-read/));
  const before = requests.length;
  setWorkerPage("7:mz-worker-a", snapshot("atlas", {
    watch_seq: 21, workers: [worker("mz-worker-b")], next_cursor: "7:mz-worker-b",
    attempts: [{ ...attempt, worker_id: "mz-worker-b", activity: [{ kind: "item/completed", tool: "second-page-edit" }] }],
    tickets: [ticket], reports: [report], dispatches: [dispatch("delivered", true)],
  }));
  emit("ext", 21, managedChange(21));
  await browser.until(`${hasText(activity, /second-page-edit/)} && !${hasText(activity, /second-page-read/)}`);
  assert.equal(await browser.evaluate("document.activeElement === window.laterDisclosure && window.laterDisclosure.parentElement.open"), true);
  assert.ok(requests.slice(before).some(({ project, after }) => project === "atlas" && after === "7:mz-worker-a"));
  assert.equal(await browser.evaluate(`${picker}.value`), "atlas");
  setSnapshot(snapshot("atlas", { revision: 8, watch_seq: 22, workers: [worker("mz-worker-c")] }));
  emit("ext", 22, managedChange(22));
  await browser.until(hasText(team, /mz-worker-c/));
  assert.equal(await browser.evaluate(`!window.laterDisclosure.isConnected && document.activeElement === ${picker}`), true);
});

test("keeps reports with their ticket and actor and identifies missing inspection evidence", browserOnly, async (t) => {
  const { url, setSnapshot } = await serveUi(t);
  const noAttempt = worker("mz-worker-b");
  const historical = { ...report, actor: "former-reviewer", text: "Prior ticket review" };
  setSnapshot(snapshot("atlas", {
    workers: [worker(attempt.worker_id), noAttempt],
    attempts: [{ ...attempt, activity: [], probe: "succeeded" }],
    tickets: [ticket], reports: [historical],
  }));
  const browser = await openDashboard(t, url);
  const detail = (id) => `[...document.querySelectorAll('.managed-activity details')]
    .find(item => item.querySelector('summary').textContent.includes(${JSON.stringify(id)}))`;
  await browser.until(`!!(${detail(attempt.worker_id)}) && !!(${detail(noAttempt.worker_id)})`);
  await browser.evaluate(`(${detail(attempt.worker_id)}).open = true; (${detail(noAttempt.worker_id)}).open = true;`);
  await browser.until(hasText(detail(attempt.worker_id), /tool inspection unavailable/i));
  await browser.until(hasText(detail(noAttempt.worker_id), /no (?:worker )?attempt/i));
  assert.equal(await browser.evaluate(hasText(detail(attempt.worker_id), /Prior ticket review/i)), false);
  await browser.until(hasText(activity, /former-reviewer/));
  await browser.until(hasText(activity, /Prior ticket review/));
  await tabTo(browser, "document.activeElement.tagName === 'BUTTON' && /older ticket history/i.test(document.activeElement.getAttribute('aria-label'))");
  await browser.enter();
  await browser.until(`document.querySelector('aside[aria-label="Task atlas-3"]')?.innerText.includes('Events')`);
});

test("hands keyboard focus to a scoped Board drawer and restores it on close", browserOnly, async (t) => {
  const { url, emit, hideBoardDetail, setBoardProjects } = await serveUi(t);
  const browser = await openDashboard(t, url);
  const ticketFocused = "document.activeElement.tagName === 'BUTTON' && /Review index migration/.test(document.activeElement.textContent)";
  const closeFocused = "document.activeElement.tagName === 'BUTTON' && document.activeElement.getAttribute('aria-label') === 'Close'";
  const drawerFocused = "document.activeElement.closest('aside[aria-label=\"Task atlas-3\"]') !== null";
  await tabTo(browser, ticketFocused);
  await browser.enter();
  await browser.until(drawerFocused);
  await tabTo(browser, closeFocused);
  await browser.enter();
  await browser.until(`(${ticketFocused}) && document.activeElement.closest('.board') !== null`);

  await browser.enter();
  await browser.until(drawerFocused);
  hideBoardDetail("atlas-3");
  emit("ext", 21, { ...managedChange(21), ext: "board" });
  await browser.until(hasText("document.querySelector('.board')", /ticket atlas-3 is unavailable/i));
  assert.equal(await browser.evaluate(`${picker}.value`), "atlas");
  await tabTo(browser, closeFocused);
  await browser.enter();
  await browser.until(`document.activeElement === ${picker}`);

  await tabTo(browser, "document.activeElement.textContent === 'dashboard'");
  await browser.enter();
  await browser.until(`!!${picker} && ${picker}.value === 'atlas'`);
  setBoardProjects(["harbor"]);
  await tabTo(browser, "document.activeElement.textContent === 'Open Board'");
  await browser.enter();
  await browser.until(hasText("document.querySelector('.board')", /project atlas is unavailable/i));
  assert.equal(await browser.evaluate(`${picker}.value === 'harbor'`), false);
  assert.equal(await browser.evaluate("document.activeElement.closest('.board') !== null"), true);
});

test("filters Dashboard history and opens its matching ticket, message, and agent", browserOnly, async (t) => {
  const queries = [];
  const to = 1796205600;
  const active = "mzr-dashboard-worker";
  const previous = "mzr-retired-worker";
  const { url } = await serveUi(t, {
    relayState: {
      status: { agents: [{ name: active, online: true }], extensions: ["board", "notes"] },
      peers: { agents: [{ name: active, label: "personal", harness: "codex", role: "builder" }] },
    },
    dashboardStats(query) {
      const hours = Number(query.get("hours"));
      const project = query.get("project");
      queries.push({ hours, project });
      return {
        hours, project, from: to - hours * 3600, to,
        projects: [{ id: "atlas", title: "Atlas Search" }, { id: "harbor", title: "Harbor CLI" }],
        links: { board: true },
        tickets: {
          stages: [{ key: "review", count: project === "harbor" ? 3 : 11, project: project ?? "atlas",
            ticket: project === "harbor" ? harborTicket.id : ticket.id }],
          throughput: [{ at: to - 3600, opened: 12, done: 5, cancelled: 1 }],
          time_in_stage: [{ key: "in_progress", count: 2, median_s: 75, p95_s: 152 }],
        },
        relay: {
          outcomes: [{ key: "acked", count: 8, source: "roster-agent", id: "historical-message" }],
          activity: [{ at: to - 14400, sent: 3, delivered: 0, acked: 0 },
            { at: to - 9000, sent: 2, delivered: 1, acked: 2 },
            { at: to - 3600, sent: 10, delivered: 9, acked: 8, source: "roster-agent", id: "historical-message" }],
          observed_from: to - 7200,
          delivery: { count: 2, median_s: 1.5, p95_s: 3 },
          ack: { count: 0, median_s: null, p95_s: null },
        },
        agents: {
          presence: [{ agent: active, online_s: 3600, observed_s: 7200 },
            { agent: previous, online_s: 0, observed_s: 3600 }],
          jobs: [{ key: "running", count: 2, agent: active }],
        },
        schedules: [{ key: "succeeded", count: 4 }],
        decisions: [{ key: "pending", count: 1 }],
        usage: [{ model: "codex-fixture", input_tokens: "9007199254740993", output_tokens: "18",
          agents: [{ agent: active, input_tokens: "9007199254740993", output_tokens: "18",
            context_tokens: 10, context_capacity: 100, context_at: to - 5 }] },
          { model: "context-only", input_tokens: null, output_tokens: null, agents: [] }],
        lifetime_usage: [{ agent: active, input_tokens: "9007199254740999", output_tokens: "0" }],
      };
    },
  });
  const browser = await openDashboard(t, url);
  const stats = "document.querySelector('#dashboard-statistics')";
  const range = "document.querySelector('[aria-label=\"Time range\"]')";
  const choose = (selector, value) => browser.evaluate(`(() => {
    const control = ${selector};
    control.value = ${JSON.stringify(value)};
    control.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
  const button = (text) => `[...(${stats}).querySelectorAll('button')].find(button => ${text}.test(button.textContent.trim()))`;
  await browser.until(hasText(stats, /codex-fixture.*9,007,199,254,740,993/s));
  await browser.until(hasText(stats, /context-only\s*No token changes recorded/));
  await browser.resize(1120, 850);
  const chartRows = await browser.evaluate(`(() => {
    const sections = [...(${stats}).querySelectorAll('.stats-grid > section')].slice(0, 2);
    return sections.map(section => [...section.querySelectorAll('.stats-trend, h4, .stats-timings')]
      .map(node => node.getBoundingClientRect().top));
  })()`);
  assert.equal(chartRows[0].length, 3);
  chartRows[0].forEach((top, index) => assert.ok(Math.abs(top - chartRows[1][index]) <= 1));
  assert.match(await browser.evaluate(
    `${stats}.querySelector('table[aria-label="Lifetime tokens by agent"]').innerText`,
  ), /9,007,199,254,740,999\s+0/);
  assert.deepEqual(queries[0], { hours: 168, project: null });
  assert.equal(await browser.evaluate(`[...${range}.options].map(option => option.value).join(',')`), "24,168,720");
  await choose("document.querySelector('[aria-label=\"Statistics project\"]')", "harbor");
  await choose(range, "24");
  await browser.until(`!!(${button(/Review\s*3$/)})`);
  assert.ok(queries.some(({ hours, project }) => hours === 24 && project === "harbor"));
  await browser.resize(390, 844);
  assert.equal(await browser.evaluate("document.documentElement.scrollWidth <= innerWidth"), true);
  await browser.evaluate(`(${button(/Review\s*3$/)}).focus()`);
  await browser.enter();
  await browser.until(hasText("document.querySelector('.board .drawer')", /Harbor criterion/));
  await browser.evaluate(`${nav("dashboard")}.click()`);
  await browser.until(`!!(${button(/Acknowledged\s*8$/)})`);
  await browser.evaluate(`[...(${stats}).querySelectorAll('summary')]
    .find(summary => summary.textContent.includes('recorded message activity')).click()`);
  const values = await browser.evaluate(`(${stats}).querySelector('figure details[open] tbody')?.innerText`);
  assert.match(values, /3\s+Unavailable\s+Unavailable/);
  assert.match(values, /2\s+1 recorded\s+2 recorded/);
  await browser.evaluate(`(${button(/^Open message$/)}).click()`);
  await browser.until(hasText("document.querySelector('main.relay-view')", /Historical delivery fixture/));
  await browser.evaluate(`${nav("dashboard")}.click()`);
  const model = `${stats}.querySelector('.stats-models summary')`;
  await browser.until(`!!${model}`);
  await browser.evaluate(`${model}.click()`);
  await browser.evaluate(`(${button(/^mzr-dashboard-worker$/)}).click()`);
  await browser.until(`document.activeElement.dataset.agent === '${active}'`);
  await browser.evaluate(`${nav("dashboard")}.click()`);
  await browser.until(`!!(${button(/^mzr-retired-worker/)})`);
  await browser.evaluate(`(${button(/^mzr-retired-worker/)}).click()`);
  await browser.until(hasText("document.querySelector('#relay-agents')", /Historical agent mzr-retired-worker/));
});

test("archives all Done tickets in the selected Board project", browserOnly, async (t) => {
  const closed = { ...ticket, project: "atlas", state: "done", ready: false, creator: "user" };
  const { url } = await serveUi(t, { extraBoardTasks: [
    { ...closed, id: "atlas-4" }, { ...closed, id: "atlas-5" },
    { ...closed, id: "harbor-4", project: "harbor" },
  ] });
  const browser = await openDashboard(t, url);
  await browser.evaluate(`${nav("board")}.click()`);
  const button = (label) => `[...document.querySelectorAll('.board button')].find(b => (b.getAttribute('aria-label') || b.textContent.trim()) === '${label}')`;
  const card = (id) => `document.querySelector('[data-ticket="${id}"]')`;
  await browser.until(`!!${card("atlas-4")}`);
  await browser.evaluate(`(${button("More project actions")}).click()`);
  await browser.evaluate(`(${button("Archive all done")}).click()`);
  await browser.until(`!${card("atlas-4")} && !${card("atlas-5")} && !!${card(ticket.id)}`);
  await browser.until(hasText("document.querySelector('.board')", /Archived 2 done tickets/));
  assert.equal(await browser.evaluate(`(${button("Archive all done")}).disabled`), true);
  await browser.evaluate(`(${button("Archived")}).click()`);
  await browser.until(`!!${card("atlas-4")}`);
});

test("shows test-writer evidence and requires a reason for recording a RED exception", browserOnly, async (t) => {
  const redTicket = {
    ...ticket, id: "atlas-4", project: "atlas", title: "Write the regression test", state: "review",
    creator: "user", acceptance: "Prove the regression", body: "Check the approved behavior", ready: false,
  };
  const handoff = {
    role: "red", base_commit: "a".repeat(40), test_writer: "test-writer", red_exception: null,
    test_report: { commit: "b".repeat(40), actor: "test-writer", command: "pytest -q", result: "green",
      details: "The baseline already satisfies the new assertion." },
  };
  const { url } = await serveUi(t, { extraBoardTasks: [redTicket], boardHandoffs: { [redTicket.id]: handoff } });
  const browser = await openDashboard(t, url);
  await browser.evaluate(`${nav("board")}.click()`);
  const card = 'document.querySelector(\'[data-ticket="atlas-4"]\')';
  await browser.until(`!!${card}`);
  await browser.evaluate(`${card}.click()`);
  const drawer = "document.querySelector('.board .drawer')";
  await browser.until(hasText(drawer, /pytest -q/));
  await browser.evaluate(`${drawer}.querySelector('button[aria-label="Status"]').click()`);
  const save = `[...${drawer}.querySelectorAll("button")].find(button => button.textContent.trim() === "Record RED exception")`;
  await browser.until(`(${save})?.disabled === true`);
  await browser.evaluate(`(() => {
    const input = ${drawer}.querySelector('textarea[aria-label="RED exception reason"]');
    input.value = "  This change documents behavior already covered.  ";
    input.dispatchEvent(new Event("input", { bubbles: true }));
  })()`);
  await browser.until(`(${save})?.disabled === false`);
  await browser.evaluate(`(${save}).click()`);
  await browser.until(hasText(drawer, /This change documents behavior already covered/));
  assert.equal(handoff.red_exception, "This change documents behavior already covered.");
  assert.equal(await browser.evaluate(`!!(${save})`), false);
});

test("shows panel progress and publishes verdict notes together when review closes", browserOnly, async (t) => {
  const implementation = {
    ...ticket, id: "atlas-4", project: "atlas", title: "Implement the rollout", state: "review",
    creator: "user", acceptance: "Rollout verified", body: "Review the candidate", ready: false,
  };
  const candidate = "b".repeat(40);
  const verdicts = [
    { reviewer: "claude", decision: "approve", note: "Rollout paths checked." },
    { reviewer: "codex", decision: "approve", note: "Regression checks passed." },
    { reviewer: "pi", decision: "reject", note: "Handle the retry failure." },
  ];
  const reviewPanel = {
    reviewers: ["claude", "codex", "pi"],
    current: { id: 43, candidate_commit: candidate, pending: ["codex", "pi"], verdicts: [verdicts[0]] },
    history: [],
  };
  const handoff = {
    role: "implementation", base_commit: "a".repeat(40), test_writer: "test-writer",
    reviewer: "claude", owned_paths: ["src"], requests: [], review_panel: reviewPanel,
  };
  const { url, emit } = await serveUi(t, {
    extraBoardTasks: [implementation], boardHandoffs: { [implementation.id]: handoff },
  });
  const browser = await openDashboard(t, url);
  await browser.evaluate(`${nav("board")}.click()`);
  const card = 'document.querySelector(\'[data-ticket="atlas-4"]\')';
  await browser.until(`!!${card}`);
  await browser.evaluate(`${card}.click()`);
  const panel = "document.querySelector('.board .drawer section[aria-label=\"Review panel\"]')";
  await browser.until(hasText(panel, /1 of 3 verdicts submitted/));
  assert.match(await browser.evaluate(`${panel}.innerText`), /Waiting for codex, pi/);
  assert.match(await browser.evaluate(`${panel}.innerText`), new RegExp(candidate));
  assert.doesNotMatch(await browser.evaluate(`${panel}.textContent`), /Rollout paths checked/);

  implementation.state = "in_progress";
  reviewPanel.current = null;
  reviewPanel.history = [{ id: 43, candidate_commit: candidate, outcome: "reject", verdicts }];
  emit("ext", 21, { kind: "ext", ext: "board", action: "review", seq: 21 });
  await browser.until(hasText(panel, /Handle the retry failure/));
  const published = await browser.evaluate(`${panel}.innerText`);
  for (const { note } of verdicts) assert.ok(published.includes(note));
  assert.match(published, /Changes requested/);

  const revision = "c".repeat(40);
  implementation.state = "review";
  reviewPanel.current = { id: 57, candidate_commit: revision, pending: reviewPanel.reviewers };
  emit("ext", 22, { kind: "ext", ext: "board", action: "update", seq: 22 });
  await browser.until(hasText(panel, /0 of 3 verdicts submitted/));
  assert.match(await browser.evaluate(`${panel}.innerText`), new RegExp(revision));
  assert.match(await browser.evaluate(`${panel}.textContent`), /Handle the retry failure/);

  implementation.state = "done";
  reviewPanel.current = null;
  reviewPanel.history.unshift({
    id: 57, candidate_commit: revision, outcome: "approve",
    verdicts: verdicts.map(({ reviewer }) => ({ reviewer, decision: "approve", note: "Revision verified." })),
  });
  emit("ext", 23, { kind: "ext", ext: "board", action: "review", seq: 23 });
  await browser.until(hasText(panel, /All reviewers passed/));
  assert.match(await browser.evaluate(`${panel}.querySelector('details[open]').innerText`), /Revision verified/);
  assert.match(await browser.evaluate(`${panel}.querySelector('details:not([open])').textContent`), /Handle the retry failure/);
  await browser.resize(390, 844);
  assert.equal(await browser.evaluate("document.documentElement.scrollWidth <= innerWidth"), true);
});

test("archives and restores closed Board tickets while keeping their history and links", browserOnly, async (t) => {
  const complete = {
    ...ticket, id: "atlas-4", project: "atlas", title: "Close rollout", state: "done",
    creator: "user", acceptance: "Deployment verified", body: "Rollout checklist", ready: false,
  };
  const cancelled = { ...complete, id: "atlas-5", title: "Abandoned rollout", state: "cancelled", archived: 1 };
  const { url, emit, setSnapshot } = await serveUi(t, { extraBoardTasks: [complete, cancelled] });
  const browser = await openDashboard(t, url);
  await browser.evaluate(`${nav("board")}.click()`);
  const card = (id) => `document.querySelector('button[data-ticket="${id}"]')`;
  const drawer = "document.querySelector('.board .drawer')";
  const boardView = "document.querySelector('.board')";
  const button = (label, scope = drawer) =>
    `[...(${scope})?.querySelectorAll('button') ?? []].find(b => (b.getAttribute('aria-label') || b.textContent.trim()) === '${label}')`;
  const archiveToggle = button("Archived", "document.querySelector('.board .toolbar')");
  const moreActions = button("More actions");
  await browser.until(`!!${card(ticket.id)} && !!${card(complete.id)}`);
  await browser.evaluate(`${card(ticket.id)}.click()`);
  await browser.until(hasText(drawer, /Atlas criterion/));
  assert.equal(await browser.evaluate(`!!(${button("Archive task")})`), false);
  await browser.evaluate(`(${button("Close")}).click()`);
  await browser.evaluate(`${card(complete.id)}.click()`);
  await browser.until(`!!(${moreActions})`);
  await browser.evaluate(`(${moreActions}).click()`);
  await browser.until(`!!(${button("Archive task")})`);
  await browser.evaluate(`(${button("Archive task")}).click()`);
  await browser.until(`!${card(complete.id)} && !!(${button("Restore task")}) && !!${card(ticket.id)}`);
  assert.equal(await browser.evaluate(`!!${card(cancelled.id)}`), false);
  await browser.evaluate(`(${archiveToggle}).click()`);
  await browser.until(`!!${card(complete.id)} && !!(${button("Load more archived tasks", boardView)}) && !${card(ticket.id)}`);
  assert.equal(await browser.evaluate(`!!${card(cancelled.id)}`), false);
  await browser.evaluate(`(${button("Load more archived tasks", boardView)}).click()`);
  await browser.until(`!!${card(complete.id)} && !!${card(cancelled.id)}`);
  assert.equal(await browser.evaluate(`(${archiveToggle}).getAttribute('aria-pressed')`), "true");

  setSnapshot(snapshot("atlas", { tickets: [complete], revision: 8, watch_seq: 22 }));
  emit("reset", 22);
  await browser.evaluate(`${nav("dashboard")}.click()`);
  const archivedLink = `[...document.querySelectorAll('main:not([hidden]) button')]
    .find(control => control.textContent.includes('Close rollout'))`;
  await browser.until(`!!(${archivedLink})`);
  await browser.evaluate(`(${archivedLink}).click()`);
  await browser.until(hasText(drawer, /Deployment verified.*archive_task/s));
  assert.equal(await browser.evaluate(`!!${card(complete.id)}`), false);
  assert.equal(await browser.evaluate(`!!(${drawer})?.querySelector('[aria-label="Move to"]')`), false);
  await browser.evaluate(`(${moreActions}).click()`);
  await browser.evaluate(`(${button("Restore task")}).click()`);
  await browser.until(`!!${card(complete.id)} && !!(${button("Archive task")})`);
  await browser.until(hasText(drawer, /done.*archive_task.*restore_task/s));
});

const controlledActivityClock = `(() => {
  const realSet = window.setTimeout.bind(window);
  const realClear = window.clearTimeout.bind(window);
  const scheduled = new Map();
  let next = -1;
  let hidden = false;
  window.setTimeout = (fn, delay, ...args) => {
    if (delay < 1000 || !Number.isFinite(delay)) return realSet(fn, delay, ...args);
    const id = next--;
    scheduled.set(id, () => fn(...args));
    return id;
  };
  window.clearTimeout = id => scheduled.delete(id) || realClear(id);
  Object.defineProperty(document, 'visibilityState', { get: () => hidden ? 'hidden' : 'visible' });
  window.activityVisibility = value => {
    hidden = value;
    document.dispatchEvent(new Event('visibilitychange'));
  };
  window.activityTimers = () => scheduled.size;
  window.activityTick = () => {
    const batch = [...scheduled.values()];
    scheduled.clear();
    for (const tick of batch) tick();
    return batch.length;
  };
})()`;

test("polls silent activity only while visible and waits for the outstanding poll", browserOnly, async (t) => {
  const { url, requests, setSnapshot, holdSnapshot } = await serveUi(t);
  const browser = await openDashboard(t, url, controlledActivityClock);
  await browser.until(hasText(team, /succeeded/));
  await browser.evaluate("document.querySelector('.managed-activity summary').click()");
  await browser.until(hasText(activity, /fixture-read/));
  await browser.evaluate("activityVisibility(true)");
  assert.equal(await browser.evaluate("activityTick()"), 0, "a hidden document cancels its timer");

  const before = requests.length;
  setSnapshot(snapshot("atlas", {
    workers: [worker(attempt.worker_id)], tickets: [ticket], reports: [report],
    attempts: [{ ...attempt, activity: [{ kind: "item/completed", tool: "silent-edit" }] }],
  }));
  const release = holdSnapshot();
  try {
    await browser.evaluate("activityVisibility(false)");
    assert.equal(await browser.evaluate("activityTick()"), 1, "visible Dashboard schedules one bounded poll");
    await until(() => requests.length > before, "the held activity request");
    await browser.evaluate("activityVisibility(true); activityVisibility(false)");
    assert.equal(await browser.evaluate("activityTick()"), 0, "no second poll starts while the first is in flight");
    assert.equal(requests.length, before + 1);
  } finally {
    release();
  }
  await browser.until(hasText(activity, /silent-edit/));
  assert.equal(await browser.evaluate(hasText(team, /process\s*:?\s*running\s+presence\s*:?\s*offline\s+job\s*:?\s*succeeded/i)), true);
  await browser.until("activityTimers() === 1");
  await browser.evaluate(`${nav("relay")}.click()`);
  await browser.until("!document.querySelector('.managed') && activityTimers() === 0");
  await browser.evaluate("activityVisibility(true); activityVisibility(false)");
  assert.equal(await browser.evaluate("activityTick()"), 0, "leaving Dashboard removes its visibility listener");
});

test("renders explicit inbox and other-channel receipts and leaves unknown senders unavailable", browserOnly, async (t) => {
  const { url, setSnapshot } = await serveUi(t);
  const { source, ...unsigned } = dispatch("delivered", true);
  setSnapshot(snapshot("atlas", {
    tickets: [ticket],
    dispatches: [
      { ...dispatch("acked", true, true), source: "operator-a", pull_received: true },
      { ...dispatch("delivered", true), message_id: "other-channel", source: "operator-b", pull_received: false },
      { ...unsigned, message_id: "unknown-sender" },
    ],
  }));
  const browser = await openDashboard(t, url);
  for (const [sender, receipt, ack] of [
    ["operator-a", "Received in inbox", "Acknowledged"],
    ["operator-b", "Another delivery channel", "Awaiting acknowledgement"],
    ["Sender unavailable", "Unavailable", "Awaiting acknowledgement"],
  ]) {
    const row = `[...document.querySelectorAll('.dispatch-row')]
      .find(item => item.textContent.includes(${JSON.stringify(sender)}))`;
    await browser.until(`!!(${row})`);
    await tabTo(browser, `document.activeElement === (${row})`);
    await browser.enter();
    await browser.until(`(${row}).getAttribute('aria-pressed') === 'true'`);
    const text = await browser.evaluate(`document.querySelector('[aria-label="Selected handoff"]').innerText`);
    assert.ok(text.includes(`Pull receipt: ${receipt}`));
    assert.ok(text.includes(ack));
  }
});

for (const [label, catalogError, notice, controls] of [
  ["setup", { status: 404, error: { code: "managed_setup_required" } }, /managed\.toml/i, false],
  ["expired session", { status: 401, error: { message: "not signed in" } }, /reload.*reconnect/i, false],
  ["permission denied", { status: 403, error: { code: "bad_token", message: "operator capability required" } }, /operator capability required/i, false],
  ["failed request", { status: 503, error: { code: "daemon_unavailable", message: "relay fixture offline" } }, /relay fixture offline.*retry/is, false],
  ["empty catalog", null, /no managed projects yet/i, true],
]) {
  test(`keeps the relay Dashboard usable with ${label}`, browserOnly, async (t) => {
    const messages = Array.from({ length: 24 }, (_, index) => logRow({
      id: `preview-${index}`, preview: `Ticket: atlas-3 · event ${index + 1}`,
      time: new Date(Date.parse(eventTime) + index * 1000).toISOString(),
    }));
    const ui = await serveUi(t, { catalogError, catalogEmpty: !catalogError, relayState: { log: { messages } } });
    const browser = await openChrome(t, chrome);
    await browser.navigate(ui.url);
    await browser.until(`!!${nav("dashboard")}`);
    await browser.evaluate(`${nav("dashboard")}.click()`);
    await browser.until(hasText(dashboard, notice));
    await browser.until(hasText(dashboard, /roster-agent/));
    await browser.until(hasText(dashboard, /Ticket: atlas-3/));
    await browser.until(hasText(dashboard, /Atlas Search.*Harbor CLI/is));
    assert.equal(await browser.evaluate(hasText(dashboard, /New project/)), controls);
    if (label === "setup") {
      ui.setBoardProjects(["harbor"]);
      ui.emit("ext", 21, { kind: "ext", ext: "board", seq: 21 });
      await browser.until(`!${hasText(dashboard, /Atlas Search/)}`);
      await browser.evaluate(`[...${dashboard}.querySelectorAll('button')].find(button => button.textContent.includes('Harbor CLI')).click()`);
      await browser.until(`${picker}?.value === 'harbor'`);
    } else if (label === "permission denied") {
      const activity = "document.querySelector('.timeline-compact')";
      assert.equal(await browser.evaluate(
        `Boolean(${activity}.compareDocumentPosition(document.querySelector('#dashboard-statistics')) & Node.DOCUMENT_POSITION_FOLLOWING)`,
      ), true);
      assert.equal(await browser.evaluate(`${activity}.querySelectorAll('.messages > li').length`), 5);
      assert.equal(await browser.evaluate(`!${activity}.querySelector('.filters')`), true);
      await browser.evaluate(`${activity}.querySelector('button[aria-label="Older messages"]').focus()`);
      await browser.enter();
      await browser.until(hasText(activity, /6–10 of 24/));
      assert.match(await browser.evaluate(`${activity}.querySelector('.preview').textContent`), /event 19$/);
      await browser.evaluate(`${activity}.querySelector('h2 button').click()`);
      const relay = "document.querySelector('.relay-view .timeline')";
      await browser.until(hasText(relay, /1–20 of 24/));
      await browser.evaluate(`${relay}.querySelector('button[aria-label="Older messages"]').click()`);
      await browser.until(hasText(relay, /21–24 of 24/));
      await browser.evaluate(`(() => {
        const search = ${relay}.querySelector('[type="search"]');
        search.value = 'event 24';
        search.dispatchEvent(new Event('input', { bubbles: true }));
      })()`);
      await browser.until(`${relay}.querySelectorAll('.messages > li').length === 1`);
      assert.match(await browser.evaluate(`${relay}.querySelector('.preview').textContent`), /event 24$/);
    }
  });
}

test("failed initial relay read cannot present an empty roster or timeline", browserOnly, async (t) => {
  const ui = await serveUi(t, {
    catalogError: { status: 404, error: { code: "managed_setup_required" } },
    relayStateError: true,
  });
  const browser = await openChrome(t, chrome);
  await browser.navigate(ui.url);
  await browser.until(`!!${nav("dashboard")}`);
  await browser.evaluate(`${nav("dashboard")}.click()`);
  await browser.until(hasText(dashboard, /relay activity is unavailable/i));
  assert.equal(await browser.evaluate(hasText(dashboard, /No messages|0\/0 online/i)), false);
});

for (const [gap, cursor, head] of [["above head", 20, 2], ["below retained window", 2, 90]]) {
  test(`hello with a cursor ${gap} refreshes core, Dashboard, work, decisions and Board once`, browserOnly, async (t) => {
    const relayState = { stream_id: "original" };
    const ui = await serveUi(t, { relayState });
    const browser = await openDashboard(t, ui.url);
    await browser.evaluate(`${nav("board")}.click()`);
    await until(() => ui.boardOverviewReads() > 0, "initial Board overview");
    await browser.until(`document.querySelector('.stream.live') !== null`);
    await browser.evaluate(`(() => {
      const fetch = window.fetch.bind(window);
      window.streamReads = [];
      window.fetch = (path, init) => {
        window.streamReads.push(String(path));
        return fetch(path, init);
      };
    })()`);

    if (cursor > head) relayState.stream_id = "replacement";
    ui.emit("hello", cursor, { last_seq: cursor, head, stream_id: relayState.stream_id, reset_pending: true });
    ui.emit("reset", head, { last_seq: head, stream_id: relayState.stream_id });
    const paths = ["/api/state", "/api/managed", "/api/work", "/api/managed/decision_list", "/api/ext/board/overview"];
    await browser.until(`${JSON.stringify(paths)}.every(path => window.streamReads.includes(path))`);
    await browser.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))");
    const reads = await browser.evaluate("window.streamReads");
    for (const path of paths) assert.equal(reads.filter((read) => read === path).length, 1, path);
  });
}

test("Retry after repeated snapshot churn reloads core state without refreshing Board", browserOnly, async (t) => {
  let failure;
  const ui = await serveUi(t, { relayStateError: () => failure });
  const browser = await openDashboard(t, ui.url);
  await browser.evaluate(`${nav("board")}.click()`);
  await until(() => ui.boardOverviewReads() > 0, "initial Board overview");
  await browser.until("document.querySelector('.stream.live') !== null");

  failure = { status: 503, error: { code: "state_unstable", message: "Relay state changed" } };
  const initial = ui.relayStateReads();
  ui.emit("message", 21, { kind: "message", seq: 21, source: "fixture", id: "absent", status: "acked" });
  const retry = "document.querySelector('.banner[role=alert] button')";
  await browser.until(`${retry}?.textContent === 'Retry'`);
  assert.equal(ui.relayStateReads(), initial + 2);
  const overviewReads = ui.boardOverviewReads();

  failure = undefined;
  await browser.evaluate(`${retry}.click()`);
  await until(() => ui.relayStateReads() === initial + 3, "explicit core retry");
  await browser.until(`!${retry}`);
  assert.equal(ui.boardOverviewReads(), overviewReads);
});

test("adds and removes agents from a ticket's watcher list", browserOnly, async (t) => {
  const { url } = await serveUi(t, { watcherCandidates: ["roster-agent", "reviewer"] });
  const browser = await openDashboard(t, url);
  await browser.evaluate(`${nav("board")}.click()`);
  const card = `document.querySelector('button[data-ticket="${ticket.id}"]')`;
  await browser.until(`!!${card}`);
  await browser.evaluate(`${card}.click()`);
  const panel = "document.querySelector('section[aria-label=\"Watchers\"]')";
  const select = `${panel}?.querySelector('select')`;
  const add = `${panel}?.querySelector('button[type="submit"]')`;
  const remove = (name) => `${panel}?.querySelector('button[aria-label="Remove ${name} as watcher"]')`;
  for (const name of ["roster-agent", "reviewer"]) {
    await browser.until(`!!${select}`);
    await browser.evaluate(`(() => {
      const picker = ${select};
      picker.value = ${JSON.stringify(name)};
      picker.dispatchEvent(new Event("change", { bubbles: true }));
    })()`);
    await browser.until(`${add}?.disabled === false`);
    await browser.evaluate(`${add}.click()`);
    await browser.until(`!!${remove(name)}`);
  }
  await browser.evaluate(`${remove("roster-agent")}.click()`);
  await browser.until(`!${remove("roster-agent")} && !!${remove("reviewer")}`);
});

test("Board comments preserve the open ticket's priority draft without refreshing overview", browserOnly, async (t) => {
  const second = { ...ticket, id: "atlas-4", title: "Check rollback", priority: 2, project: "atlas", ready: false, creator: "user", acceptance: "", body: "" };
  const ui = await serveUi(t, { extraBoardTasks: [second] });
  const browser = await openDashboard(t, ui.url);
  await tabTo(browser, "document.activeElement.tagName === 'BUTTON' && /Review index migration/.test(document.activeElement.textContent)");
  await browser.enter();
  const drawer = "document.querySelector('aside.drawer')";
  const priority = `${drawer}?.querySelector('input[aria-label="Priority"]')`;
  const togglePriority = `${drawer}?.querySelector('button[aria-label="Priority"]')`;
  async function openPriority() {
    await browser.until(`!!${togglePriority}`);
    await browser.evaluate(`${togglePriority}.click()`);
  }
  const editPriority = (value) => browser.evaluate(`(() => {
    const input = ${priority};
    input.value = ${JSON.stringify(value)};
    input.dispatchEvent(new Event('input', { bubbles: true }));
  })()`);
  const card = (id) => `document.querySelector('button[data-ticket="${id}"]')`;
  await browser.until(hasText(drawer, /Events/));
  await openPriority();
  assert.equal(await browser.evaluate(`${priority}.value`), "4");
  await editPriority("9");
  const priorReads = ui.boardOverviewReads();
  ui.commentOnBoard(ticket.id, "Reviewed the schema.");
  await browser.until(hasText(drawer, /Reviewed the schema/));
  assert.equal(await browser.evaluate(`${priority}.value`), "9");

  const detailReads = "performance.getEntriesByType('resource').filter(entry => entry.name.endsWith('/api/ext/board/task')).length";
  const priorDetails = await browser.evaluate(detailReads);
  ui.commentOnBoard(second.id, "Reviewed the rollback.");
  await browser.until(`${detailReads} > ${priorDetails}`);
  await browser.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))");
  assert.equal(await browser.evaluate(`${priority}.value`), "9");
  assert.equal(await browser.evaluate(hasText(drawer, /Reviewed the rollback/)), false);
  assert.equal(ui.boardOverviewReads(), priorReads);

  await browser.evaluate(`${card(second.id)}.click()`);
  await openPriority();
  await browser.until(`${priority}?.value === '2'`);
  await browser.until(hasText(drawer, /Reviewed the rollback/));
  await browser.evaluate(`${card(ticket.id)}.click()`);
  await openPriority();
  await browser.until(`${priority}?.value === '4'`);
  await editPriority("07");
  await browser.evaluate(`[...${drawer}.querySelectorAll('button')].find(button => button.textContent === 'Set priority').click()`);
  await browser.until(hasText(card(ticket.id), /p7/));
  await browser.until(`${priority}?.value === '7'`);
  await browser.evaluate(`${card(second.id)}.click()`);
  await openPriority();
  await browser.until(`${priority}?.value === '2'`);
  await browser.evaluate(`${card(ticket.id)}.click()`);
  await openPriority();
  await browser.until(`${priority}?.value === '7'`);
});
