import { html, useEffect, useState } from "./preact-htm.module.js";
import { statusTone } from "./view.js";

function managedUrl(project, after) {
  const query = new URLSearchParams();
  if (project) query.set("project", project);
  if (after) query.set("after", after);
  return query.size ? `/api/managed?${query}` : "/api/managed";
}

function mergeById(first, next, field) {
  return [...new Map([...first, ...next].map((row) => [row[field], row])).values()];
}

export function createManagedDashboard({ api }) {
  let state = {
    projects: [], projectCursor: null, projectId: null, snapshot: null,
    status: "idle", stream: "connecting", error: null, loadingProjects: false, loadingWorkers: false,
  };
  const listeners = new Set();
  let catalogRequest = 0;
  let snapshotGeneration = 0;
  let lastEvent = null;
  let retry = refresh;

  function update(fields) {
    state = { ...state, ...fields };
    for (const listener of listeners) listener(state);
  }

  async function fetchSnapshot(projectId) {
    const generation = ++snapshotGeneration;
    const snapshot = projectId === state.projectId ? state.snapshot : null;
    update({ projectId, snapshot, loadingWorkers: false, error: null, status: snapshot ? "refreshing" : "loading" });
    try {
      const response = await api(managedUrl(projectId));
      if (generation !== snapshotGeneration) return;
      if (response.project_id !== projectId) throw new Error("The relay returned a different project.");
      update({ snapshot: response, status: "ready" });
    } catch (error) {
      if (generation === snapshotGeneration) showError(error, refresh);
    }
  }

  function selectProject(projectId) {
    if (state.projects.some((project) => project.project_id === projectId)) return fetchSnapshot(projectId);
  }

  async function loadCatalog(after = null) {
    const request = ++catalogRequest;
    update({ loadingProjects: true, error: null, ...(after ? {} : { status: "loading" }) });
    try {
      const response = await api(managedUrl(null, after));
      if (request !== catalogRequest) return;
      const projects = after ? mergeById(state.projects, response.projects, "project_id") : response.projects;
      update({ projects, projectCursor: response.next_cursor });
      if (!after && projects.length) {
        const selected = projects.find((project) => project.project_id === state.projectId) ?? projects[0];
        await selectProject(selected.project_id);
      } else if (!after) {
        ++snapshotGeneration;
        update({ projectId: null, snapshot: null, status: "empty", loadingWorkers: false });
      }
    } catch (error) {
      if (request === catalogRequest) {
        if (!after && error.status === 404) update({ status: "unavailable" });
        else showError(error, () => loadCatalog(after));
      }
    } finally {
      if (request === catalogRequest) update({ loadingProjects: false });
    }
  }

  function refresh() {
    return state.projectId ? fetchSnapshot(state.projectId) : loadCatalog();
  }

  function showError(error, retryRequest) {
    retry = retryRequest;
    update({ status: "error", error: error.message });
  }

  async function loadMoreWorkers() {
    const { projectId, snapshot } = state;
    if (!snapshot?.next_cursor || state.loadingWorkers || state.status === "refreshing") return;
    const generation = snapshotGeneration;
    update({ loadingWorkers: true, error: null, status: "ready" });
    try {
      const page = await api(managedUrl(projectId, snapshot.next_cursor));
      // A reset can leave the project, revision and cursor identical while invalidating the page.
      if (generation !== snapshotGeneration || snapshot !== state.snapshot) return;
      if (page.project_id !== projectId) throw new Error("The relay returned a different project.");
      if (page.revision !== snapshot.revision) return refresh();
      const latest = page.watch_seq >= snapshot.watch_seq ? page : snapshot;
      update({
        snapshot: {
          ...latest,
          workers: mergeById(snapshot.workers, page.workers, "worker_id"),
          attempts: mergeById(snapshot.attempts, page.attempts, "worker_id"),
          next_cursor: page.next_cursor,
        },
      });
    } catch (error) {
      if (generation !== snapshotGeneration) return;
      if (error.status === 409 || error.code === "conflict") return refresh();
      showError(error, loadMoreWorkers);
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
      const initial = state.stream === "connecting" && event.type === "hello";
      lastEvent = Number(event.lastEventId);
      update({ stream: "live" });
      if (!initial && state.status !== "idle") return refresh();
      return;
    }
    const entry = parsed ?? JSON.parse(event.data);
    if (lastEvent !== null && entry.seq <= lastEvent) return;
    lastEvent = entry.seq;
    if (state.status === "idle" || state.status === "unavailable") return;
    const { snapshot } = state;
    const affectsProject = entry.kind === "ext"
      ? entry.ext === "managed" || entry.ext === "board"
      : state.projectId && (!snapshot || snapshot.workers.some(({ worker_id }) =>
          worker_id === entry.agent || worker_id === entry.to || worker_id === entry.source) ||
          snapshot.dispatches.some(({ message_id, worker_id }) => message_id === entry.id && worker_id === entry.to));
    if (affectsProject) return refresh();
  }

  return {
    start: () => { if (state.status === "idle") return loadCatalog(); },
    getState: () => state,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    selectProject,
    refresh,
    retry: () => retry(),
    refreshProjects: () => loadCatalog(),
    loadMoreProjects: () => {
      if (state.projectCursor && !state.loadingProjects) return loadCatalog(state.projectCursor);
    },
    loadMoreWorkers,
    handleStreamEvent,
  };
}

