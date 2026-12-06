import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { test } from "node:test";
import { setImmediate } from "node:timers/promises";

// Defer the new module import until execution so discovery works on the test-only tree.
const controlsModule = () => import("../../src/mz_relay/ui/managed_controls.js");
const action = (name) => `/api/managed/${name}`;
const snapshot = (project_id, revision, attempts = []) => ({
  project_id, revision, attempts, zone: "personal",
});
const refused = (code, message, status) => Object.assign(new Error(message), { code, status });

const repositories = [{ alias: "work", path: "/fixture/private/repo" }];
const profiles = [
  { id: "review-local", harness: "codex", model: "fixture", label: "personal", zone: "personal", scope: "read_only" },
  { id: "build-local", harness: "opencode", model: "fixture", label: "personal", zone: "personal", scope: "workspace" },
  { id: "other-review", harness: "codex", model: "fixture", label: "corporate", zone: "work", scope: "read_only" },
];
const reviewer = {
  slot_key: "reviewer",
  harness: "codex",
  profile_id: "review-local",
  role: "Review the fix",
  grants: { actions: ["review"], send_peers: ["alice"] },
  workspace: { mode: "worktree", base_ref: "refs/heads/main" },
  guides: ["review.md"],
  skills: [{ skill_id: "review", mode: "request", required: false }],
  initial_prompt: "Review the ticket when it arrives.",
};
const oldAttempt = {
  worker_id: "mz-worker-reviewer", attempt_id: "old-attempt", revision: 4, process_state: "lost",
};

async function rig() {
  const { createManagedControls } = await controlsModule();
  const calls = [];
  const projectRefreshes = [];
  const selected = [];
  let nextId = 0;
  const controls = createManagedControls({
    newId: () => `operation-${++nextId}`,
    api(path, body) {
      const pending = Promise.withResolvers();
      calls.push({ path, body: structuredClone(body), ...pending });
      return pending.promise;
    },
  });

  function show(projectId, revision, attempts = []) {
    controls.setContext({
      projectId, snapshot: revision == null ? null : snapshot(projectId, revision, attempts),
      refresh: async () => { projectRefreshes.push(projectId); },
      refreshProjects: async () => {},
      selectProject: (id) => { selected.push(id); },
    });
  }
  async function request(name, body) {
    await setImmediate();
    const pending = calls.shift();
    assert.ok(pending, `expected a request for ${name}`);
    assert.equal(pending.path, action(name));
    assert.deepEqual(pending.body, body);
    return pending;
  }
  async function loadCatalog() {
    const loading = controls.loadCatalog();
    await setImmediate();
    assert.equal(calls.length, 2);
    for (const pending of calls.splice(0)) {
      assert.deepEqual(pending.body, {});
      if (pending.path === action("repositories")) pending.resolve({ repositories });
      else if (pending.path === action("profiles")) pending.resolve({ profiles });
      else assert.fail(`unexpected catalog route: ${pending.path}`);
    }
    await loading;
  }
  async function noRequest(operation) {
    await setImmediate();
    assert.equal(calls.length, 0, "this action must not issue a request");
    await operation;
  }

  show("atlas", 7);
  return { controls, calls, request, show, loadCatalog, noRequest, projectRefreshes, selected };
}

test("sends only authorized aliases and the complete saved worker setup", async () => {
  const { controls, request, show, loadCatalog, noRequest } = await rig();
  await loadCatalog();
  await noRequest(controls.create({ slug: "new-team", title: "New team", repo_alias: repositories[0].path }));
  await noRequest(controls.saveTeam([{ ...reviewer, profile_id: "unlisted" }]));
  await noRequest(controls.saveTeam([{ ...reviewer, profile_id: "build-local" }]));
  await noRequest(controls.saveTeam([{ ...reviewer, profile_id: "other-review" }]));

  const title = { slug: "new-team", title: "New team", repo_alias: "work", zone: "personal" };
  await noRequest(controls.create({ ...title, zone: "" }));
  const creating = controls.create(title);
  (await request("create", { ...title, operation_id: "operation-1" })).resolve({
    project_id: title.slug, revision: 0,
  });
  await creating;
  show("atlas", 7);
  const saving = controls.saveTeam([reviewer]);
  (await request("team_save", {
    project: "atlas", expected_revision: 7, operation_id: "operation-2", workers: [reviewer],
  })).resolve({ project_id: "atlas", revision: 8 });
  await saving;
});

