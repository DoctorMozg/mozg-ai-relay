import { html } from "./preact-htm.module.js";

const paths = {
  dashboard: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  relay: "M3 7h17m-4-4 4 4-4 4M21 17H4m4-4-4 4 4 4",
  board: "M3 4h18v16H3zM9 4v16m6-16v16M5.5 8h1m5 0h1m5 0h1m-13 3h1",
  notes: "M5 3h10l4 4v14H5zM15 3v5h4M8 12h8m-8 4h8",
  held: "M3 14l3-9h12l3 9v5H3zM3 14h6l1 2h4l1-2h6",
  theme: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Zm0 0v18",
};

const themeLabels = { auto: "Auto", enamel: "Enamel", paper: "Paper" };

function NavigationIcon({ name }) {
  return html`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"
    stroke-linecap="square" stroke-linejoin="miter" aria-hidden="true" focusable="false">
    <path d=${paths[name]}></path>
  </svg>`;
}

function ProductLockup() {
  return html`
    <span class="brand-lockup">
      <svg class="brand-mark" viewBox="-2 -2 98 98" aria-hidden="true" focusable="false">
        <path d="M56 26 L44 14 L24 14 L14 24 L14 44 L26 56 M38 68 L50 80 L70 80 L80 70 L80 50 L68 38 M62 8 L86 8 L86 32 M8 62 L8 86 L32 86"
          fill="none" stroke="currentColor" stroke-width="10" stroke-linecap="butt" stroke-linejoin="miter"></path>
        <polygon class="brand-mark-signal" points="47,33 61,47 47,61 33,47"></polygon>
      </svg>
      <span class="brand-name">relay</span>
      <span class="label brand-endorse">by SGON.AI</span>
    </span>`;
}

export function AppNavigation({ tabs, tab, onSelect, onHeld, stream, relay, heldCount, theme = "auto", onTheme }) {
  return html`
    <header class="app-header" data-theme="enamel">
      <button type="button" class="app-brand plain" aria-label="relay, by SGON.AI" onClick=${() => onSelect("dashboard")}>
        <${ProductLockup} />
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
          <${NavigationIcon} name="held" /><span>Held for you</span>
          <span class=${heldCount > 0 ? "count badge badge--turn" : "count badge"}>${heldCount}</span>
        </button>
        <div class="header-meta">
          <span class=${`stream ${stream}`} role="status"
            title=${relay ? `relayd ${relay.version} · pid ${relay.pid}` : undefined}>${stream}</span>
          ${onTheme && html`
            <button type="button" class="theme-toggle" aria-label=${`Theme: ${themeLabels[theme] ?? theme}`} onClick=${onTheme}>
              <${NavigationIcon} name="theme" /><span>${themeLabels[theme] ?? theme}</span>
            </button>`}
        </div>
      </div>
    </header>`;
}
