// The mz-relay UI: agents, live traffic, the held queue, a composer and the user's inbox.
import { AgentGroups, AgentPage } from "./agents.js";
import { Board } from "./board.js";
import { DashboardStats } from "./dashboard.js";
import { DecisionRequests, useDecisionInbox } from "./decisions.js";
import { createManagedDashboard, ManagedView } from "./managed.js";
import { AppNavigation } from "./navigation.js";
import { Notes } from "./notes.js";
import { html, render, useCallback, useEffect, useRef, useState } from "./preact-htm.module.js";
import { StatusValue } from "./status.js";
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
import { watchWorkReports } from "./work.js";

const STATUSES = ["queued", "held", "delivering", "handed_off", "delivered", "fallback", "leased", "acked", "finished", "denied", "undeliverable", "expired"];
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

const THEMES = ["auto", "enamel", "paper"];
const initialTheme = () => {
  const param = new URLSearchParams(window.location.search).get("theme");
  return THEMES.includes(param) ? param : "auto";
};

function Route({ m, label }) {
  const name = (who) => (who === USER ? html`<b class="user">you</b>` : label(who));
  return html`<span class="route">${name(m.source)} → ${name(m.to)}</span>`;
}

function Body({ m, label, history = false }) {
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
        ${history && html`<dt>Route</dt><dd><${Route} m=${env} label=${label} /></dd>
          <dt>Status</dt><dd><${StatusValue} status=${detail.status} /></dd>`}
        <dt>kind</dt><dd>${env.kind}</dd>
        <dt>context</dt><dd><code>${env.context_id}</code></dd>
        <dt>hop</dt><dd>${env.hop}</dd>
        ${detail.reason && html`<dt>reason</dt><dd>${detail.reason}</dd>`}
      </dl>
      <pre class="body">${env.body}</pre>
    </div>`;
}

function HeldItem({ m, onDone, label }) {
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
        <span>${label(m.source)} <span class="tag label-${m.source_label}">${m.source_label}</span>
          → ${label(m.to)} <span class="tag label-${m.to_label}">${m.to_label ?? "not in roster"}</span></span>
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

function Held({ held, decisions, onChange, onOpenBoard, label }) {
  const count = held.length + decisions.rows.length;
  return html`
    <section class="panel held-panel" id="held-for-you" tabindex="-1" aria-labelledby="held-heading">
      <h2 id="held-heading">Held for you <span class="count" aria-live="polite">${count}</span></h2>
      ${!count && !decisions.readState.loading && !decisions.readState.error
        && html`<p class="muted">Nothing is waiting for an answer.</p>`}
      <${DecisionRequests} inbox=${decisions} api=${api} onOpenBoard=${onOpenBoard} label=${label} />
      ${held.length > 0 && html`
        <ul>${held.map((m) => html`<${HeldItem} key=${`${m.source}/${m.id}`} m=${m} onDone=${onChange} label=${label} />`)}</ul>`}
    </section>`;
}

function Timeline({ log, agents, history, headingId, openRelay, label }) {
  const [filter, setFilter] = useState({ agent: "", status: "", text: "" });
  const [openKey, setOpenKey] = useState(null);
  const [requestedPage, setPage] = useState(0);
  const set = (key) => (event) => {
    setFilter({ ...filter, [key]: event.target.value });
    setPage(0);
    setOpenKey(null);
  };
  const matching = openRelay ? log : filterMessages(log, filter);
  const pageSize = openRelay ? 5 : 20;
  const lastPage = Math.max(0, Math.ceil(matching.length / pageSize) - 1);
  const page = Math.min(requestedPage, lastPage);
  const start = page * pageSize;
  const end = Math.min(start + pageSize, matching.length);
  const shown = matching.slice(matching.length - end, matching.length - start).reverse();
  function movePage(next) {
    setPage(next);
    setOpenKey(null);
  }
  return html`
    <section class=${openRelay ? "panel timeline timeline-compact" : "panel timeline"}>
      <h2 id=${headingId} tabindex=${headingId ? -1 : null}>
        ${openRelay ? "Recent activity" : "Messages"}
        ${openRelay && html`<button class="link" onClick=${openRelay}>Open Relay</button>`}
      </h2>
      ${history?.id && html`
        <section id="relay-history-message" class="trace-surface" data-theme="enamel" tabindex="-1" aria-label="Selected historical message">
          <h3>Selected message</h3>
          <${Body} key=${`${history.source}/${history.id}`} m=${history} label=${label} history />
        </section>`}
      ${!openRelay && html`<div class="filters">
        <select aria-label="Agent" value=${filter.agent} onChange=${set("agent")}>
          <option value="">all agents</option>
          <option value=${USER}>you</option>
          ${agents.map((id) => html`<option value=${id}>${label(id)}</option>`)}
        </select>
        <select aria-label="Status" value=${filter.status} onChange=${set("status")}>
          <option value="">any status</option>
          ${STATUSES.map((s) => html`<option value=${s}>${s}</option>`)}
        </select>
        <input type="search" aria-label="Search" placeholder="search" value=${filter.text} onInput=${set("text")} />
      </div>`}
      ${shown.length === 0 && html`<p class="muted">No messages.</p>`}
      <ul class="messages">
        ${shown.map((m) => {
          const key = `${m.source}/${m.id}`;
          const open = key === openKey;
          return html`
            <li key=${key} class=${open ? "open" : ""}>
              <button class="row plain" aria-expanded=${open} onClick=${() => setOpenKey(open ? null : key)}>
                <span class="muted time">${clockTime(m.time)}</span>
                <${Route} m=${m} label=${label} />
                <span class="kind">${m.kind}</span>
                ${openRelay && html`<span class="preview">${m.preview}</span>`}
                <${StatusValue} status=${m.status} />
              </button>
              ${open ? html`<div class="trace-surface message-trace" data-theme="enamel">
                <dl class="trace-stops">
                  <div><dt>From</dt><dd>${label(m.source)}</dd></div>
                  <div><dt>To</dt><dd>${label(m.to)}</dd></div>
                  <div><dt>Message status</dt><dd><${StatusValue} status=${m.status} /></dd></div>
                </dl>
                ${m.status === "handed_off" && html`<p class="trace-receipt">Delivery to the agent is still unconfirmed.</p>`}
              </div><${Body} key=${key} m=${m} />` : !openRelay && html`<p class="preview">${m.preview}</p>`}
            </li>`;
        })}
      </ul>
      ${lastPage > 0 && html`
        <nav class="timeline-pager" aria-label=${openRelay ? "Recent activity pages" : "Message pages"}>
          <span class="muted" aria-live="polite">${start + 1}–${end} of ${matching.length}</span>
          <div class="row">
            <button aria-label="Newer messages" disabled=${page === 0} onClick=${() => movePage(page - 1)}>Newer</button>
            <button aria-label="Older messages" disabled=${page === lastPage} onClick=${() => movePage(page + 1)}>Older</button>
          </div>
        </nav>`}
    </section>`;
}

function Composer({ agents, replyTo, onClearReply, fixedTo, label }) {
  const [to, setTo] = useState("");
  const [kind, setKind] = useState("request");
  const [body, setBody] = useState("");
  const [note, setNote] = useState(null);
  const [sending, setSending] = useState(false);
  useEffect(() => {
    if (replyTo) {
      setTo(replyTo.source);
      setKind("reply");
    }
  }, [replyTo]);
  const target = fixedTo ?? (to || agents?.[0] || "");
  const send = async (e) => {
    e.preventDefault();
    if (sending) return;
    setSending(true);
    const args = { to: target, kind, body };
    if (replyTo) args.in_reply_to = replyTo.id;
    try {
      const sent = await api("/api/send", args);
      setBody("");
      setNote({ ok: true, text: `Sent to ${label(target)} (${sent.status}).` });
      onClearReply?.();
    } catch (err) {
      setNote({ ok: false, text: err.message });
    } finally {
      setSending(false);
    }
  };
  return html`
    <section class="panel">
      <h2>${fixedTo ? `Message ${label(fixedTo)}` : "Message an agent"}</h2>
      <form class="composer" onSubmit=${send}>
        <div class="row">
          ${!fixedTo && html`<select aria-label="To" value=${target} onChange=${(e) => setTo(e.target.value)}>
            ${!target && html`<option value="">No agents available</option>`}
            ${target && !agents.includes(target) && html`<option value=${target}>${label(target)}</option>`}
            ${agents.map((id) => html`<option value=${id}>${label(id)}</option>`)}
          </select>`}
          <select aria-label="Kind" value=${kind} onChange=${(e) => setKind(e.target.value)}>
            ${KINDS.map((k) => html`<option value=${k}>${k}</option>`)}
          </select>
        </div>
        ${replyTo && html`
          <p class="muted">answering <code>${replyTo.id}</code>
            <button type="button" class="link" onClick=${onClearReply}>clear</button></p>`}
        <textarea aria-label="Message" rows="5" placeholder="Write as yourself; the agent sees it comes from you."
          value=${body} onInput=${(e) => setBody(e.target.value)}></textarea>
        <button type="submit" class="btn-primary" disabled=${sending || !target || (!body.trim() && kind !== "done")}>Send</button>
        ${note && html`<p class=${note.ok ? "muted" : "error"} role="status">${note.text}</p>`}
      </form>
    </section>`;
}

function Inbox({ inbox, onAck, onReply, label }) {
  return html`
    <section class="panel">
      <h2>Your inbox <span class="count" aria-live="polite">${inbox.length}</span></h2>
      ${inbox.length === 0 && html`<p class="muted">No messages from agents.</p>`}
      <ul>
        ${inbox.map((m) => html`
          <li key=${m.id} class="inbox">
            <div class="row"><span>from <b>${label(m.source)}</b> · ${m.kind}</span><span class="muted">${clockTime(m.time)}</span></div>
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
        ${projects.map(({ name, title, zone, archived }) => html`
          <li key=${name}>
            <button class="link" onClick=${() => onOpenBoard(name)}>${title} (${name})</button>
            <span class="muted"> · ${zone}</span>
            ${archived && html`<span class="muted"> · archived</span>`}
          </li>`)}
      </ul>`}
    </section>`;
}

function App() {
  const [model, setModel] = useState(emptyModel);
  const [directory, setDirectory] = useState([]);
  const [directoryTick, refreshDirectory] = useState(0);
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
  const [theme, setTheme] = useState(initialTheme);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
  }, [theme]);
  const cycleTheme = () => setTheme((current) => THEMES[(THEMES.indexOf(current) + 1) % THEMES.length]);
  const [tab, setTab] = useState("dashboard");
  const [agentTarget, setAgentTarget] = useState(null);
  const returningAgent = useRef(null);
  const [statsFilters, setStatsFilters] = useState({ hours: 168, project: "" });
  const [relayTarget, setRelayTarget] = useState(null);
  useEffect(() => {
    if (agentTarget || returningAgent.current === null) return;
    const id = returningAgent.current;
    returningAgent.current = null;
    const row = [...document.querySelectorAll("main:not([hidden]) [data-agent]")]
      .find(({ dataset }) => dataset.agent === id);
    row?.querySelector(".agent-link")?.focus();
  }, [agentTarget]);
  useEffect(() => {
    if (tab !== "relay" || !relayTarget) return;
    if (relayTarget.view === "agent") {
      const row = [...document.querySelectorAll("#relay-agents [data-agent]")]
        .find(({ dataset }) => dataset.agent === relayTarget.agent);
      (row ?? document.getElementById("relay-agents"))?.focus();
    } else {
      document.getElementById(relayTarget.id ? "relay-history-message" : "relay-messages")?.focus();
    }
  }, [tab, relayTarget]);
  const [heldJump, setHeldJump] = useState(0);
  useEffect(() => {
    if (heldJump) document.getElementById("held-for-you")?.focus();
  }, [heldJump]);
  const [dashboard] = useState(() => createManagedDashboard({ api }));
  const [boardTarget, setBoardTarget] = useState(null);
  const [noteTarget, setNoteTarget] = useState(null);
  const [extTick, setExtTick] = useState(0);
  const [boardCommentTick, setBoardCommentTick] = useState(0);
  const [decisionTick, setDecisionTick] = useState(0);
  const decisions = useDecisionInbox(api, decisionTick);
  const bumpExt = () => setExtTick((n) => n + 1);
  const refreshDecisions = () => setDecisionTick((n) => n + 1);
  const timer = useRef(null);
  // The stream handler outlives renders, so it reads the newest model through a ref.
  const latest = useRef(model);

  useEffect(() => {
    const controller = new AbortController();
    api("/api/agents", undefined, controller.signal).then(({ agents }) => {
      if (!controller.signal.aborted && Array.isArray(agents)) setDirectory(agents);
    }, (failure) => {
      if (!controller.signal.aborted && [401, 403, 404].includes(failure.status)) setDirectory([]);
    });
    return () => controller.abort();
  }, [directoryTick]);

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
      if (result.ext === "managed") {
        workReports.refresh();
        refreshDirectory((value) => value + 1);
      }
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
      refreshDirectory((value) => value + 1);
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
      refreshDirectory((value) => value + 1);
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
  const tabs = ["dashboard", relayTab, ...extensionTabs];
  const byId = new Map(directory.map((agent) => [agent.id, agent]));
  for (const peer of model.agents) {
    byId.set(peer.name, { id: peer.name, display_name: peer.name, ...peer, ...byId.get(peer.name),
      online: peer.online ?? byId.get(peer.name)?.online });
  }
  const agents = [...byId.values()];
  const names = new Map();
  for (const agent of agents) names.set(agent.display_name, (names.get(agent.display_name) ?? 0) + 1);
  const label = (id) => {
    if (id === USER) return "You";
    const agent = byId.get(id);
    if (!agent) return id;
    return names.get(agent.display_name) > 1
      ? `${agent.display_name} · ${agent.team ?? agent.zone}` : agent.display_name;
  };
  const openAgent = (id) => setAgentTarget(id);
  const backFromAgent = () => {
    returningAgent.current = agentTarget;
    setAgentTarget(null);
  };
  const heldCount = model.held.length + decisions.rows.length;
  const openBoard = (projectId, ticketId = null) => {
    setAgentTarget(null);
    setBoardTarget({ projectId, ticketId });
    setTab("board");
  };
  const openNote = (projectId, noteId) => {
    setAgentTarget(null);
    setNoteTarget({ projectId, noteId });
    setTab("notes");
  };
  const showTab = (name) => {
    if (name === "board" && tab !== "board") setBoardTarget(null);
    if (name === "notes" && tab !== "notes") setNoteTarget(null);
    setAgentTarget(null);
    setRelayTarget(null);
    setTab(name);
  };
  const openBoardIfEnabled = extensionTabs.includes("board") ? openBoard : null;
  const openNoteIfEnabled = extensionTabs.includes("notes") ? openNote : null;
  function openStatisticsTarget(target) {
    if (target.view === "board") {
      openBoardIfEnabled?.(target.project, target.ticket);
      return;
    }
    if (target.view === "agent" && directory.some(({ id }) => id === target.agent)) {
      openAgent(target.agent);
      return;
    }
    setAgentTarget(null);
    setTab("relay");
    setRelayTarget(target.view === "held" ? null : target);
    if (target.view === "held") setHeldJump((n) => n + 1);
  }
  return html`
    <div class="app-shell">
    <${AppNavigation} tabs=${tabs} tab=${tab} onSelect=${showTab} stream=${stream} relay=${model.relay}
      onHeld=${() => openStatisticsTarget({ view: "held" })} heldCount=${heldCount}
      theme=${theme} onTheme=${cycleTheme} />
    <div class="app-content">
    ${error && html`<p class="banner error" role="alert">${error}</p>`}
    ${stateFailure && html`<p class="banner error" role="alert">${stateFailure}
      <button type="button" onClick=${() => { setStateFailure(null); reload(); }}>Retry</button>
    </p>`}
    ${agentTarget && html`<${AgentPage} key=${agentTarget} api=${api} id=${agentTarget}
      seed=${byId.get(agentTarget)} agents=${agents} label=${label} work=${work} liveTick=${directoryTick}
      backLabel=${tab === "dashboard" ? "Team Status" : "Relay"} onBack=${backFromAgent}
      messages=${model.log.filter((message) => [message.source, message.to].includes(agentTarget)).slice(-8).reverse()}
      renderComposer=${(agent) => html`<${Composer} fixedTo=${agent.id} label=${label} />`} />`}
    ${tab === "dashboard" && !agentTarget && html`
      <main class="wide view-dashboard" aria-labelledby="dashboard-heading">
        <h1 class="view-title" id="dashboard-heading">Dashboard</h1>
        <${ManagedView} controller=${dashboard} work=${work} onOpenBoard=${openBoardIfEnabled}
          onOpenAgent=${openAgent} agentDirectory=${byId} agentLabel=${label} relayOverview=${relayRead !== "ready" ? html`
          <p role="status" class="panel muted">${relayRead === "loading" ? "Loading relay activity…" : "Relay activity is unavailable."}</p>
        ` : html`
          <div class="managed-grid">
            <${Timeline} log=${model.log} label=${label} openRelay=${() => showTab("relay")} />
            <div class="managed-context">
              <${AgentGroups} api=${api} agents=${agents} work=${work} paused=${stream !== "live"} onOpen=${openAgent} />
              ${openBoardIfEnabled && html`<${DashboardBoard} tick=${extTick} onOpenBoard=${openBoardIfEnabled} />`}
            </div>
          </div>`} />
        <${DashboardStats} api=${api} filters=${statsFilters} onChange=${setStatsFilters} open=${openStatisticsTarget} agentLabel=${label} />
      </main>`}
    ${tab === "board" && !agentTarget && html`
      <main class="wide view-board" aria-labelledby="board-heading">
        <h1 class="view-title" id="board-heading">Board</h1>
        <${Board} api=${api} agents=${model.agents} tick=${extTick} commentTick=${boardCommentTick}
          target=${boardTarget} onOpenNote=${openNoteIfEnabled} /></main>`}
    ${tab === "notes" && !agentTarget && html`<main class="wide view-notes" aria-labelledby="notes-heading">
      <h1 class="view-title" id="notes-heading">Notes</h1>
      <${Notes} api=${api} tick=${extTick} agentLabel=${label} target=${noteTarget} onOpenTicket=${openBoardIfEnabled} /></main>`}
    <main class="relay-view" aria-labelledby="relay-heading" hidden=${tab !== "relay" || Boolean(agentTarget)}>
      <h1 class="view-title" id="relay-heading">Relay</h1>
      <${Timeline} log=${model.log} agents=${[...byId.keys()]} label=${label} headingId="relay-messages"
        history=${relayTarget?.view === "relay" ? relayTarget : null} />
      <div class="col relay-roster">
        <${AgentGroups} api=${api} agents=${agents} work=${work} active=${tab === "relay" && !agentTarget} paused=${stream !== "live"}
          onOpen=${openAgent} sectionId="relay-agents" selected=${relayTarget?.view === "agent" ? relayTarget.agent : null} />
        <${Held} held=${model.held} decisions=${decisions} onChange=${reload}
          onOpenBoard=${openBoardIfEnabled} label=${label} />
      </div>
      <div class="col relay-actions">
        <${Composer} agents=${[...byId.keys()]} label=${label} replyTo=${replyTo} onClearReply=${() => setReplyTo(null)} />
        <${Inbox} inbox=${inbox} onAck=${ack} onReply=${setReplyTo} label=${label} />
      </div>
    </main>
    </div>
    </div>`;
}

const root = document.getElementById("app");
// Preact appends to what is there, so the loading note goes first.
root.replaceChildren();
render(html`<${App} />`, root);
