// The board panel: projects, task columns, and the operator's task drawer.
import { ActionToolbar, IconAction, SidePanel } from "./actions.js";
import { AddItemLink, ItemLinks } from "./item_links.js";
import { html, useCallback, useEffect, useLayoutEffect, useRef, useState } from "./preact-htm.module.js";
import { boardColumns, clockTime } from "./view.js";

const STATES = ["open", "in_progress", "review", "done", "cancelled"];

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

function NewProject({ act, onCreate }) {
  const [name, setName] = useState("");
  const [title, setTitle] = useState("");
  const [zone, setZone] = useState("");
  const create = async (e) => {
    e.preventDefault();
    const args = { name: name.trim(), zone: zone.trim() };
    if (title.trim()) args.title = title.trim();
    if (await act("create_project", args)) onCreate();
  };
  return html`
    <form class="action-fields" onSubmit=${create}>
      <label>Project name<input placeholder="e.g. web" required value=${name} onInput=${(e) => setName(e.target.value)} /></label>
      <label>Project title<input value=${title} onInput=${(e) => setTitle(e.target.value)} /></label>
      <label>Trust zone<input placeholder="e.g. company-a" value=${zone}
        onInput=${(e) => setZone(e.target.value)} required /></label>
      <button type="submit" disabled=${!name.trim() || !zone.trim()}>Create</button>
    </form>`;
}

function Card({ task, workerName, selected, onOpen }) {
  const waits = task.state === "open" && !task.ready;
  const holder = task.assignee ?? task.designated_worker;
  return html`
    <li>
      <button class="card plain" data-ticket=${task.id} aria-expanded=${selected} onClick=${(event) => onOpen(task.id, event.currentTarget)}>
        <span class="row"><code>${task.id}</code><span class="muted">p${task.priority}</span></span>
        <span class="title">${task.title}</span>
        <span class="row">
          <span class="muted" title=${holder}>${holder ? workerName(holder) : ""}</span>
          ${task.ready && html`<span class="tag tone-ok">ready</span>`}
          ${waits && html`<span class="tag tone-warn">waits</span>`}
        </span>
      </button>
    </li>`;
}

function Watchers({ id, watchers, candidates, workerName, act }) {
  const [draft, setDraft] = useState("");
  const [changing, setChanging] = useState(false);
  const remaining = candidates.filter((candidate) => !watchers.includes(candidate));
  const selected = remaining.includes(draft) ? draft : "";
  const change = async (watcher, watching) => {
    setChanging(true);
    try {
      if (await act("watch", { id, watcher, watching }) && watching) setDraft("");
    } finally {
      setChanging(false);
    }
  };
  return html`
    <section aria-label="Watchers">
      <h3>Watchers</h3>
      ${watchers.length > 0 && html`<ul>${watchers.map((watcher) => html`
        <li key=${watcher}>${workerName(watcher)} ${" "}
          <button type="button" disabled=${changing} aria-label=${`Remove ${workerName(watcher)} as watcher`}
            onClick=${() => change(watcher, false)}>Remove</button>
        </li>`)}</ul>`}
      ${remaining.length > 0 && html`<form class="action-fields" onSubmit=${(event) => {
        event.preventDefault();
        if (selected) change(selected, true);
      }}>
        <label>Add watcher<select value=${selected} onChange=${(event) => setDraft(event.target.value)}>
          <option value="">Select an agent</option>
          ${remaining.map((watcher) => html`<option key=${watcher} value=${watcher}>${workerName(watcher)}</option>`)}
        </select></label>
        <button type="submit" disabled=${!selected || changing}>Add watcher</button>
      </form>`}
    </section>`;
}

function TestHandoffEvidence({ handoff, workerName }) {
  const report = handoff.test_report ?? handoff.green_report;
  const implementation = handoff.role === "implementation";
  return html`
    <section aria-label="Test handoff">
      <h3>Test handoff</h3>
      <p>Test writer <strong>${workerName(handoff.test_writer)}</strong></p>
      <p>Base commit <code>${handoff.base_commit}</code></p>
      ${implementation && html`
        ${!handoff.review_panel && html`<p>Reviewer <strong>${workerName(handoff.reviewer)}</strong></p>`}
        <p>Coder paths <code>${handoff.owned_paths.join(", ")}</code></p>
        ${handoff.requests.length > 0 && html`<ul>
          ${handoff.requests.map((request) => html`<li key=${request.request_id}>
            ${request.expected_behavior}
            <span class="muted"> · ${request.test_ticket ?? "Awaiting linked test ticket"}</span>
          </li>`)}
        </ul>`}`}
      ${report ? html`
        <p><strong>${report.result?.toUpperCase() ?? "GREEN"}</strong> reported by ${workerName(report.actor)}</p>
        <p><code>${report.commit ?? report.commit_id}</code></p>
        <pre class="body">${report.command}</pre>
        <pre class="body">${report.details}</pre>
      ` : html`<p class="muted">Waiting for ${implementation ? "GREEN evidence" : "the test writer's report"}.</p>`}
      ${handoff.red_exception && html`<p><strong>Recorded RED exception</strong> ${handoff.red_exception}</p>`}
    </section>`;
}