test("saves explicit pool bounds and retries the same exact scale operation", async () => {
  const { controls, request, projectRefreshes } = await rig();
  const spec = {
    pool: "review", template_slot: "reviewer", minimum: 1, maximum: 4,
    enabled: true, expected_revision: 0,
  };
  const saving = controls.configurePool(spec);
  (await request("pool_configure", { ...spec, project: "atlas", operation_id: "operation-1" }))
    .resolve({ project_id: "atlas", pool: "review", revision: 7, settings_revision: 1, slots: [] });
  assert.equal((await saving).pool, "review");

  const args = { project: "atlas", pool: "review", count: 2, operation_id: "operation-2" };
  const scaling = controls.scalePool("review", 2);
  (await request("pool_scale", args)).reject(new TypeError("connection interrupted"));
  await scaling;
  assert.equal(controls.getState().canRetry, true);
  const retrying = controls.retry();
  const jobs = ["job-pool-1", "job-pool-2"];
  (await request("pool_scale", args)).resolve({ project_id: "atlas", pool: "review", revision: 7, jobs });
  assert.deepEqual((await retrying).jobs, jobs);
  assert.deepEqual(projectRefreshes, ["atlas", "atlas"]);
});

test("uses watched pool settings without rebasing a stale draft", async () => {
  const { poolSettingsView } = await controlsModule();
  const original = { name: "review", minimum: 1, maximum: 4, enabled: true, settings_revision: 1 };
  const draft = { ...original, maximum: 5 };
  const disabled = { ...original, enabled: false, settings_revision: 2 };
  assert.deepEqual(poolSettingsView(draft, disabled, original), {
    latest: disabled, settings: draft, stale: true,
  });
  assert.deepEqual(poolSettingsView(null, original, disabled), {
    latest: disabled, settings: disabled, stale: false,
  });
});

test("replays saved-revision writes after daemon unavailability and rejected fetches", async () => {
  const { controls, request, show, loadCatalog } = await rig();
  await loadCatalog();
  const team = { project: "atlas", expected_revision: 7, operation_id: "operation-1", workers: [reviewer] };
  const saving = controls.saveTeam([reviewer]);
  (await request("team_save", team)).reject(refused("daemon_unavailable", "relay is unavailable", 503));
  await saving;
  assert.ok(controls.getState().error);
  const rejectedSave = controls.saveTeam([reviewer]);
  (await request("team_save", team)).reject(new TypeError("Failed to fetch"));
  await rejectedSave;
  assert.ok(controls.getState().error);
  const retrySave = controls.retry();
  (await request("team_save", team)).resolve({ project_id: "atlas", revision: 8 });
  await retrySave;
  show("atlas", 7); // The dashboard may still be showing its last completed read.
  const body = { project: "atlas", expected_revision: 8, operation_id: "operation-2" };
  const starting = controls.start();
  const initial = await request("start", body);
  assert.equal(controls.getState().pending, true);
  initial.reject(new TypeError("Failed to fetch"));
  await starting;
  assert.ok(controls.getState().error);
  const unavailableStart = controls.start();
  (await request("start", body)).reject(refused("daemon_unavailable", "relay is unavailable", 503));
  await unavailableStart;
  assert.ok(controls.getState().error);
  const retry = controls.retry();
  (await request("start", body)).resolve({ project_id: "atlas", revision: 8, jobs: ["job-atlas"] });
  await retry;
  assert.equal(controls.getState().pending, false);
  assert.equal(controls.getState().error, null);
});

test("retains an uncertain operation when switching panels and projects", async () => {
  for (const returnBeforeFailure of [false, true]) {
    const { controls, request, show } = await rig();
    const start = { project: "atlas", expected_revision: 7, operation_id: "operation-1" };
    const starting = controls.start();
    const lost = await request("start", start);
    show("harbor", 8);
    if (returnBeforeFailure) show("atlas", 7);
    lost.reject(new TypeError("Failed to fetch"));
    await starting;
    if (!returnBeforeFailure) {
      assert.equal(controls.getState().canRetry, false);
      show("atlas", 7);
    }
    assert.equal(controls.getState().canRetry, true);
    controls.clear();
    const replay = controls.start();
    (await request("start", start)).resolve({ project_id: "atlas", revision: 7, jobs: ["job-atlas"] });
    await replay;
    assert.equal(controls.getState().canRetry, false);
  }
});

test("keeps an unreadable Start receipt recoverable after a checkpoint", async () => {
  const { controls, request } = await rig();
  const bodies = { project: "atlas", expected_revision: 7, operation_id: "operation-1" };
  const start = controls.start();
  // The signed-in client returns an empty object when a successful response body cannot be read.
  (await request("start", bodies)).resolve({});
  await start;
  assert.equal(controls.getState().result, null);
  assert.equal(controls.getState().canRetry, true);

  const checkpoint = controls.saveCheckpoint();
  (await request("save", { project: "atlas", operation_id: "operation-2" }))
    .resolve({ project_id: "atlas", revision: 7, checkpoint_id: "checkpoint-a" });
  await checkpoint;

  const replay = controls.start();
  (await request("start", bodies)).resolve({ project_id: "atlas", revision: 7, jobs: ["job-atlas"] });
  await replay;
  assert.equal(controls.getState().canRetry, false);
});

test("retries writes whose receipts lack action-specific confirmation", async (t) => {
  const cases = [
    ["team_save", (controls) => controls.saveTeam([reviewer]), {
      project: "atlas", expected_revision: 7, workers: [reviewer],
    }, { revision: 8 }],
    ["start", (controls) => controls.start(), {
      project: "atlas", expected_revision: 7,
    }, { jobs: ["job-atlas"] }],
    ["save", (controls) => controls.saveCheckpoint(), { project: "atlas" }, {
      checkpoint_id: "checkpoint-a",
    }],
  ];
  for (const [name, submit, fields, confirmation] of cases) {
    await t.test(name, async () => {
      const { controls, request, loadCatalog } = await rig();
      await loadCatalog();
      const body = { ...fields, operation_id: "operation-1" };
      const incomplete = { project_id: "atlas", revision: 7 };
      const first = submit(controls);
      (await request(name, body)).resolve(incomplete);
      await first;
      assert.equal(controls.getState().result, null);
      assert.equal(controls.getState().canRetry, true);
      const retry = submit(controls);
      (await request(name, body)).resolve({ ...incomplete, ...confirmation });
      await retry;
      assert.equal(controls.getState().canRetry, false);
    });
  }
});

test("saves only the changed and removed slots when the full team would exceed the body limit", async () => {
  const { controls, request, loadCatalog } = await rig();
  await loadCatalog();
  const original = ["reviewer", "helper", "auditor", "reserve"].map((slot_key) => ({
    ...reviewer, slot_key, initial_prompt: "é".repeat(170_000),
  }));
  const edited = { ...original[0], role: "Review the current plan" };
  const workers = [edited, ...original.slice(1, 3)];
  const body = {
    project: "atlas", expected_revision: 7, workers: [edited], removed_slots: ["reserve"],
    operation_id: "operation-1",
  };
  const save = controls.saveTeam(workers, 7, { id: Symbol(), saved: original });
  (await request("team_save", body)).reject(new TypeError("Failed to fetch"));
  await save;
  const retry = controls.retry();
  (await request("team_save", body)).resolve({ project_id: "atlas", revision: 8 });
  await retry;
});

test("refuses to start a newer team on behalf of a stale editor", async () => {
  const { controls, noRequest, request, show } = await rig();
  show("atlas", 8);
  await noRequest(controls.start(7));
  const start = controls.start(8);
  (await request("start", { project: "atlas", expected_revision: 8, operation_id: "operation-1" }))
    .resolve({ project_id: "atlas", revision: 8, jobs: ["job-atlas"] });
  await start;
});

