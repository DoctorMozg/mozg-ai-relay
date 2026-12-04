// The board panel: projects and access, task columns, and a drawer with the user's actions.
import { html, useCallback, useEffect, useLayoutEffect, useRef, useState } from "./preact-htm.module.js";
import { accessOf, boardColumns, clockTime } from "./view.js";

const STATES = ["open", "in_progress", "review", "done", "cancelled"];
const ACCESS = ["none", "read", "write"];

function useBoard(api) {
  const [error, setError] = useState(null);
  const act = useCallback(
    async (action, args = {}) => {
      try {
        const result = await api(`/api/ext/board/${action}`, args);
        setError(null);
        return result;
      } catch (e) {
        setError(e.message);
        return null;
      }
    },
    [api],
  );
  return { act, error };
}

function NewProject({ act }) {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [title, setTitle] = useState("");
  const [access, setAccess] = useState("none");
  if (!open) return html`<button onClick=${() => setOpen(true)}>New project…</button>`;
  const create = async (e) => {
    e.preventDefault();
    const args = { name: name.trim(), default_access: access };
    if (title.trim()) args.title = title.trim();
    if (await act("create_project", args)) {
      setOpen(false);
      setName("");
      setTitle("");
    }
  };
  return html`
    <form class="row new-project" onSubmit=${create}>
      <input aria-label="Project name" placeholder="name, e.g. web" value=${name} onInput=${(e) => setName(e.target.value)} />
      <input aria-label="Project title" placeholder="title" value=${title} onInput=${(e) => setTitle(e.target.value)} />
      <select aria-label="Default access" value=${access} onChange=${(e) => setAccess(e.target.value)}>
        ${ACCESS.map((a) => html`<option value=${a}>agents: ${a}</option>`)}
      </select>
      <button type="submit" disabled=${!name.trim()}>Create</button>
      <button type="button" onClick=${() => setOpen(false)}>Cancel</button>
    </form>`;
}

function AccessPanel({ project, agents, act }) {
  return html`
    <details class="panel access">
      <summary>Access to ${project.name}${project.archived ? " (archived)" : ""}</summary>
      <div class="row">
        <label>default
          <select value=${project.default_access}
            onChange=${(e) => act("set_access", { project: project.name, access: e.target.value })}>
            ${ACCESS.map((a) => html`<option value=${a}>${a}</option>`)}
          </select>
        </label>
        ${!project.archived && html`
          <button onClick=${() => act("archive_project", { name: project.name })}>Archive</button>`}
      </div>
      <ul class="grants">
        ${agents.map((a) => html`
          <li key=${a.name} class="row">
            <span>${a.name} <span class="muted">${a.label}</span></span>
            <span class="muted">now ${accessOf(project, a.name)}</span>
            <select aria-label=${`Access for ${a.name}`} value=${project.grants[a.name] ?? "inherit"}
              onChange=${(e) => act("set_access", { project: project.name, agent: a.name, access: e.target.value })}>
              <option value="inherit">inherit</option>
              ${ACCESS.map((x) => html`<option value=${x}>${x}</option>`)}
            </select>
          </li>`)}
      </ul>
    </details>`;
}

function Card({ task, onOpen }) {
  const waits = task.state === "open" && !task.ready;
  return html`
    <li>
      <button class="card plain" data-ticket=${task.id} onClick=${(event) => onOpen(task.id, event.currentTarget)}>
        <span class="row"><code>${task.id}</code><span class="muted">p${task.priority}</span></span>
        <span class="title">${task.title}</span>
        <span class="row">
          <span class="muted">${task.assignee ?? ""}</span>
          ${task.ready && html`<span class="tag tone-ok">ready</span>`}
          ${waits && html`<span class="tag tone-warn">waits</span>`}
        </span>
      </button>
    </li>`;
}

