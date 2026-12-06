import { html, useEffect, useLayoutEffect, useRef, useState } from "./preact-htm.module.js";
import { Notes } from "./notes.js";

const actionUrl = (action) => `/api/managed/${action}`;
const ARCHIVE_LIMIT = 512 * 1024;
const canReplace = (attempt) => ["lost", "exited"].includes(attempt?.process_state);
const conflict = (error) => error?.status === 409 || error?.code === "conflict";
const uncertain = (error) => error instanceof TypeError || error?.status >= 500;
const unreadableReceipt = () => new TypeError("The relay receipt could not be read. The outcome is unknown.");
// Match the signed-in team-save body budget, including a browser UUID.
const TEAM_SAVE_BODY_LIMIT = 992 * 1024;
const teamSaveSize = (body) => new TextEncoder().encode(
  JSON.stringify({ ...body, operation_id: "0".repeat(36) }),
).length;
const changedRevision = () => Object.assign(
  new Error("The saved team revision changed. Reload the saved team."), { code: "conflict" },
);

function archiveBytes(content) {
  return Uint8Array.from(atob(content), (character) => character.charCodeAt(0));
}

const nonempty = (value) => typeof value === "string" && value.trim().length > 0;
const validZone = (value) => typeof value === "string" && /^[a-z][a-z0-9-]{0,31}$/.test(value);
const relayId = (value) => typeof value === "string" && /^[A-Za-z0-9][A-Za-z0-9-]{7,63}$/.test(value);
const record = (value) => value !== null && typeof value === "object" && !Array.isArray(value);

async function exportedGit(download, receipt) {
  if (download?.export_id !== receipt.export_id || !nonempty(download.archive)
    || typeof download.archive_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(download.archive_sha256)) {
    throw unreadableReceipt();
  }
  const bytes = archiveBytes(download.archive);
  if (bytes.length > ARCHIVE_LIMIT) throw unreadableReceipt();
  // The daemon runs the Restore schema validator before hashing the exact download bytes.
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  const checksum = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
  if (checksum !== download.archive_sha256) throw unreadableReceipt();
  const manifest = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  if (manifest?.version !== 2 || !record(manifest.git) || !validZone(manifest.project?.zone)
    || manifest.project?.slug !== receipt.project_id || manifest.project.revision !== receipt.revision) {
    throw unreadableReceipt();
  }
  return manifest.git;
}

function validReceipt(name, body, result) {
  const target = body.project ?? body.slug;
  if (!nonempty(result?.project_id) || !Number.isSafeInteger(result.revision)
    || result.revision < 0 || (target && result.project_id !== target)) return false;
  switch (name) {
    case "create": return result.revision === 0;
    case "team_save": return result.revision === body.expected_revision + 1;
    case "start":
      return result.revision === body.expected_revision
        && Array.isArray(result.jobs) && result.jobs.every(relayId);
    case "pool_configure":
      return result.pool === body.pool && Array.isArray(result.slots)
        && result.settings_revision === body.expected_revision + 1;
    case "pool_scale":
      return result.pool === body.pool && Array.isArray(result.jobs)
        && result.jobs.length === body.count && result.jobs.every(relayId);
    case "save": return relayId(result.checkpoint_id);
    case "export": return relayId(result.export_id);
    case "restore":
      return Array.isArray(result.restored_refs) && Array.isArray(result.unresolved_refs)
        && result.unresolved_refs.every((ref) => nonempty(ref?.name));
    case "restart": return result.revision === body.expected_revision && relayId(result.job_id);
    default: return false;
  }
}

