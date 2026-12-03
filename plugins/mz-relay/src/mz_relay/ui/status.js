import { html } from "./preact-htm.module.js";
import { statusTone } from "./view.js";

const paths = {
  check: "m3 8 3 3 7-7",
  acknowledged: "m2 8 3 3 7-7m-4 7 6-6",
  clock: "M14 8a6 6 0 1 1-12 0 6 6 0 0 1 12 0Zm-6-3v3l2 1",
  move: "M2.5 8h11m-4-4 4 4-4 4",
  pause: "M6 4v8m4-8v8",
  play: "m5 3 8 5-8 5Z",
  online: "M14 8a6 6 0 1 1-12 0 6 6 0 0 1 12 0Z M9.5 8a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0Z",
  offline: "M14 8a6 6 0 1 1-12 0 6 6 0 0 1 12 0ZM5.5 8h5",
  stop: "M4 4h8v8H4Z",
  cross: "m4 4 8 8m0-8-8 8",
  warning: "M8 2.5 14.5 13h-13L8 2.5ZM8 6v3m0 1.8v.2",
  review: "M1.5 8s2.4-4 6.5-4 6.5 4 6.5 4-2.4 4-6.5 4-6.5-4-6.5-4Zm8 0a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0Z",
};

const deliveryIcons = new Map([
  ["queued", "clock"], ["delivering", "move"], ["held", "pause"],
  ["handed_off", "move"], ["delivered", "check"], ["acked", "acknowledged"],
  ["leased", "clock"], ["fallback", "warning"], ["denied", "cross"],
  ["undeliverable", "cross"], ["expired", "clock"],
]);

const workerStates = new Map([
  ["running", ["play", "active"]], ["starting", ["clock", "active"]],
  ["online", ["online", "ok"]], ["offline", ["offline", "wait"]],
  ["exited", ["stop", "warn"]], ["lost", ["warning", "bad"]],
  ["pending", ["clock", "wait"]], ["succeeded", ["check", "ok"]], ["failed", ["cross", "bad"]],
]);

const ticketStates = new Map([
  ["open", ["clock", "wait"]], ["in_progress", ["play", "active"]],
  ["review", ["review", "warn"]], ["done", ["check", "ok"]], ["cancelled", ["cross", "bad"]],
]);

export function StatusValue({ status, kind = "delivery", text }) {
  const [icon, tone] = kind === "delivery"
    ? [deliveryIcons.get(status), status === "acked" ? "ok" : statusTone(status)]
    : (kind === "ticket" ? ticketStates : workerStates).get(status) ?? [null, "wait"];
  return html`
    <span class="status status-value tone-${tone}" data-ticket-state=${kind === "ticket" ? status : null}>
      ${icon && html`<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"
        stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d=${paths[icon]} /></svg>`}
      <span>${text ?? status?.replaceAll("_", " ") ?? "Unavailable"}</span>
    </span>`;
}
