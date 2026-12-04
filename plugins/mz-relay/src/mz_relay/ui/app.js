// The mz-relay UI: agents, live traffic, the held queue, a composer and the user's inbox.
import { Board } from "./board.js";
import { DecisionRequests, useDecisionInbox } from "./decisions.js";
import { createManagedDashboard, ManagedView } from "./managed.js";
import { Notes } from "./notes.js";
import { html, render, useCallback, useEffect, useRef, useState } from "./preact-htm.module.js";
import { StatusValue } from "./status.js";
import { useWorkerUsage, WorkerUsage } from "./usage.js";
import {
  USER,
  clockTime,
  createRelayStateReader,
  emptyModel,
  filterMessages,
  invalidateAgentUsage,
  isStateChurn,
  mergeInbox,
  viewTabs,
} from "./view.js";
import { WorkReport, watchWorkReports } from "./work.js";

const STATUSES = ["queued", "held", "delivering", "handed_off", "delivered", "fallback", "leased", "acked", "denied", "undeliverable", "expired"];
const KINDS = ["request", "inform", "reply", "done"];
const STREAM_EVENTS = ["message", "presence", "ext"];
const REFRESH_MS = 250;

async function api(path, body, signal) {
  const init = body === undefined
    ? {}
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const resp = await fetch(path, { ...init, credentials: "same-origin", signal });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw Object.assign(new Error(data.error?.message ?? `${resp.status} ${resp.statusText}`), {
      status: resp.status, code: data.error?.code,
    });
  }
  return data;
}

const messageUrl = (m) => `/api/message?source=${encodeURIComponent(m.source)}&id=${encodeURIComponent(m.id)}`;

function Route({ m }) {
  const name = (who) => (who === USER ? html`<b class="user">you</b>` : who);
  return html`<span class="route">${name(m.source)} → ${name(m.to)}</span>`;
}

function Body({ m }) {
  const [detail, setDetail] = useState(null);
  const [error, setError] = useState(null);
  useEffect(() => {
    api(messageUrl(m)).then(setDetail, (e) => setError(e.message));
  }, [m.source, m.id]);
  if (error) return html`<p class="error">${error}</p>`;
  if (!detail) return html`<p class="muted">loading…</p>`;
  const env = detail.envelope;
  return html`
    <div class="detail">
      <dl>
        <dt>kind</dt><dd>${env.kind}</dd>
        <dt>context</dt><dd><code>${env.context_id}</code></dd>
        <dt>hop</dt><dd>${env.hop}</dd>
        ${detail.reason && html`<dt>reason</dt><dd>${detail.reason}</dd>`}
      </dl>
      <pre class="body">${env.body}</pre>
    </div>`;
}

function Agents({ agents, work, active = true, paused }) {
  const usage = useWorkerUsage(api, agents.map(({ name, usageEpoch }) => ({
    worker_id: name, usageEpoch,
  })), active, paused);
  return html`
    <section class="panel">
      <h2>Agents <span class="count">${agents.filter((a) => a.online).length}/${agents.length} online</span></h2>
      <ul class="agents">
        ${agents.map((a) => html`
          <li key=${a.name}>
            <span class="dot ${a.online ? "on" : "off"}" title=${a.online ? "online" : "offline"}></span>
            <span class="name">${a.name}</span>
            <span class="tag label-${a.label}">${a.label}</span>
            <span class="muted">${a.harness} · ${a.role}</span>
            <${WorkerUsage} usage=${usage.get(a.name)} online=${a.online} />
            <${WorkReport} report=${work.reports.get(a.name)} online=${a.online} now=${work.now} />
          </li>`)}
      </ul>
    </section>`;
}