function ReviewPanel({ panel, workerName }) {
  const { reviewers, current, history } = panel;
  return html`
    <section aria-label="Review panel">
      <h3>Review panel</h3>
      <p>Reviewers <strong>${reviewers.map(workerName).join(", ")}</strong></p>
      ${current ? html`
        <p role="status">
          <strong>${reviewers.length - current.pending.length} of ${reviewers.length} verdicts submitted</strong>
          ${current.pending.length > 0 && html`<br /><span>Waiting for ${current.pending.map(workerName).join(", ")}</span>`}
        </p>
        <p>Pinned candidate</p>
        <pre class="body">${current.candidate_commit}</pre>
      ` : history.length === 0 && html`<p class="muted">Waiting for a candidate.</p>`}
      ${history.map((round, index) => html`
        <details key=${round.id} open=${index === 0}>
          <summary>
            <strong class=${round.outcome === "approve" ? "tone-ok" : "tone-bad"}>
              ${round.outcome === "approve" ? "All reviewers passed" : "Changes requested"}
            </strong>
            <code>${round.candidate_commit.slice(0, 12)}</code>
          </summary>
          <pre class="body">${round.candidate_commit}</pre>
          <ul class="events">
            ${round.verdicts.map((verdict) => html`<li key=${verdict.reviewer}>
              <b>${workerName(verdict.reviewer)}</b>${" "}
              <strong class=${verdict.decision === "approve" ? "tone-ok" : "tone-bad"}>
                ${verdict.decision === "approve" ? "PASS" : "REJECT"}
              </strong>
              <pre class="body">${verdict.note}</pre>
            </li>`)}
          </ul>
        </details>`)}
    </section>`;
}

function RedExceptionForm({ id, commit, act, onRecorded }) {
  const [reason, setReason] = useState("");
  const [saving, setSaving] = useState(false);
  async function record(event) {
    event.preventDefault();
    const text = reason.trim();
    if (saving || !text) return;
    setSaving(true);
    try {
      if (await act("allow_red_exception", { id, commit, reason: text })) onRecorded();
    } finally {
      setSaving(false);
    }
  }
  return html`
    <form class="action-fields" onSubmit=${record}>
      <label>RED exception reason
        <textarea aria-label="RED exception reason" value=${reason} required maxlength="2000"
          onInput=${(event) => setReason(event.currentTarget.value)}></textarea>
      </label>
      <button type="submit" disabled=${saving || !reason.trim()}>Record RED exception</button>
    </form>`;
}

