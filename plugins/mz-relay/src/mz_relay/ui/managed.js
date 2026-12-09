import { AgentCard } from "./agents.js";
import { html, useEffect, useLayoutEffect, useRef, useState } from "./preact-htm.module.js";
import { createManagedControls, ManagedActions } from "./managed_controls.js";
import { StatusValue } from "./status.js";
import { usageForAttempt, useWorkerUsage } from "./usage.js";
import { BOARD_COLUMNS } from "./view.js";

const ACTIVITY_REFRESH_MS = 5000;

function managedUrl(project, after) {
  const query = new URLSearchParams();
  if (project) query.set("project", project);
  if (after) query.set("after", after);
  return query.size ? `/api/managed?${query}` : "/api/managed";
}

function mergeById(first, next, field) {
  return [...new Map([...first, ...next].map((row) => [row[field], row])).values()];
}

function mergeWorkerPage(snapshot, page) {
  return {
    ...(page.watch_seq >= snapshot.watch_seq ? page : snapshot),
    workers: mergeById(snapshot.workers, page.workers, "worker_id"),
    attempts: mergeById(snapshot.attempts, page.attempts, "worker_id"),
    next_cursor: page.next_cursor,
  };
}

const isConflict = (error) => error.status === 409 || error.code === "conflict";
const isTransientRead = (error) => error instanceof TypeError || error.status === 429 || error.status >= 500;
const readError = (error, retry) => ({ message: error.message, retry });