test("shows revision conflicts and requires a current revision before resubmitting the team", async () => {
  const { controls, request, calls, show, loadCatalog, projectRefreshes } = await rig();
  await loadCatalog();
  const saving = controls.saveTeam([reviewer]);
  (await request("team_save", {
    project: "atlas", expected_revision: 7, operation_id: "operation-1", workers: [reviewer],
  })).reject(refused("conflict", "Project revision changed", 409));
  await saving;
  assert.match(controls.getState().error.message, /revision changed/i);
  assert.deepEqual(projectRefreshes, ["atlas"]);
  await controls.retry();
  assert.equal(calls.length, 0, "a conflict is not an uncertain write and may not replay");

  show("atlas", 9);
  const savingAgain = controls.saveTeam([reviewer]);
  (await request("team_save", {
    project: "atlas", expected_revision: 9, operation_id: "operation-2", workers: [reviewer],
  })).resolve({ project_id: "atlas", revision: 10 });
  await savingAgain;
});

test("ignores late success and failure across project switches, including revisiting the same project", async () => {
  const { controls, request, show, projectRefreshes } = await rig();
  const a = controls.start();
  const oldSuccess = await request("start", { project: "atlas", expected_revision: 7, operation_id: "operation-1" });
  show("harbor", 12);
  const b = controls.start();
  const oldFailure = await request("start", { project: "harbor", expected_revision: 12, operation_id: "operation-2" });
  show("atlas", 8);
  const current = controls.start();
  const currentRequest = await request("start", { project: "atlas", expected_revision: 8, operation_id: "operation-3" });
  oldSuccess.resolve({ project_id: "atlas", revision: 7, jobs: ["stale-job"] });
  oldFailure.reject(refused("conflict", "Harbor changed", 409));
  await Promise.all([a, b]);
  assert.equal(controls.getState().pending, true);
  assert.equal(controls.getState().error, null);
  assert.equal(controls.getState().result, null);
  assert.deepEqual(projectRefreshes, []);
  currentRequest.resolve({ project_id: "atlas", revision: 8, jobs: ["fresh-job"] });
  await current;
  assert.deepEqual(controls.getState().result.jobs, ["fresh-job"]);
});

test("requires explicit restart confirmation and expires it when attempt, project or revision changes", async () => {
  const { controls, request, calls, show, noRequest } = await rig();
  show("atlas", 7, [{ ...oldAttempt, process_state: "running" }]);
  controls.prepareRestart(oldAttempt.worker_id);
  await noRequest(controls.confirmRestart());
  show("atlas", 7, [oldAttempt]);
  await noRequest(controls.confirmRestart());
  const replacement = { ...oldAttempt, attempt_id: "replacement" };
  for (const [project, revision, attempts] of [
    ["atlas", 8, [oldAttempt]],
    ["harbor", 7, [oldAttempt]],
    ["atlas", 7, [replacement]],
  ]) {
    show("atlas", 7, [oldAttempt]);
    controls.prepareRestart(oldAttempt.worker_id);
    assert.equal(calls.length, 0, "opening confirmation cannot queue a restart");
    show(project, revision, attempts);
    await noRequest(controls.confirmRestart());
  }
  const firstDead = { ...oldAttempt, worker_id: "mz-worker-other", attempt_id: "other-attempt" };
  show("atlas", 8, [firstDead, replacement]);
  controls.prepareRestart(replacement.worker_id);
  const confirming = controls.confirmRestart();
  (await request("restart", {
    project: "atlas", worker_id: replacement.worker_id, attempt_id: replacement.attempt_id,
    expected_revision: 8, approval_id: "operation-1",
  })).resolve({ project_id: "atlas", revision: 8, job_id: "job-replacement" });
  await confirming;
});

test("does not let a late restore result replace a newer project selection", async () => {
  const { controls, request, selected, show } = await rig();
  const archive = Buffer.from("{}").toString("base64");
  const restoring = controls.restoreArchive(archive);
  const pending = await request("restore", { archive, operation_id: "operation-1" });
  show("harbor", 12);
  pending.resolve({ project_id: "restored", revision: 1, restored_refs: [], unresolved_refs: [] });
  await restoring;
  assert.deepEqual(selected, []);
  assert.equal(controls.getState().result, null);
  assert.equal(controls.getState().error, null);
});