function Drawer({ id, projectId, api, agents, act, tick, onClose, entryFocus }) {
  const [result, setResult] = useState(null);
  const [priorityDraft, setPriorityDraft] = useState(null);
  const [reason, setReason] = useState("");
  const [changingArchive, setChangingArchive] = useState(false);
  const heading = useRef(null);
  const needsFocus = useRef(true);
  useEffect(() => {
    let current = true;
    api("/api/ext/board/task", { id }).then((detail) => {
      if (!current) return;
      if (detail.task?.id !== id || detail.task.project !== projectId) {
        setResult({ missing: true });
        return;
      }
      setResult({ detail });
    }, (error) => {
      if (current) setResult(error.status === 404 || error.code === "not_found"
        ? { missing: true }
        : { error: error.message });
    });
    return () => { current = false; };
  }, [api, id, projectId, tick]);
  const missing = result?.missing;
  const detail = !missing && result?.detail;
  const t = detail?.task;
  const priority = priorityDraft ?? String(t?.priority ?? "");
  const savePriority = async () => {
    if (await act("reprioritize", { id, priority: Number(priority) })) {
      setPriorityDraft((draft) => draft === priorityDraft ? null : draft);
    }
  };
  const settled = missing || Boolean(result);
  useLayoutEffect(() => {
    if (!settled) return;
    const focus = document.activeElement;
    if (focus === document.body || (needsFocus.current && focus === entryFocus)) heading.current?.focus();
    needsFocus.current = false;
  }, [settled, missing, entryFocus]);
  const title = t
    ? `${id} · ${t.state.replace("_", " ")}${t.archived ? " · archived" : ""}`
    : `Ticket ${id}${missing ? " is unavailable" : ""}`;
  const changeArchive = async () => {
    setChangingArchive(true);
    await act(t.archived ? "restore_task" : "archive_task", { id });
    setChangingArchive(false);
  };
  return html`
    <aside class="panel drawer" aria-label=${`Task ${id}`} aria-busy=${!settled}>
      <div class="row">
        <h2 ref=${heading} tabIndex="-1">${title}</h2>
        <button onClick=${() => onClose(!missing)}>Close</button>
      </div>
      ${!settled && html`<p role="status" class="muted">Loading ticket…</p>`}
      ${result?.error && !missing && html`<p role="alert" class="error">${result.error}</p>`}
      ${detail && html`
      <div>
      <h3>${t.title}</h3>
      <p class="muted">by ${t.creator}${t.assignee ? `, held by ${t.assignee}` : ""}</p>
      ${detail.deps.length > 0 && html`
        <p>depends on ${detail.deps.map((d) => html`<code key=${d.id}>${d.id}</code> (${d.state}) `)}</p>`}
      <p><b>Acceptance:</b> ${t.acceptance}</p>
      <pre class="body">${t.body}</pre>
      ${!t.archived && html`
        <div class="actions">
          ${t.state === "review" && html`<button class="approve" onClick=${() => act("approve", { id })}>Approve</button>`}
          <select aria-label="Move to" value=${t.state} onChange=${(e) => act("move", { id, state: e.target.value })}>
            ${STATES.map((s) => html`<option value=${s}>${s.replace("_", " ")}</option>`)}
          </select>
          <select aria-label="Holder" value=${t.assignee ?? ""}
            onChange=${(e) => act("reassign", e.target.value ? { id, agent: e.target.value } : { id })}>
            <option value="">nobody</option>
            ${agents.map((a) => html`<option value=${a.name}>${a.name}</option>`)}
          </select>
        </div>
        <div class="actions">
          <input type="number" min="-100" max="100" aria-label="Priority" value=${priority}
            onInput=${(e) => setPriorityDraft(e.target.value)} />
          <button onClick=${savePriority}>Set priority</button>
        </div>
        ${t.state !== "cancelled" && html`
          <div class="actions">
            <input aria-label="Cancel reason" placeholder="reason" value=${reason} onInput=${(e) => setReason(e.target.value)} />
            <button class="deny" onClick=${() => act("cancel", reason.trim() ? { id, reason: reason.trim() } : { id })}>Cancel task</button>
          </div>`}`}
      ${(t.archived || t.state === "done" || t.state === "cancelled") && html`
        <div class="actions">
          <button disabled=${changingArchive} onClick=${changeArchive}>${t.archived ? "Restore task" : "Archive task"}</button>
        </div>`}
      <h3>Events</h3>
      <ul class="events">
        ${detail.events.map((e, i) => html`
          <li key=${i}><span class="muted">${clockTime(new Date(e.at * 1000).toISOString())}</span>
            ${" "}<b>${e.actor}</b> ${e.kind}${e.note ? `: ${e.note}` : ""}</li>`)}
      </ul>
      </div>`}
    </aside>`;
}