export function createManagedControls({ api, newId = () => crypto.randomUUID() }) {
  let context = {};
  let generation = 0;
  let teamRead = 0;
  let savedRevision = null;
  const writes = new Map();
  let state = { pending: false, error: null, result: null, action: null, approval: null };
  const listeners = new Set();

  function update(fields) {
    state = { ...state, ...fields };
    for (const listener of listeners) listener(state);
  }

  function setContext(next) {
    const changed = context.projectId !== next.projectId;
    context = next;
    if (changed) {
      generation += 1;
      savedRevision = null;
      const write = [...(writes.get(next.projectId)?.values() ?? [])].findLast((entry) => entry.error);
      const restoredHere = state.action === "restore" && state.result?.project_id === next.projectId;
      update({
        pending: false, error: write?.error ?? null, approval: null,
        action: restoredHere ? "restore" : write?.error ? write.operation.name : null,
        result: restoredHere ? state.result : null,
      });
    }
    const revision = next.snapshot?.revision;
    if (Number.isInteger(revision)) savedRevision = Math.max(savedRevision ?? revision, revision);
    if (state.approval && !currentApproval(state.approval)) update({ approval: null });
  }

  async function loadCatalog() {
    const [repos, profiles] = await Promise.all([
      api(actionUrl("repositories"), {}), api(actionUrl("profiles"), {}),
    ]);
    const catalog = { repositories: repos.repositories, profiles: profiles.profiles };
    update({ catalog });
    return catalog;
  }

  async function loadTeam(projectId) {
    const request = ++teamRead;
    const epoch = generation;
    const workers = [];
    const cursors = new Set();
    const slots = new Set();
    let revision;
    let after;
    do {
      const query = new URLSearchParams({ project: projectId, definitions: "1" });
      if (after) query.set("after", after);
      const page = await api(`/api/managed?${query}`);
      if (epoch !== generation || request !== teamRead || context.projectId !== projectId) return null;
      revision ??= page.revision;
      if (page.project_id !== projectId || !Number.isInteger(revision)
        || page.revision !== revision || revision < (savedRevision ?? revision)) throw changedRevision();
      for (const { definition } of page.workers) {
        if (!definition?.slot_key || slots.has(definition.slot_key)) {
          throw new Error("The relay returned an incomplete team. Reload the saved team.");
        }
        slots.add(definition.slot_key);
        workers.push(definition);
      }
      after = page.next_cursor;
      if (cursors.has(after)) throw new Error("The relay returned a repeated team page.");
      if (after) cursors.add(after);
    } while (after);
    return { revision, workers };
  }

  function validate(message) {
    update({ error: new Error(message), action: null, result: null });
  }

  async function execute(operation) {
    if (state.pending) return null;
    const { name, body } = operation;
    const epoch = generation;
    const scope = project();
    const write = { operation, error: null };
    if (name !== "restart") {
      if (!writes.has(scope)) writes.set(scope, new Map());
      writes.get(scope).set(name, write);
    }
    const currentWrite = () => writes.get(scope)?.get(name) === write;
    const forgetWrite = () => {
      const actions = writes.get(scope);
      actions.delete(name);
      if (actions.size === 0) writes.delete(scope);
    };
    update({ pending: true, action: name, error: null, result: null });
    let result;
    try {
      result = operation.exportReceipt ?? await api(actionUrl(name), body);
      if (!validReceipt(name, body, result)) throw unreadableReceipt();
      if (name === "export") {
        operation.exportReceipt = result;
        const download = await api(actionUrl("download"), { export_id: result.export_id });
        const git = await exportedGit(download, result);
        result = { ...result, git, archive: download.archive };
      }
    } catch (error) {
      const problem = operation.exportReceipt
        ? new Error("The archive could not be read. Retry to download the same export.", { cause: error })
        : name === "team_save" && conflict(error) ? changedRevision() : error;
      if (currentWrite()) {
        if (operation.exportReceipt || uncertain(error)) write.error = problem;
        else forgetWrite();
      }
      if (epoch !== generation) {
        if (scope === project() && state.action === null && currentWrite()
          && write.error) update({ action: name, error: problem });
        return null;
      }
      update({ pending: false, error: problem });
      if (conflict(error) && context.projectId) await context.refresh?.();
      return null;
    }
    if (currentWrite()) {
      if (name === "export" && epoch !== generation) {
        write.error = new Error("Archive ready. Retry export to download it.");
      } else forgetWrite();
    }
    if (epoch !== generation) return null;
    if (name === "team_save") savedRevision = Math.max(savedRevision ?? 0, result.revision);
    update({ pending: false, result, approval: null, submittedEditor: operation.editor });
    if (name === "create" || name === "restore") {
      await context.refreshProjects?.();
      if (epoch === generation) await context.selectProject?.(result.project_id);
    } else if (["team_save", "start", "restart", "pool_configure", "pool_scale"].includes(name)) {
      await context.refresh?.();
    }
    return epoch === generation || name === "create" || name === "restore" ? result : null;
  }

  const send = (name, body, editor) => {
    if (state.pending) return null;
    const replay = writes.get(project())?.get(name)?.operation;
    if (replay) {
      const candidate = { ...body, operation_id: replay.body.operation_id };
      if (JSON.stringify(candidate) === JSON.stringify(replay.body)) return execute(replay);
    }
    return execute({ name, body: { ...body, operation_id: newId() }, editor });
  };
  const project = () => context.projectId;

  function currentApproval(approval) {
    return project() === approval.project && context.snapshot?.revision === approval.expected_revision
      && context.snapshot.attempts.some((attempt) => attempt.worker_id === approval.worker_id
        && attempt.attempt_id === approval.attempt_id && canReplace(attempt));
  }

  return {
    setContext, loadCatalog, loadTeam,
    getState: () => ({
      ...state, savedRevision,
      canRetry: Boolean(state.error && state.error === writes.get(project())?.get(state.action)?.error),
    }),
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    clear() {
      if (!state.pending) {
        update({ error: null, result: null, action: null });
      }
    },
    retry() {
      const write = writes.get(project())?.get(state.action);
      return write?.error ? execute(write.operation) : null;
    },
    create({ slug, title, repo_alias, zone }) {
      if (state.pending) return null;
      if (!state.catalog?.repositories.some(({ alias }) => alias === repo_alias)) {
        return validate("Choose an authorized repository.");
      }
      if (!validZone(zone)) return validate("Enter a valid trust zone.");
      return send("create", { slug, title, repo_alias, zone });
    },
    saveTeam(workers, revision = savedRevision, { id, saved } = {}) {
      if (!project() || revision == null || state.pending) return null;
      const slots = new Set();
      for (const worker of workers) {
        if (!state.catalog?.profiles.some(({ id, harness, zone }) =>
          id === worker.profile_id && harness === worker.harness && zone === context.snapshot?.zone)) {
          return validate("Choose a profile in this project’s zone for each worker.");
        }
        if (!/^[a-z][a-z0-9-]{0,31}$/.test(worker.slot_key) || !worker.role.trim()
          || slots.has(worker.slot_key)) return validate("Use a unique slot and role for every worker.");
        slots.add(worker.slot_key);
      }
      let body = { project: project(), expected_revision: revision, workers };
      if (teamSaveSize(body) > TEAM_SAVE_BODY_LIMIT) {
        const tooLarge = "These changes are too large to save together. Save a smaller set of edits.";
        if (!saved) return validate(tooLarge);
        const original = new Map(saved.map((worker) => [worker.slot_key, JSON.stringify(worker)]));
        body = {
          ...body,
          workers: workers.filter((worker) => original.get(worker.slot_key) !== JSON.stringify(worker)),
          removed_slots: saved.filter((worker) => !slots.has(worker.slot_key)).map((worker) => worker.slot_key),
        };
        if (teamSaveSize(body) > TEAM_SAVE_BODY_LIMIT) return validate(tooLarge);
      }
      return send("team_save", body, id);
    },
    start(revision = savedRevision) {
      if (!project() || revision == null || revision < savedRevision) return null;
      return send("start", { project: project(), expected_revision: revision });
    },
    configurePool(settings) {
      return project() && send("pool_configure", { ...settings, project: project() });
    },
    scalePool(pool, count) {
      return project() && send("pool_scale", { project: project(), pool, count });
    },
    saveCheckpoint: () => project() && send("save", { project: project() }),
    exportArchive: () => project() && send("export", { project: project() }),
    restoreArchive: (archive) => send("restore", { archive }),
    prepareRestart(worker_id) {
      if (state.pending) return;
      const attempt = context.snapshot?.attempts.find((row) => row.worker_id === worker_id);
      if (canReplace(attempt)) {
        update({ approval: {
          project: project(), worker_id, attempt_id: attempt.attempt_id,
          expected_revision: context.snapshot.revision,
        } });
      }
    },
    cancelRestart: () => update({ approval: null }),
    confirmRestart() {
      if (!state.approval || !currentApproval(state.approval) || state.pending) return null;
      return execute({
        name: "restart", body: { ...state.approval, approval_id: newId() },
      });
    },
  };
}

