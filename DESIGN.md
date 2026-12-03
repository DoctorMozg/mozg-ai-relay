---
name: mz-relay
description: Incumbent visual system for the local relay web UI
colors:
  masthead: "#142741"
  masthead-text: "#f0f5fd"
  masthead-muted: "#adbfd7"
  masthead-accent: "#97bbff"
  masthead-online: "#93e4bc"
  background-light: "#f6f7f9"
  panel-light: "#ffffff"
  text-light: "#1c2129"
  muted-light: "#687385"
  line-light: "#dde1e7"
  accent-light: "#2f6fde"
  success-light: "#1f8a4c"
  warning-light: "#b26a00"
  error-light: "#c2362f"
  corporate-light: "#8a4fd1"
  background-dark: "#12151a"
  panel-dark: "#1a1f26"
  text-dark: "#e3e7ee"
  muted-dark: "#8d97a7"
  line-dark: "#2b323c"
  accent-dark: "#6b9cff"
  success-dark: "#4cc27d"
  warning-dark: "#e2a33a"
  error-dark: "#f0645c"
  corporate-dark: "#b98af0"
typography:
  body:
    fontFamily: 'system-ui, -apple-system, "Segoe UI", sans-serif'
    fontSize: "14px"
    lineHeight: 1.45
  project-title:
    fontSize: "24px"
    fontWeight: 650
  heading:
    fontSize: "18px"
    fontWeight: 700
  section-label:
    fontSize: "13px"
    fontWeight: 700
    letterSpacing: "0.04em"
  identifier:
    fontFamily: 'ui-monospace, "SFMono-Regular", Menlo, monospace'
    fontSize: "12px"
rounded:
  control: "6px"
  panel: "8px"
  tag: "10px"
spacing:
  control-gap: "6px"
  row-gap: "8px"
  panel: "12px"
  page-gutter: "16px"
---

# Design system

## Overview

mz-relay is a compact local operator UI. Relay, Board and Notes share the same header, panels, forms and status colors. The visual reference is the bundled `app.css` and the incumbent rendered views.

## Colors

The navy masthead anchors navigation in both themes. The page follows the browser's preferred color scheme. The Dashboard project band uses a blue tint for its summary, with distinct colors and labels for ticket stages. Panels sit directly on a neutral page background. Blue marks the active view, links and keyboard focus. Green, amber and red indicate state, with muted text used for timestamps and secondary detail. Personal labels use blue and corporate labels use purple.

## Typography

The interface uses system sans-serif. The header title and Dashboard's Recent activity heading are 18 px. Panel headings use 14 px, with muted 13 px labels for activity groups. Use monospace for identifiers and preformatted message bodies.

## Layout

Dashboard opens with the selected project and a snapshot of recent tickets, workers, and dispatches. It puts recent activity in the wide column, with Board context and team status alongside it. From 1240 px, Board and Team use separate columns so both stay visible when the Board has several tickets. Tickets use compact cards with a title, stage, and assignment. The Team column shows a project-to-worker graph with known work previews and independent process, presence, and job states. Archive controls sit in a disclosure below project actions. The desktop Relay view puts Messages in the wide center column with Agents and Held on the left, and the composer and inbox on the right. Board uses flexible status columns and a side drawer when a ticket is open. At 960 px and below, Dashboard, Relay, and the Board drawer flow in one column, with recent activity or Messages first in their views. The page uses 16 px side gutters and 12 px panel gaps.

## Elevation & Depth

Thin borders and a contrasting panel background define surfaces.

## Shapes

Panels have 8 px corners. Buttons, inputs and Board cards use 6 px corners. Small tags use a 10 px radius and a thin outline.

## Components

Active view buttons use blue text, a light accent tint, and an outline. Input controls and buttons share the neutral background and border. The keyboard ring is a 2 px accent outline with a 1 px offset. Message rows pair a timestamp and route with a written status, and reveal detail inline.
