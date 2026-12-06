import { html, useState } from "./preact-htm.module.js";

const kinds = [
  ["file", "File"],
  ["ticket", "Ticket"],
  ["note", "Note"],
  ["url", "HTTPS URL"],
];
const blank = { value: "", label: "", line: "", revision: "" };

function httpsUrl(value) {
  try {
    const url = new URL(value);
    return url.protocol === "https:" && !url.username && !url.password ? url.href : null;
  } catch {
    return null;
  }
}

export function ItemLinks({ links = [], onOpenTicket, onOpenNote }) {
  const [notice, setNotice] = useState("");
  async function copy(path) {
    try {
      await navigator.clipboard.writeText(path);
      setNotice("File reference copied.");
    } catch {
      setNotice("Copy failed. Select the file reference to copy it.");
    }
  }

  function linkContent(link) {
    if (link.kind === "file") {
      const path = link.line ? `${link.path}:${link.line}` : link.path;
      return html`
        ${link.label && html`<span>${link.label}</span>`}
        <code>${path}</code>
        ${link.revision && html`<small class="muted">Revision ${link.revision}</small>`}
        <button type="button" class="link" aria-label=${`Copy file reference ${path}`} onClick=${() => copy(path)}>Copy</button>`;
    }
    if (link.kind === "url") {
      const href = httpsUrl(link.url);
      return href
        ? html`<a href=${href} target="_blank" rel="noopener noreferrer">${link.label || link.url}</a>`
        : html`<span>${link.label || link.url}</span>`;
    }
    const isTicket = link.kind === "ticket";
    const title = link.label || (isTicket ? link.id : `Note #${link.id}`);
    const open = isTicket ? onOpenTicket : onOpenNote;
    return open
      ? html`<button type="button" class="link" onClick=${(event) => open(link.id, event.currentTarget)}>${title}</button>`
      : html`<span>${title}</span>`;
  }

  return html`
    <section class="item-links" aria-label="Links">
      <h3>Links</h3>
      ${links.length ? html`<ul>
        ${links.map((link) => html`<li key=${JSON.stringify(link)}>${linkContent(link)}</li>`)}
      </ul>` : html`<p class="muted">No links yet.</p>`}
      ${notice && html`<p role="status" class="muted">${notice}</p>`}
    </section>`;
}

export function AddItemLink({ onAdd }) {
  const [kind, setKind] = useState("file");
  const [draft, setDraft] = useState(blank);
  const [waiting, setWaiting] = useState(false);
  const [error, setError] = useState("");
  const field = (name) => (event) => setDraft((current) => ({ ...current, [name]: event.currentTarget.value }));
  const type = { file: "Repository-relative path", ticket: "Ticket ID", note: "Note ID", url: "HTTPS URL" }[kind];

  async function submit(event) {
    event.preventDefault();
    if (waiting) return;
    const value = draft.value.trim();
    if (!value) return;
    const label = draft.label.trim();
    const link = { kind, ...(label && { label }) };
    if (kind === "file") {
      const line = draft.line === "" ? null : Number(draft.line);
      if (line !== null && (!Number.isSafeInteger(line) || line < 1)) {
        setError("Enter a positive line number.");
        return;
      }
      link.path = value;
      if (line !== null) link.line = line;
      if (draft.revision.trim()) link.revision = draft.revision.trim();
    } else if (kind === "url") {
      if (!httpsUrl(value)) {
        setError("Enter an HTTPS URL without credentials.");
        return;
      }
      link.url = value;
    } else if (kind === "note") {
      const id = Number(value);
      if (!Number.isSafeInteger(id) || id < 1) {
        setError("Enter a positive note ID.");
        return;
      }
      link.id = id;
    } else {
      link.id = value;
    }
    setWaiting(true);
    setError("");
    try {
      await onAdd(link);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setWaiting(false);
    }
  }

  return html`
    <form class="action-fields" aria-label="Add link" onSubmit=${submit}>
      <label>Link type<select value=${kind} disabled=${waiting} onChange=${(event) => {
        setKind(event.currentTarget.value);
        setDraft(blank);
        setError("");
      }}>
        ${kinds.map(([value, name]) => html`<option key=${value} value=${value}>${name}</option>`)}
      </select></label>
      <label>${type}<input type=${kind === "note" ? "number" : kind === "url" ? "url" : "text"}
        min=${kind === "note" ? "1" : undefined} value=${draft.value} required
        disabled=${waiting} onInput=${field("value")} /></label>
      ${kind === "file" && html`
        <label>Line (optional)<input type="number" min="1" value=${draft.line} disabled=${waiting} onInput=${field("line")} /></label>
        <label>Git commit ID (optional)<input value=${draft.revision} maxLength="64" disabled=${waiting} onInput=${field("revision")} /></label>`}
      <label>Label (optional)<input value=${draft.label} disabled=${waiting} onInput=${field("label")} /></label>
      <button type="submit" disabled=${waiting || !draft.value.trim()}>Add link</button>
      ${error && html`<p role="alert" class="error">${error}</p>`}
    </form>`;
}