const splitList = (text) => [...new Set(text.split(/[,\n]/).map((item) => item.trim()).filter(Boolean))];

function editWorker(definition) {
  return {
    ...definition,
    editKey: crypto.randomUUID(),
    guideText: definition.guides.join("\n"),
    peerText: definition.grants.send_peers.join(", "),
  };
}

function workerPayload({ editKey, guideText, peerText, ...definition }) {
  const guides = guideText === definition.guides.join("\n")
    ? definition.guides : guideText.split("\n").map((line) => line.trim()).filter(Boolean);
  return {
    ...definition, guides,
    grants: { ...definition.grants, send_peers: splitList(peerText) },
  };
}

function Field({ label, value, onChange, options, multiline = false, required = false }) {
  const change = (event) => onChange(event.currentTarget.value);
  return html`<label>${label}${options
    ? html`<select aria-label=${label} value=${value} onChange=${change} required=${required}>
        ${options.map(({ value, text }) => html`<option key=${value} value=${value}>${text}</option>`)}
      </select>`
    : multiline
      ? html`<textarea aria-label=${label} value=${value} onInput=${change} rows="2" required=${required} />`
      : html`<input aria-label=${label} value=${value} onInput=${change} required=${required} />`}
  </label>`;
}

const choice = (value, text = value) => ({ value, text });

function Check({ label, checked, onChange }) {
  return html`<label class="managed-check"><input type="checkbox" aria-label=${label} checked=${checked}
    onChange=${(event) => onChange(event.currentTarget.checked)} />${label}</label>`;
}

const WORKER_ACTIONS = ["claim", "update", "review", "note"];
const BLANK_WORKER = {
  slot_key: "", harness: "", profile_id: "", role: "",
  grants: { actions: [], send_peers: [] },
  workspace: { mode: "current", base_ref: null }, guides: [], skills: [], initial_prompt: "",
};

function SkillFields({ skill, index, onChange, onRemove }) {
  const edit = (key) => (value) => onChange({ ...skill, [key]: value });
  return html`
    <div class="managed-fields managed-skill">
      <${Field} label="Skill ID" value=${skill.skill_id} onChange=${edit("skill_id")} required />
      <${Field} label="Skill mode" value=${skill.mode} onChange=${edit("mode")}
        options=${[choice("preload", "Preload"), choice("request", "On request")]} />
      <${Check} label="Required" checked=${skill.required} onChange=${edit("required")} />
      <button type="button" onClick=${onRemove} aria-label=${`Remove skill ${index + 1}`}>Remove skill</button>
    </div>`;
}