export function createManagedDashboard({ api }) {
  let state = {
    projects: [], projectCursor: null, projectId: null, snapshot: null,
    status: "idle", stream: "connecting",
    catalogRebuildError: null, catalogPageError: null, projectError: null,
    catalogLoaded: false, loadingProjects: false, loadingWorkers: false,
    missingProjectId: null,
  };
  const listeners = new Set();
  const pendingRetries = new Set();
  let catalogRequest = 0;
  let pendingCatalogPage = false;
  let snapshotGeneration = 0;
  let pendingSnapshotGeneration = null;
  let lastEvent = null;
  let activityPolling = false;
  let pendingActionProject = null;

  function activeReadError() {
    return state.catalogRebuildError ?? state.catalogPageError ?? state.projectError;
  }

  function getState() {
    const { catalogRebuildError, catalogPageError, projectError, ...view } = state;
    const error = activeReadError();
    return {
      ...view, error, status: error?.status ?? (error ? "error" : view.status),
      retrying: pendingRetries.has(error), canLoadMoreWorkers: canLoadMoreWorkers(),
    };
  }

  function update(fields) {
    state = { ...state, ...fields };
    if (!listeners.size) return;
    const view = getState();
    for (const listener of listeners) listener(view);
  }

  function resetForAccessError(error) {
    const needsSetup = error.code === "managed_setup_required";
    const signedOut = error.status === 401;
    const denied = error.code === "bad_token" || error.code === "managed_config_invalid";
    if (!needsSetup && !denied && !signedOut) return false;
    const status = needsSetup ? "setup" : signedOut ? "signed-out" : "denied";
    ++catalogRequest;
    ++snapshotGeneration;
    pendingCatalogPage = false;
    pendingActionProject = null;
    update({
      status,
      catalogRebuildError: needsSetup ? null : { ...readError(error, reconcile), status },
      catalogPageError: null, projectError: null,
      projects: [], projectId: null, projectCursor: null, snapshot: null,
      catalogLoaded: false, loadingProjects: false, loadingWorkers: false, missingProjectId: null,
    });
    return true;
  }

  async function readSnapshot(projectId, after) {
    const snapshot = await api(managedUrl(projectId, after));
    if (snapshot.project_id !== projectId) throw new Error("The relay returned a different project.");
    return snapshot;
  }

  async function fetchSnapshot(projectId, { firstPageOnly = false, background = false } = {}) {
    const generation = ++snapshotGeneration;
    pendingSnapshotGeneration = generation;
    const previous = projectId === state.projectId ? state.snapshot : null;
    update({
      projectId, snapshot: previous, loadingWorkers: false, projectError: null,
      status: previous ? "refreshing" : "loading",
    });
    const current = () => generation === snapshotGeneration;
    try {
      let snapshot = await readSnapshot(projectId);
      if (!current()) return;
      // The byte budget can move page boundaries without changing the team revision.
      if (!firstPageOnly && snapshot.revision === previous?.revision) {
        try {
          while (snapshot.next_cursor && snapshot.workers.length < previous.workers.length) {
            const page = await readSnapshot(projectId, snapshot.next_cursor);
            if (!current()) return;
            if (page.revision !== snapshot.revision) {
              snapshot = await readSnapshot(projectId);
              break;
            }
            snapshot = mergeWorkerPage(snapshot, page);
          }
        } catch (error) {
          if (!current()) return;
          if (!isConflict(error)) throw error;
          snapshot = await readSnapshot(projectId);
        }
      }
      if (current()) update({ snapshot, status: "ready" });
    } catch (error) {
      if (!current()) return;
      if (resetForAccessError(error)) return;
      if (background && isTransientRead(error)) update({ status: "ready" });
      else {
        const retry = error.status === 404 || error.code === "not_found" ? reconcile : refresh;
        update({ projectError: readError(error, retry), status: previous ? "ready" : "loading" });
      }
    } finally {
      if (pendingSnapshotGeneration === generation) pendingSnapshotGeneration = null;
    }
  }

  function selectProject(projectId) {
    if (!state.projects.some((project) => project.project_id === projectId)) return;
    pendingActionProject = null;
    if (state.missingProjectId) update({ missingProjectId: null });
    return fetchSnapshot(projectId);
  }

  function selectActionProject(projectId) {
    if (state.projects.some((project) => project.project_id === projectId)) return selectProject(projectId);
    pendingActionProject = projectId;
    return reconcile();
  }

  async function loadCatalog(after = null) {
    const request = ++catalogRequest;
    const loadedCount = state.projects.length;
    if (after) pendingCatalogPage = true;
    update({ loadingProjects: true, ...(!after && !state.snapshot ? { status: "loading" } : {}) });
    try {
      const response = await api(managedUrl(null, after));
      if (request !== catalogRequest) return;
      let projects = after ? mergeById(state.projects, response.projects, "project_id") : response.projects;
      let cursor = response.next_cursor;
      const hasProject = (projectId) => projects.some((project) => project.project_id === projectId);
      let append = pendingCatalogPage;
      // Rebuild the visible range before honoring an append superseded by a stream event.
      while (!after && cursor) {
        const requested = pendingActionProject ?? state.projectId;
        const restoring = projects.length < loadedCount || (requested && !hasProject(requested));
        if (!restoring && !append) break;
        if (!restoring) append = false;
        const page = await api(managedUrl(null, cursor));
        if (request !== catalogRequest) return;
        projects = mergeById(projects, page.projects, "project_id");
        cursor = page.next_cursor;
      }
      pendingCatalogPage = false;
      let { missingProjectId } = state;
      if (hasProject(missingProjectId)) missingProjectId = null;
      if (!after && state.projectId && !hasProject(state.projectId)) missingProjectId = state.projectId;
      const recovered = state.catalogPageError?.after === after;
      const pendingSnapshot = pendingSnapshotGeneration === snapshotGeneration;
      const reloadProject = !after || (recovered && !state.snapshot && !pendingSnapshot);
      update({
        projects, projectCursor: cursor, missingProjectId, catalogLoaded: true,
        ...(!after ? { catalogRebuildError: null } : {}),
        ...(!after || recovered ? { catalogPageError: null } : {}),
      });
      if (pendingActionProject && hasProject(pendingActionProject)) {
        await selectProject(pendingActionProject);
      } else if (reloadProject && projects.length) {
        const selected = projects.find((project) => project.project_id === state.projectId) ?? projects[0];
        if (!pendingSnapshot || selected.project_id !== state.projectId) {
          await fetchSnapshot(selected.project_id);
        }
      } else if (reloadProject) {
        ++snapshotGeneration;
        update({ projectId: null, snapshot: null, status: "empty", projectError: null, loadingWorkers: false });
      }
    } catch (error) {
      if (request === catalogRequest) {
        if (resetForAccessError(error)) return;
        if (after) {
          update({ catalogPageError: { ...readError(error, () => loadCatalog(after)), after } });
        } else {
          update({ catalogRebuildError: readError(error, () => loadCatalog()) });
        }
      }
    } finally {
      if (request === catalogRequest) update({ loadingProjects: false });
    }
  }

  function refresh() {
    return state.projectId ? fetchSnapshot(state.projectId) : loadCatalog();
  }

  function reconcile() {
    ++snapshotGeneration;
    update({ loadingWorkers: false, ...(state.snapshot ? { status: "ready" } : {}) });
    return loadCatalog();
  }

  async function refreshActivity() {
    if (activityPolling || state.loadingProjects || state.loadingWorkers || state.status !== "ready") return;
    if (activeReadError()) return;
    if (!state.snapshot?.attempts.some((attempt) => attempt.process_state === "running")) return;
    // An SSE refresh can supersede a poll before its HTTP request settles.
    activityPolling = true;
    try {
      await fetchSnapshot(state.projectId, { background: true });
    } finally {
      activityPolling = false;
    }
  }

  function canLoadMoreWorkers() {
    return Boolean(state.snapshot?.next_cursor) &&
      !state.loadingProjects && !state.loadingWorkers && state.status !== "refreshing";
  }

  async function loadMoreWorkers() {
    if (!canLoadMoreWorkers()) return;
    const { projectId, snapshot } = state;
    const generation = snapshotGeneration;
    update({ loadingWorkers: true });
    try {
      const page = await readSnapshot(projectId, snapshot.next_cursor);
      // A reset can leave the project, revision and cursor identical while invalidating the page.
      if (generation !== snapshotGeneration || snapshot !== state.snapshot) return;
      if (page.revision !== snapshot.revision) return fetchSnapshot(projectId, { firstPageOnly: true });
      update({
        snapshot: mergeWorkerPage(snapshot, page),
        ...(state.projectError?.after === snapshot.next_cursor ? { projectError: null } : {}),
      });
    } catch (error) {
      if (generation !== snapshotGeneration) return;
      if (resetForAccessError(error)) return;
      if (isConflict(error)) return fetchSnapshot(projectId, { firstPageOnly: true });
      update({ projectError: { ...readError(error, loadMoreWorkers), after: snapshot.next_cursor } });
    } finally {
      if (generation === snapshotGeneration) update({ loadingWorkers: false });
    }
  }

  function handleStreamEvent(event, parsed) {
    if (event.type === "error") {
      update({ stream: "reconnecting" });
      return;
    }
    if (event.type === "hello" || event.type === "reset") {
      lastEvent = Number(event.lastEventId);
      update({ stream: "live" });
      // GET samples the Store head after assembling data, so equal watermarks can hide a mutation.
      if (state.status !== "idle") return reconcile();
      return;
    }
    const entry = parsed ?? JSON.parse(event.data);
    if (lastEvent !== null && entry.seq <= lastEvent) return;
    lastEvent = entry.seq;
    if (state.status === "idle") return;
    if (entry.kind === "ext" && (entry.ext === "managed" || entry.ext === "board")) return reconcile();
    const { snapshot } = state;
    const affectsProject = entry.kind !== "ext" && state.projectId &&
      (!snapshot || snapshot.workers.some(({ worker_id }) =>
          worker_id === entry.agent || worker_id === entry.to || worker_id === entry.source) ||
          snapshot.dispatches.some(({ message_id, worker_id }) => message_id === entry.id && worker_id === entry.to));
    if (affectsProject) return refresh();
  }

  async function retry() {
    const error = activeReadError();
    if (!error || pendingRetries.has(error)) return;
    pendingRetries.add(error);
    update({});
    try {
      await error.retry();
    } finally {
      pendingRetries.delete(error);
      update({});
    }
  }

  return {
    actionApi: api,
    actionControls: createManagedControls({ api }),
    selectActionProject,
    start: () => { if (state.status === "idle") return loadCatalog(); },
    getState,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    selectProject,
    refresh,
    refreshActivity,
    retry,
    refreshProjects: reconcile,
    loadMoreProjects: () => {
      if (state.projectCursor && !state.loadingProjects) return loadCatalog(state.projectCursor);
    },
    loadMoreWorkers,
    handleStreamEvent,
  };
}

