// The UI's pure helpers: event folding, filters and the user's inbox merge.
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { createUsageReader, formatTokenCount, usageForAttempt, usageForScope, WorkerUsage } from "../../src/mz_relay/ui/usage.js";
import {
  accessOf,
  applyEvent,
  boardColumns,
  createRelayStateReader,
  emptyModel,
  filterMessages,
  invalidateAgentUsage,
  isStateChurn,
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

function stateReadFixture() {
  const requests = [];
  const errors = [];
  let current = emptyModel();
  const reader = createRelayStateReader((signal) => {
    const request = Promise.withResolvers();
    requests.push({ ...request, signal });
    return request.promise;
  }, () => current, (fresh) => { current = fresh; }, (error) => errors.push(error));
  return {
    reader, requests, errors, current: () => current,
    observe: (event) => {
      const result = reader.observe(event);
      current = result.model;
      return result;
    },
    reset: (head) => { current = reader.reset(head); },
    hello: (head, streamId, cursor = head, resetPending = false) => {
      const result = reader.hello(head, streamId, cursor, resetPending);
      current = result?.model ?? current;
      return result;
    },
  };
}

const stateRows = (head, messages, held = [], name = "mzr-worker") => ({
  head, status: { agents: [{ name, online: true }] }, peers: { agents: [{ name }] },
  log: { messages }, held: { messages: held },
});

test("a newer in-flight event updates a coherent log and held snapshot", async () => {
  const { reader, requests, current, observe } = stateReadFixture();
  const held = row("m1", { status: "held" });
  const initial = reader.reload();
  requests[0].resolve(stateRows(6, [held], [held]));
  await initial;
  const pending = reader.reload();
  assert.equal(observe({ kind: "message", seq: 7, ...held, status: "acked" }).refresh, true);
  assert.equal(observe({ kind: "ext", seq: 8, ext: "board", action: "comment" }).ext, "board");
  requests[1].resolve(stateRows(6, [held], [held]));
  await pending;
  assert.equal(current().log[0].status, "acked");
  assert.deepEqual(current().held, []);
  assert.equal(current().head, 8);
});

test("an older buffered or late event cannot regress a coherent acknowledged row", async () => {
  const { reader, requests, current, observe } = stateReadFixture();
  const acked = row("m1", { status: "acked" });
  const pending = reader.reload();
  observe({ ...acked, kind: "message", seq: 11, status: "held" });
  requests[0].resolve(stateRows(12, [acked]));
  await pending;
  observe({ ...acked, kind: "message", seq: 12, status: "held" });
  assert.equal(current().log[0].status, "acked");
  assert.deepEqual(current().held, []);
});

test("reverse state completions cannot overwrite a newer snapshot", async () => {
  const { reader, requests, current, errors } = stateReadFixture();
  const old = reader.reload();
  const olderFailure = reader.reload();
  const fresh = reader.reload();
  assert.equal(requests[0].signal.aborted, true);
  assert.equal(requests[1].signal.aborted, true);
  requests[2].resolve(stateRows(7, [row("m2")]));
  await fresh;
  requests[1].reject(new Error("old failure"));
  requests[0].resolve(stateRows(7, [row("m1")]));
  await Promise.all([old, olderFailure]);
  assert.equal(current().log[0].id, "m2");
  assert.deepEqual(errors, []);
});

test("overflow abandons an in-flight snapshot and schedules a fresh read", async () => {
  const { reader, requests, current, observe } = stateReadFixture();
  const first = reader.reload();
  const messages = Array.from({ length: 1024 }, (_, index) => row(`m${index}`));
  for (const [index, message] of messages.entries()) {
    const result = observe({ ...message, kind: "message", seq: index + 1 });
    if (requests[0].signal?.aborted) {
      assert.equal(result.refresh, true);
      break;
    }
  }
  assert.equal(requests[0].signal?.aborted, true);
  requests[0].resolve(stateRows(1024, [row("old")]));
  await first;
  assert.deepEqual(current().log, []);
});

test("a fresh SSE hello can restart core state at a recreated database head", async () => {
  const { reader, requests, current, hello } = stateReadFixture();
  const first = reader.reload();
  requests[0].resolve({ ...stateRows(90, [row("m1")]), stream_id: "old" });
  await first;
  const old = reader.reload();
  hello(2, "replacement");
  assert.equal(requests[1].signal.aborted, true);
  assert.equal(current().head, 2);
  assert.deepEqual(current().log, []);
  const fresh = reader.reload();
  requests[2].resolve({ ...stateRows(2, [row("m2")], [], "mzr-new"), stream_id: "replacement" });
  requests[1].resolve(stateRows(91, [row("m1")]));
  await Promise.all([old, fresh]);
  assert.equal(current().head, 2);
  assert.equal(current().agents[0].name, "mzr-new");
});

test("an older hello from the snapshot's own daemon leaves the newer model intact", async () => {
  const { reader, requests, current, hello } = stateReadFixture();
  const first = reader.reload();
  requests[0].resolve({ ...stateRows(90, [row("m1")]), stream_id: "same" });
  await first;
  const newer = current();
  assert.equal(hello(80, "same").waitForReset, false);
  assert.equal(current(), newer);
  assert.equal(hello(2, "replacement", 90).waitForReset, true);
  assert.equal(current(), newer);
  assert.equal(hello(100, "same", 2, true).waitForReset, true);
  assert.equal(current(), newer);
});

test("snapshot churn retries once even without a core stream event", async () => {
  const { reader, requests, current, errors, observe } = stateReadFixture();
  const first = reader.reload();
  const churn = Object.assign(new Error("busy"), { code: "state_unstable", status: 503 });
  requests[0].reject(churn);
  observe({ kind: "ext", ext: "board", seq: 1 });
  observe({ kind: "ext", ext: "work", seq: 2 });
  await new Promise((resolve) => setTimeout(resolve, 300));
  assert.equal(requests.length, 2);
  requests[1].resolve(stateRows(2, [row("m1")]));
  await first;
  assert.deepEqual(errors, []);
  assert.equal(current().log[0].id, "m1");

  const exhausted = reader.reload();
  requests[2].reject(churn);
  await new Promise((resolve) => setTimeout(resolve, 300));
  requests[3].reject(churn);
  await exhausted;
  assert.deepEqual(errors, [churn]);
  assert.equal(requests.length, 4);
});

test("authorization and hard state errors are reported without retrying", async () => {
  const { reader, requests, errors } = stateReadFixture();
  for (const [index, status] of [401, 403, 503].entries()) {
    const pending = reader.reload();
    const code = status === 503 ? "daemon_unavailable" : "state_unstable";
    const hard = Object.assign(new Error("request failed"), { status, code });
    assert.equal(isStateChurn(hard), false);
    requests[index].reject(hard);
    await pending;
    assert.equal(errors[index], hard);
  }
  assert.equal(requests.length, 3);
});

test("a newer state read cancels the pending churn retry", async () => {
  const { reader, requests, current, errors } = stateReadFixture();
  const old = reader.reload();
  requests[0].reject(Object.assign(new Error("busy"), { code: "state_unstable", status: 503 }));
  await Promise.resolve();
  await Promise.resolve();
  const fresh = reader.reload();
  requests[1].resolve(stateRows(7, [row("m1")]));
  await Promise.all([old, fresh]);
  assert.equal(requests[0].signal.aborted, true);
  assert.equal(requests.length, 2);
  assert.deepEqual(errors, []);
  assert.equal(current().head, 7);
});

test("a lower-head reset clears old identity and discards its pending state read", async () => {
  const { reader, requests, current, reset } = stateReadFixture();
  const first = reader.reload();
  requests[0].resolve(stateRows(90, [row("m1")]));
  await first;
  const old = reader.reload();
  reset(2);
  assert.equal(current().head, 2);
  assert.deepEqual(current().agents, []);
  const fresh = reader.reload();
  requests[2].resolve(stateRows(3, [row("m2")], [], "mzr-recreated"));
  await fresh;
  requests[1].resolve(stateRows(99, [row("m1")]));
  await old;
  assert.equal(current().head, 3);
  assert.equal(current().agents[0].name, "mzr-recreated");
});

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

  test("snapshot refreshes preserve observed lifecycle epochs and detect new transitions", () => {
    const name = "mzr-worker";
    const state = (online, head) => ({
      status: { agents: [{ name, online }] }, peers: { agents: [{ name }] },
      log: { messages: [] }, held: { messages: [] }, head,
    });
    const first = modelFromState(state(true, 10));
    const offline = applyEvent(first, { kind: "presence", agent: name, online: false, seq: 11 }).model;
    const online = modelFromState(state(true, 12), offline);
    assert.notEqual(online.agents[0].usageEpoch, first.agents[0].usageEpoch);
    assert.deepEqual(modelFromState(state(true, 13), online).agents, online.agents);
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

test("same-worker offline/online invalidates current context before a delayed usage reply", async () => {
  const name = "mzr-worker";
  const before = model({ agents: [{ name, online: true }] });
  const old = before.agents[0];
  const scope = (agent) => JSON.stringify([[agent.name, null, null, agent.usageEpoch]]);
  const prior = { model: "old", context_tokens: "2", context_current: true, input_tokens: "9" };
  let visible = prior;
  let respond;
  const reader = createUsageReader(() => new Promise((resolve) => { respond = resolve; }),
    (cards) => { visible = cards.get(name); });
  const pending = reader.refresh([name]);

  const offline = applyEvent(before, { kind: "presence", agent: name, online: false, seq: 1 }).model;
  const online = applyEvent(offline, { kind: "presence", agent: name, online: true, seq: 2 }).model;
  assert.notEqual(online.agents[0].usageEpoch, old.usageEpoch);
  const sample = { scope: scope(old), cards: new Map([[name, prior]]) };
  for (const changed of [online, invalidateAgentUsage(before)]) {
    const masked = usageForScope(sample, scope(changed.agents[0])).get(name);
    assert.equal(masked.model, null);
    assert.equal(masked.context_tokens, null);
    assert.equal(masked.context_current, false);
    assert.equal(masked.input_tokens, "9");
  }
  reader.invalidate();
  respond({ usage: { [name]: { ...prior, model: "delayed" } } });
  await pending;
  assert.equal(visible, prior);
});

test("invalidating a held telemetry request releases its transport before replacement", async () => {
  const name = "mzr-worker";
  let occupied = false;
  let started = false;
  const updates = [];
  const read = async (_path, signal) => {
    if (occupied) throw new Error("old transport is still occupied");
    if (started) return { usage: { [name]: { model: "new" } } };
    started = true;
    occupied = true;
    if (signal) {
      await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }));
      occupied = false;
    }
    return { usage: { [name]: { model: "old" } } };
  };
  const oldReader = createUsageReader(read, (usage) => updates.push(usage));
  const old = oldReader.refresh([name]);
  oldReader.invalidate();
  await old;
  assert.equal(occupied, false);
  assert.deepEqual(updates, []);
  await oldReader.refresh([name]);
  assert.deepEqual(updates, [new Map([[name, { model: "new" }]])]);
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
