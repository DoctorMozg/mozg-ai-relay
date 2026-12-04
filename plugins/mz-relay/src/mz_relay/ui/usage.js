import { html, useLayoutEffect, useState } from "./preact-htm.module.js";

const tokenFormat = new Intl.NumberFormat("en-US");
const emptyUsage = new Map();
const USAGE_REFRESH_MS = 5000;
const USAGE_PAGE_LIMIT = 64;

export function createUsageReader(read, publish) {
  let generation = 0;
  let pending;
  const invalidate = () => {
    generation++;
    pending?.abort();
    pending = undefined;
  };
  return {
    invalidate,
    async refresh(names) {
      invalidate();
      const request = generation;
      const controller = new AbortController();
      pending = controller;
      const pages = [];
      for (let offset = 0; offset < names.length; offset += USAGE_PAGE_LIMIT) {
        const batch = names.slice(offset, offset + USAGE_PAGE_LIMIT);
        pages.push((async () => {
          const query = new URLSearchParams(batch.map((name) => ["worker_id", name]));
          try {
            const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(4500)]);
            const { usage } = await read(`/api/usage?${query}`, signal);
            return batch.filter((name) => Object.hasOwn(usage ?? {}, name))
              .map((name) => [name, usage[name]]);
          } catch {
            return [];
          }
        })());
      }
      const entries = (await Promise.all(pages)).flat();
      if (request === generation) {
        pending = undefined;
        publish(new Map(entries));
      }
    },
  };
}

export function useWorkerUsage(api, workers, active = true, paused = false) {
  const scope = JSON.stringify(workers.filter(({ worker_id }) => worker_id.startsWith("mzr-"))
    .map(({ worker_id, attempt_id, native_session_id, usageEpoch }) =>
      [worker_id, attempt_id, native_session_id, usageEpoch]));
  const [sample, setSample] = useState(null);
  useLayoutEffect(() => {
    if (!active || scope === "[]") {
      setSample(null);
      return;
    }
    if (paused) return;
    const ids = JSON.parse(scope).map(([id]) => id);
    const reader = createUsageReader(
      (path, signal) => api(path, undefined, signal),
      (cards) => setSample({ scope, cards }),
    );
    let pending = false;
    const refresh = async () => {
      if (pending || document.visibilityState !== "visible") return;
      pending = true;
      try {
        await reader.refresh(ids);
      } finally {
        pending = false;
      }
    };
    refresh();
    const timer = setInterval(refresh, USAGE_REFRESH_MS);
    return () => {
      reader.invalidate();
      clearInterval(timer);
    };
  }, [active, api, paused, scope]);
  return active ? usageForScope(sample, scope) : emptyUsage;
}

export function usageForScope(sample, scope) {
  if (!sample) return emptyUsage;
  if (sample.scope === scope) return sample.cards;
  const prior = new Map(JSON.parse(sample.scope).map(([id, ...binding]) => [id, JSON.stringify(binding)]));
  const cards = new Map();
  for (const [id, ...binding] of JSON.parse(scope)) {
    const usage = sample.cards.get(id);
    if (usage) cards.set(id, prior.get(id) === JSON.stringify(binding) ? usage : lifetimeOnly(usage));
  }
  return cards;
}

function lifetimeOnly(usage) {
  return {
    ...usage, model: null, context_tokens: null, context_capacity: null, context_current: false,
  };
}

export function usageForAttempt(usage, attempt) {
  if (!usage || (
    usage.attempt_id === attempt.attempt_id && usage.native_session_id === attempt.native_session_id
  )) return usage;
  return lifetimeOnly(usage);
}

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
