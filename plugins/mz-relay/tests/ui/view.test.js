// The UI's pure helpers: event folding, filters and the user's inbox merge.
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { createUsageReader, formatTokenCount, usageForAttempt, WorkerUsage } from "../../src/mz_relay/ui/usage.js";
import {
  accessOf,
  applyEvent,
  boardColumns,
  emptyModel,
  filterMessages,
  mergeInbox,
  modelFromState,
  statusTone,
  viewTabs,
} from "../../src/mz_relay/ui/view.js";

const row = (id, extra = {}) => ({
  id,
  source: "alice",
  to: "bob",
  status: "queued",
  preview: `about ${id}`,
  time: `2026-11-14T10:00:0${id.at(-1)}.000Z`,
  ...extra,
});

const model = (extra = {}) => ({ ...emptyModel(), ...extra });

describe("modelFromState", () => {
  test("takes roster cards from peers and online flags from status", () => {
    const state = {
      status: { pid: 7, version: "0.1.1", agents: [{ name: "bob", online: true }] },
      peers: { agents: [{ name: "bob", label: "personal", role: "builder", online: false }] },
      log: { messages: [row("m1")] },
      held: { messages: [] },
      head: 12,
    };

    const built = modelFromState(state);

    assert.deepEqual(built.agents, [{ name: "bob", label: "personal", role: "builder", online: true }]);
    assert.equal(built.head, 12);
    assert.deepEqual(built.relay, { pid: 7, version: "0.1.1" });
  });
});

test("core relay snapshots never install telemetry", () => {
  const state = {
    status: { agents: [] },
    peers: { agents: [{ name: "mzr-worker" }] },
    usage: { "mzr-worker": { input_tokens: "0" } },
    log: { messages: [] },
    held: { messages: [] },
  };
  assert.equal(modelFromState(state).usage, undefined);
});

test("optional usage retains successful exact worker batches when a later batch fails", async () => {
  const names = Array.from({ length: 65 }, (_, index) => `mzr-worker-${index}`);
  const updates = [];
  const reader = createUsageReader(async (path) => {
    const batch = new URL(path, "http://fixture").searchParams.getAll("worker_id");
    if (batch.includes(names.at(-1))) throw new Error("fixture timeout");
    return { usage: { [batch[0]]: { input_tokens: "0" }, "mzr-foreign": {} } };
  }, (usage) => updates.push(usage));
  await reader.refresh(names);
  assert.deepEqual(updates, [new Map([[names[0], { input_tokens: "0" }]])]);
});

test("late or invalidated optional responses cannot overwrite newer telemetry", async () => {
  const pending = [];
  const updates = [];
  const reader = createUsageReader(
    () => new Promise((resolve) => pending.push(resolve)),
    (usage) => updates.push(usage),
  );
  const old = reader.refresh(["mzr-worker"]);
  const fresh = reader.refresh(["mzr-worker"]);
  pending[1]({ usage: { "mzr-worker": { input_tokens: "9" } } });
  await fresh;
  pending[0]({ usage: { "mzr-worker": { input_tokens: "1" } } });
  await old;
  const abandoned = reader.refresh(["mzr-worker"]);
  reader.invalidate();
  pending[2]({ usage: { "mzr-worker": { input_tokens: "10" } } });
  await abandoned;
  assert.deepEqual(updates, [new Map([["mzr-worker", { input_tokens: "9" }]])]);
});

test("changed attempts and native sessions suppress last-seen context but retain lifetime totals", () => {
  const usage = { attempt_id: "first", native_session_id: "native", model: "old",
    context_tokens: "1", context_capacity: "2", context_current: true, input_tokens: "3" };
  assert.equal(usageForAttempt(usage, usage), usage);
  for (const change of [{ attempt_id: "second" }, { native_session_id: "other" }]) {
    const visible = usageForAttempt(usage, { ...usage, ...change });
    assert.equal(visible.model, null);
    assert.equal(visible.context_tokens, null);
    assert.equal(visible.context_current, false);
    assert.equal(visible.input_tokens, "3");
  }
});

test("formats exact decimal token counts and keeps zero distinct from unavailable", () => {
  assert.equal(formatTokenCount("9223372036854775807"), "9,223,372,036,854,775,807");
  assert.equal(formatTokenCount("0"), "0");
  for (const invalid of [null, undefined, 0, "1.5", "-1", ""]) {
    assert.equal(formatTokenCount(invalid), null);
  }
});

test("worker usage requires a sample and marks only observed context and model as last seen", () => {
  assert.equal(WorkerUsage({ online: true }), null);
  const usage = {
    model: "model", context_tokens: "0", context_capacity: null,
    input_tokens: null, output_tokens: "0", context_current: false,
  };
  const facts = WorkerUsage({ usage, online: true }).props.children.map(
    (row) => row.props.children.map((cell) => cell.props.children),
  );
  assert.deepEqual(facts, [
    ["Last seen model", "model"],
    ["Last seen context", "0"],
    ["Context capacity", "Unavailable"],
    ["Lifetime input tokens", "Unavailable"],
    ["Lifetime output tokens", "0"],
  ]);
});


