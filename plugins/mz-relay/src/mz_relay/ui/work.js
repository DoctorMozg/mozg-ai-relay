import { html } from "./preact-htm.module.js";

// A report describes current work for one hour after its server timestamp.
const STALE_MS = 60 * 60 * 1000;
const timestamp = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

async function readReports(api, isActive) {
  const reports = new Map();
  let after = "";
  while (isActive()) {
    const page = await api(after ? `/api/work?after=${encodeURIComponent(after)}` : "/api/work");
    if (!isActive()) break;
    for (const report of page.reports) {
      const current = reports.get(report.agent);
      if (!current || report.updated_at >= current.updated_at) reports.set(report.agent, report);
    }
    const next = page.next_cursor;
    if (next == null) return reports;
    if (typeof next !== "string" || next <= after) throw new Error("Work report cursor did not advance");
    after = next;
  }
  return reports;
}

export function watchWorkReports(api, onReports) {
  let active = true;
  let reading = false;
  let pending = false;

  async function refresh() {
    pending = true;
    if (reading) return;
    reading = true;
    try {
      while (active && pending) {
        pending = false;
        try {
          const reports = await readReports(api, () => active);
          if (active) onReports(reports);
        } catch (error) {
          if (!active) return;
          if (error.status === 401) onReports(new Map());
          console.warn("Could not refresh work reports", error.status);
        }
      }
    } finally {
      reading = false;
    }
  }

  return { refresh, stop: () => { active = false; } };
}

export function WorkReport({ report, online, now }) {
  if (!report) return null;
  const updated = new Date(report.updated_at);
  return html`
    <div class="work-report">
      <p>${report.summary}</p>
      <p class="muted">
        ${report.project && html`<span>${report.project} · </span>`}
        ${report.reference && html`<code>${report.reference}</code> · `}
        <time datetime=${report.updated_at} title=${report.updated_at}>Updated ${timestamp.format(updated)}</time>
        ${!online && html`<span> · Offline</span>`}
        ${now - updated.getTime() >= STALE_MS && html`<span title="Reports are stale after 1 hour"> · Stale</span>`}
        ${report.previous_attempt && html`<span> · Previous attempt</span>`}
      </p>
    </div>`;
}
