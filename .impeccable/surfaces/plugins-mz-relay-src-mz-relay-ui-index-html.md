---
version: 1
slug: "plugins-mz-relay-src-mz-relay-ui-index-html"
primary_target: "plugins/mz-relay/src/mz_relay/ui/index.html"
related_targets: ["plugins/mz-relay/src/mz_relay/ui/managed.js", "plugins/mz-relay/src/mz_relay/ui/managed.css", "plugins/mz-relay/src/mz_relay/ui/app.js", "plugins/mz-relay/src/mz_relay/ui/board.js"]
---

## Scope

Mode: Operate. Refine the authenticated web UI across Dashboard, Relay, Board and Notes. The developer should be able to spot recent work and ticket progress quickly. Board and ticket links retain the selected project.

## Direction contract

**THESIS:** Recent work leads. Open with the project’s ticket stages, worker availability, and dispatch outcomes. Place the records that explain them immediately below.

**OWN-WORLD:** A navy masthead anchors the app. A blue-tinted project band holds the status breakdown, with neutral light and dark surfaces for the detailed work.

**STORY:** Pick a project and read reports and dispatch receipts before opening worker tool details. Use ticket cards for progress and the agent graph for the current ticket, last tool, and job state. Keep IDs available for exact reference. Keep the disclosure trigger in place for keyboard use.

**FIRST VIEWPORT:** Put the project heading, picker, and compact status breakdown above the content. Lead with recent activity, with Board context and team status in separate columns on wide desktop, a stacked right column on smaller desktop, and below the activity on narrow screens. In Relay, give messages the center column on desktop and the first position on narrow screens.

**FORM:** Code-led extension. `seed: none (pinned)` “Activity first — recent work leads, with team status and Board context alongside”.

**FINISH:** unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance
