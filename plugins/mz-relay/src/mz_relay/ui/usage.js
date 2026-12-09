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
  const scope = JSON.stringify(workers.map(({ worker_id, attempt_id, native_session_id, usageEpoch }) =>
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

const usageIcons = {
  model: "M4 4h8v8H4zM6 2v2m4-2v2M6 12v2m4-2v2M2 6h2m-2 4h2m8-4h2m-2 4h2",
  context: "M3 3h10v10H3zM5.5 6h5m-5 4h5",
  capacity: "M6 3H3v3m7-3h3v3M3 10v3h3m7-3v3h-3",
  input: "M8 2v8m-3-3 3 3 3-3M3 12v2h10v-2",
  output: "M8 10V2M5 5l3-3 3 3M3 12v2h10v-2",
};

export function WorkerUsage({ usage, online }) {
  if (!usage) return null;

  const current = online === true && usage.context_current === true;
  const model = usage.model || null;
  const context = formatTokenCount(usage.context_tokens);
  const capacity = formatTokenCount(usage.context_capacity);
  const facts = [
    ["model", !current && model ? "Last seen model" : "Model", model],
    ["context", !current && context !== null ? "Last seen context" : "Context", context],
    ["capacity", !current && capacity !== null ? "Last seen capacity" : "Context capacity", capacity],
    ["input", "Lifetime input tokens", formatTokenCount(usage.input_tokens)],
    ["output", "Lifetime output tokens", formatTokenCount(usage.output_tokens)],
  ];
  return html`
    <dl class="worker-usage" aria-label="Worker usage">
      ${facts.map(([key, label, value]) => {
        const description = `${label}: ${value ?? "Unavailable"}`;
        return html`<div key=${key} tabindex="0" aria-label=${description}>
          <dt>
            <svg aria-hidden="true" viewBox="0 0 16 16" fill="none" stroke="currentColor"
              stroke-width="1.4" stroke-linecap="square" stroke-linejoin="miter">
              <path d=${usageIcons[key]} />
            </svg>
            <span class="worker-usage-hidden">${label}</span>
            <span class="worker-usage-tooltip" aria-hidden="true">${description}</span>
          </dt>
          <dd>${value ?? html`<span aria-hidden="true">—</span><span class="worker-usage-hidden">Unavailable</span>`}</dd>
        </div>`;
      })}
    </dl>`;
}
