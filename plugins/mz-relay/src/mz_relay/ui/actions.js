import { html } from "./preact-htm.module.js";

const ICONS = {
  add: "M12 5v14M5 12h14",
  archive: "M4 9v11h16V9M3 4h18v5H3zM10 13h4",
  assignment: "M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2M12 3a4 4 0 1 0 0 8 4 4 0 1 0 0-8",
  close: "m6 6 12 12M18 6 6 18",
  delete: "M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7m4-7v7",
  filter: "M3 5h18M6 12h12m-9 7h6",
  link: "M10 13l4-4m-5 6-2 2a3 3 0 0 1-4-4l4-4a3 3 0 0 1 4 0m2 0 2-2a3 3 0 0 1 4 4l-4 4a3 3 0 0 1-4 0",
  more: "M5 12h.1m6.9 0h.1m6.9 0h.1",
  priority: "m6 11 6-6 6 6m-12 7 6-6 6 6",
  status: "M9 5h11M9 12h11M9 19h11M4 5h.1M4 12h.1M4 19h.1",
};

export function IconAction({ icon, label, onClick, disabled, expanded, pressed, controls, iconOnly = false }) {
  return html`
    <button type="button" class="icon-action" aria-label=${label} title=${iconOnly ? label : undefined}
      aria-expanded=${expanded} aria-pressed=${pressed} aria-controls=${controls}
      disabled=${disabled} onClick=${onClick}>
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width=${icon === "more" ? "2.5" : "1.75"}
        stroke-linecap="square" stroke-linejoin="miter" aria-hidden="true">
        <path d=${ICONS[icon]} />
      </svg>
      ${!iconOnly && html`<span>${label}</span>`}
    </button>`;
}

export function ActionToolbar({ label, children }) {
  return html`<div class="action-toolbar" role="group" aria-label=${label}>${children}</div>`;
}

export function SidePanel({ label, title, headingRef, onClose, busy, children, className = "" }) {
  function handleKey(event) {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    event.preventDefault();
    onClose();
  }
  return html`
    <aside class=${`panel side-panel ${className}`} aria-label=${label} aria-busy=${busy} onKeyDown=${handleKey}>
      <div class="side-panel-heading">
        <h2 ref=${headingRef} tabindex="-1">${title}</h2>
        <${IconAction} icon="close" label="Close" iconOnly onClick=${onClose} />
      </div>
      ${children}
    </aside>`;
}