function HeldItem({ m, onDone }) {
  const [open, setOpen] = useState(false);
  const [denying, setDenying] = useState(false);
  const [reason, setReason] = useState("");
  const [error, setError] = useState(null);
  const decide = async (decision) => {
    setError(null);
    const args = { source: m.source, id: m.id, decision };
    if (decision === "deny" && reason.trim()) args.reason = reason.trim();
    try {
      await api("/api/decide", args);
      onDone();
    } catch (e) {
      setError(e.message);
    }
  };
  return html`
    <li class="held">
      <div class="row">
        <span>${m.source} <span class="tag label-${m.source_label}">${m.source_label}</span>
          → ${m.to} <span class="tag label-${m.to_label}">${m.to_label ?? "not in roster"}</span></span>
        <span class="muted">${clockTime(m.time)}</span>
      </div>
      ${!open && html`<p class="preview">${m.preview}</p>`}
      ${open && html`<${Body} m=${m} />`}
      <div class="actions">
        ${!open && html`<button onClick=${() => setOpen(true)}>Review</button>`}
        ${open && !denying && html`
          <button class="approve" onClick=${() => decide("approve")}>Approve</button>
          <button class="deny" onClick=${() => setDenying(true)}>Deny…</button>`}
        ${denying && html`
          <input aria-label="Reason shown to the sender" placeholder="reason (optional)"
            value=${reason} onInput=${(e) => setReason(e.target.value)} />
          <button class="deny" onClick=${() => decide("deny")}>Deny</button>
          <button onClick=${() => setDenying(false)}>Cancel</button>`}
      </div>
      ${error && html`<p class="error">${error}</p>`}
    </li>`;
}

function Held({ held, decisions, onChange, onOpenBoard }) {
  const count = held.length + decisions.rows.length;
  return html`
    <section class="panel">
      <h2>Held for you <span class="count" aria-live="polite">${count}</span></h2>
      ${!count && !decisions.readState.loading && !decisions.readState.error
        && html`<p class="muted">Nothing is waiting for an answer.</p>`}
      <${DecisionRequests} inbox=${decisions} api=${api} onOpenBoard=${onOpenBoard} />
      ${held.length > 0 && html`
        <ul>${held.map((m) => html`<${HeldItem} key=${`${m.source}/${m.id}`} m=${m} onDone=${onChange} />`)}</ul>`}
    </section>`;
}

function Timeline({ log, agents }) {
  const [filter, setFilter] = useState({ agent: "", status: "", text: "" });
  const [openKey, setOpenKey] = useState(null);
  const set = (key) => (e) => setFilter({ ...filter, [key]: e.target.value });
  const shown = filterMessages(log, filter).slice().reverse();
  return html`
    <section class="panel timeline">
      <h2>Messages</h2>
      <div class="filters">
        <select aria-label="Agent" value=${filter.agent} onChange=${set("agent")}>
          <option value="">all agents</option>
          <option value=${USER}>you</option>
          ${agents.map((a) => html`<option value=${a.name}>${a.name}</option>`)}
        </select>
        <select aria-label="Status" value=${filter.status} onChange=${set("status")}>
          <option value="">any status</option>
          ${STATUSES.map((s) => html`<option value=${s}>${s}</option>`)}
        </select>
        <input type="search" aria-label="Search" placeholder="search" value=${filter.text} onInput=${set("text")} />
      </div>
      ${shown.length === 0 && html`<p class="muted">No messages.</p>`}
      <ul class="messages">
        ${shown.map((m) => {
          const key = `${m.source}/${m.id}`;
          const open = key === openKey;
          return html`
            <li key=${key} class=${open ? "open" : ""}>
              <button class="row plain" aria-expanded=${open} onClick=${() => setOpenKey(open ? null : key)}>
                <span class="muted time">${clockTime(m.time)}</span>
                <${Route} m=${m} />
                <span class="kind">${m.kind}</span>
                <${StatusValue} status=${m.status} />
              </button>
              ${open ? html`<${Body} m=${m} />` : html`<p class="preview">${m.preview}</p>`}
            </li>`;
        })}
      </ul>
    </section>`;
}