function WorkerEditor({ worker, profiles, disabled, onChange, onRemove }) {
  const edit = (key) => (value) => onChange({ ...worker, [key]: value });
  const grant = (key) => (value) => edit("grants")({ ...worker.grants, [key]: value });
  const skill = (index, next) => edit("skills")(next
    ? worker.skills.map((current, i) => index === i ? next : current)
    : worker.skills.filter((_, i) => index !== i));
  const changeHarness = (harness) => onChange({ ...worker, harness, profile_id: "" });
  const harnesses = [...new Set(profiles.map((profile) => profile.harness))];
  const aliases = profiles.filter((profile) => profile.harness === worker.harness);
  return html`
    <fieldset class="managed-worker-editor" disabled=${disabled}>
      <legend>${worker.slot_key || "New worker"}</legend>
      <div class="managed-fields">
        <${Field} label="Slot" value=${worker.slot_key} onChange=${edit("slot_key")} required />
        <${Field} label="Harness" value=${worker.harness} onChange=${changeHarness}
          options=${[choice("", "Choose harness"), ...harnesses.map((value) => choice(value))]} required />
        <${Field} label="Profile" value=${worker.profile_id} onChange=${edit("profile_id")}
          options=${[choice("", "Choose profile"), ...aliases.map((profile) => choice(profile.id))]} required />
        <${Field} label="Role" value=${worker.role} onChange=${edit("role")} required />
      </div>
      <div class="managed-checks" role="group" aria-label="Worker actions">
        ${WORKER_ACTIONS.map((action) => html`<${Check} key=${action}
          label=${action[0].toUpperCase() + action.slice(1)} checked=${worker.grants.actions.includes(action)}
          onChange=${(checked) => grant("actions")(WORKER_ACTIONS.filter((name) =>
            name === action ? checked : worker.grants.actions.includes(name)))} />`)}
      </div>
      <div class="managed-fields">
        <${Field} label="Send peers" value=${worker.peerText} onChange=${edit("peerText")} />
        <${Field} label="Workspace mode" value=${worker.workspace.mode}
          options=${[choice("current", "Current checkout"), choice("worktree", "Dedicated worktree")]}
          onChange=${(mode) => edit("workspace")({ mode, base_ref: null })} />
        ${worker.workspace.mode === "worktree" && html`<${Field} label="Base ref"
          value=${worker.workspace.base_ref ?? ""}
          onChange=${(base_ref) => edit("workspace")({ ...worker.workspace, base_ref: base_ref || null })} />`}
      </div>
      <div class="managed-fields">
        <${Field} label="Guides" value=${worker.guideText} onChange=${edit("guideText")} multiline />
        <${Field} label="Initial prompt" value=${worker.initial_prompt} onChange=${edit("initial_prompt")} multiline />
      </div>
      ${worker.skills.map((entry, index) => html`<${SkillFields} key=${index} skill=${entry} index=${index}
        onChange=${(next) => skill(index, next)} onRemove=${() => skill(index)} />`)}
      <div class="managed-action-row">
        <button type="button" onClick=${() => edit("skills")([
          ...worker.skills, { skill_id: "", mode: "preload", required: true },
        ])}>Add skill</button>
        <button type="button" onClick=${onRemove}>Remove worker</button>
      </div>
    </fieldset>`;
}

function CreateProject({ controls, state, onCreated }) {
  const [form, setForm] = useState({ slug: "", title: "", repo_alias: "", zone: "" });
  const edit = (field) => (value) => setForm((previous) => ({ ...previous, [field]: value }));
  async function submit(event) {
    event.preventDefault();
    if (await controls.create(form)) onCreated();
  }
  return html`<form class="panel managed-action-panel" aria-label="New project" onSubmit=${submit}>
    <h2>New project</h2>
    <fieldset disabled=${!state.catalog || state.pending}>
      <div class="managed-fields">
        <${Field} label="Project name" value=${form.slug} onChange=${edit("slug")} required />
        <${Field} label="Project title" value=${form.title} onChange=${edit("title")} required />
        <${Field} label="Trust zone" value=${form.zone} onChange=${edit("zone")} required />
        <${Field} label="Repository" value=${form.repo_alias} onChange=${edit("repo_alias")} required
          options=${[choice("", "Choose repository"), ...(state.catalog?.repositories ?? []).map(({ alias }) => choice(alias))]} />
      </div>
      <button type="submit">Create project</button>
    </fieldset>
  </form>`;
}

