import { html, useEffect, useRef, useState } from "./preact-htm.module.js";

const route = (action) => `/api/managed/decision_${action}`;
const outcomes = new Map([
  ["approved", "Approved"], ["denied", "Denied"], ["answered", "Answered"],
]);

async function readPending(api, active) {
  const rows = [];
  let after = 0;
  while (active()) {
    const page = await api(route("list"), { after });
    rows.push(...page.decisions);
    if (page.next_after == null) break;
    if (!Number.isSafeInteger(page.next_after) || page.next_after <= after) {
      throw new Error("The decision list did not advance.");
    }
    after = page.next_after;
  }
  return rows;
}

export function useDecisionInbox(api, tick) {
  const [pending, setPending] = useState([]);
  const [readState, setReadState] = useState({ loading: true });
  const [retained, setRetained] = useState(() => new Map());
  const [receipts, setReceipts] = useState([]);
  const reader = useRef(null);
  const refresh = () => reader.current?.();

  useEffect(() => {
    let active = true;
    let reading = false;
    let requested = false;
    reader.current = async () => {
      requested = true;
      if (reading) return;
      reading = true;
      // Let a page scan finish, then reconcile events that arrived while it ran.
      while (active && requested) {
        requested = false;
        try {
          const rows = await readPending(api, () => active);
          if (!active) break;
          setPending(rows);
          setReadState({});
        } catch (error) {
          if (!active) break;
          const unconfigured = error.code === "managed_setup_required";
          if (unconfigured || error.status === 401 || error.status === 403) setPending([]);
          setReadState(unconfigured ? {} : { error: error.message });
        }
      }
      reading = false;
    };
    return () => {
      active = false;
      reader.current = null;
    };
  }, [api]);

  useEffect(() => { reader.current?.(); }, [api, tick]);

  // A decision event can remove a submitted row before the answer response arrives.
  function retain(row, keep) {
    setRetained((current) => {
      const next = new Map(current);
      if (keep) next.set(row.id, row);
      else next.delete(row.id);
      return next;
    });
  }

  const dismiss = (id) => setReceipts((current) => current.filter((item) => item.id !== id));
  function resolve(row) {
    retain(row, false);
    setPending((current) => current.filter((item) => item.id !== row.id));
    setReceipts((current) => [...current.filter((item) => item.id !== row.id), row]);
    refresh();
  }

  const rows = new Map(pending.map((row) => [row.id, row]));
  for (const [id, row] of retained) if (!rows.has(id)) rows.set(id, row);
  for (const row of receipts) rows.delete(row.id);
  return { rows: [...rows.values()], receipts, readState, refresh, retain, resolve, dismiss };
}