export function projectActivity(snapshot, log) {
  const attempts = new Map(snapshot.attempts.map((attempt) => [attempt.worker_id, attempt]));
  return {
    workers: snapshot.workers.map((worker) => {
      const attempt = attempts.get(worker.worker_id);
      return {
        ...worker,
        process: attempt?.process_state ?? null,
        presence: attempt?.presence ?? null,
        job: attempt?.job ?? null,
        probe: attempt?.probe ?? null,
        workspace: attempt?.workspace_path ?? null,
        activity: attempt?.activity.map(({ kind, tool }) => ({ kind, tool })) ?? [],
        changedFiles: null,
      };
    }),
    tickets: snapshot.tickets,
    reports: snapshot.reports,
    messages: snapshot.dispatches.map((dispatch) => {
      const sources = new Set(dispatch.delivery_status ? log.filter((message) =>
        message.id === dispatch.message_id && message.to === dispatch.worker_id &&
        message.kind === "request" && message.preview === `Ticket: ${dispatch.ticket_id}`
      ).map(({ source }) => source) : []);
      return {
        id: dispatch.message_id, ticketId: dispatch.ticket_id, source: sources.size === 1 ? [...sources][0] : null,
        recipient: dispatch.worker_id, state: dispatch.state, status: dispatch.delivery_status,
        delivered: dispatch.delivered, acknowledged: dispatch.acknowledged, pullReceived: null,
      };
    }),
  };
}

const label = (value) => value?.replaceAll("_", " ") ?? "Unavailable";
const noActions = () => null;
const reportTime = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

function acknowledgementLabel(message) {
  if (message.acknowledged) return "Acknowledged";
  return message.status === "delivered" ? "Awaiting acknowledgement" : "Not acknowledged";
}

function Activity({ data, openTicket }) {
  const tickets = new Map(data.tickets.map((ticket) => [ticket.id, ticket]));
  const workerIds = new Set(data.workers.map((worker) => worker.worker_id));
  const relatedWorker = (report) => {
    const ticket = tickets.get(report.ticket_id);
    return [report.actor, ticket?.assignee, ticket?.designated_worker].find((id) => workerIds.has(id));
  };
  const reportItem = (report) => html`
    <li key=${`${report.ticket_id}:${report.at}:${report.actor}:${report.text}`}>
      <p>${report.text}</p>
      <div class="muted managed-report-meta">
        <span>${report.actor} · <time datetime=${new Date(report.at * 1000).toISOString()}>${reportTime.format(report.at * 1000)}</time></span>
        ${openTicket ? html`<button class="link" onClick=${() => openTicket(report.ticket_id)}>${report.ticket_id}</button>` : report.ticket_id}
      </div>
    </li>`;
  const work = data.workers.filter((worker) =>
    worker.activity.length || data.reports.some((report) => relatedWorker(report) === worker.worker_id));
  const otherReports = data.reports.filter((report) => !relatedWorker(report));
  const hasActivity = work.length || otherReports.length || data.messages.length;
  return html`
    <section class="panel managed-activity">
      <h2>Recent activity</h2>
      ${!hasActivity && html`<p class="muted">No recent activity.</p>`}
      <ul>
        ${work.map((worker) => {
          const reports = data.reports.filter((report) => relatedWorker(report) === worker.worker_id);
          return html`
            <li key=${worker.worker_id}>
              <details>
                <summary><strong>${worker.worker_id}</strong><span class="muted"> Work details</span></summary>
                <div class="managed-detail">
                  <h3>Tool activity</h3>
                  ${worker.activity.length ? html`<ul>${worker.activity.map((event) =>
                    html`<li>${event.tool ? html`<code>${event.tool}</code> · ` : null}${event.kind}</li>`)}</ul>`
                    : html`<p class="muted">${worker.probe === "unsupported" ? "Unavailable" : "No recent tool activity."}</p>`}
                  <p class="muted">Changed files: Unavailable</p>
                  ${reports.length > 0 && html`<h3>Ticket reports</h3><ul>${reports.map(reportItem)}</ul>`}
                </div>
              </details>
            </li>`;
        })}
        ${data.messages.map((message) => html`
          <li key=${message.id}>
            <div class="managed-activity-row">
              <strong>${message.source ?? "Sender unavailable"} → ${message.recipient}</strong>
              <span class="status tone-${statusTone(message.status)}">${label(message.status ?? message.state)}</span>
            </div>
            <p class="muted">${message.ticketId} · ${acknowledgementLabel(message)}</p>
            ${message.delivered && message.status !== "delivered" && html`<p class="muted">Delivery recorded</p>`}
          </li>`)}
        ${otherReports.map(reportItem)}
      </ul>
      ${hasActivity > 0 && html`<p class="muted managed-source-note">
        Older activity is unavailable.${data.messages.length > 0 && " Pull receipts are unavailable."}
      </p>`}
    </section>`;
}

