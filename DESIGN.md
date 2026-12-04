---
name: mz-relay
description: Agent Trace design system for the local relay web UI
colors:
  signal-gold: "#cba344"
  accent: "#7a5e14"
  accent-dark: "#e2c878"
  paper: "#f3f4f2"
  panel: "#ffffff"
  inset: "#e9eceb"
  text: "#0e0f12"
  muted: "#5a626c"
  rule: "#dce0e2"
  strong-rule: "#bcc4c9"
  paper-dark: "#171a1b"
  panel-dark: "#202426"
  inset-dark: "#151719"
  text-dark: "#eff0ec"
  muted-dark: "#b0bac1"
  rule-dark: "#3b4448"
  strong-rule-dark: "#586269"
  trace-ink: "#0e0f12"
  trace-text: "#f3f4f2"
  trace-muted: "#bdc6ce"
  trace-rule: "#59626a"
  trace-link: "#f0d78c"
  success: "#1b6b46"
  warning: "#895217"
  error: "#a3301c"
  success-dark: "#84d5af"
  warning-dark: "#edb77d"
  error-dark: "#ff9786"
  personal: "#285f6c"
  corporate: "#665375"
  personal-dark: "#8acada"
  corporate-dark: "#d1b5e6"
typography:
  display:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "clamp(26px, 3vw, 38px)"
    fontWeight: 700
    lineHeight: 1.05
    letterSpacing: "-0.035em"
  project:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "24px"
    fontWeight: 700
    lineHeight: 1.2
  activity:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "22px"
    fontWeight: 700
    lineHeight: 1.25
  section:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "17px"
    fontWeight: 700
    lineHeight: 1.25
  body:
    fontFamily: "system-ui, sans-serif"
    fontSize: "14px"
    lineHeight: 1.45
  status:
    fontFamily: "system-ui, sans-serif"
    fontSize: "12px"
    fontWeight: 600
  preformatted:
    fontFamily: 'ui-monospace, "SFMono-Regular", Menlo, monospace'
    fontSize: "13px"
    lineHeight: 1.45
rounded:
  square: "0px"
  edge: "2px"
spacing:
  row-gap: "8px"
  dashboard-gap: "12px"
  relay-gap: "16px"
  panel-padding: "15px"
  gutter: "clamp(16px, 3.2vw, 48px)"
components:
  button:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.text}"
    rounded: "{rounded.edge}"
    padding: "4px 10px"
  button-approve:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.success}"
    rounded: "{rounded.edge}"
    padding: "4px 10px"
  button-cancel:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.error}"
    rounded: "{rounded.edge}"
    padding: "4px 10px"
  field:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.text}"
    rounded: "{rounded.edge}"
    padding: "4px 8px"
  view-tab-active:
    textColor: "{colors.text}"
    rounded: "{rounded.square}"
  personal-tag:
    textColor: "{colors.personal}"
    rounded: "{rounded.edge}"
    padding: "0 6px"
  ticket-card:
    backgroundColor: "{colors.panel}"
    textColor: "{colors.text}"
    rounded: "{rounded.edge}"
    padding: "10px"
  trace:
    backgroundColor: "{colors.trace-ink}"
    textColor: "{colors.trace-text}"
    rounded: "{rounded.edge}"
    padding: "13px"
---

# Design System: mz-relay

## Overview

**Creative North Star: "Agent Trace"**

Cool paper, bold Archivo and thin graphite rules give the signed-in workspace the restraint of SGON.AI. Recent work leads the scan, and an ink panel brings the selected handoff into focus. The same materials carry across Dashboard, Relay, Board and Notes.

**Key characteristics**

- Cool paper, near-square controls and thin rules.
- Gold rules mark the active view and selected path.
- Compact status labels and tabular counts support quick scanning.

## Colors

Signal gold marks navigation and trace rules. The accent tones cover links and keyboard focus, with a lighter accent on dark surfaces. Green, amber and red communicate operational state. Personal and corporate tags use teal and plum.

The page follows the browser's preferred color scheme. Panels and inset areas step away from the page tone. The ink trace keeps its own light text and link colors in both schemes.

**The Status Label Rule.** Pair status color with a written label. Use the status icon alongside the label when a status value has one.

## Typography

Archivo Bold anchors the view, project and section headings. The Recent activity heading sits between the project title and the standard section size. System sans-serif handles controls and interface copy. Use muted 12 px text for supporting metadata, tabular numerals for timestamps and counts, and monospace for identifiers and preformatted content.

## Layout

The workspace is centered and capped at 1640 px, with fluid side gutters. The header keeps the brand and Held for you visible as navigation moves to a second row on narrow screens.

Dashboard opens with project progress and puts project actions below Recent activity. The dispatch list and selected trace sit side by side above 620 px. Team status and Board context stack below the activity column on narrow screens. Relay starts with Messages, followed by Agents, Held for you, the composer and inbox as columns collapse. Board uses flexible stage columns and an inline detail drawer that moves below the columns at 960 px. Notes keeps search and records in one reading lane with a `75ch` content measure.

## Elevation & Depth

The workspace uses flat surfaces. Thin rules divide records, inset tones set off Board stages and the selected dispatch, and the ink panel picks out the active trace. The confirmation dialog uses a translucent backdrop.

## Shapes

Use the 2 px edge for panels, controls, cards and tags. Keep tab indicators and stage markers square. The header pairs a small connection dot with a label. Agent rows use the shared presence icon and a written status.

## Components

- **Controls.** Paper fills and stronger rules frame buttons and fields. A 2 px accent outline with a 1 px offset marks keyboard focus. Approval and cancellation use the corresponding semantic tones.
- **Navigation.** The active view uses stronger text and a 2 px gold underline.
- **Ticket cards.** Each panel-tone card keeps its title and supporting metadata together inside an inset stage column.
- **Selected handoff.** A gold top rule identifies the selected dispatch. In the ink panel, gold rules group route and delivery fields. Dashboard shows acknowledgement and pull receipt below the route. Relay uses the same panel for the expanded message route and status.

## Do's and Don'ts

### Do

- Keep recent work first when supporting panels stack.
- Show delivery and acknowledgement as separate facts.

### Don't

- Use color alone to distinguish operational states.