export function projectActivity(snapshot) {
  const attempts = new Map(snapshot.attempts.map((attempt) => [attempt.worker_id, attempt]));
  return {
    workers: snapshot.workers.map((worker) => {
      const attempt = attempts.get(worker.worker_id);
      return {
        ...worker,
        attempt_id: attempt?.attempt_id ?? null,
        native_session_id: attempt?.native_session_id ?? null,
        process: attempt?.process_state ?? null,
        presence: attempt?.presence ?? null,
        job: attempt?.job ?? null,
        probe: attempt?.probe ?? null,
        workspace: attempt?.workspace_path ?? null,
        hasAttempt: Boolean(attempt),
        activity: attempt?.activity.map(({ kind, tool }) => ({ kind, tool })) ?? [],
        changedFiles: null,
      };
    }),
    tickets: snapshot.tickets,
    reports: snapshot.reports,
    messages: snapshot.dispatches.map((dispatch) => ({
      id: dispatch.message_id, ticketId: dispatch.ticket_id, source: dispatch.source ?? null,
      recipient: dispatch.worker_id, state: dispatch.state, status: dispatch.delivery_status,
      delivered: dispatch.delivered, acknowledged: dispatch.acknowledged,
      pullReceived: dispatch.pull_received ?? null,
    })),
  };
}

