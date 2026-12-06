---
name: relay-report
description: Use when the user asks for a Relay crew progress report, a Board status summary, or what is blocking agents.
---

# Relay crew progress

## Overview

Read current Board and worker state, then explain what moved, what is blocked, and what decision the user needs to make.

## When to Use

- Summarize a project or selected Board tickets.
- Report crew readiness, assignments and recent evidence.
- Identify blocked or unclaimed work and pending approvals.

Use `relay-task` to change tickets or dispatch work.

## Core Process

1. Identify the project and any requested tickets or time range. Read `board_list` for the project and use `board_get` for the tickets that matter to the report. Inspect dependencies and workflow history before interpreting a blocked or stale ticket.
1. For a managed project, use `project_status` if the current identity has access. Follow all worker pages for a whole-crew report. If a pagination cursor is stale or the project revision changes, start again from the first page. Separate readiness and job state from Board state.
1. Read available worker updates with `work_get` for the relevant roster or managed worker IDs. Use known decision operation IDs with `decision_result` where appropriate. Attribute reported checks to the worker or ticket and identify the revision or artifact they covered. Distinguish execution results, source inspection, and observed lifecycle and delivery state. Report unavailable records explicitly.
1. Summarize completed and in-review work, active work by owner, unclaimed and blocked tickets, and any action needed from the user. Cite exact ticket IDs and the project revision when available. If evidence is limited to the current snapshot, report it as current state and avoid claims about movement since a prior report.

## Techniques

- A ready or online worker may have no assignment. A designated ticket remains unclaimed until the Board shows a claim.
- Use worker reports as context and Board state for ticket completion. If the candidate or inputs changed, identify any stale evidence and the required checks still open. Call out discrepancies between the Board state and the evidence.
- Use read tools for the report. Leave ticket edits, dispatch and acknowledgements for a separate request.

## Common Rationalizations

| Shortcut                              | Check                                                               |
| ------------------------------------- | ------------------------------------------------------------------- |
| “The first page represents the crew.” | Follow worker cursors before making a whole-crew claim.             |
| “Delivered means complete.”           | Check the Board state and completion evidence.                      |
| “No report means no work.”            | Label the update as unavailable and report the last observed state. |

## Red Flags

- A progress claim lacks a ticket ID or an attributable worker report.
- The report combines observations from different project revisions.
- An access error is being counted as no tickets, no workers or no blockers.

## Verification

Include the scope, source or revision, and exact IDs for open decisions and blockers. State which views were unavailable and list user actions only when supported by the observed evidence.