describe("applyEvent", () => {
  test("a presence event flips one agent and moves the head", () => {
    const before = model({ agents: [{ name: "bob", online: false }, { name: "carol", online: false }], head: 3 });

    const { model: after, refresh } = applyEvent(before, { seq: 4, kind: "presence", agent: "bob", online: true });

    assert.deepEqual(after.agents.map((a) => a.online), [true, false]);
    assert.equal(after.head, 4);
    assert.equal(refresh, false);
  });

  test("a status change on a known row updates it without a reload", () => {
    const before = model({ log: [row("m1")] });

    const { model: after, refresh } = applyEvent(before, {
      seq: 5,
      kind: "message",
      source: "alice",
      id: "m1",
      to: "bob",
      status: "delivered",
    });

    assert.equal(after.log[0].status, "delivered");
    assert.equal(refresh, false);
  });

  test("an unknown message or anything touching the held queue asks for a reload", () => {
    const before = model({ log: [row("m1", { status: "held" })], held: [row("m1", { status: "held" })] });

    const unknown = applyEvent(before, { seq: 6, kind: "message", source: "dave", id: "m9", to: "bob", status: "queued" });
    const released = applyEvent(before, { seq: 7, kind: "message", source: "alice", id: "m1", to: "bob", status: "queued" });

    assert.equal(unknown.refresh, true);
    assert.equal(released.refresh, true);
  });

  test("a new message to the user asks for the inbox", () => {
    const { inbox } = applyEvent(model(), { seq: 1, kind: "message", source: "bob", id: "m1", to: "user", status: "queued" });

    assert.equal(inbox, true);
  });
});

describe("filterMessages", () => {
  const messages = [row("m1"), row("m2", { source: "carol", to: "alice", status: "held" }), row("m3", { preview: "Release notes" })];

  test("an agent filter matches either end of the route", () => {
    assert.deepEqual(filterMessages(messages, { agent: "alice" }).map((m) => m.id), ["m1", "m2", "m3"]);
    assert.deepEqual(filterMessages(messages, { agent: "carol" }).map((m) => m.id), ["m2"]);
  });

  test("status and text filters combine, text ignoring case", () => {
    assert.deepEqual(filterMessages(messages, { status: "held" }).map((m) => m.id), ["m2"]);
    assert.deepEqual(filterMessages(messages, { text: "release" }).map((m) => m.id), ["m3"]);
    assert.deepEqual(filterMessages(messages, { status: "held", text: "release" }), []);
  });
});

describe("mergeInbox", () => {
  test("keeps each message once, drops acked ones and sorts by time", () => {
    const shown = [row("m1"), row("m2")];

    const merged = mergeInbox(shown, { messages: [row("m3")], awaiting_ack: [row("m2"), row("m3")] });

    assert.deepEqual(merged.map((m) => m.id), ["m2", "m3"]);
  });
});

describe("statusTone", () => {
  test("names a tone for every terminal state and falls back to wait", () => {
    assert.equal(statusTone("denied"), "bad");
    assert.equal(statusTone("acked"), "done");
    assert.equal(statusTone("something-new"), "wait");
  });
});

describe("board helpers", () => {
  const tasks = [
    { id: "web-1", project: "web", state: "open" },
    { id: "web-2", project: "web", state: "review" },
    { id: "api-1", project: "api", state: "open" },
    { id: "web-3", project: "web", state: "cancelled" },
  ];

  test("boardColumns groups one project's tasks and hides cancelled ones by default", () => {
    const columns = boardColumns(tasks, "web");

    assert.deepEqual(Object.keys(columns), ["open", "in_progress", "review", "done"]);
    assert.deepEqual(columns.open.map((t) => t.id), ["web-1"]);
    assert.deepEqual(columns.review.map((t) => t.id), ["web-2"]);
    assert.deepEqual(boardColumns(tasks, "web", { cancelled: true }).cancelled.map((t) => t.id), ["web-3"]);
  });

  test("accessOf prefers a grant over the default", () => {
    const project = { default_access: "none", grants: { bob: "write" } };

    assert.equal(accessOf(project, "bob"), "write");
    assert.equal(accessOf(project, "carol"), "none");
  });

  test("an ext event names the extension and asks for no relay reload", () => {
    const { refresh, ext } = applyEvent(model(), { seq: 3, kind: "ext", ext: "board", agent: "bob" });

    assert.equal(refresh, false);
    assert.equal(ext, "board");
  });
});

describe("viewTabs", () => {
  test("adds a tab per enabled extension that has a panel, in a fixed order", () => {
    assert.deepEqual(viewTabs([]), ["relay"]);
    assert.deepEqual(viewTabs(["notes", "other", "board"]), ["relay", "board", "notes"]);
  });
});
