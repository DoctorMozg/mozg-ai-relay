import { html, useEffect, useState } from "./preact-htm.module.js";
import { formatTokenCount } from "./usage.js";

const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 3 });
const date = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
const hour = new Intl.DateTimeFormat(undefined, { hour: "numeric", timeZone: "UTC" });
const ranges = [[24, "Last 24 hours"], [168, "Last 7 days"], [720, "Last 30 days"]];
const names = { acked: "Acknowledged", in_progress: "In progress" };
const nameOf = (key) => names[key] ?? (key[0].toUpperCase() + key.slice(1).replaceAll("_", " "));
const token = (value) => formatTokenCount(value == null ? null : String(value)) ?? "Unavailable";
const seconds = (value) => value == null ? "Unavailable" : `${number.format(value)} s`;
const timestamp = (at) => new Date(at * 1000);

function destination(target) {
  if (target.ticket) return `Open ticket ${target.ticket}`;
  if (target.agent) return `Open agent ${target.agentName ?? target.agent}`;
  if (target.id) return "Open message";
  if (target.view === "board") return "Open Board";
  if (target.view === "agent") return "Open Agents";
  return target.view === "held" ? "Open Held for you" : "Open Relay";
}

const Open = ({ target, open }) => target && html`<button class="link" onClick=${() => open(target)}>${destination(target)}</button>`;

function Bar({ value, max, tone = "one" }) {
  return html`<svg class=${`stats-bar stats-tone-${tone}`} aria-hidden="true" viewBox="0 0 100 6" preserveAspectRatio="none">
    <rect class="stats-track" width="100" height="6" />
    <rect width=${max > 0 ? 100 * (value / max) : 0} height="6" />
  </svg>`;
}

function Rows({ rows, open, max = Math.max(1, ...rows.map(({ value }) => value)) }) {
  if (!rows.length) return html`<p class="muted">No observations in this range.</p>`;
  return html`<ul class="stats-rows">${rows.map(({ label, value, text, target }) => {
    const cell = html`<span>${label}</span><${Bar} value=${value} max=${max} />
      <strong>${text ?? number.format(value)}</strong>`;
    return html`<li key=${label}>${target
      ? html`<button class="plain stats-row" aria-label=${`${label} ${text ?? number.format(value)}. ${destination(target)}`}
          title=${destination(target)} onClick=${() => open(target)}>${cell}</button>`
      : html`<div class="stats-row">${cell}</div>`}</li>`;
  })}</ul>`;
}

function Trend({ title, points, series, from, to, hours, fallback, pointTarget, open, coveredFrom = from }) {
  if (!points.length) return null;
  const covered = (point, key) => key === "sent" || (coveredFrom != null && point.at >= coveredFrom);
  const recorded = (point, key) => covered(point, key) || point[key] > 0;
  const display = (point, key) => {
    const value = number.format(point[key]);
    if (covered(point, key)) return value;
    return recorded(point, key) ? `${value} recorded` : "Unavailable";
  };
  const max = Math.max(1, ...points.map((point) => Math.max(...series.map(([key]) => point[key]))));
  const labelAt = (at) => {
    const time = timestamp(at);
    return hours === 24 ? `${date.format(time)}, ${hour.format(time)}` : date.format(time);
  };
  const x = (at) => 500 * Math.max(0, Math.min(1, (at - from) / (to - from)));
  const y = (value) => 116 - 112 * value / max;
  return html`<figure class="stats-trend">
    <figcaption class="row">${title} <${Open} target=${fallback} open=${open} /></figcaption>
    <div class="stats-legend">${series.map(([key, label, tone]) => html`
      <span class=${`stats-tone-${tone}`} key=${key}>${label}</span>`)}</div>
    <div class="stats-plot">
      <div class="stats-axis" aria-hidden="true"><span>${number.format(max)}</span><span>0</span></div>
      <svg aria-hidden="true" viewBox="0 0 500 120" preserveAspectRatio="none">
        <path class="stats-grid-rule" d="M0 4H500M0 60H500M0 116H500" />
        ${series.map(([key, , tone]) => {
          const samples = points.filter((point) => recorded(point, key));
          return html`<g class=${`stats-tone-${tone}`} key=${key}>
            ${samples.length > 1 && html`<polyline points=${samples.map((point) => `${x(point.at)},${y(point[key])}`).join(" ")} />`}
            ${samples.length === 1 && html`<rect x=${Math.min(495, x(samples[0].at))} y=${y(samples[0][key]) - 2} width="5" height="5" />`}
          </g>`;
        })}
      </svg>
    </div>
    <div class="stats-dates" aria-hidden="true"><span>${labelAt(from)}</span><span>${labelAt(to)} UTC</span></div>
    ${(coveredFrom == null || coveredFrom > from) && html`
      <p class="muted">Early delivery and acknowledgement history may be incomplete.</p>`}
    <details>
      <summary>View ${title.toLowerCase()} values</summary>
      <table><thead><tr><th scope="col">UTC</th>${series.map(([key, label]) => html`<th key=${key} scope="col">${label}</th>`)}
        <th scope="col">Details</th></tr></thead>
        <tbody>${points.map((point) => html`<tr key=${point.at}><th scope="row">${labelAt(point.at)}</th>
          ${series.map(([key]) => html`<td key=${key}>${display(point, key)}</td>`)}
          <td><${Open} target=${pointTarget(point)} open=${open} /></td></tr>`)}</tbody></table>
    </details>
  </figure>`;
}