function RestartDialog({ approval, controls, pending, error }) {
  const dialog = useRef(null);
  useLayoutEffect(() => {
    const prior = document.activeElement;
    const element = dialog.current;
    element.showModal();
    return () => {
      element.close();
      if (prior?.isConnected) prior.focus();
    };
  }, []);
  return html`<dialog class="managed-confirm" ref=${dialog} aria-labelledby="managed-restart-title"
    onCancel=${(event) => { event.preventDefault(); if (!pending) controls.cancelRestart(); }}>
    <h2 id="managed-restart-title">Restart worker</h2>
    <p>Replace attempt <code>${approval.attempt_id}</code> for <strong>${approval.worker_id}</strong> in <strong>${approval.project}</strong> at revision ${approval.expected_revision}?</p>
    ${error && html`<p class="error" role="alert">${error.message}</p>`}
    <div class="managed-action-row">
      <button autofocus disabled=${pending} onClick=${controls.cancelRestart}>Cancel</button>
      <button class="approve" disabled=${pending} onClick=${controls.confirmRestart}>Confirm restart</button>
    </div>
  </dialog>`;
}

const pendingText = {
  create: "Creating project…", team_save: "Saving team…", start: "Starting team…",
  restart: "Restarting worker…", save: "Saving checkpoint…", export: "Exporting archive…",
  restore: "Restoring archive…", pool_configure: "Saving pool…", pool_scale: "Starting workers…",
};

function ActionResult({ state }) {
  const { action, result } = state;
  if (state.pending) return html`<p role="status">${pendingText[action]}</p>`;
  if (!result) return null;
  if (action === "save") return html`<p role="status">Checkpoint saved at revision ${result.revision}.</p>`;
  if (action === "team_save") return html`<p role="status">Team saved at revision ${result.revision}.</p>`;
  if (action === "start") return html`<p role="status">Start queued at revision ${result.revision}.</p>`;
  if (action === "restart") return html`<p role="status">Restart queued.</p>`;
  if (action === "pool_configure") return html`<p role="status">Pool saved.</p>`;
  if (action === "pool_scale") {
    return html`<p role="status">Queued ${result.jobs.length} worker starts.</p>`;
  }
  if (action === "export") return html`<p role="status">Archive ready.
    ${result.git?.dirty && " Dirty changes were excluded."}
    ${result.git?.untracked && " Untracked files were excluded."}
    ${result.git?.truncated && " The workspace status listing was truncated."}</p>`;
  if (action === "restore") return html`<div role="status">
    <p>Project restored. Reconcile worker attempts before approving a restart.</p>
    ${result.unresolved_refs?.length > 0 && html`<p>Unresolved refs:
      ${result.unresolved_refs.map(({ name }) => name).join(", ")}.</p>`}
  </div>`;
  return null;
}

