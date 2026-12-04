import { html } from "./preact-htm.module.js";

const tokenFormat = new Intl.NumberFormat("en-US");

export function formatTokenCount(value) {
  return typeof value === "string" && /^\d+$/.test(value)
    ? tokenFormat.format(BigInt(value))
    : null;
}

export function WorkerUsage({ usage, online }) {
  if (!usage) return null;

  const current = online === true && usage.context_current === true;
  const model = usage.model || null;
  const context = formatTokenCount(usage.context_tokens);
  const capacity = formatTokenCount(usage.context_capacity);
  return html`
    <dl class="worker-usage" aria-label="Worker usage">
      <div><dt class="muted">${!current && model ? "Last seen model" : "Model"}</dt><dd>${model ?? "Unavailable"}</dd></div>
      <div><dt class="muted">${!current && context !== null ? "Last seen context" : "Context"}</dt><dd>${context ?? "Unavailable"}</dd></div>
      <div><dt class="muted">${!current && capacity !== null ? "Last seen capacity" : "Context capacity"}</dt><dd>${capacity ?? "Unavailable"}</dd></div>
      <div><dt class="muted">Lifetime input tokens</dt><dd>${formatTokenCount(usage.input_tokens) ?? "Unavailable"}</dd></div>
      <div><dt class="muted">Lifetime output tokens</dt><dd>${formatTokenCount(usage.output_tokens) ?? "Unavailable"}</dd></div>
    </dl>`;
}
