---
version: 1
slug: "plugins-mz-relay-src-mz-relay-ui-index-html"
primary_target: "plugins/mz-relay/src/mz_relay/ui/index.html"
related_targets: ["plugins/mz-relay/src/mz_relay/ui/managed.js", "plugins/mz-relay/src/mz_relay/ui/managed.css", "plugins/mz-relay/src/mz_relay/ui/app.js", "plugins/mz-relay/src/mz_relay/ui/board.js"]
---

## Scope

Mode: Operate. Extend the local web UI with a Dashboard for the developer managing their own relay projects. The opening view answers what is happening in the selected project. Board and ticket links retain that project.

## Direction contract

**THESIS:** Recent work leads. Keep team state and Board context close enough to explain each activity item.

**OWN-WORLD:** Keep the system type, neutral light and dark panels, thin borders, blue focus treatment and written status labels.

**STORY:** Pick a project, scan activity, then expand a row for available tool summaries, changed files and its ticket or report. Keep the trigger in place for keyboard use. Older activity remains reachable where supported.

**FIRST VIEWPORT:** Put the project picker directly above the content. Lead with activity in the main column. Place team status and Board context alongside on desktop and after activity in the narrow reading order. Reserve space for scoped loading and reconnect feedback.

**FORM:** Code-led extension. `seed: none (pinned)` “Activity first — recent work leads, with team status and Board context alongside”.

**FINISH:** unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance
