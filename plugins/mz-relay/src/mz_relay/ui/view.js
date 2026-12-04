// Pure helpers for the UI: no DOM, no fetch, so node --test covers them.

export const USER = "user";

const TONES = {
  queued: "wait",
  delivering: "wait",
  held: "warn",
  fallback: "warn",
  handed_off: "ok",
  delivered: "ok",
  leased: "ok",
  acked: "done",
  denied: "bad",
  undeliverable: "bad",
  expired: "bad",
};

export function statusTone(status) {
  return TONES[status] ?? "wait";
}

export const BOARD_COLUMNS = ["open", "in_progress", "review", "done"];

const PANELS = ["board", "notes"];

// The header tabs: the relay view, then a panel per enabled extension that has one.
export function viewTabs(extensions) {
  return ["relay", ...PANELS.filter((name) => extensions.includes(name))];
}

export function emptyModel() {
  return { agents: [], log: [], held: [], head: 0, relay: null, extensions: [] };
}

// The /api/state answer as the model: roster cards from peers, online flags from status.
export function modelFromState(state, previous = emptyModel()) {
  const online = new Map(state.status.agents.map((a) => [a.name, a.online]));
  const prior = new Map(previous.agents.map((card) => [card.name, card]));
  let usageEpoch = previous.usageEpoch ?? 0;
  const agents = state.peers.agents.map((card) => {
    const old = prior.get(card.name);
    const flag = online.get(card.name) ?? card.online;
    if (!card.name.startsWith("mzr-")) return { ...card, online: flag };
    return { ...card, online: flag, usageEpoch: old && old.online === flag ? old.usageEpoch : ++usageEpoch };
  });
  return {
    agents,
    usageEpoch,
    log: state.log.messages,
    held: state.held.messages,
    head: Math.max(previous.head, state.head ?? 0),
    relay: { pid: state.status.pid, version: state.status.version },
    extensions: state.status.extensions ?? [],
  };
}

const sameMessage = (a, b) => a.source === b.source && a.id === b.id;

export function invalidateAgentUsage(model, worker) {
  let usageEpoch = model.usageEpoch ?? 0;
  const agents = model.agents.map((card) => card.name.startsWith("mzr-") && (worker === undefined || worker === card.name)
    ? { ...card, usageEpoch: ++usageEpoch }
    : card);
  return { ...model, agents, usageEpoch };
}

export function isStateChurn(error) {
  return error?.code === "state_unstable" && error.status === 503;
}

export function createRelayStateReader(read, current, publish, onError) {
  const replayLimit = 256;
  let pending;
  let snapshotHead = -1;
  let streamId;
  const invalidate = () => {
    const request = pending;
    pending = undefined;
    request?.controller.abort();
  };
  const reset = (head, nextStreamId) => {
    invalidate();
    snapshotHead = -1;
    const model = current();
    const replaced = nextStreamId && streamId && nextStreamId !== streamId;
    streamId = nextStreamId ?? streamId;
    if (replaced || head < model.head) return { ...emptyModel(), usageEpoch: model.usageEpoch, head };
    return { ...invalidateAgentUsage(model), head };
  };
  const readWithRetry = async (signal) => {
    try {
      return await read(signal);
    } catch (error) {
      if (!isStateChurn(error) || signal.aborted) throw error;
      await new Promise((resolve) => {
        const done = () => {
          clearTimeout(timer);
          signal.removeEventListener("abort", done);
          resolve();
        };
        const timer = setTimeout(done, 250);
        signal.addEventListener("abort", done, { once: true });
      });
      if (signal.aborted) throw error;
      return read(signal);
    }
  };
  return {
    async reload() {
      invalidate();
      const request = { head: current().head, events: new Map(), controller: new AbortController() };
      pending = request;
      try {
        const state = await readWithRetry(request.controller.signal);
        if (pending !== request || state.head < request.head) return;
        if (state.stream_id && streamId && state.stream_id !== streamId) return;
        streamId ??= state.stream_id;
        let model = modelFromState(state, current());
        for (const event of request.events.values()) {
          if (event.seq > state.head) model = applyEvent(model, event).model;
        }
        snapshotHead = state.head;
        publish(model);
      } catch (error) {
        if (pending === request) onError(error);
      } finally {
        if (pending === request) pending = undefined;
      }
    },
    observe(event) {
      const model = current();
      const result = applyEvent(model, event);
      if (event.kind !== "ext" && event.seq <= snapshotHead) {
        // Preserve the lifecycle signal without putting an older presence flag back on screen.
        const observed = event.kind === "presence" ? invalidateAgentUsage(model, event.agent) : model;
        return { ...result, model: observed };
      }
      if (pending && event.kind !== "ext") {
        const key = event.kind === "presence" ? [event.kind, event.agent] : [event.kind, event.source, event.id];
        const lookup = JSON.stringify(key);
        if (pending.events.size >= replayLimit && !pending.events.has(lookup)) {
          invalidate();
          return { ...result, refresh: true };
        }
        pending.events.set(lookup, event);
      }
      return result;
    },
    hello(head, nextStreamId, cursor, resetPending = false) {
      if (resetPending || cursor > head) return { waitForReset: true };
      const model = nextStreamId && streamId && nextStreamId !== streamId
        ? reset(head, nextStreamId) : null;
      streamId = nextStreamId ?? streamId;
      return { waitForReset: false, model };
    },
    reset,
    invalidate,
  };
}