function Team({ data, state, loadMore }) {
  return html`
    <section class="panel managed-team">
      <h2>Team status</h2>
      ${!data.workers.length && html`<p class="muted">No managed workers.</p>`}
      <ul>
        ${data.workers.map((worker) => html`
          <li key=${worker.worker_id}>
            <strong>${worker.worker_id}</strong>
            <p class="muted">${worker.harness} · ${worker.role}</p>
            <dl class="managed-facts">
              <div><dt>Process</dt><dd>${label(worker.process)}</dd></div>
              <div><dt>Presence</dt><dd>${label(worker.presence)}</dd></div>
              <div><dt>Job</dt><dd>${label(worker.job)}</dd></div>
            </dl>
            ${worker.workspace && html`<p class="muted">Workspace <code>${worker.workspace}</code></p>`}
          </li>`)}
      </ul>
      ${state.snapshot.next_cursor && html`
        <button disabled=${state.loadingWorkers || state.status === "refreshing"} onClick=${loadMore}>Load more workers</button>`}
    </section>`;
}

function BoardContext({ tickets, openBoard, openTicket }) {
  return html`
    <section class="panel managed-board">
      <h2>Board context</h2>
      ${tickets.length ? html`<ul>${tickets.map((ticket) => html`
        <li key=${ticket.id}>
          <div class="managed-activity-row"><code>${ticket.id}</code><span class="status">${label(ticket.state)}</span></div>
          ${openTicket ? html`<button class="link managed-ticket" onClick=${() => openTicket(ticket.id)}>${ticket.title}</button>` : ticket.title}
        </li>`)}</ul>` : html`<p class="muted">No tickets in this project.</p>`}
      ${openBoard && html`<button onClick=${openBoard}>Open Board</button>`}
    </section>`;
}

// App shares its controller. Standalone consumers can provide the same API and action slot.
export function ManagedView({ api, controller, log = [], onProjectChange, onOpenBoard, renderActions = noActions }) {
  const [dashboard] = useState(() => controller ?? createManagedDashboard({ api }));
  const [state, setState] = useState(dashboard.getState);
  useEffect(() => {
    const unsubscribe = dashboard.subscribe(setState);
    setState(dashboard.getState());
    dashboard.start();
    return unsubscribe;
  }, [dashboard]);
  useEffect(() => {
    onProjectChange?.(state.projectId);
  }, [state.projectId, onProjectChange]);
  const { projectId, snapshot, status } = state;
  const data = snapshot && projectActivity(snapshot, log);
  const openTicket = onOpenBoard && ((ticketId) => onOpenBoard(projectId, ticketId));
  return html`
    <div class="managed">
      <div class="managed-toolbar">
        ${state.projects.length > 0 && html`
          <label>Project
            <select aria-label="Project" value=${projectId ?? ""} onChange=${(event) => dashboard.selectProject(event.target.value)}>
              ${state.projects.map((project) => html`
                <option key=${project.project_id} value=${project.project_id}>${project.title} (${project.project_id})${project.archived ? " · archived" : ""}</option>`)}
            </select>
          </label>`}
        ${state.projectCursor && html`
          <button disabled=${state.loadingProjects} onClick=${dashboard.loadMoreProjects}>Load more projects</button>`}
        ${renderActions({ projectId, snapshot, refresh: dashboard.refresh, refreshProjects: dashboard.refreshProjects, selectProject: dashboard.selectProject })}
      </div>
      ${state.stream === "reconnecting" && html`<p role="status" class="muted">Reconnecting to the relay…</p>`}
      ${status === "error" && html`<p role="alert" class="error">${state.error} <button onClick=${dashboard.retry}>Retry</button></p>`}
      ${status === "unavailable" && html`<p class="panel">Managed projects are unavailable in this relay session.</p>`}
      ${status === "empty" && html`<p class="panel">No managed projects yet.</p>`}
      ${(status === "idle" || status === "loading") && html`<p class="panel muted" role="status">Loading ${projectId ? "project" : "projects"}…</p>`}
      ${data && html`
        <div class="managed-grid" key=${projectId}>
          <${Activity} data=${data} openTicket=${openTicket} />
          <div class="managed-context">
            <${Team} data=${data} state=${state} loadMore=${dashboard.loadMoreWorkers} />
            <${BoardContext} tickets=${data.tickets} openTicket=${openTicket}
              openBoard=${onOpenBoard && (() => onOpenBoard(projectId))} />
          </div>
        </div>`}
    </div>`;
}