function downloadArchive(result) {
  const data = new Blob([archiveBytes(result.archive)], { type: "application/json" });
  const url = URL.createObjectURL(data);
  const link = document.createElement("a");
  link.href = url;
  link.download = `${result.project_id}-${result.export_id}.json`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

const newPool = () => ({
  name: "", template_slot: "", minimum: 1, maximum: 4, enabled: true, settings_revision: 0,
});

export function poolSettingsView(draft, listed, observed) {
  const latest = (observed?.settings_revision ?? -1) >= (listed?.settings_revision ?? 0)
    ? observed : listed;
  return {
    latest,
    settings: draft ?? latest ?? newPool(),
    stale: Boolean(draft && latest && draft.settings_revision !== latest.settings_revision),
  };
}

function WorkerPools({ api, controls, projectId, state, snapshot, close }) {
  const [page, setPage] = useState(null);
  const [after, setAfter] = useState(null);
  const [templates, setTemplates] = useState([]);
  const [selected, setSelected] = useState("");
  const [details, setDetails] = useState(null);
  const [draft, setDraft] = useState(null);
  const [count, setCount] = useState(1);
  const [error, setError] = useState(null);
  const existing = Boolean(selected);
  const listed = page?.pools.find(({ name }) => name === selected);
  const current = details?.settings?.name === selected ? details : null;
  const { latest, settings, stale } = poolSettingsView(draft, listed, current?.settings);
  const slots = current?.slots;
  const availability = current?.availability;
  const edit = (fields) => setDraft({ ...settings, ...fields });

  useEffect(() => {
    let current = true;
    controls.loadTeam(projectId).then(
      (result) => { if (current && result) setTemplates(result.workers); },
      (problem) => { if (current) setError(problem); },
    );
    return () => { current = false; };
  }, [controls, projectId]);
  useEffect(() => {
    let current = true;
    api(actionUrl("pool_list"), { project: projectId, ...(after ? { after } : {}) }).then(
      (result) => { if (current) setPage(result); },
      (problem) => { if (current) setError(problem); },
    );
    return () => { current = false; };
  }, [api, projectId, after, state.result, snapshot]);
  useEffect(() => {
    if (!selected) return;
    let current = true;
    api(actionUrl("pool_status"), { project: projectId, pool: selected }).then(
      (result) => { if (current) setDetails(result); },
      (problem) => { if (current) setError(problem); },
    );
    return () => { current = false; };
  }, [api, projectId, selected, state.result, snapshot]);

  function choose(name) {
    setSelected(name);
    setDraft(null);
    setDetails(null);
    setError(null);
  }

  async function save(event) {
    event.preventDefault();
    if (stale || (existing && !latest)) return;
    const { name, template_slot, minimum, maximum, enabled, settings_revision } = settings;
    const result = await controls.configurePool({
      pool: name, template_slot, minimum, maximum, enabled, expected_revision: settings_revision,
    });
    if (!result) return;
    if (!existing) {
      setSelected(result.pool);
      setAfter(null);
    }
    setDraft(null);
    setDetails(result);
  }

  return html`
    <section class="panel managed-action-panel" aria-label="Worker pools">
      <div class="managed-section-heading"><h2>Worker pools</h2>
        <button type="button" disabled=${state.pending} onClick=${close}>Close</button></div>
      <div class="managed-action-row">
        <label>Pool <select value=${selected} disabled=${state.pending}
          onChange=${(event) => choose(event.currentTarget.value)}>
          <option value="">New pool</option>
          ${existing && !page?.pools.some(({ name }) => name === selected) && html`<option>${selected}</option>`}
          ${page?.pools.map(({ name, role }) => html`<option value=${name}>${name} (${role})</option>`)}
        </select></label>
        ${after && html`<button type="button" onClick=${() => setAfter(null)}>First page</button>`}
        ${page?.next_cursor && html`<button type="button" onClick=${() => setAfter(page.next_cursor)}>More pools</button>`}
      </div>
      <form class="managed-action-row" onSubmit=${save}>
        <label>Name <input required pattern="[a-z][a-z0-9-]{0,31}" disabled=${existing || state.pending}
          value=${settings.name} onInput=${(event) => edit({ name: event.currentTarget.value })} /></label>
        <label>Template <select required value=${settings.template_slot} disabled=${existing || state.pending}
          onChange=${(event) => edit({ template_slot: event.currentTarget.value })}>
          <option value="">Choose a team slot</option>
          ${existing && !templates.some(({ slot_key }) => slot_key === settings.template_slot)
            && html`<option>${settings.template_slot}</option>`}
          ${templates.map(({ slot_key, role }) => html`<option value=${slot_key}>${slot_key} (${role})</option>`)}
        </select></label>
        <label>Minimum <input type="number" required min="0" max=${settings.maximum} value=${settings.minimum}
          disabled=${state.pending}
          onInput=${(event) => edit({ minimum: event.currentTarget.valueAsNumber })} /></label>
        <label>Maximum <input type="number" required min=${settings.minimum} max="64" value=${settings.maximum}
          disabled=${state.pending}
          onInput=${(event) => edit({ maximum: event.currentTarget.valueAsNumber })} /></label>
        <label><input type="checkbox" checked=${settings.enabled} disabled=${state.pending}
          onChange=${(event) => edit({ enabled: event.currentTarget.checked })} /> Enabled</label>
        <button type="submit" disabled=${state.pending || stale || (existing && !latest)}>Save pool</button>
      </form>
      ${stale && html`<p role="status">Pool settings changed while you were editing.
        <button type="button" disabled=${state.pending} onClick=${() => setDraft(null)}>Discard draft and reload settings</button></p>`}
      ${existing && html`
        ${availability && html`<p>${availability.ready} ready · ${availability.starting} starting
          · ${availability.occupied} of ${current.settings.maximum} slots occupied.
          ${availability.shortfall > 0 && (availability.at_capacity
            ? "The pool is at capacity and below its ready minimum."
            : `Ready workers needed: ${availability.shortfall}.`)}
          ${availability.recovery_blocked && !availability.at_capacity
            && " No eligible slots are available for automatic recovery."}
        </p>`}
        <form class="managed-action-row" onSubmit=${(event) => {
          event.preventDefault();
          controls.scalePool(selected, count);
        }}>
          <label>Additional workers <input type="number" required min="1" max="64" value=${count}
            disabled=${state.pending} onInput=${(event) => setCount(event.currentTarget.valueAsNumber)} /></label>
          <button type="submit" disabled=${state.pending || !latest?.enabled
            || availability?.at_capacity}>Scale up</button>
        </form>
        ${slots?.length > 0 && html`<ul>${slots.map((slot) => html`<li key=${slot.worker_id}>
          <code>${slot.worker_id}</code> · ${slot.desired}
          · ${slot.process_state ?? (slot.reserved ? "reserved" : "unstarted")}
          ${slot.ready && " · ready"}
          ${slot.holding && " · holds a ticket"}
        </li>`)}</ul>`}`}
      ${error && html`<p role="alert" class="error">${error.message}</p>`}
    </section>`;
}

function ProfileCatalog({ api, onClose }) {
  const [result, setResult] = useState(null);
  const [reload, setReload] = useState(0);
  const heading = useRef(null);
  useLayoutEffect(() => { heading.current?.focus(); }, []);
  useEffect(() => {
    const request = new AbortController();
    api(actionUrl("profiles"), {}, request.signal).then(
      ({ profiles }) => { if (!request.signal.aborted) setResult({ profiles }); },
      (error) => { if (!request.signal.aborted) setResult({ error: error.message }); },
    );
    return () => request.abort();
  }, [api, reload]);

  return html`
    <section class="panel managed-action-panel" aria-label="Agent profiles">
      <div class="managed-section-heading">
        <h2 ref=${heading} tabindex="-1">Agent profiles</h2>
        <button type="button" onClick=${onClose}>Close</button>
      </div>
      ${!result && html`<p role="status">Loading agent profiles…</p>`}
      ${result?.error && html`<p role="alert" class="error">${result.error}
        <button type="button" onClick=${() => { setResult(null); setReload((value) => value + 1); }}>Retry</button></p>`}
      ${result?.profiles?.length === 0 && html`<p class="muted">No managed profiles configured.</p>`}
      ${result?.profiles?.length > 0 && html`
        <p class="muted">Profile definitions are configured in <code>managed.toml</code>.</p>
        <ul>
          ${[...result.profiles].sort((a, b) => a.id.localeCompare(b.id)).map((profile) => html`
            <li key=${profile.id}>
              <details>
                <summary><strong>${profile.id}</strong> <span class="muted">· ${profile.harness} · ${profile.zone}</span></summary>
                <dl class="agent-facts">
                  <div><dt>Model</dt><dd><code>${profile.model}</code></dd></div>
                  <div><dt>Executable</dt><dd><code>${profile.executable ?? "Unavailable"}</code></dd></div>
                  <div><dt>Account</dt><dd><code>${profile.account ?? "Unavailable"}</code></dd></div>
                  <div><dt>Trust zone</dt><dd>${profile.zone}</dd></div>
                  <div><dt>Label</dt><dd>${profile.label}</dd></div>
                  <div><dt>Local model</dt><dd>${profile.local ? "Yes" : "No"}</dd></div>
                  <div><dt>Tools</dt><dd>${profile.tools}</dd></div>
                  <div><dt>Workspace scope</dt><dd>${profile.scope}</dd></div>
                  ${profile.keep_alive_s != null && html`<div><dt>Idle timeout</dt><dd>${profile.keep_alive_s} s</dd></div>`}
                </dl>
              </details>
            </li>`)}
        </ul>`}
    </section>`;
}

export function ManagedActions({ api, controls, state, projectId, snapshot, loading, agentLabel, onOpenTicket }) {
  const [panel, setPanel] = useState(null);
  const [editor, setEditor] = useState(null);
  const [loadError, setLoadError] = useState(null);
  const [file, setFile] = useState(null);
  const profilesButton = useRef(null);
  const read = useRef(0);
  const selection = useRef(projectId);
  useLayoutEffect(() => {
    selection.current = projectId;
    read.current += 1;
    setPanel((previous) => previous === "create" || previous === "profiles" ? previous : null);
    setEditor(null);
    setLoadError(null);
  }, [projectId]);
  useLayoutEffect(() => {
    const { action, result, submittedEditor } = state;
    if (action === "team_save" && result?.project_id === projectId) {
      setEditor((previous) => previous?.id === submittedEditor && previous?.revision < result.revision
        ? {
            ...previous, revision: result.revision, saved: previous.workers.map(workerPayload), dirty: false,
          } : previous);
    }
  }, [projectId, state.action, state.result, state.submittedEditor]);

  async function open(kind) {
    const ticket = ++read.current;
    controls.clear();
    setLoadError(null);
    setPanel(kind);
    try {
      if (kind === "team") setEditor(null);
      if (kind === "team" || kind === "create") await controls.loadCatalog();
      if (ticket !== read.current) return;
      if (kind === "team") {
        const saved = await controls.loadTeam(projectId);
        if (saved && ticket === read.current) {
          setEditor({
            id: Symbol(), revision: saved.revision, saved: saved.workers,
            workers: saved.workers.map(editWorker), dirty: false,
          });
        }
      }
    } catch (error) {
      if (ticket === read.current) setLoadError(error);
    }
  }

  function editWorkers(workers) {
    controls.clear();
    setEditor({ ...editor, workers, dirty: true });
  }

  async function execute(action) {
    const project = selection.current;
    const result = await action();
    if (!result || project !== selection.current) return;
    if (result.archive) downloadArchive(result);
    const active = controls.getState().action;
    if (active === "create") setPanel(null);
  }

  function submitTeam(event) {
    event.preventDefault();
    execute(() => controls.saveTeam(editor.workers.map(workerPayload), editor.revision, editor));
  }

  async function restore() {
    const project = selection.current;
    setLoadError(null);
    if (!file || file.size > ARCHIVE_LIMIT) {
      setLoadError(new Error("Choose a portable archive of at most 512 KiB."));
      return;
    }
    try {
      const bytes = new Uint8Array(await file.arrayBuffer());
      if (project !== selection.current) return;
      await controls.restoreArchive(btoa(Array.from(bytes, (byte) => String.fromCharCode(byte)).join("")));
    } catch (error) {
      if (project === selection.current) setLoadError(error);
    }
  }

  const teamConflict = state.action === "team_save" && conflict(state.error);
  const editorOutdated = editor && Math.max(snapshot?.revision ?? 0, state.savedRevision ?? 0) > editor.revision;
  const teamBlocked = teamConflict || editorOutdated;
  const restartError = state.approval && state.action === "restart" ? state.error : null;
  const error = loadError ?? (restartError ? null : state.error);
  const retryLabel = state.action === "team_save" ? "Retry save"
    : state.action === "start" ? "Retry start" : "Retry";
  const hasWorkers = Boolean(editor?.workers.length || snapshot?.workers.length);
  const startDisabled = !snapshot || !hasWorkers || state.pending || editor?.dirty
    || (panel === "team" && (!editor || teamBlocked));

  return html`
    <div class="managed-actions" aria-label="Project actions">
      <div class="managed-action-row">
        <button type="button" disabled=${loading || state.pending} onClick=${() => open("create")}>New project</button>
        <button type="button" ref=${profilesButton} aria-expanded=${panel === "profiles"} disabled=${state.pending}
          onClick=${() => open(panel === "profiles" ? null : "profiles")}>Profiles</button>
        ${projectId && html`
          <button type="button" disabled=${state.pending} onClick=${() => open("team")}>Edit team</button>
          <button type="button" disabled=${state.pending} onClick=${() => open("pools")}>Worker pools</button>
          <button type="button" disabled=${startDisabled}
            onClick=${() => controls.start(panel === "team" ? editor?.revision : undefined)}>Start team</button>
          <button type="button" disabled=${state.pending} onClick=${() => open(panel === "notes" ? null : "notes")}>Notes</button>`}
      </div>
      <details class="managed-archive">
        <summary>Archive and checkpoints</summary>
        <div class="managed-action-row">
          <button type="button" disabled=${!projectId || state.pending} onClick=${controls.saveCheckpoint}>Save checkpoint</button>
          <button type="button" disabled=${!projectId || state.pending} onClick=${() => execute(controls.exportArchive)}>Export archive</button>
          <input type="file" aria-label="Portable archive" accept=".json,application/json" disabled=${state.pending}
            onChange=${(event) => setFile(event.currentTarget.files[0] ?? null)} />
          <button type="button" disabled=${!file || loading || state.pending} onClick=${restore}>Restore archive</button>
        </div>
      </details>
      ${error && html`<p role="alert" class="error">${error.message}
        ${state.canRetry && html`<button type="button" onClick=${() => execute(controls.retry)}>${retryLabel}</button>`}
      </p>`}
      <${ActionResult} state=${state} />
      ${panel === "profiles" && html`<${ProfileCatalog} api=${api} onClose=${() => {
        open(null);
        profilesButton.current?.focus();
      }} />`}
      ${panel === "create" && html`
        <${CreateProject} controls=${controls} state=${state} onCreated=${() => setPanel(null)} />
        ${loadError && html`<button type="button" onClick=${() => open("create")}>Reload repository aliases</button>`}`}
      ${panel === "team" && html`
        <form class="panel managed-action-panel" aria-label="Team setup" onSubmit=${submitTeam}>
          <div class="managed-section-heading"><h2>Team setup</h2>
            <button type="button" disabled=${state.pending} onClick=${() => open(null)}>Close</button></div>
          ${!editor && !loadError && html`<p role="status">Loading saved team…</p>`}
          ${editorOutdated && !teamConflict && html`<p role="status">The saved team changed. Reload it before continuing.</p>`}
          ${(loadError || teamBlocked) && html`<button type="button" disabled=${state.pending}
            onClick=${() => open("team")}>Reload saved team</button>`}
          ${editor?.workers.map((worker, index) => html`<${WorkerEditor} key=${worker.editKey} worker=${worker}
            profiles=${state.catalog.profiles.filter(({ zone }) => zone === snapshot?.zone)}
            disabled=${state.pending || teamBlocked}
            onChange=${(next) => editWorkers(editor.workers.map((current, i) => i === index ? next : current))}
            onRemove=${() => editWorkers(editor.workers.filter((_, i) => i !== index))} />`)}
          <div class="managed-action-row">
            <button type="button" disabled=${!editor || state.pending || teamBlocked}
              onClick=${() => editWorkers([...editor.workers, editWorker(BLANK_WORKER)])}>Add worker</button>
            <button type="submit" disabled=${!editor?.dirty || state.pending || teamBlocked}>Save team</button>
          </div>
        </form>`}
      ${panel === "notes" && projectId && html`<${Notes} key=${projectId} api=${api} projectId=${projectId}
        agentLabel=${agentLabel} onOpenTicket=${onOpenTicket} />`}
      ${panel === "pools" && projectId && html`<${WorkerPools} key=${projectId}
        api=${api} controls=${controls} projectId=${projectId} state=${state}
        snapshot=${snapshot} close=${() => open(null)} />`}
      ${state.approval && html`<${RestartDialog} approval=${state.approval} controls=${controls}
        pending=${state.pending} error=${restartError} />`}
    </div>`;
}
