---
name: mz-relay
description: Agent Trace specialisation of the SGON corporate brand for the local relay web UI
colors:
  ae-black: "#0e0f12"
  ae-gold: "#cba344"
  paper: "#f3f4f2"
  paper-alt: "#e9eceb"
  surface: "#ffffff"
  sunk: "#eceeed"
  rule: "#dce0e2"
  rule-strong: "#c3c9ce"
  edge: "#7c818a"
  ink: "#0e0f12"
  ink-soft: "#3f4650"
  ink-dim: "#5a626c"
  signal: "#cba344"
  signal-text: "#7a5e14"
  signal-tint: "#fbf6e8"
  read: "#2b7a8c"
  read-text: "#236878"
  idle: "#8f98a3"
  accent-4: "#665375"
  ok: "#1b6b46"
  warn: "#895217"
  danger: "#a3301c"
  enamel: "#0e0f12"
  enamel-raised: "#1a1c21"
  enamel-rule: "#2c2f36"
  enamel-ink: "#f3f4f2"
  enamel-dim: "#9aa0a9"
  gold-soft: "#e2c878"
  read-light: "#6fb3c4"
typography:
  display:
    fontFamily: 'Archivo, "Readex Pro", system-ui, sans-serif'
    fontSize: "clamp(24px, 2.6vw, 32px)"
    fontWeight: 800
    lineHeight: 1.05
    letterSpacing: "-0.025em"
  headline:
    fontFamily: 'Archivo, "Readex Pro", system-ui, sans-serif'
    fontSize: "22px"
    fontWeight: 800
    lineHeight: "28px"
  title:
    fontFamily: 'Archivo, "Readex Pro", system-ui, sans-serif'
    fontSize: "16px"
    fontWeight: 700
    lineHeight: "24px"
  body:
    fontFamily: '"Readex Pro", system-ui, sans-serif'
    fontSize: "14px"
    lineHeight: "20px"
  label:
    fontFamily: 'Archivo, "Readex Pro", system-ui, sans-serif'
    fontSize: "11px"
    fontWeight: 600
    lineHeight: "16px"
    letterSpacing: "0.12em"
    fontVariation: "'wdth' 78"
  code:
    fontFamily: '"JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace'
    fontSize: "13px"
    lineHeight: "20px"
rounded:
  none: "0px"
  hair: "1px"
  print: "2px"
  max: "3px"
spacing:
  grid: "4px"
  s1: "4px"
  s2: "8px"
  s3: "12px"
  s4: "16px"
  s6: "24px"
  s7: "32px"
  s8: "40px"
  rail: "232px"
  gutter: "clamp(16px, 3.2vw, 32px)"
  maxw-app: "1640px"
components:
  button-primary:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.paper}"
    rounded: "{rounded.print}"
    height: "32px"
  button-quiet:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.print}"
    height: "32px"
  button-approve:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ok}"
    rounded: "{rounded.print}"
    height: "32px"
  button-deny:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.danger}"
    rounded: "{rounded.print}"
    height: "32px"
  field:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.print}"
    height: "32px"
  rail:
    backgroundColor: "{colors.enamel}"
    textColor: "{colors.enamel-ink}"
    width: "232px"
  ticket-card:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.print}"
    padding: "12px"
  trace:
    backgroundColor: "{colors.enamel}"
    textColor: "{colors.enamel-ink}"
    rounded: "{rounded.print}"
    padding: "16px"
---

# Design System: mz-relay

## Overview

**Creative North Star: "Agent Trace" (SGON Instrument)**

`mz-relay` is an endorsed SGON.AI tool specialising the SGON corporate brand (`sgon-brand`) in the productive system-UI register (`data-theme="auto"`, `data-density="compact"`). An AEBlack enamel rail frames cool paper work surfaces, bold Archivo heads, Readex Pro interface copy, JetBrains Mono identifiers, hairline rules and one AEGold signal marking the live state and operator turn.

**Key characteristics**

- Self-hosted SGON tokens (`tokens.css`), base components (`sgon.css`) and variable fonts (`fonts.css`) under a strict self-only CSP.
- Product lockup: interlocked radar-chain mark (`assets/brand/logo/relay-mark-{paper,enamel}.svg`, two square-cut chain links + corner radar waves around a flat AEGold signal diamond) + lowercase `relay` in Archivo 700 + condensed `by SGON.AI`.
- Hero & README visuals (`assets/brand/`): Drafting sheet axonometric hero plate (`SG-I1`, `SG-I2`) and deterministic 960×540 HTML→GIF scenes rendered via `python3 assets/brand/render.py`.
- Enamel navigation rail and enamel trace panels (`data-theme="enamel"`) paired with paper/auto work surfaces.
- One AEGold signal for the active view, selected dispatch, live stream indicator and held-for-you turn markers (**SG-C1**).

