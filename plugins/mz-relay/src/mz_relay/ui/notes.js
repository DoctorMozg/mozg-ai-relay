// Searchable project notes, with a side panel for reading and editing the log.
import { ActionToolbar, IconAction, SidePanel } from "./actions.js";
import { AddItemLink, ItemLinks } from "./item_links.js";
import { html, useCallback, useEffect, useLayoutEffect, useRef, useState } from "./preact-htm.module.js";
import { clockTime } from "./view.js";

function NoteForm({ projectId, projects, saving, onAdd }) {
  const [project, setProject] = useState(projectId ?? "");
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const destination = projectId || project;
  return html`
    <form class="action-fields" onSubmit=${(event) => {
      event.preventDefault();
      onAdd({ project: destination, title, body });
    }}>
      ${!projectId && html`<label>Note project
        <select required value=${project} onChange=${(event) => setProject(event.currentTarget.value)}>
          <option value="">Choose a project</option>
          ${projects.map((name) => html`<option key=${name} value=${name}>${name}</option>`)}
        </select>
      </label>`}
      <label>Note title
        <input maxLength="200" required value=${title} onInput=${(event) => setTitle(event.currentTarget.value)} />
      </label>
      <label>Note body
        <textarea maxLength="8000" rows="6" required value=${body}
          onInput=${(event) => setBody(event.currentTarget.value)} />
      </label>
      <button type="submit" disabled=${saving || !destination || !title.trim() || !body.trim()}>Add note</button>
    </form>`;
}

function noteMeta(note, agentLabel) {
  return `${note.project} · ${agentLabel(note.author)} · ${clockTime(new Date(note.created_at * 1000).toISOString())}`;
}

function notePanel(id, project, linked) {
  return { kind: "note", id, project, linked };
}

function NoteCard({ note, selected, onOpen, agentLabel }) {
  const preview = note.body.trim().replace(/\s+/g, " ");
  return html`<li>
    <button type="button" class="note-card" data-note=${note.id} aria-expanded=${selected}
      onClick=${(event) => onOpen(note, event.currentTarget)}>
      <strong>${note.title}</strong>
      <span class="note-meta muted">${noteMeta(note, agentLabel)}</span>
      <span class="note-preview">${preview.length > 180 ? `${preview.slice(0, 180)}…` : preview}</span>
    </button>
  </li>`;
}