test("keeps checkpoint, portable download and restore receipts separate and replays uncertain archive writes", async () => {
  const { controls, request, calls, selected } = await rig();
  const saving = controls.saveCheckpoint();
  const saveBody = { project: "atlas", operation_id: "operation-1" };
  (await request("save", saveBody)).reject(refused("archive_outcome_unknown", "Checkpoint outcome unknown", 504));
  await saving;
  const retrySave = controls.retry();
  (await request("save", saveBody)).resolve({ project_id: "atlas", revision: 7, checkpoint_id: "checkpoint-a" });
  await retrySave;
  assert.equal(controls.getState().result.checkpoint_id, "checkpoint-a");
  assert.deepEqual(calls, [], "a checkpoint has no portable download");

  const exported = controls.exportArchive();
  const exportBody = { project: "atlas", operation_id: "operation-2" };
  (await request("export", exportBody)).reject(refused("archive_outcome_unknown", "Export outcome unknown", 504));
  await exported;
  const invalidId = controls.retry();
  const receipt = { project_id: "atlas", revision: 7, export_id: "export-a" };
  (await request("export", exportBody)).resolve({ ...receipt, export_id: "bad/id" });
  await setImmediate();
  assert.deepEqual(calls, [], "an invalid receipt must never start a download");
  await invalidId;
  assert.equal(controls.getState().canRetry, true);
  const retryExport = controls.retry();
  (await request("export", exportBody)).resolve(receipt);
  (await request("download", { export_id: "export-a" }))
    .resolve({ export_id: "export-a", archive: Buffer.from("{").toString("base64") });
  await retryExport;
  assert.equal(controls.getState().canRetry, true);
  const nextCheckpoint = controls.saveCheckpoint();
  (await request("save", { project: "atlas", operation_id: "operation-3" }))
    .resolve({ project_id: "atlas", revision: 7, checkpoint_id: "checkpoint-b" });
  await nextCheckpoint;
  const manifest = {
    version: 2,
    project: {
      slug: "atlas", revision: 7, title: "\uFEFF", repo_alias: "work",
      created_at: 1, archived: 0, zone: "personal",
    },
    workers: [], tickets: [], dependencies: [], reports: [], notes: [], sessions: [],
    git: { head: "a".repeat(40), head_ref: null, dirty: true, untracked: true, truncated: false, refs: [] },
  };
  const invalidArchives = [
    [{ ...manifest, notes: [{}] }, manifest],
    [manifest, null],
    [{ ...manifest, version: 1 }],
    [{ ...manifest, project: { ...manifest.project, zone: "" } }],
    [{ ...manifest, project: { ...manifest.project, slug: "harbor" } }],
    [{ ...manifest, project: { ...manifest.project, revision: 6 } }],
  ];
  for (const [invalid, verified = invalid] of invalidArchives) {
    const download = controls.exportArchive();
    (await request("download", { export_id: "export-a" }))
      .resolve({
        export_id: "export-a",
        archive: Buffer.from(JSON.stringify(invalid)).toString("base64"),
        archive_sha256: verified && createHash("sha256").update(JSON.stringify(verified)).digest("hex"),
      });
    await download;
    assert.equal(controls.getState().result, null);
    assert.equal(controls.getState().canRetry, true);
  }
  const downloadExport = controls.retry();
  const archive = Buffer.from(JSON.stringify(manifest)).toString("base64");
  (await request("download", { export_id: "export-a" })).resolve({
    export_id: "export-a", archive,
    archive_sha256: createHash("sha256").update(JSON.stringify(manifest)).digest("hex"),
  });
  await downloadExport;
  assert.equal(controls.getState().result.git.dirty, true);
  assert.equal(controls.getState().result.git.untracked, true);

  const restoring = controls.restoreArchive(archive);
  const restoreBody = { archive, operation_id: "operation-4" };
  (await request("restore", restoreBody)).reject(refused("restore_outcome_unknown", "Restore outcome unknown", 504));
  await restoring;
  assert.deepEqual(selected, []);
  const retryRestore = controls.retry();
  const unresolved_refs = [{ name: "refs/heads/feature", reason: "object_missing" }];
  (await request("restore", restoreBody)).resolve({
    project_id: "restored", revision: 7, restored_refs: [], unresolved_refs,
  });
  await retryRestore;
  assert.deepEqual(controls.getState().result.unresolved_refs, unresolved_refs);
  assert.deepEqual(selected, ["restored"]);
});