const label = (value) => value?.replaceAll("_", " ") ?? "Unavailable";
const reportTime = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const ticketStages = [...BOARD_COLUMNS, "cancelled"];

function ProjectOverview({ data, partialTeam }) {
  const stages = ticketStages.map((state) => ({
    state, count: data.tickets.filter((ticket) => ticket.state === state).length,
  }));
  const online = data.workers.filter((worker) => worker.presence === "online").length;
  const stopped = data.workers.filter((worker) => ["lost", "exited"].includes(worker.process)).length;
  const delivered = data.messages.filter((message) => message.delivered).length;
  const acknowledged = data.messages.filter((message) => message.acknowledged).length;
  return html`
    <dl class="managed-overview">
      <div class="managed-overview-board">
        <dt>Recent tickets <span class="managed-overview-count">${data.tickets.length}</span></dt>
        <dd>
          ${data.tickets.length > 0 && html`
            <div class="managed-stage-track" aria-hidden="true">
              ${stages.filter(({ count }) => count > 0).map(({ state, count }) => html`
                <span key=${state} data-ticket-state=${state} style=${{ flexGrow: count }}></span>`)}
            </div>`}
          <ul class="managed-stage-legend">
            ${stages.filter(({ state, count }) => state !== "cancelled" || count > 0).map(({ state, count }) => html`
              <li key=${state} data-ticket-state=${state}><strong>${count}</strong> ${label(state)}</li>`)}
          </ul>
        </dd>
      </div>
      <div>
        <dt>${partialTeam ? "Loaded workers" : "Workers"} <span class="managed-overview-count">${data.workers.length}</span></dt>
        <dd><strong>${online}</strong> online · <strong class=${stopped ? "tone-bad" : ""}>${stopped}</strong> stopped</dd>
      </div>
      <div>
        <dt>Recent dispatches <span class="managed-overview-count">${data.messages.length}</span></dt>
        <dd><strong>${delivered}</strong> delivered · <strong>${acknowledged}</strong> acknowledged</dd>
      </div>
    </dl>`;
}

function acknowledgementLabel(message) {
  if (message.acknowledged) return "Acknowledged";
  return message.status === "delivered" ? "Awaiting acknowledgement" : "Not acknowledged";
}