function Drawer({ id, projectId, api, candidates, workerName, managed, act, tick, onClose, entryFocus, onOpenTicket, onOpenNote, projectWritable }) {
  const [result, setResult] = useState(null);
  const [detailRefresh, setDetailRefresh] = useState(0);
  const [priorityDraft, setPriorityDraft] = useState(null);
  const [reason, setReason] = useState("");
  const [changingArchive, setChangingArchive] = useState(false);
  const [action, setAction] = useState(null);
  const heading = useRef(null);
  const linkButton = useRef(null);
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
  }, [api, id, projectId, tick, detailRefresh]);
  const missing = result?.missing;
  const detail = !missing && result?.detail;
  const t = detail?.task;
  const handoff = detail?.test_handoff;
  const requiresReviewer = handoff?.role === "implementation";
  const availableStates = STATES.filter((state) => state !== "done" || !requiresReviewer || t?.state === "done");
  const canRecordRedException = projectWritable && t?.state === "review"
    && handoff?.role === "red" && handoff.test_report && !handoff.red_exception;
  const holder = t?.assignee ?? t?.designated_worker ?? "";
  const canAssign = t && !t.archived && (!managed || ["open", "in_progress", "review"].includes(t.state));
  const canArchive = t && (t.archived || t.state === "done" || t.state === "cancelled");
  const actionId = `ticket-actions-${id}`;
  const toggleAction = (next) => setAction((current) => current === next ? null : next);
  async function addLink(link) {
    const { links } = await api("/api/ext/board/add_links", { id, links: [link] });
    setResult((current) => current?.detail ? {
      detail: { ...current.detail, task: { ...current.detail.task, links } },
    } : current);
    setDetailRefresh((current) => current + 1);
    setAction((current) => current === "link" ? null : current);
    if (document.activeElement?.closest('form[aria-label="Add link"]')) linkButton.current?.focus();
  }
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
    <${SidePanel} className="drawer" label=${`Task ${id}`} title=${title} headingRef=${heading}
      onClose=${() => onClose(!missing)} busy=${!settled}>
      ${!settled && html`<p role="status" class="muted">Loading ticket…</p>`}
      ${result?.error && !missing && html`<p role="alert" class="error">${result.error}</p>`}
      ${detail && html`
      <${ActionToolbar} label="Ticket actions">
        ${canAssign && html`<${IconAction} icon="assignment" label="Assignment"
          expanded=${action === "assignment"} controls=${actionId} onClick=${() => toggleAction("assignment")} />`}
        ${!t.archived && html`
          <${IconAction} icon="status" label="Status"
            expanded=${action === "status"} controls=${actionId} onClick=${() => toggleAction("status")} />
          <${IconAction} icon="priority" label="Priority"
            expanded=${action === "priority"} controls=${actionId} onClick=${() => toggleAction("priority")} />`}
        ${projectWritable && !t.archived && html`<${IconAction} icon="link" label="Add link"
          expanded=${action === "link"} controls=${actionId} onClick=${(event) => {
            linkButton.current = event.currentTarget;
            toggleAction("link");
          }} />`}
        <${IconAction} icon="more" label="More actions" iconOnly
          expanded=${action === "more"} controls=${actionId} onClick=${() => toggleAction("more")} />
      <//>
      <div id=${actionId}>
        ${action === "assignment" && canAssign && html`<div class="action-fields">
          <label>Holder<select aria-label="Holder" value=${holder}
            onChange=${(e) => act("reassign", e.target.value ? { id, agent: e.target.value } : { id })}>
            <option value="">nobody</option>
            ${holder && !candidates.includes(holder) && html`<option value=${holder} disabled>${workerName(holder)}</option>`}
            ${candidates.map((worker) => html`<option key=${worker} value=${worker}>${workerName(worker)}</option>`)}
          </select></label>
        </div>`}
        ${action === "status" && !t.archived && html`<div class="action-fields">
          <label>Move to<select aria-label="Move to" value=${t.state} onChange=${(e) => act("move", { id, state: e.target.value })}>
            ${availableStates.map((state) => html`<option key=${state} value=${state}>${state.replace("_", " ")}</option>`)}
          </select></label>
          ${t.state === "review" && !requiresReviewer && html`<button type="button" class="approve" onClick=${() => act("approve", { id })}>Approve</button>`}
          ${canRecordRedException && html`<${RedExceptionForm} key=${handoff.test_report.commit}
            id=${id} commit=${handoff.test_report.commit} act=${act} onRecorded=${() => {
              setDetailRefresh((current) => current + 1);
              heading.current?.focus();
            }} />`}
        </div>`}
        ${action === "priority" && !t.archived && html`<form class="action-fields"
          onSubmit=${(event) => { event.preventDefault(); savePriority(); }}>
          <label>Priority
            <input aria-label="Priority" type="number" min="-100" max="100" required value=${priority}
              onInput=${(e) => setPriorityDraft(e.target.value)} />
          </label>
          <button type="submit">Set priority</button>
        </form>`}
        ${action === "link" && projectWritable && !t.archived && html`<${AddItemLink} onAdd=${addLink} />`}
        ${action === "more" && html`<div class="action-fields">
          ${canArchive && html`<button type="button" disabled=${changingArchive} onClick=${changeArchive}>
            ${t.archived ? "Restore task" : "Archive task"}
          </button>`}
          ${!t.archived && t.state !== "cancelled" && html`
            <label>Cancel reason<input value=${reason} onInput=${(e) => setReason(e.target.value)} /></label>
            <button type="button" class="deny"
              onClick=${() => act("cancel", reason.trim() ? { id, reason: reason.trim() } : { id })}>Cancel task</button>`}
        </div>`}
      </div>
      <h3>${t.title}</h3>
      <p class="muted">by ${t.creator}${holder ? `, ${t.assignee ? "held by" : "designated for"} ${workerName(holder)}` : ""}</p>
      ${detail.deps.length > 0 && html`
        <p>depends on ${detail.deps.map((d) => html`<code key=${d.id}>${d.id}</code> (${d.state}) `)}</p>`}
      <p><b>Acceptance:</b> ${t.acceptance}</p>
      <pre class="body">${t.body}</pre>
      ${handoff && html`<${TestHandoffEvidence} handoff=${handoff} workerName=${workerName} />`}
      ${handoff?.review_panel && html`<${ReviewPanel} panel=${handoff.review_panel} workerName=${workerName} />`}
      <${ItemLinks} links=${t.links} onOpenTicket=${onOpenTicket}
        onOpenNote=${onOpenNote && ((noteId) => onOpenNote(projectId, noteId))} />
      ${detail.watchers && html`<${Watchers} id=${id} watchers=${detail.watchers}
        candidates=${detail.watcher_candidates} workerName=${workerName} act=${act} />`}
      <h3>Events</h3>
      <ul class="events">
        ${detail.events.map((e, i) => html`
          <li key=${i}><span class="muted">${clockTime(new Date(e.at * 1000).toISOString())}</span>
            ${" "}<b title=${e.actor}>${workerName(e.actor)}</b> ${e.kind}${e.note ? `: ${e.note}` : ""}</li>`)}
      </ul>
      `}
    <//>`;
}

