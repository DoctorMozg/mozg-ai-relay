import { html, useEffect, useLayoutEffect, useRef, useState } from "./preact-htm.module.js";
import { StatusValue } from "./status.js";
import { useWorkerUsage, WorkerUsage } from "./usage.js";
import { WorkReport } from "./work.js";

const BOARD_ACTIONS = [
  ["claim", "Claim tickets"],
  ["update", "Update tickets"],
  ["review", "Review tickets"],
  ["note", "Add notes"],
];

export function AgentCard({ agent, onOpen, usage, work, children }) {
  const { id, display_name: name, harness, role, online, process_state: process, job } = agent;
  return html`
    <li data-agent=${id} data-online=${online} tabindex="-1">
      <div class="managed-activity-row">
        ${onOpen ? html`
          <button type="button" class="link agent-link" onClick=${() => onOpen(id)}>${name}</button>
        ` : html`<strong>${name}</strong>`}
        <span class="managed-harness">${harness}</span>
      </div>
      ${role && role !== name && html`<p class="agent-role muted">${role}</p>`}
      <dl class="managed-facts">
        ${process && html`<div><dt>Process</dt><dd><${StatusValue} status=${process} kind="worker" /></dd></div>`}
        <div><dt>Presence</dt><dd><${StatusValue} status=${online == null ? null : online ? "online" : "offline"} kind="worker" /></dd></div>
        ${job && html`<div><dt>Job</dt><dd><${StatusValue} status=${job} kind="worker" /></dd></div>`}
      </dl>
      ${children}
      <${WorkReport} report=${work?.reports.get(id)} online=${online} now=${work?.now} />
      <${WorkerUsage} usage=${usage} online=${online} />
    </li>`;
}

export function AgentGroups({ api, agents, work, active = true, paused, selected, sectionId, onOpen }) {
  const usage = useWorkerUsage(api, agents.map(({ id, usageEpoch }) => ({
    worker_id: id, usageEpoch,
  })), active, paused);
  const groups = new Map();
  for (const agent of agents) {
    const key = agent.project ? `team:${agent.project}` : `zone:${agent.zone ?? ""}`;
    if (!groups.has(key)) {
      const label = agent.project ? agent.team ?? agent.project : ["Standalone", agent.zone].filter(Boolean).join(" · ");
      groups.set(key, { key, label, agents: [], team: Boolean(agent.project) });
    }
    groups.get(key).agents.push(agent);
  }
  const sorted = [...groups.values()].sort((a, b) => Number(b.team) - Number(a.team) || a.label.localeCompare(b.label));
  return html`
    <section class="panel agent-groups" id=${sectionId} tabindex=${sectionId ? -1 : null}>
      <h2>Agents <span class="count">${agents.filter((a) => a.online).length}/${agents.length} online</span></h2>
      ${selected && !agents.some(({ id }) => id === selected) && html`
        <p class="muted">Historical agent <code>${selected}</code> is absent from the current roster.</p>`}
      ${!agents.length && html`<p class="muted">No agents in the current roster.</p>`}
      ${sorted.map((group) => html`
        <section class="agent-group" key=${group.key} aria-label=${group.label}>
          <h3 class="managed-graph-root">${group.label}</h3>
          <ul class="managed-agent-graph agents">
            ${group.agents.map((agent) => html`<${AgentCard} key=${agent.id}
              agent=${agent} onOpen=${onOpen} work=${work} usage=${usage.get(agent.id)} />`)}
          </ul>
        </section>`)}
    </section>`;
}