export function Board({ api, agents, tick, commentTick = 0, target }) {
  const { act, error } = useBoard(api);
  const [view, setView] = useState(null);
  const [selection, setSelection] = useState({ id: target?.projectId ?? "", scoped: Boolean(target?.projectId) });
  const [openTicket, setOpenTicket] = useState(target?.ticketId ? target : null);
  const [cancelled, setCancelled] = useState(false);
  const [archived, setArchived] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const board = useRef(null);
  const toolbar = useRef(null);
  const picker = useRef(null);
  const current = view?.projects.find((p) => p.name === selection.id) ?? (selection.scoped ? null : view?.projects[0]);
  const archiveProject = archived ? current?.name ?? "" : null;
  useEffect(() => {
    let pending = true;
    const args = archived ? { archived: true, project: archiveProject || undefined } : {};
    act("overview", args).then((r) => { if (pending && r) setView({ ...r, archiveProject }); });
    return () => { pending = false; };
  }, [act, archived, archiveProject, tick]);
  const missingProject = Boolean(view && selection.scoped && !current);
  const loaded = view?.archiveProject === archiveProject;
  const columns = current && loaded ? boardColumns(view.tasks, current.name, { cancelled: archived || cancelled }) : {};
  const openId = openTicket?.projectId === current?.name ? openTicket?.ticketId : null;
  const loadMore = async () => {
    setLoadingMore(true);
    const next = await act("overview", { archived: true, project: archiveProject, after: view.next_cursor });
    if (next) {
      setView((latest) => latest === view ? { ...latest, tasks: [...latest.tasks, ...next.tasks], next_cursor: next.next_cursor } : latest);
    }
    setLoadingMore(false);
  };
  useLayoutEffect(() => {
    if (target?.projectId) toolbar.current?.focus();
  }, []);
  useLayoutEffect(() => {
    if (missingProject && document.activeElement === document.body) toolbar.current?.focus();
  }, [missingProject]);
  const closeDrawer = (restoreCard) => {
    setOpenTicket(null);
    const card = restoreCard && [...board.current.querySelectorAll("button[data-ticket]")]
      .find((button) => button.dataset.ticket === openId);
    (card || picker.current || toolbar.current)?.focus();
  };
  return html`
    <div class="board" ref=${board}>
      <div class="row toolbar" role="group" aria-label="Board controls" tabIndex="-1" ref=${toolbar}>
        ${!loaded && !error && html`<span role="status" class="muted">Loading Board…</span>`}
        ${view?.projects.length > 0 && html`
          <select ref=${picker} aria-label="Project" value=${current?.name ?? ""} onChange=${(event) => {
            setSelection({ id: event.target.value, scoped: false });
            setOpenTicket(null);
          }}>
            ${missingProject && html`<option value="" disabled>Choose a project</option>`}
            ${view.projects.map((p) => html`<option value=${p.name}>${p.title} (${p.name})</option>`)}
          </select>`}
        ${view && html`
          ${!archived && html`<label><input type="checkbox" checked=${cancelled} onChange=${(e) => setCancelled(e.target.checked)} /> cancelled</label>`}
          <button aria-pressed=${archived} disabled=${!current} onClick=${() => {
            setArchived(!archived);
            setOpenTicket(null);
          }}>Archived</button>
          <${NewProject} act=${act} />`}
      </div>
      ${error && html`<p class="banner error" role="alert">${error}</p>`}
      ${missingProject && html`<p role="status" class="muted">Project ${selection.id} is unavailable.</p>`}
      ${view && !current && !missingProject && html`<p class="muted">No projects yet. Agents can only post to projects you create.</p>`}
      ${current && html`<${AccessPanel} project=${current} agents=${agents} act=${act} />`}
      ${archived && current && loaded && !view.tasks.length && html`<p class="muted">No archived tasks.</p>`}
      <div class="board-body">
        <div class="columns">
          ${Object.entries(columns).filter(([state]) => !archived || state === "done" || state === "cancelled").map(([state, tasks]) => html`
            <section class="panel column" key=${state}>
              <h2>${state.replace("_", " ")} <span class="count">${tasks.length}</span></h2>
              <ul>${tasks.map((t) => html`<${Card} key=${t.id} task=${t}
                onOpen=${(ticketId, entryFocus) => setOpenTicket({ projectId: current.name, ticketId, entryFocus })} />`)}</ul>
            </section>`)}
        </div>
        ${openId && html`<${Drawer} key=${openId} id=${openId} projectId=${current.name}
          api=${api} agents=${agents} act=${act} tick=${tick + commentTick} onClose=${closeDrawer}
          entryFocus=${openTicket.entryFocus ?? toolbar.current} />`}
      </div>
      ${archived && loaded && view.next_cursor && html`
        <button disabled=${loadingMore} onClick=${loadMore}>Load more archived tasks</button>`}
    </div>`;
}
