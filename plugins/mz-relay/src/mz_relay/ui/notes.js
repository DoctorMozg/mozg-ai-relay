// The notes panel: every project's decision log, searchable, with the user's delete.
import { html, useEffect, useState } from "./preact-htm.module.js";
import { clockTime } from "./view.js";

export function Notes({ api, tick, projectId }) {
  const [view, setView] = useState(null);
  const [error, setError] = useState(null);
  const [project, setProject] = useState("");
  const [query, setQuery] = useState("");
  const [again, setAgain] = useState(0);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [saving, setSaving] = useState(false);

  const call = (action, args) => api(projectId ? `/api/managed/notes_${action}` : `/api/ext/notes/${action}`, args);
  useEffect(() => {
    let active = true;
    const args = {};
    if (projectId || project) args.project = projectId || project;
    if (query.trim()) args.query = query.trim();
    call("list", args).then((result) => {
      if (active) { setView(result); setError(null); }
    }, (failure) => { if (active) setError(failure.message); });
    return () => { active = false; };
  }, [tick, project, projectId, query, again]);

  async function change(action, args) {
    if (saving) return;
    setSaving(true);
    try {
      await call(action, args);
      if (action === "add") { setTitle(""); setBody(""); }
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
        ${!projectId && html`<select aria-label="Project" value=${project} onChange=${(e) => setProject(e.target.value)}>
          <option value="">all projects</option>
          ${view.projects.map((p) => html`<option value=${p}>${p}</option>`)}
        </select>`}
        <input type="search" aria-label="Search notes" placeholder="search titles and bodies" value=${query}
          onInput=${(e) => setQuery(e.target.value)} />
      </div>
      ${error && html`<p class="banner error" role="alert">${error}</p>`}
      ${projectId && html`<form class="managed-note-form"
        onSubmit=${(event) => { event.preventDefault(); change("add", { project: projectId, title, body }); }}>
        <label>Note title<input aria-label="Note title" maxLength="200" required value=${title}
          onInput=${(event) => setTitle(event.currentTarget.value)} /></label>
        <label>Note body<textarea aria-label="Note body" maxLength="8000" rows="3" required value=${body}
          onInput=${(event) => setBody(event.currentTarget.value)} /></label>
        <button type="submit" disabled=${saving}>Add note</button>
      </form>`}
      ${view.notes.length === 0 && html`<p class="muted">${view.projects.length ? "No notes yet." : view.text}</p>`}
      <ul>
        ${view.notes.map((n) => html`
          <li key=${n.id}>
            <div class="row">
              <span><code>#${n.id}</code> <span class="tag">${n.kind}</span> <b>${n.title}</b></span>
              <span class="muted">${n.project} · ${n.author} · ${clockTime(new Date(n.created_at * 1000).toISOString())}</span>
            </div>
            <pre class="body">${n.body}</pre>
            <div class="actions"><button class="deny" disabled=${saving}
              onClick=${() => change("delete", { id: n.id })}>Delete</button></div>
          </li>`)}
      </ul>
    </section>`;
}