function Permissions({ saved, agents, label, api, onSaved, reload }) {
  const { permissions, agent, revision } = saved;
  const [draft, setDraft] = useState(permissions);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(null);
  const peers = new Set([...agents.map(({ id }) => id), ...draft.send_peers]);
  peers.delete(agent.id);
  const checked = (field, value) => draft[field].includes(value);
  const toggle = (field, value) => setDraft((current) => ({
    ...current,
    [field]: current[field].includes(value) ? current[field].filter((item) => item !== value) : [...current[field], value],
  }));
  const dirty = ["actions", "send_peers"].some((field) => (
    draft[field].length !== permissions[field].length || draft[field].some((value) => !permissions[field].includes(value))
  ));
  async function save(event) {
    event.preventDefault();
    setBusy(true);
    setMessage(null);
    try {
      const receipt = await api("/api/agents/permissions", {
        id: agent.id, expected_revision: revision, operation_id: crypto.randomUUID(),
        actions: draft.actions, send_peers: draft.send_peers,
      });
      onSaved({ ...saved, permissions: { ...permissions, actions: draft.actions, send_peers: draft.send_peers },
        revision: receipt.revision });
      setMessage({ text: "Permissions saved.", reconnect: draft.actions.some((action) => !permissions.actions.includes(action)) });
    } catch (error) {
      setMessage({ error: true, conflict: error.status === 409, text: error.message });
    } finally {
      setBusy(false);
    }
  }
  return html`
    <section class="panel agent-permissions">
      <h2>Permissions</h2>
      ${!permissions.editable ? html`
        <dl class="agent-facts">
          <div><dt>Tool mode</dt><dd>${agent.tools ?? "Unavailable"}</dd></div>
          ${agent.project && html`<div><dt>Board actions</dt><dd>${permissions.actions.join(", ") || "None"}</dd></div>`}
          <div><dt>Allowed peers</dt><dd>${permissions.send_peers.map(label).join(", ") || "None"}</dd></div>
          ${permissions.inbound && html`<div><dt>Allowed senders</dt><dd>${permissions.inbound.map(label).join(", ") || "None"}</dd></div>`}
        </dl>
      ` : html`
        <form onSubmit=${save}>
          <fieldset disabled=${busy}>
            <legend>Board actions</legend>
            ${BOARD_ACTIONS.map(([action, name]) => html`
              <label key=${action}><input type="checkbox" checked=${checked("actions", action)}
                onChange=${() => toggle("actions", action)} />${name}</label>`)}
          </fieldset>
          <fieldset disabled=${busy}>
            <legend>Allowed peers</legend>
            ${[...peers].sort((a, b) => label(a).localeCompare(label(b))).map((peer) => html`
              <label key=${peer}><input type="checkbox" checked=${checked("send_peers", peer)}
                onChange=${() => toggle("send_peers", peer)} />${label(peer)}</label>`)}
          </fieldset>
          <button type="submit" disabled=${busy || !dirty || message?.conflict}>Save permissions</button>
          ${message && html`<p role=${message.error ? "alert" : "status"} class=${message.error ? "error" : "muted"}>${message.text}</p>`}
          ${message?.reconnect && html`<p class="muted">Reconnect the agent’s Relay tools if a newly enabled action is missing.</p>`}
          ${message?.conflict && html`<button type="button" onClick=${reload}>Reload permissions</button>`}
        </form>`}
    </section>`;
}