const ticketSeries = [["opened", "Opened", "one"], ["done", "Done", "two"], ["cancelled", "Cancelled", "three"]];
const relaySeries = [["sent", "Sent", "one"], ["delivered", "Delivered", "two"], ["acked", "Acknowledged", "three"]];

function Timings({ title, rows }) {
  if (!rows.some(({ count }) => count)) return html`<p class="muted">No timing samples in this range.</p>`;
  return html`<table class="stats-timings">
    <caption>${title}</caption>
    <thead><tr><th scope="col">Stage</th><th scope="col">Samples</th><th scope="col">Median</th>
      <th scope="col"><abbr title="95th percentile">P95</abbr></th></tr></thead>
    <tbody>${rows.map(({ label, count, median_s, p95_s }) => html`<tr key=${label}>
      <th scope="row">${label}</th><td>${number.format(count)}</td><td>${seconds(median_s)}</td><td>${seconds(p95_s)}</td></tr>`)}</tbody>
  </table>`;
}

function StateRows({ rows, target, open }) {
  return html`<${Rows} rows=${rows.map((row) => ({
    label: nameOf(row.key), value: row.count, target: target(row),
  }))} open=${open} />`;
}

function Usage({ models, open, agentLabel }) {
  const sum = (entry) => BigInt(entry.input_tokens ?? 0) + BigInt(entry.output_tokens ?? 0);
  const max = models.reduce((peak, model) => sum(model) > peak ? sum(model) : peak, 1n);
  return html`
    ${!models.length && html`<p class="muted">No token or context observations in this range.</p>`}
    <ul class="stats-models">${models.map((model) => html`<li key=${model.model ?? ""}>
      <details>
        <summary><strong>${model.model || "Unattributed model"}</strong>
          <span>${model.input_tokens == null && model.output_tokens == null
            ? "No token changes recorded"
            : html`${token(model.input_tokens)} input · ${token(model.output_tokens)} output tokens`}</span>
          <${Bar} value=${Number(sum(model))} max=${Number(max)} tone="two" />
        </summary>
        <table>
          <thead><tr><th scope="col">Agent</th><th scope="col">Input</th><th scope="col">Output</th><th scope="col">Last context</th></tr></thead>
          <tbody>${model.agents.map((row) => html`<tr key=${row.agent}>
            <th scope="row"><button class="link" onClick=${() => open({ view: "agent", agent: row.agent })}>${agentLabel(row.agent)}</button></th>
            <td>${token(row.input_tokens)}</td><td>${token(row.output_tokens)}</td>
            <td>${token(row.context_tokens)}${row.context_capacity != null && html` / ${token(row.context_capacity)}`}
              ${row.context_at != null && html`<br /><time class="muted" datetime=${timestamp(row.context_at).toISOString()}>
                ${date.format(timestamp(row.context_at))}, ${hour.format(timestamp(row.context_at))} UTC</time>`}</td>
          </tr>`)}</tbody>
        </table>
      </details>
    </li>`)}</ul>`;
}