export function Board({ api, agents, tick, commentTick = 0, target, onOpenNote }) {
  const { act, error } = useBoard(api);
  const [view, setView] = useState(null);
  const [selection, setSelection] = useState({ id: target?.projectId ?? "", scoped: Boolean(target?.projectId) });
  const [openTicket, setOpenTicket] = useState(target?.ticketId ? target : null);
  const [cancelled, setCancelled] = useState(false);
  const [archived, setArchived] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [archivingDone, setArchivingDone] = useState(false);
  const [archiveResult, setArchiveResult] = useState(null);
  const [projectPanel, setProjectPanel] = useState(null);
  const board = useRef(null);
  const toolbar = useRef(null);
  const picker = useRef(null);
  const panelHeading = useRef(null);
  const panelTrigger = useRef(null);
  const current = view?.projects.find((p) => p.name === selection.id) ?? (selection.scoped ? null : view?.projects[0]);
  const workers = current?.workers;
  const managed = Array.isArray(workers);
  const names = new Map((workers ?? []).map((worker) => [
    worker.id, workers.some((peer) => peer.id !== worker.id && peer.role === worker.role)
      ? `${worker.role} (${worker.slot})`
      : worker.role,
  ]));
  const workerName = (id) => names.get(id) || id;
  const candidates = managed
    ? workers.filter(({ assignable }) => assignable).map(({ id }) => id)
    : agents.filter((agent) => agent.zone === current?.zone && agent.tools !== "read_only" && !agent.name.startsWith("mzr-"))
      .map(({ name }) => name);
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
  async function archiveDone() {
    const project = current.name;
    setArchiveResult(null);
    setArchivingDone(true);
    try {
      const result = await act("archive_done", { project });
      if (result) setArchiveResult({ project, text: result.text });
    } finally {
      setArchivingDone(false);
    }
  }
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
  useLayoutEffect(() => {
    if (projectPanel) panelHeading.current?.focus();
  }, [projectPanel]);
  const closeDrawer = (restoreCard) => {
    setOpenTicket(null);
    const card = restoreCard && [...board.current.querySelectorAll("button[data-ticket]")]
      .find((button) => button.dataset.ticket === openId);
    (card || picker.current || toolbar.current)?.focus();
  };
  function closeProjectPanel(restore = true) {
    setProjectPanel(null);
    const trigger = restore && panelTrigger.current?.isConnected ? panelTrigger.current : null;
    (trigger || picker.current || toolbar.current)?.focus();
  }
  function toggleProjectPanel(next, trigger) {
    if (projectPanel === next) {
      closeProjectPanel();
      return;
    }
    panelTrigger.current = trigger;
    setOpenTicket(null);
    setProjectPanel(next);
  }
  function openCard(ticketId, entryFocus) {
    if (ticketId === openId) {
      closeDrawer(true);
      return;
    }
    setProjectPanel(null);
    setOpenTicket({ projectId: current.name, ticketId, entryFocus });
  }
  function openLinkedTicket(ticketId, entryFocus) {
    if (ticketId !== openId) openCard(ticketId, entryFocus);
  }
  const projectPanelTitle = { create: "New project", filter: "Board filters", more: "Project actions" }[projectPanel];
  return html`
    <div class="board" ref=${board}>
      <div class="row toolbar" role="group" aria-label="Board controls" tabIndex="-1" ref=${toolbar}>
        ${!loaded && !error && html`<span role="status" class="muted">Loading Board…</span>`}
        ${view?.projects.length > 0 && html`
          <select ref=${picker} aria-label="Project" value=${current?.name ?? ""} onChange=${(event) => {
            setSelection({ id: event.target.value, scoped: false });
            setOpenTicket(null);
            setProjectPanel(null);
          }}>
            ${missingProject && html`<option value="" disabled>Choose a project</option>`}
            ${view.projects.map((p) => html`<option value=${p.name}>${p.title} (${p.name})</option>`)}
          </select>`}
        ${view && html`<${ActionToolbar} label="Board actions">
          <${IconAction} icon="add" label="New project" expanded=${projectPanel === "create"}
            onClick=${(event) => toggleProjectPanel("create", event.currentTarget)} />
          <${IconAction} icon="archive" label="Archived" pressed=${archived} disabled=${!current} onClick=${() => {
            setArchived(!archived);
            setOpenTicket(null);
            setProjectPanel(null);
          }} />
          ${current && !archived && html`<${IconAction} icon="filter" label="Filters" expanded=${projectPanel === "filter"}
            onClick=${(event) => toggleProjectPanel("filter", event.currentTarget)} />`}
          ${current && !current.archived && html`<${IconAction} icon="more" label="More project actions" iconOnly
            expanded=${projectPanel === "more"} onClick=${(event) => toggleProjectPanel("more", event.currentTarget)} />`}
        <//>`}
      </div>
      ${error && html`<p class="banner error" role="alert">${error}</p>`}
      ${archiveResult && archiveResult.project === current?.name && html`
        <p class="muted" role="status">${archiveResult.text}</p>`}
      ${missingProject && html`<p role="status" class="muted">Project ${selection.id} is unavailable.</p>`}
      ${view && !current && !missingProject && html`<p class="muted">No projects yet. Agents can only post to projects you create.</p>`}
      ${current && html`<div class="row">
        <span>Trust zone <code>${current.zone}</code></span>
        ${current.archived && html`<span class="muted">Archived project</span>`}
      </div>`}
      ${archived && current && loaded && !view.tasks.length && html`<p class="muted">No archived tasks.</p>`}
      <div class="board-body">
        <div class="columns">
          ${Object.entries(columns).filter(([state]) => !archived || state === "done" || state === "cancelled").map(([state, tasks]) => html`
            <section class="panel column" key=${state}>
              <h2>${state.replace("_", " ")} <span class="count">${tasks.length}</span></h2>
              <ul>${tasks.map((t) => html`<${Card} key=${t.id} task=${t} workerName=${workerName}
                selected=${openId === t.id} onOpen=${openCard} />`)}</ul>
            </section>`)}
        </div>
        ${openId && html`<${Drawer} key=${openId} id=${openId} projectId=${current.name}
          api=${api} candidates=${candidates} workerName=${workerName} managed=${managed}
          act=${act} tick=${tick + commentTick} onClose=${closeDrawer}
          entryFocus=${openTicket.entryFocus ?? toolbar.current}
          onOpenTicket=${openLinkedTicket} onOpenNote=${onOpenNote} projectWritable=${!current.archived} />`}
        ${projectPanel && html`<${SidePanel} className="drawer" label=${projectPanelTitle} title=${projectPanelTitle}
          headingRef=${panelHeading} onClose=${closeProjectPanel}>
          ${projectPanel === "create" && html`<${NewProject} act=${act} onCreate=${closeProjectPanel} />`}
          ${projectPanel === "filter" && html`<div class="action-fields">
            <label class="action-check"><input type="checkbox" checked=${cancelled}
              onChange=${(event) => setCancelled(event.currentTarget.checked)} /> Show cancelled tasks</label>
          </div>`}
          ${projectPanel === "more" && current && !current.archived && html`<div class="action-fields">
            <button type="button" disabled=${archivingDone || archived || !columns.done?.length}
              onClick=${archiveDone}>Archive all done</button>
            <button type="button" onClick=${async () => {
              if (await act("archive_project", { name: current.name })) closeProjectPanel(false);
            }}>Archive project</button>
          </div>`}
        <//>`}
      </div>
      ${archived && loaded && view.next_cursor && html`
        <button disabled=${loadingMore} onClick=${loadMore}>Load more archived tasks</button>`}
    </div>`;
}