function pullReceiptLabel(received) {
  if (received === true) return "Received in inbox";
  if (received === false) return "Another delivery channel";
  return "Unavailable";
}

function TicketReports({ reports, tickets, openTicket }) {
  const byTicket = new Map();
  for (const report of reports) {
    if (!byTicket.has(report.ticket_id)) byTicket.set(report.ticket_id, []);
    byTicket.get(report.ticket_id).push(report);
  }
  return html`
    <section class="managed-reports" aria-labelledby="managed-reports-heading">
      <h3 id="managed-reports-heading">Ticket reports</h3>
      <ul>${[...byTicket].map(([id, group]) => {
        const title = tickets.find((ticket) => ticket.id === id)?.title;
        return html`
        <li key=${id}>
          <p class="managed-activity-row">
            ${openTicket ? html`<button class="link managed-ticket" aria-label=${`Older ticket history for ${id}`}
              onClick=${() => openTicket(id)}>${title ?? id}</button>` : title ?? id}
            ${title && html`<code class="muted">${id}</code>`}
          </p>
          <ul>${group.map((report) => html`
            <li key=${`${report.at}:${report.actor}:${report.text}`}>
              <p>${report.text}</p>
              <span class="muted">${report.actor} · <time datetime=${new Date(report.at * 1000).toISOString()}>${reportTime.format(report.at * 1000)}</time></span>
            </li>`)}</ul>
        </li>`;
      })}</ul>
    </section>`;
}

function DispatchTrace({ messages, tickets, workers, openTicket }) {
  const [selectedId, select] = useState(null);
  const message = messages.find(({ id }) => id === selectedId) ?? messages[0];
  const ticket = tickets.find(({ id }) => id === message.ticketId);
  const workerNames = new Map(workers.map((worker) => [worker.worker_id, worker.display_name ?? worker.slot_key]));
  const workerName = (id) => workerNames.get(id) ?? id;
  return html`
    <section class="managed-activity-group" aria-labelledby="managed-dispatch-heading">
      <h3 id="managed-dispatch-heading">Dispatches</h3>
      <div class="dispatch-layout">
        <ul aria-label="Recent dispatches">
          ${messages.map((entry) => html`
            <li key=${entry.id}>
              <button class="plain dispatch-row" aria-pressed=${entry === message}
                onClick=${() => select(entry.id)}>
                <span class="managed-activity-row">
                  <strong title=${entry.recipient}>${entry.source ?? "Sender unavailable"} → ${workerName(entry.recipient)}</strong>
                  <${StatusValue} status=${entry.status ?? entry.state} />
                </span>
                <span class="muted">${entry.ticketId}</span>
              </button>
            </li>`)}
        </ul>
        <section class="trace-surface" data-theme="enamel" aria-label="Selected handoff">
          <h3>${openTicket && message.ticketId ? html`
            <button class="link" onClick=${() => openTicket(message.ticketId)}>${ticket?.title ?? message.ticketId}</button>
          ` : ticket?.title ?? message.ticketId ?? "Dispatch"}</h3>
          <dl class="trace-stops">
            <div><dt>Sender</dt><dd>${message.source ?? "Unavailable"}</dd></div>
            <div><dt>Recipient</dt><dd title=${message.recipient}>${workerName(message.recipient)}</dd></div>
            <div><dt>Delivery</dt><dd><${StatusValue}
              status=${message.status ?? message.state} /></dd></div>
          </dl>
          <div class="trace-receipt">
            <${StatusValue} status=${message.acknowledged ? "acked" : null} text=${acknowledgementLabel(message)} />
            <span>Pull receipt: ${pullReceiptLabel(message.pullReceived)}</span>
            ${message.delivered && message.status !== "delivered" && html`<span>Delivery recorded</span>`}
          </div>
        </section>
      </div>
    </section>`;
}