function Results({ data, open, agentLabel }) {
  const { tickets, relay, agents, schedules, decisions, usage, links, limits, from, to, hours, project } = data;
  const boardTarget = (row) => links?.board ? {
    view: "board", project: row.project ?? project, ticket: row.ticket,
  } : null;
  const relayTarget = ({ source, id }) => ({ view: "relay", source, id });
  const agentTarget = ({ agent }) => ({ view: "agent", agent, agentName: agent && agentLabel(agent) });
  return html`<div class="stats-grid">
    <section>
      <h3>Tickets</h3>
      <${Trend} title="Ticket throughput" points=${tickets.throughput} series=${ticketSeries} from=${from} to=${to} hours=${hours}
        fallback=${boardTarget({})} pointTarget=${(row) => row.ticket && boardTarget(row)} open=${open} />
      <h4>Current ticket stages</h4>
      <${StateRows} rows=${tickets.stages} target=${boardTarget} open=${open} />
      <${Timings} title="Time in stage" rows=${tickets.time_in_stage.map((row) => ({ ...row, label: nameOf(row.key) }))} />
    </section>
    <section>
      <h3>Relay traffic</h3>
      <${Trend} title="Recorded message activity" points=${relay.activity} series=${relaySeries} from=${from} to=${to} hours=${hours}
        fallback=${relayTarget({})} pointTarget=${(row) => row.id && relayTarget(row)} open=${open}
        coveredFrom=${relay.observed_from} />
      <h4>Message outcomes</h4>
      <${StateRows} rows=${relay.outcomes} target=${relayTarget} open=${open} />
      <${Timings} title="Delivery timing" rows=${[{ ...relay.delivery, label: "Queued to delivered" }, { ...relay.ack, label: "Delivered to acknowledged" }]} />
    </section>
    <section>
      <h3>Agents</h3>
      <h4>Uptime during observed time</h4>
      <${Rows} max=${100} open=${open} rows=${agents.presence.map(({ agent, online_s, observed_s }) => {
        const value = observed_s > 0 ? online_s / observed_s * 100 : 0;
        return { label: agentLabel(agent), value, text: observed_s > 0 ? `${number.format(value)}% · ${seconds(online_s)} of ${seconds(observed_s)}` : "Unavailable", target: agentTarget({ agent }) };
      })} />
      ${limits?.presence && html`<p class="muted">Showing a limited set of agents.</p>`}
      <h4>Worker jobs</h4>
      <${StateRows} rows=${agents.jobs} target=${agentTarget} open=${open} />
    </section>
    <section>
      <h3>Schedules and decisions</h3>
      <h4>Schedule runs</h4>
      <${StateRows} rows=${schedules} target=${boardTarget} open=${open} />
      <h4>Operator decisions</h4>
      <${StateRows} rows=${decisions} target=${(row) => row.ticket ? boardTarget(row) : { view: "held" }} open=${open} />
    </section>
    <section class="stats-wide">
      <h3>Usage by model</h3>
      ${usage.length > 0 && html`<p class="muted">Token changes start at the first full hour in the selected range. Context shows the last observation for each agent and model.</p>`}
      <${Usage} models=${usage} open=${open} agentLabel=${agentLabel} />
      ${limits?.usage && html`<p class="muted">Showing a limited set of models and agents.</p>`}
      ${data.lifetime_usage?.length > 0 && html`
        <h4>Lifetime tokens by agent</h4>
        <table aria-label="Lifetime tokens by agent">
          <thead><tr><th scope="col">Agent</th><th scope="col">Input</th><th scope="col">Output</th></tr></thead>
          <tbody>${data.lifetime_usage.map((row) => html`<tr key=${row.agent}>
            <th scope="row"><button class="link" onClick=${() => open({ view: "agent", agent: row.agent })}>${agentLabel(row.agent)}</button></th>
            <td>${token(row.input_tokens)}</td><td>${token(row.output_tokens)}</td>
          </tr>`)}</tbody>
        </table>
        ${limits?.lifetime_usage && html`<p class="muted">Showing the agents with the highest recorded lifetime usage.</p>`}
      `}
    </section>
  </div>`;
}

export function DashboardStats({ api, filters, onChange, open, agentLabel = (id) => id }) {
  const { hours, project } = filters;
  const query = new URLSearchParams({ hours });
  if (project) query.set("project", project);
  const path = `/api/dashboard?${query}`;
  const [catalog, setCatalog] = useState([]);
  const [load, setLoad] = useState(null);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let request;
    const refresh = async () => {
      if (request) return;
      const controller = new AbortController();
      request = controller;
      try {
        const result = await api(path, undefined, controller.signal);
        if (controller.signal.aborted) return;
        setCatalog(result.projects);
        setLoad({ path, data: result });
      } catch (error) {
        if (!controller.signal.aborted) setLoad({ path, error });
      } finally {
        request = null;
      }
    };
    refresh();
    const timer = setInterval(() => { if (!document.hidden) refresh(); }, 30000);
    return () => { clearInterval(timer); request?.abort(); };
  }, [api, path, retry]);
  const current = load?.path === path ? load : null;
  return html`<section class="panel dashboard-statistics" id="dashboard-statistics" aria-labelledby="statistics-heading">
    <div class="stats-heading row">
      <h2 id="statistics-heading">Statistics</h2>
      <div class="row stats-filters">
        <select aria-label="Statistics project" value=${project} onChange=${(event) => onChange({ hours, project: event.target.value })}>
          <option value="">All projects</option>
          ${catalog.map(({ id, title }) => html`<option value=${id} key=${id}>${title} (${id})</option>`)}
        </select>
        <select aria-label="Time range" value=${hours} onChange=${(event) => onChange({ hours: Number(event.target.value), project })}>
          ${ranges.map(([value, label]) => html`<option value=${value} key=${value}>${label}</option>`)}
        </select>
      </div>
    </div>
    ${!current && html`<p class="muted" role="status">Loading statistics…</p>`}
    ${current?.error && html`<p class="error" role="alert">${current.error.message}
      <button type="button" onClick=${() => { setLoad(null); setRetry((count) => count + 1); }}>Retry statistics</button></p>`}
    ${current?.data?.limits?.projects && html`<p class="muted">The project picker shows a limited set of projects.</p>`}
    ${current?.data?.tickets && html`<${Results} data=${current.data} open=${open} agentLabel=${agentLabel} />`}
  </section>`;
}
