import { html } from "./preact-htm.module.js";

const paths = {
  brand: "M3 18h5l3-12 3 12h7",
  dashboard: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  relay: "M3 7h17m-4-4 4 4-4 4M21 17H4m4-4-4 4 4 4",
  board: "M3 4h18v16H3zM9 4v16m6-16v16M5.5 8h1m5 0h1m5 0h1m-13 3h1",
  notes: "M5 3h10l4 4v14H5zM15 3v5h4M8 12h8m-8 4h8",
  held: "M3 14l3-9h12l3 9v5H3zM3 14h6l1 2h4l1-2h6",
};

function NavigationIcon({ name }) {
  return html`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"
    stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">
    <path d=${paths[name]}></path>
  </svg>`;
}

export function AppNavigation({ tabs, tab, onSelect, onHeld, stream, relay, heldCount }) {
  return html`
    <header class="app-header">
      <button type="button" class="app-brand plain" onClick=${() => onSelect("dashboard")}>
        <${NavigationIcon} name="brand" />mz-relay
      </button>
      <nav class="tabs" aria-label="Views">
        ${tabs.map((name) => html`
          <button type="button" key=${name} class=${tab === name ? "active" : ""}
            aria-pressed=${tab === name} onClick=${() => onSelect(name)}>
            <${NavigationIcon} name=${name} /><span>${name}</span>
          </button>`)}
      </nav>
      <div class="header-actions">
        <button type="button" class="held-link" onClick=${onHeld}>
          <${NavigationIcon} name="held" /><span>Held for you</span><span class="count">${heldCount}</span>
        </button>
        <span class=${`stream ${stream}`} role="status"
          title=${relay ? `relayd ${relay.version} · pid ${relay.pid}` : undefined}>${stream}</span>
      </div>
    </header>`;
}