function Composer({ agents, replyTo, onClearReply }) {
  const [to, setTo] = useState("");
  const [kind, setKind] = useState("request");
  const [body, setBody] = useState("");
  const [note, setNote] = useState(null);
  useEffect(() => {
    if (replyTo) {
      setTo(replyTo.source);
      setKind("reply");
    }
  }, [replyTo]);
  const target = to || agents[0]?.name || "";
  const send = async (e) => {
    e.preventDefault();
    const args = { to: target, kind, body };
    if (replyTo) args.in_reply_to = replyTo.id;
    try {
      const sent = await api("/api/send", args);
      setBody("");
      setNote({ ok: true, text: `sent ${sent.id} to ${target} (${sent.status})` });
      onClearReply();
    } catch (err) {
      setNote({ ok: false, text: err.message });
    }
  };
  return html`
    <section class="panel">
      <h2>Message an agent</h2>
      <form class="composer" onSubmit=${send}>
        <div class="row">
          <select aria-label="To" value=${target} onChange=${(e) => setTo(e.target.value)}>
            ${!target && html`<option value="">No agents available</option>`}
            ${agents.map((a) => html`<option value=${a.name}>${a.name}</option>`)}
          </select>
          <select aria-label="Kind" value=${kind} onChange=${(e) => setKind(e.target.value)}>
            ${KINDS.map((k) => html`<option value=${k}>${k}</option>`)}
          </select>
        </div>
        ${replyTo && html`
          <p class="muted">answering <code>${replyTo.id}</code>
            <button type="button" class="link" onClick=${onClearReply}>clear</button></p>`}
        <textarea aria-label="Message" rows="5" placeholder="Write as yourself; the agent sees it comes from you."
          value=${body} onInput=${(e) => setBody(e.target.value)}></textarea>
        <button type="submit" disabled=${!target || (!body.trim() && kind !== "done")}>Send</button>
        ${note && html`<p class=${note.ok ? "muted" : "error"} role="status">${note.text}</p>`}
      </form>
    </section>`;
}

function Inbox({ inbox, onAck, onReply }) {
  return html`
    <section class="panel">
      <h2>Your inbox <span class="count" aria-live="polite">${inbox.length}</span></h2>
      ${inbox.length === 0 && html`<p class="muted">No messages from agents.</p>`}
      <ul>
        ${inbox.map((m) => html`
          <li key=${m.id} class="inbox">
            <div class="row"><span>from <b>${m.source}</b> · ${m.kind}</span><span class="muted">${clockTime(m.time)}</span></div>
            <pre class="body">${m.body}</pre>
            <div class="actions">
              <button onClick=${() => onReply(m)}>Reply</button>
              <button onClick=${() => onAck(m)}>Mark handled</button>
            </div>
          </li>`)}
      </ul>
    </section>`;
}

function DashboardBoard({ tick, onOpenBoard }) {
  const [projects, setProjects] = useState(null);
  const [error, setError] = useState(null);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let current = true;
    async function readProjects() {
      const projects = [];
      let after = null;
      do {
        const page = await api("/api/ext/board/projects", after ? { after } : {});
        if (!current) return projects;
        projects.push(...page.projects);
        after = page.next_cursor;
      } while (after);
      return projects;
    }
    readProjects().then((projects) => {
      if (!current) return;
      setProjects(projects);
      setError(null);
    }, (error) => {
      if (!current) return;
      setProjects(null);
      setError(error.message);
    });
    return () => { current = false; };
  }, [tick, retry]);

  return html`
    <section class="panel">
      <h2>Board projects</h2>
      ${!projects && !error && html`<p class="muted" role="status">Loading Board projects…</p>`}
      ${error && html`<p class="error" role="alert">${error} <button onClick=${() => setRetry((n) => n + 1)}>Retry Board</button></p>`}
      ${projects?.length === 0 && html`<p class="muted">No Board projects yet.</p>`}
      ${projects?.length > 0 && html`<ul class="dashboard-projects">
        ${projects.map(({ name, title, archived }) => html`
          <li key=${name}>
            <button class="link" onClick=${() => onOpenBoard(name)}>${title} (${name})</button>
            ${archived && html`<span class="muted"> · archived</span>`}
          </li>`)}
      </ul>`}
    </section>`;
}