export function Notes({ api, tick, projectId, target, onOpenTicket, agentLabel = (id) => id }) {
  const [view, setView] = useState(null);
  const [error, setError] = useState(null);
  const [project, setProject] = useState(target?.projectId ?? "");
  const [query, setQuery] = useState("");
  const [again, setAgain] = useState(0);
  const [saving, setSaving] = useState(false);
  const [panel, setPanel] = useState(() => target && notePanel(target.noteId, target.projectId, true));
  const [fetched, setFetched] = useState(null);
  const [noteAction, setNoteAction] = useState(null);
  const heading = useRef(null);
  const list = useRef(null);
  const search = useRef(null);
  const entry = useRef(null);
  const linkButton = useRef(null);
  const activePanel = useRef(panel);
  const fromList = view?.notes.find((note) => note.id === panel?.id && note.project === panel.project);
  const fetchedSelection = fetched?.panel === panel ? fetched : null;
  const selected = fromList ?? fetchedSelection?.note;
  const creating = panel?.kind === "create";
  const hasView = Boolean(view);

  const call = useCallback((action, args) => (
    api(projectId ? `/api/managed/notes_${action}` : `/api/ext/notes/${action}`, args)
  ), [api, projectId]);
  useEffect(() => {
    let active = true;
    const args = {};
    if (projectId || project) args.project = projectId || project;
    if (query.trim()) args.query = query.trim();
    call("list", args).then((result) => {
      if (active) { setView(result); setError(null); }
    }, (failure) => { if (active) setError(failure.message); });
    return () => { active = false; };
  }, [call, tick, project, projectId, query, again]);

  useEffect(() => {
    if (!hasView || !panel?.linked || fromList) return;
    let active = true;
    const { id, project } = panel;
    call("list", { id, project }).then(({ notes }) => {
      if (active) setFetched({ panel, note: notes.find((note) => note.id === id && note.project === project) });
    }, (failure) => {
      if (active) setFetched({ panel, error: failure.message });
    });
    return () => { active = false; };
  }, [call, hasView, panel, fromList, tick, again]);

  useLayoutEffect(() => {
    activePanel.current = panel;
    if (panel) heading.current?.focus();
  }, [panel, hasView]);
  useLayoutEffect(() => {
    if (panel?.kind !== "note" || panel.linked || selected) return;
    setPanel(null);
    setNoteAction(null);
    if (document.activeElement === document.body) search.current?.focus();
  }, [panel, selected]);

  function close(restore = true) {
    setPanel(null);
    setNoteAction(null);
    const card = restore && panel?.kind === "note" && [...list.current.querySelectorAll("button[data-note]")]
      .find((button) => button.dataset.note === String(panel.id));
    const trigger = restore && entry.current?.isConnected ? entry.current : null;
    (card || trigger || search.current)?.focus();
  }

  function open(next, trigger) {
    entry.current = trigger;
    setPanel(next);
    setNoteAction(null);
  }

  function toggleNoteAction(next) {
    setNoteAction((current) => current === next ? null : next);
  }

  async function addLink(link) {
    const { id, links } = await call("add_links", { id: selected.id, links: [link] });
    setView((current) => ({
      ...current, notes: current.notes.map((note) => note.id === id ? { ...note, links } : note),
    }));
    setFetched((current) => current?.note?.id === id
      ? { ...current, note: { ...current.note, links } } : current);
    setAgain((current) => current + 1);
    if (activePanel.current === panel) {
      setNoteAction((current) => current === "link" ? null : current);
      if (document.activeElement?.closest('form[aria-label="Add link"]')) linkButton.current?.focus();
    }
  }

  async function change(action, args) {
    if (saving) return;
    setSaving(true);
    try {
      await call(action, args);
      if (action === "delete") {
        setView((current) => ({ ...current, notes: current.notes.filter((note) => note.id !== args.id) }));
      }
      close(action !== "delete");
      setError(null);
      setAgain((n) => n + 1);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setSaving(false);
    }
  }

  if (!view) return html`<section class="panel"><p class=${error ? "error" : "muted"}>${error ?? "loading…"}</p></section>`;
  return html`
    <section class="panel notes">
      ${projectId && html`<h2>Notes · ${projectId}</h2>`}
      <div class="filters">
        ${!projectId && html`<select aria-label="Project" value=${project} onChange=${(event) => {
          setProject(event.currentTarget.value);
          setPanel(null);
          setNoteAction(null);
        }}>
          <option value="">all projects</option>
          ${view.projects.map((p) => html`<option value=${p}>${p}</option>`)}
        </select>`}
        <input ref=${search} type="search" aria-label="Search notes" placeholder="Search titles and bodies" value=${query}
          onInput=${(e) => setQuery(e.target.value)} />
        <${ActionToolbar} label="Notes actions">
          <${IconAction} icon="add" label="New note" expanded=${creating}
            disabled=${!projectId && !view.projects.length}
            onClick=${(event) => creating ? close() : open({ kind: "create" }, event.currentTarget)} />
        <//>
      </div>
      ${error && html`<p class="banner error" role="alert">${error}</p>`}
      <div class="notes-body">
        <div>
          ${view.notes.length === 0 && html`<p class="muted">
            ${query.trim() ? "No matching notes." : view.projects.length ? "No notes yet." : view.text}
          </p>`}
          <ul class="notes-cards" aria-label="Notes" ref=${list}>
            ${view.notes.map((note) => html`<${NoteCard} key=${note.id} note=${note}
              selected=${selected?.id === note.id} agentLabel=${agentLabel}
              onOpen=${(row, trigger) => selected?.id === row.id
                ? close() : open(notePanel(row.id, row.project, false), trigger)} />`)}
          </ul>
        </div>
        ${creating && html`
          <${SidePanel} label="New note" title="New note" headingRef=${heading} onClose=${close}>
            <${NoteForm} projectId=${projectId || project} projects=${view.projects}
              saving=${saving} onAdd=${(args) => change("add", args)} />
          <//>`}
        ${(selected || panel?.linked) && html`
          <${SidePanel} label=${`Note ${selected?.title ?? `#${panel.id}`}`}
            title=${selected?.title ?? `Note #${panel.id}`} headingRef=${heading}
            onClose=${close} busy=${!selected && !fetchedSelection}>
            ${!selected ? html`
            <p role=${fetchedSelection?.error ? "alert" : "status"} class=${fetchedSelection?.error ? "error" : "muted"}>
              ${fetchedSelection?.error ?? (fetchedSelection ? "This note is unavailable." : "Loading note…")}
            </p>` : html`
            <${ActionToolbar} label="Note actions">
              <${IconAction} icon="link" label="Add link" expanded=${noteAction === "link"} onClick=${(event) => {
                linkButton.current = event.currentTarget;
                toggleNoteAction("link");
              }} disabled=${saving} />
              <${IconAction} icon="delete" label="Delete note" expanded=${noteAction === "delete"}
                onClick=${() => toggleNoteAction("delete")} disabled=${saving} />
            <//>
            ${noteAction === "link" && html`<${AddItemLink} key=${selected.id} onAdd=${addLink} />`}
            ${noteAction === "delete" && html`<div class="action-fields">
              <strong>Delete this note?</strong>
              <button type="button" class="deny" disabled=${saving}
                onClick=${() => change("delete", { id: selected.id })}>Delete permanently</button>
            </div>`}
            <p class="note-meta muted">#${selected.id} · ${noteMeta(selected, agentLabel)} · ${selected.kind}</p>
            <pre class="body">${selected.body}</pre>
            <${ItemLinks} key=${selected.id} links=${selected.links}
              onOpenTicket=${onOpenTicket && ((id) => onOpenTicket(selected.project, id))}
              onOpenNote=${(id, trigger) => {
                if (id !== selected.id) open(notePanel(id, selected.project, true), trigger);
              }} />`}
          <//>`}
      </div>
    </section>`;
}