// Applies one stream event; `refresh` asks for a reload when the event names rows the model lacks.
export function applyEvent(model, event) {
  const head = Math.max(model.head, event.seq ?? 0);
  if (event.kind === "presence") {
    let usageEpoch = model.usageEpoch ?? 0;
    const agents = model.agents.map((a) => {
      if (a.name !== event.agent || a.online === event.online) return a;
      return a.name.startsWith("mzr-")
        ? { ...a, online: event.online, usageEpoch: ++usageEpoch }
        : { ...a, online: event.online };
    });
    return { model: { ...model, agents, head, usageEpoch }, refresh: false, inbox: false };
  }
  if (event.kind === "ext") {
    return { model: { ...model, head }, refresh: false, inbox: false, ext: event.ext };
  }
  const known = model.log.some((m) => sameMessage(m, event));
  const log = model.log.map((m) => (sameMessage(m, event) ? { ...m, status: event.status } : m));
  const touchesHeld = event.status === "held" || model.held.some((m) => sameMessage(m, event));
  const held = event.status === "held" ? model.held : model.held.filter((m) => !sameMessage(m, event));
  return {
    model: { ...model, log, held, head },
    refresh: !known || touchesHeld,
    inbox: event.to === USER && event.status === "queued",
  };
}

export function filterMessages(messages, { agent = "", status = "", text = "" } = {}) {
  const needle = text.trim().toLowerCase();
  return messages.filter(
    (m) =>
      (!agent || m.source === agent || m.to === agent) &&
      (!status || m.status === status) &&
      (!needle || `${m.preview} ${m.id}`.toLowerCase().includes(needle)),
  );
}

// The user's inbox: what is awaiting an ack, newest last, each message once.
export function mergeInbox(current, result) {
  const byId = new Map(current.map((m) => [m.id, m]));
  for (const m of [...result.awaiting_ack, ...result.messages]) byId.set(m.id, m);
  const waiting = new Set(result.awaiting_ack.map((m) => m.id));
  for (const m of result.messages) waiting.add(m.id);
  return [...byId.values()].filter((m) => waiting.has(m.id)).sort((a, b) => a.time.localeCompare(b.time));
}

export function clockTime(iso) {
  const at = new Date(iso);
  return Number.isNaN(at.getTime()) ? iso : at.toLocaleTimeString([], { hour12: false });
}

// One project's tasks by board column; cancelled ones only when asked for.
export function boardColumns(tasks, project, { cancelled = false } = {}) {
  const names = cancelled ? [...BOARD_COLUMNS, "cancelled"] : BOARD_COLUMNS;
  const columns = Object.fromEntries(names.map((name) => [name, []]));
  for (const task of tasks) {
    if (task.project === project && columns[task.state]) columns[task.state].push(task);
  }
  return columns;
}

// The access an agent has on a project: its grant, else the project's default.
export function accessOf(project, agent) {
  return project.grants[agent] ?? project.default_access;
}