export function AgentPage({ api, id, seed, agents, label, work, onBack, backLabel, renderComposer, messages, liveTick }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [copied, setCopied] = useState("");
  const [refresh, setRefresh] = useState(0);
  const heading = useRef(null);
  const agent = data?.agent ?? seed;
  const attempt = data?.attempt;
  const online = work.presence.get(id) ?? seed?.online ?? agent?.online;
  const usage = useWorkerUsage(api, [{ worker_id: id, attempt_id: attempt?.attempt_id,
    native_session_id: attempt?.native_session_id, usageEpoch: seed?.usageEpoch }]);
  useLayoutEffect(() => { heading.current?.focus(); }, []);
  const reload = () => {
    setData(null);
    setRefresh((value) => value + 1);
  };
  useEffect(() => {
    const controller = new AbortController();
    setError(null);
    api(`/api/agents?id=${encodeURIComponent(id)}`, undefined, controller.signal).then(
      (result) => {
        if (!controller.signal.aborted) {
          // Leave the permission draft tied to the revision the operator loaded.
          setData((current) => current ? {
            ...result, permissions: current.permissions, revision: current.revision,
          } : result);
        }
      },
      (failure) => { if (!controller.signal.aborted) setError(failure.message); },
    );
    return () => controller.abort();
  }, [api, id, refresh, liveTick]);
  async function copy() {
    try {
      await navigator.clipboard.writeText(id);
      setCopied("ID copied.");
    } catch {
      setCopied("Could not copy the ID. You can select it above.");
    }
  }
  return html`
    <main class="wide agent-page" aria-labelledby="agent-heading">
      <button class="link" type="button" onClick=${onBack}>Back to ${backLabel}</button>
      <h1 id="agent-heading" class="view-title" ref=${heading} tabindex="-1">${agent?.display_name ?? "Agent details"}</h1>
      ${error && html`<p class="banner error" role="alert">${error}
        <button type="button" onClick=${reload}>Retry</button></p>`}
      ${!data && !error && html`<p role="status" class="muted">Loading agent details…</p>`}
      ${agent && html`<div class="agent-page-grid">
        <div class="agent-page-main">
          <section class="panel">
            <div class="row"><h2>Status</h2>
              <${StatusValue} status=${online == null ? null : online ? "online" : "offline"} kind="worker" /></div>
            <dl class="agent-facts">
              ${agent.role && html`<div><dt>Role</dt><dd>${agent.role}</dd></div>`}
              <div><dt>Team</dt><dd>${agent.team ?? agent.project ?? "Standalone"}</dd></div>
              <div><dt>Trust zone</dt><dd>${agent.zone ?? "Unavailable"}</dd></div>
              <div><dt>Harness</dt><dd>${agent.harness}</dd></div>
              ${agent.model && html`<div><dt>Configured model</dt><dd>${agent.model}</dd></div>`}
              ${attempt && html`
                <div><dt>Process</dt><dd><${StatusValue} status=${seed?.process_state ?? attempt.process_state} kind="worker" /></dd></div>
                <div><dt>Job</dt><dd><${StatusValue} status=${attempt.job} kind="worker" /></dd></div>
                <div><dt>Relay tools</dt><dd>${attempt.ready ? "Ready" : "Unavailable"}</dd></div>
                ${attempt.workspace_path && html`<div><dt>Workspace</dt><dd><code>${attempt.workspace_path}</code></dd></div>`}`}
              <div><dt>Internal ID</dt><dd><code>${id}</code> <button type="button" class="link" onClick=${copy}>Copy ID</button></dd></div>
            </dl>
            ${data?.description && html`<p>${data.description}</p>`}
            ${copied && html`<p class="muted" role="status">${copied}</p>`}
            <${WorkerUsage} usage=${usage.get(id)} online=${online} />
          </section>
          <section class="panel">
            <h2>Activity</h2>
            <${WorkReport} report=${work.reports.get(id)} online=${online} now=${work.now} />
            ${attempt?.activity?.length > 0 && html`<ul class="agent-events">
              ${attempt.activity.slice(-8).reverse().map((event, index) => html`<li key=${index}>${event.tool || event.kind}</li>`)}
            </ul>`}
            ${messages.length > 0 && html`<ul class="agent-events">
              ${messages.map((message) => html`<li key=${`${message.source}/${message.id}`}>
                <span>${label(message.source)} → ${label(message.to)}</span>
                <${StatusValue} status=${message.status} />
              </li>`)}
            </ul>`}
            ${!messages.length && !attempt?.activity?.length && !work.reports.has(id) && html`<p class="muted">No recent activity.</p>`}
          </section>
        </div>
        <div class="agent-page-side">
          ${renderComposer(agent)}
          ${data && html`<${Permissions} key=${refresh} saved=${data}
            agents=${agents} label=${label} api=${api} onSaved=${setData} reload=${reload} />`}
        </div>
      </div>`}
    </main>`;
}