function Activity({ data, openTicket }) {
  const hasActivity = data.workers.length || data.reports.length || data.messages.length;
  return html`
    <section class="panel managed-activity">
      <h2>Recent activity</h2>
      ${!hasActivity && html`<p class="muted">No recent activity.</p>`}
      ${data.messages.length > 0 && html`
        <${DispatchTrace} messages=${data.messages} tickets=${data.tickets} workers=${data.workers} openTicket=${openTicket} />`}
      ${data.reports.length > 0 && html`
        <${TicketReports} reports=${data.reports} tickets=${data.tickets} openTicket=${openTicket} />`}
      ${data.workers.length > 0 && html`
        <section class="managed-activity-group" aria-labelledby="managed-worker-activity-heading">
          <h3 id="managed-worker-activity-heading">Worker activity</h3>
          <ul>
            ${data.workers.map((worker) => {
              const latest = worker.activity.at(-1);
              return html`<li key=${worker.worker_id}>
                <details>
                  <summary>
                    <strong>${worker.slot_key ?? worker.worker_id}</strong><span class="muted"> Work details</span>
                    ${latest && html`<code class="managed-tool-preview">${latest.tool ?? latest.kind}</code>`}
                  </summary>
                  <div class="managed-detail">
                    <h3>Current attempt tool activity</h3>
                    ${worker.activity.length ? html`<ul>${worker.activity.map((event) =>
                      html`<li>${event.tool ? html`<code>${event.tool}</code> · ` : null}${event.kind}</li>`)}</ul>`
                      : html`<p class="muted">${worker.hasAttempt ? "Tool inspection unavailable." : "No worker attempt in this snapshot."}</p>`}
                    <p class="muted">Changed files: Unavailable</p>
                  </div>
                </details>
              </li>`;
            })}
          </ul>
        </section>`}
      ${hasActivity > 0 && html`<p class="muted managed-source-note">Older activity is unavailable.</p>`}
    </section>`;
}