function DecisionRequest({ row, api, onOpenBoard, retain, resolve, label }) {
  const [denying, setDenying] = useState(false);
  const [answer, setAnswer] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [error, setError] = useState(null);
  const active = useRef(false);
  const moveFocus = useRef(false);
  const denyTrigger = useRef(null);
  const reasonField = useRef(null);
  const approval = row.kind === "approval";
  const inputId = `decision-input-${row.id}`;

  useEffect(() => {
    if (!moveFocus.current) return;
    moveFocus.current = false;
    (denying ? reasonField : denyTrigger).current?.focus();
  }, [denying]);

  function toggleDenial() {
    moveFocus.current = true;
    setDenying(!denying);
  }

  function accept(saved) {
    if (saved.id !== row.id || !outcomes.has(saved.status)) {
      throw new Error("The decision result could not be confirmed.");
    }
    resolve(saved);
  }

  async function checkResult(failure) {
    try {
      const saved = await api(route("result"), { id: row.id });
      if (saved.id === row.id && saved.status === "pending") {
        setUncertain(false);
        retain(row, false);
        setError(failure?.message ?? "This request is still waiting for an answer.");
      } else {
        accept(saved);
      }
    } catch {
      setUncertain(true);
      setError("Could not confirm the saved result. Check again before answering.");
    }
  }

  async function act(args) {
    if (active.current) return;
    active.current = true;
    setBusy(true);
    setError(null);
    retain(row, true);
    try {
      if (!args) {
        await checkResult();
        return;
      }
      try {
        accept(await api(route("answer"), { id: row.id, ...args }));
      } catch (failure) {
        if (!failure.status || failure.status === 409 || failure.status >= 500) {
          await checkResult(failure);
        } else {
          retain(row, false);
          setError(failure.message);
        }
      }
    } finally {
      active.current = false;
      setBusy(false);
    }
  }

  function submit(event) {
    event.preventDefault();
    if (uncertain) return;
    if (denying) act({ status: "denied", ...(reason.trim() && { reason }) });
    else if (!approval && answer.trim()) act({ status: "answered", answer });
  }

  return html`
    <li class="decision-request">
      <h3 class="decision-question">${row.question}</h3>
      <p class="muted decision-meta">
        Requested by <strong>${label(row.requester)}</strong> ·
        ${row.ticket && onOpenBoard
          ? html`<button type="button" class="link" onClick=${() => onOpenBoard(row.project, row.ticket)}>${row.ticket}</button>`
          : html`<code>${row.ticket ?? row.project}</code>`}
      </p>
      ${row.dispatch && html`
        <div class="decision-meta decision-dispatch">
          <div><span class="muted">Action</span> <code>${row.dispatch.action}</code> ·
            <span class="muted">Project</span> <code>${row.project}</code></div>
          <div><span class="muted">Worker</span> <strong>${label(row.dispatch.worker_id)}</strong>
            ${row.dispatch.attempt_id && html` ·
              <span class="muted">Attempt</span> <code>${row.dispatch.attempt_id}</code>`}</div>
          ${row.dispatch.action === "static_reservation" && html`
            <div><span class="muted">Ticket revision</span> <code>${row.dispatch.ticket_version}</code> ·
              <span class="muted">Ready generation</span> <code>${row.dispatch.ready_generation}</code></div>`}
          <div><span class="muted">Operation ID</span> <code>${row.operation_id}</code></div>
        </div>`}
      <p class="decision-context">${row.context}</p>
      ${uncertain ? html`
        <div class="actions"><button type="button" disabled=${busy} onClick=${() => act()}>Check result</button></div>
      ` : html`
        <form onSubmit=${submit} aria-busy=${busy}>
          ${denying ? html`
            <label for=${inputId}>Denial reason <span class="muted">(optional)</span></label>
            <textarea ref=${reasonField} id=${inputId} rows="2" maxlength="4096" disabled=${busy}
              value=${reason} onInput=${(event) => setReason(event.target.value)}></textarea>
          ` : row.kind === "choice" ? html`
            <label for=${inputId}>Choice</label>
            <select id=${inputId} required disabled=${busy}
              value=${answer} onChange=${(event) => setAnswer(event.target.value)}>
              <option value="">Select an option</option>
              ${row.choices.map((choice) => html`<option key=${choice} value=${choice}>${choice}</option>`)}
            </select>
          ` : row.kind === "clarification" ? html`
            <label for=${inputId}>Answer</label>
            <textarea id=${inputId} rows="3" maxlength="4096" required disabled=${busy}
              value=${answer} onInput=${(event) => setAnswer(event.target.value)}></textarea>
          ` : null}
          <div class="actions">
            ${denying ? html`
              <button type="submit" class="deny" disabled=${busy}>Deny</button>
              <button type="button" disabled=${busy} onClick=${toggleDenial}>Cancel</button>
            ` : html`
              ${approval ? html`
                <button type="button" class="approve" disabled=${busy}
                  onClick=${() => act({ status: "approved" })}>Approve</button>
              ` : html`
                <button type="submit" disabled=${busy || !answer.trim()}>Submit answer</button>
              `}
              <button type="button" class="deny" ref=${denyTrigger} disabled=${busy} onClick=${toggleDenial}>Deny…</button>
            `}
          </div>
        </form>
      `}
      ${error && html`<p class="error" role="alert">${error}</p>`}
    </li>`;
}

export function DecisionRequests({ inbox, api, onOpenBoard, label = (id) => id }) {
  const { rows, receipts, readState, refresh, retain, resolve, dismiss } = inbox;
  return html`
    ${readState.loading && html`<p class="muted" role="status">Loading decision requests…</p>`}
    ${readState.error && html`
      <p class="error" role="alert">Could not load decision requests. ${readState.error}</p>
      <button type="button" onClick=${refresh}>Retry decision list</button>
    `}
    ${receipts.map((row) => html`
      <div class="decision-receipt" key=${row.id}>
        <div role="status">
          <strong class=${row.status === "denied" ? "tone-bad" : "tone-ok"}>${outcomes.get(row.status)}</strong>
          <span> · ${row.question}</span>
          ${(row.reason || row.answer) && html`<div class="decision-context">${row.reason ?? row.answer}</div>`}
        </div>
        <button type="button" class="link" onClick=${() => dismiss(row.id)}>Dismiss</button>
      </div>`)}
    ${rows.length > 0 && html`
      <ul class="decision-requests">
        ${rows.map((row) => html`
          <${DecisionRequest} key=${row.id} row=${row} api=${api} onOpenBoard=${onOpenBoard}
            retain=${retain} resolve=${resolve} label=${label} />`)}
      </ul>`}
  `;
}