## Colors

Components reference SGON semantic roles only (`--bg`, `--surface`, `--sunk`, `--rule`, `--rule-strong`, `--edge`, `--ink`, `--ink-soft`, `--ink-dim`, `--signal`, `--signal-text`, `--signal-tint`, `--read`, `--read-text`, `--idle`, `--accent-4`, `--ok`, `--warn`, `--danger`, `--action`, `--on-action`, `--focus`) (**SG-C6**).

- **SG-C1 Signal.** AEGold `#cba344` marks live connection, active navigation, held-for-you badges/edges and the selected dispatch trace.
- **SG-C2 Bronze Text.** Gold-meaning text on paper uses `--signal-text` (`#7a5e14`); enamel subtrees resolve `--signal-text` to `#cba344`.
- **SG-C3 Black Action.** Primary submit actions fill with `--action`/`--on-action`; all other buttons are quiet surface controls or links.
- **SG-C5 Never Colour Alone.** Status colour always travels with a written label and square-cap icon.
- **SG-C7 Teal Reads & Zones.** Personal tags use `--read-text` (teal) and corporate tags use `--accent-4` (plum). Statistics series follow the brand order: ink (`--ink`), teal (`--read`), plum (`--accent-4`).

The workspace follows the OS scheme by default (`data-theme="auto"`) and exposes a header theme cycle (`auto → enamel → paper`) plus `?theme=enamel|paper`. Enamel subtrees (`app-header`, `trace-surface`) keep enamel tokens in both schemes.

## Typography

Three self-hosted faces only (**SG-T1**):

- **Archivo** (variable `wght 100..900`, `wdth 62..125`): headings, buttons, navigation, condensed `wdth 78` timetable labels and tabular figures (**SG-T2**, **SG-T4**).
- **Readex Pro** (variable `wght 160..700`): body and interface reading copy (compact `14px / 20px`).
- **JetBrains Mono** (`400`, `500`): identifiers, paths, commits and message bodies only, inside LTR-isolated `code`/`pre` elements (**SG-T3**).

## Layout

The workspace uses a sticky enamel navigation rail (`clamp(188px, 16vw, 232px)`) beside a container-queried content lane capped at `1640px` (`--maxw-app`) with fluid side gutters (`clamp(16px, 3.2vw, 32px)`). Every padding, gap and control height follows the 4 px grid (**SG-L1**).

Dashboard opens with the project overview under a 2 px ink head rule (**SG-L3**), followed by project actions, Recent activity (dispatch list + enamel trace panel side by side above `620px`), Team status, Board context and Statistics. Relay places Messages first, followed by Agents, Held for you, the composer and inbox. Board uses inset `--sunk` stage columns headed by a 2 px ink rule and a collapsible side drawer. Notes pairs searchable cards with a reading side panel.

## Elevation & Depth

Flat paper surfaces with zero content shadows (**SG-S2**). Depth comes from enamel framing over paper, `--surface` panels over `--bg` ground, `--sunk` wells/columns and 1 px `--rule` hairlines. Hover turns card and control borders to `--ink`. Confirmation dialogs use a 60 % enamel scrim (`--c-enamel`).

## Shapes & Motion

- Radii stay within the SGON ceiling: `0px` for status squares, `1px` for badges/tags/tracks, `2px` (`--r-print`) for panels, controls and cards (**SG-S1**).
- Icons use square caps and miter joins (`stroke-linecap="square"`, `stroke-linejoin="miter"`) (**SG-S3**).
- Interactive transitions use Morse intervals only (`--dur-dot` 60 ms, `--dur-dash` 180 ms) with `--ease-key` (**SG-M1**, **SG-M2**).

## Components

- **Rail navigation.** Enamel surface with a 3 px AEGold start edge on the active view (2 px bottom underline on mobile).
- **Held & decision items.** 3 px AEGold start edge and `--signal-tint` fill mark operator turn (**SG-S4**).
- **Selected handoff.** Selected dispatch rows carry a gold top and start edge; the enamel `.trace-surface` groups route and delivery facts under 1 px gold rules, keeping delivery and acknowledgement separate.
- **Board cards.** Flat `--surface` cards inside `--sunk` stage columns; the expanded card shows an ink outline and 2 px gold top rule.

## Do's and Don'ts

### Do

- Keep all tokens sourced from `tokens.css` and verify UI CSS/HTML with `sgon-brand/scripts/lint_brand.py`.
- Keep recent work first when supporting panels stack, and show delivery and acknowledgement as separate facts.
- Pair every status tone with a written label.

### Don't

- Introduce raw hex values, shadows, gradients, rounded pills or a fourth typeface.
- Use gold for decoration or as body text on paper.