function App() {
  const [model, setModel] = useState(emptyModel);
  const [relayRead, setRelayRead] = useState("loading");
  const [inbox, setInbox] = useState([]);
  const [reports, setReports] = useState(() => new Map());
  const [reportClock, setReportClock] = useState(Date.now);
  const work = {
    reports, now: reportClock,
    presence: new Map(model.agents.map(({ name, online }) => [name, online])),
  };
  const [stream, setStream] = useState("connecting");
  const [error, setError] = useState(null);
  const [stateFailure, setStateFailure] = useState(null);
  const [replyTo, setReplyTo] = useState(null);
  const [tab, setTab] = useState("relay");
  const [dashboard] = useState(() => createManagedDashboard({ api }));
  const [boardTarget, setBoardTarget] = useState(null);
  const [extTick, setExtTick] = useState(0);
  const [boardCommentTick, setBoardCommentTick] = useState(0);
  const [decisionTick, setDecisionTick] = useState(0);
  const decisions = useDecisionInbox(api, decisionTick);
  const bumpExt = () => setExtTick((n) => n + 1);
  const refreshDecisions = () => setDecisionTick((n) => n + 1);
  const timer = useRef(null);
  // The stream handler outlives renders, so it reads the newest model through a ref.
  const latest = useRef(model);

  const [stateReader] = useState(() => createRelayStateReader(
    (signal) => api("/api/state", undefined, signal),
    () => latest.current,
    (fresh) => {
      latest.current = fresh;
      setModel(fresh);
      setRelayRead("ready");
      setStateFailure(null);
      setError(null);
    },
    (e) => {
      setRelayRead((current) => current === "ready" ? current : "failed");
      const transient = isStateChurn(e);
      setStateFailure(transient ? e.message : null);
      if (!transient) setError(e.message);
    },
  ));
  const reload = stateReader.reload;
  const reloadSoon = useCallback(() => {
    clearTimeout(timer.current);
    timer.current = setTimeout(reload, REFRESH_MS);
  }, [reload]);
  const pullInbox = useCallback(async () => {
    try {
      const result = await api("/api/inbox", {});
      setInbox((current) => mergeInbox(current, result));
    } catch (e) {
      setError(e.message);
    }
  }, []);

  useEffect(() => {
    if (!reports.size) return;
    setReportClock(Date.now());
    const clock = setInterval(() => setReportClock(Date.now()), 60_000);
    return () => clearInterval(clock);
  }, [reports]);

  useEffect(() => {
    reload();
    pullInbox();
    const workReports = watchWorkReports(api, setReports);
    const source = new EventSource("/api/events");
    const invalidateUsage = () => {
      latest.current = invalidateAgentUsage(latest.current);
      setModel(latest.current);
    };
    const onEvent = (e) => {
      const entry = JSON.parse(e.data);
      const result = stateReader.observe(entry);
      latest.current = result.model;
      setModel(result.model);
      if (result.ext === "decisions") {
        refreshDecisions();
        return;
      }
      // Comment updates need only the drawer. Overview reads can reclaim claims.
      if (result.ext === "board" && entry.action === "comment") {
        setBoardCommentTick((n) => n + 1);
        return;
      }
      // Work reports are independent of Board's lease-maintaining overview.
      if (result.ext === "work") {
        workReports.refresh();
        return;
      }
      if (result.ext === "managed") workReports.refresh();
      const unknownAgent = entry.kind === "presence"
        && !result.model.agents.some((agent) => agent.name === entry.agent);
      if (result.refresh || unknownAgent) reloadSoon();
      if (result.ext) bumpExt();
      if (result.inbox) pullInbox();
      dashboard.handleStreamEvent(e, entry);
    };
    STREAM_EVENTS.forEach((name) => source.addEventListener(name, onEvent));
    source.addEventListener("reset", (event) => {
      const { last_seq: head, stream_id: streamId } = JSON.parse(event.data);
      latest.current = stateReader.reset(head, streamId);
      if (latest.current.relay === null) setRelayRead("loading");
      setModel(latest.current);
      setStream("live");
      reload();
      workReports.refresh();
      refreshDecisions();
      bumpExt();
      dashboard.handleStreamEvent(event);
    });
    source.addEventListener("relay-error", (e) => setError(JSON.parse(e.data).error.message));
    // Hello confirms relayd answered. Board reconciles through replay or a reset.
    source.addEventListener("hello", (event) => {
      const { head, last_seq: cursor, stream_id: streamId, reset_pending: resetPending } = JSON.parse(event.data);
      const { waitForReset, model: recreated } = stateReader.hello(head ?? cursor, streamId, cursor, resetPending);
      if (waitForReset) return;
      if (recreated) {
        latest.current = recreated;
        setModel(recreated);
        setRelayRead("loading");
      }
      setStream("live");
      reload();
      workReports.refresh();
      refreshDecisions();
      dashboard.handleStreamEvent(event);
    });
    source.onerror = (event) => {
      stateReader.invalidate();
      invalidateUsage();
      setStream("reconnecting");
      dashboard.handleStreamEvent(event);
    };
    return () => {
      stateReader.invalidate();
      clearTimeout(timer.current);
      source.close();
      workReports.stop();
    };
  }, []);

  const ack = async (m) => {
    try {
      await api("/api/ack", { id: m.id });
      setInbox((current) => current.filter((x) => x.id !== m.id));
    } catch (e) {
      setError(e.message);
    }
  };

  const [relayTab, ...extensionTabs] = viewTabs(model.extensions);
  const tabs = [relayTab, "dashboard", ...extensionTabs];
  const openBoard = (projectId, ticketId = null) => {
    setBoardTarget({ projectId, ticketId });
    setTab("board");
  };
  const showTab = (name) => {
    if (name === "board" && tab !== "board") setBoardTarget(null);
    setTab(name);
  };
  const openBoardIfEnabled = extensionTabs.includes("board") ? openBoard : null;
  return html`
    <header class="app-header">
      <h1>mz-relay</h1>
      <span class="stream ${stream}" role="status">${stream}</span>
      ${model.relay && html`<span class="muted">relayd ${model.relay.version} · pid ${model.relay.pid}</span>`}
      <nav class="tabs" aria-label="Views">
        ${tabs.map((name) => html`
          <button class=${tab === name ? "active" : ""} aria-pressed=${tab === name} onClick=${() => showTab(name)}>${name}</button>`)}
      </nav>
    </header>
    ${error && html`<p class="banner error" role="alert">${error}</p>`}
    ${stateFailure && html`<p class="banner error" role="alert">${stateFailure}
      <button type="button" onClick=${() => { setStateFailure(null); reload(); }}>Retry</button>
    </p>`}
    ${tab === "dashboard" && html`
      <main class="wide">
        <${ManagedView} controller=${dashboard} work=${work} onOpenBoard=${openBoardIfEnabled} relayOverview=${relayRead !== "ready" ? html`
          <p role="status" class="panel muted">${relayRead === "loading" ? "Loading relay activity…" : "Relay activity is unavailable."}</p>
        ` : html`
          <div class="managed-grid">
            <${Timeline} log=${model.log} agents=${model.agents} />
            <div class="managed-context">
              <${Agents} agents=${model.agents} work=${work} paused=${stream !== "live"} />
              ${openBoardIfEnabled && html`<${DashboardBoard} tick=${extTick} onOpenBoard=${openBoardIfEnabled} />`}
            </div>
          </div>`} />
      </main>`}
    ${tab === "board" && html`
      <main class="wide"><${Board} api=${api} agents=${model.agents} tick=${extTick} commentTick=${boardCommentTick} target=${boardTarget} /></main>`}
    ${tab === "notes" && html`<main class="wide"><${Notes} api=${api} tick=${extTick} /></main>`}
    <main class="relay-view" hidden=${tab !== "relay"}>
      <${Timeline} log=${model.log} agents=${model.agents} />
      <div class="col relay-roster">
        <${Agents} agents=${model.agents} work=${work} active=${tab === "relay"} paused=${stream !== "live"} />
        <${Held} held=${model.held} decisions=${decisions} onChange=${reload}
          onOpenBoard=${openBoardIfEnabled} />
      </div>
      <div class="col relay-actions">
        <${Composer} agents=${model.agents} replyTo=${replyTo} onClearReply=${() => setReplyTo(null)} />
        <${Inbox} inbox=${inbox} onAck=${ack} onReply=${setReplyTo} />
      </div>
    </main>`;
}

const root = document.getElementById("app");
// Preact appends to what is there, so the loading note goes first.
root.replaceChildren();
render(html`<${App} />`, root);