function Team({ data, state, loadMore, openTicket, onRestart, actionsPending, work, usage, onOpenAgent }) {
  const activeTickets = new Map();
  for (const ticket of data.tickets) {
    if (ticket.state === "done" || ticket.state === "cancelled") continue;
    const worker = ticket.assignee ?? ticket.designated_worker;
    if (worker && !activeTickets.has(worker)) activeTickets.set(worker, ticket);
  }
  return html`
    <section class="panel managed-team">
      <h2>Team status</h2>
      ${!data.workers.length && html`<p class="muted">No managed workers.</p>`}
      ${data.workers.length > 0 && html`<div class="managed-graph-root">${state.snapshot.title ?? state.projectId}</div>`}
      <ul class="managed-agent-graph" aria-label="Current agents">
        ${data.workers.map((worker) => {
          const ticket = activeTickets.get(worker.worker_id);
          const latest = worker.activity.at(-1);
          const report = work?.reports.get(worker.worker_id);
          const online = work?.presence.get(worker.worker_id) ?? report?.online;
          const agent = {
            id: worker.worker_id, display_name: worker.display_name ?? worker.slot_key ?? worker.worker_id,
            harness: worker.harness, role: worker.role, process_state: worker.process, job: worker.job,
            online: online ?? (worker.presence == null ? null : worker.presence === "online"),
          };
          return html`
          <${AgentCard} key=${worker.worker_id} agent=${agent} work=${work} onOpen=${onOpenAgent}
            usage=${usageForAttempt(usage.get(worker.worker_id), worker)}>
            ${ticket && html`<p class="managed-job-preview managed-job-ticket">
              ${openTicket ? html`<button class="link managed-ticket" onClick=${() => openTicket(ticket.id)}>${ticket.title}</button>` : ticket.title}
              <${StatusValue} status=${ticket.state} kind="ticket" />
            </p>`}
            ${latest && html`<p class="managed-job-preview"><span class="muted">${latest.tool ? "Last tool" : "Last event"}</span> <code>${latest.tool ?? latest.kind}</code></p>`}
            ${!onOpenAgent && html`<details class="managed-agent-details">
              <summary>Worker details</summary>
              <p>${worker.role}</p>
              <code>${worker.worker_id}</code>
              ${worker.workspace && html`<p>Workspace <code>${worker.workspace}</code></p>`}
            </details>`}
            ${onRestart && ["lost", "exited"].includes(worker.process) && html`
              <button type="button" class="managed-restart" disabled=${actionsPending}
                onClick=${() => onRestart(worker.worker_id)}>Restart worker</button>`}
          <//>`;
        })}
      </ul>
      ${state.snapshot.next_cursor && html`
        <button disabled=${!state.canLoadMoreWorkers}
          onClick=${loadMore}>Load more workers</button>`}
    </section>`;
}

function BoardContext({ tickets, openBoard, openTicket, agentLabel = (id) => id }) {
  return html`
    <section class="panel managed-board">
      <h2>Board context</h2>
      ${tickets.length ? html`<ul>${tickets.map((ticket) => html`
        <li key=${ticket.id}>
          <div class="managed-ticket-heading">
            ${openTicket ? html`<button class="link managed-ticket" onClick=${() => openTicket(ticket.id)}>${ticket.title}</button>` : html`<strong>${ticket.title}</strong>`}
            <${StatusValue} status=${ticket.state} kind="ticket" />
          </div>
          <p class="muted"><code>${ticket.id}</code>${ticket.assignee && html` · ${agentLabel(ticket.assignee)}`}</p>
        </li>`)}</ul>` : html`<p class="muted">No tickets in this project.</p>`}
      ${openBoard && html`<button onClick=${openBoard}>Open Board</button>`}
    </section>`;
}

function watchActivity(dashboard) {
  let timer;
  let pending = false;
  let active = true;

  function schedule() {
    clearTimeout(timer);
    if (active && !pending && document.visibilityState === "visible") {
      timer = setTimeout(tick, ACTIVITY_REFRESH_MS);
    }
  }

  async function tick() {
    if (!active || document.visibilityState !== "visible") return;
    pending = true;
    try {
      await dashboard.refreshActivity();
    } finally {
      pending = false;
      schedule();
    }
  }

  document.addEventListener("visibilitychange", schedule);
  schedule();
  return () => {
    active = false;
    clearTimeout(timer);
    document.removeEventListener("visibilitychange", schedule);
  };
}

// App shares its controller. Standalone consumers can provide the same API and action slot.
export function ManagedView({ api, controller, onProjectChange, onOpenBoard, renderActions, relayOverview, work, onOpenAgent, agentDirectory, agentLabel }) {
  const [dashboard] = useState(() => controller ?? createManagedDashboard({ api }));
  const controls = renderActions ? null : dashboard.actionControls;
  const [actionState, setActionState] = useState(() => controls?.getState());
  const [state, setState] = useState(dashboard.getState);
  const grid = useRef(null);
  const picker = useRef(null);
  const previousFocus = useRef(null);
  useLayoutEffect(() => {
    const stopActions = controls?.subscribe(() => setActionState(controls.getState()));
    const sync = (next) => {
      const focused = document.activeElement;
      if (grid.current?.contains(focused) && !focused.closest(".managed-actions")) {
        previousFocus.current = focused;
      }
      controls?.setContext({
        projectId: next.projectId, snapshot: next.snapshot,
        refresh: dashboard.refresh, refreshProjects: dashboard.refreshProjects,
        selectProject: dashboard.selectActionProject,
      });
      setState(next);
    };
    const unsubscribe = dashboard.subscribe(sync);
    sync(dashboard.getState());
    dashboard.start();
    const stopWatching = watchActivity(dashboard);
    return () => {
      stopWatching();
      unsubscribe();
      stopActions?.();
      controls?.setContext({});
    };
  }, [dashboard, controls]);
  useLayoutEffect(() => {
    const previous = previousFocus.current;
    previousFocus.current = null;
    if (previous && !previous.isConnected && document.activeElement === document.body) picker.current?.focus();
  });
  useEffect(() => {
    onProjectChange?.(state.projectId);
  }, [state.projectId, onProjectChange]);
  const { projectId, snapshot, status } = state;
  const data = snapshot && projectActivity(snapshot);
  if (data && agentDirectory) {
    data.workers = data.workers.map((worker) => ({
      ...worker, display_name: agentDirectory.get(worker.worker_id)?.display_name ?? worker.display_name,
    }));
  }
  const usage = useWorkerUsage(dashboard.actionApi, data?.workers ?? []);
  const canManage = state.catalogLoaded;
  const openTicket = onOpenBoard && ((ticketId) => onOpenBoard(projectId, ticketId));
  return html`
    <div class="managed">
      ${(state.projects.length > 0 || state.projectCursor || (canManage && renderActions) || data) && html`
        <section class="managed-project" aria-label="Project overview">
          <div class="managed-toolbar">
            ${data && html`<h2>${snapshot.title ?? projectId}</h2>`}
            ${data && html`<span>Trust zone <code>${snapshot.zone}</code></span>`}
            ${state.projects.length > 0 && html`
              <label>Project
                <select ref=${picker} aria-label="Project" value=${projectId ?? ""} onChange=${(event) => dashboard.selectProject(event.target.value)}>
                  ${state.projects.map((project) => html`
                    <option key=${project.project_id} value=${project.project_id}>${project.title} (${project.project_id})${project.archived ? " · archived" : ""}</option>`)}
                </select>
              </label>`}
            ${state.projectCursor && html`
              <button disabled=${state.loadingProjects} onClick=${dashboard.loadMoreProjects}>Load more projects</button>`}
            ${renderActions?.({ projectId, snapshot, refresh: dashboard.refresh, refreshProjects: dashboard.refreshProjects, selectProject: dashboard.selectProject })}
          </div>
          ${data && html`<${ProjectOverview} data=${data} partialTeam=${Boolean(snapshot.next_cursor)} />`}
        </section>`}
      ${state.stream === "reconnecting" && html`<p role="status" class="muted">Reconnecting to the relay…</p>`}
      ${state.missingProjectId && html`<p role="status" class="muted">Project ${state.missingProjectId} is no longer available.</p>`}
      ${state.error && html`<p role="alert" class="error">
        ${status === "signed-out" ? "Reload this page to reconnect to Relay. " : ""}
        ${status === "denied" ? "Managed access denied. Check the local operator capability. " : ""}${state.error.message}
        <button disabled=${state.retrying} onClick=${dashboard.retry}>Retry</button></p>`}
      ${!data && relayOverview}
      ${status === "setup" && html`
        <section class="panel dashboard-setup">
          <h2>Set up Managed Relay</h2>
          <p>To launch managed workers, enable Board and Notes in <code>roster.toml</code> and put an owner-only <code>managed.toml</code> beside it. Configure a local repository, harness profile and operator capability, then restart relayd.</p>
          <button onClick=${dashboard.refreshProjects}>Check setup</button>
        </section>`}
      ${status === "empty" && html`<p class="panel">No managed projects yet.</p>`}
      ${(status === "idle" || status === "loading") && html`<p class="panel muted" role="status">Loading ${projectId ? "project" : "projects"}…</p>`}
      ${(data || canManage) && html`
        <div class="managed-work" ref=${grid}>
          ${controls && canManage && html`<${ManagedActions} api=${dashboard.actionApi} controls=${controls}
              state=${actionState} projectId=${projectId} snapshot=${snapshot} agentLabel=${agentLabel} onOpenTicket=${onOpenBoard}
              loading=${!snapshot && (status === "idle" || status === "loading")} />`}
          ${data && html`<div class="managed-grid" key=${projectId}>
            <${Activity} data=${data} openTicket=${openTicket} />
            <${Team} data=${data} state=${state} work=${work} usage=${usage}
              loadMore=${dashboard.loadMoreWorkers} openTicket=${openTicket} onOpenAgent=${onOpenAgent}
              onRestart=${controls?.prepareRestart} actionsPending=${actionState?.pending} />
            <${BoardContext} tickets=${data.tickets} openTicket=${openTicket} agentLabel=${agentLabel}
              openBoard=${onOpenBoard && (() => onOpenBoard(projectId))} />
          </div>`}
        </div>`}
    </div>`;
}
