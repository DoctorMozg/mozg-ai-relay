---
version: 1
slug: "plugins-mz-relay-src-mz-relay-ui-index-html"
primary_target: "plugins/mz-relay/src/mz_relay/ui/index.html"
related_targets: ["plugins/mz-relay/src/mz_relay/ui/managed.js", "plugins/mz-relay/src/mz_relay/ui/managed.css", "plugins/mz-relay/src/mz_relay/ui/app.js", "plugins/mz-relay/src/mz_relay/ui/board.js"]
---

## Scope

Mode: Operate. Redesign the authenticated Dashboard, Relay, Board and Notes. Keep project scope on Board and ticket links.

## Direction contract

**THESIS:** Recent work leads. Open Dashboard with project progress and a dispatch list. A selected dispatch shows its ticket, sender, recipient, delivery, acknowledgment and pull receipt.

**OWN-WORLD:** Agent Trace uses SGON.AI’s cool paper, bold Archivo headings, graphite rules and gold accents. The selected handoff sits on an ink surface. Gold picks out the current path and the active view. Status still has an icon and a label.

**STORY:** Pick a project, select a dispatch and follow its ticket to Board. Open Team status for work previews and worker state. Use the top navigation to switch views or jump straight to Held for you. In Relay, select a message to see its route and body. Board uses stage columns and a ticket drawer. Notes uses a searchable list.

**FIRST VIEWPORT:** Put the project picker and status breakdown above recent activity. On desktop, the dispatch list and selected handoff share the wide column, with Team status and Board context alongside. On narrow screens, activity comes before Team and Board context. In Relay, messages come before Agents, Held for you, and the inbox.

**FORM:** Code-led replacement. `seed:1e86c45963ed6856`, round 1, “Agent Trace”.

**FINISH:** Check signed-in views at 1280 px and 390 px, exercise keyboard navigation and verify delivered and acknowledged states. Record the shipped tokens in DESIGN.md and its sidecar.
