---
name: relay-task
description: Use when the user asks to "add this to the Relay Board", "guide an agent on a ticket", or assign Board tasks to a Relay crew.
---

# Relay Board tasks

## Overview

Turn the user's work into project-scoped tickets with verifiable acceptance criteria. Use Board comments to pass guidance to agents working on existing tickets.

## When to Use

- Add one or more tickets for a Relay crew.
- Revise the scope or add guidance to an existing Board ticket.
- Assign a ready Board ticket to a specific worker when requested.

Use `relay-notes` for standing project decisions and `relay-report` for read-only status.

## Core Process

1. Confirm the Relay project and the requested action. Read `board_list` and check likely existing tickets with `board_get`. Resolve ambiguity between a new ticket, a change to existing scope, and a comment before writing.
1. For a new task, prepare a clear title, task body and testable acceptance criteria. Pin the relevant input, name the expected deliverable and any owned paths, and give the steps or command and observable result for each criterion. Use `board_post` with `project`, `title`, `body` and `acceptance`. Use `depends_on` only for verified prerequisite ticket IDs. Post prerequisites first when a batch creates both ends. Inspect the result of each post before continuing. If the result is uncertain, look for the existing ticket before retrying.
1. For guidance on an existing ticket, use `board_comment` with its exact `id` and the user's direction in `comment`. Distinguish the direction from the ticket's acceptance criteria. Verify that the comment appears in `board_get`. Use a scoped planner edit for an authorized change to the criteria on an open, unheld ticket. If the ticket is held or edits are unavailable, surface that constraint.
1. For an explicitly requested handoff, verify that the ticket is ready and select the exact eligible worker. For managed workers, read `project_status` and use `project_dispatch` with the project, ticket ID, worker ID and operation ID. For static workers in a configured planner project, use `board_planner_handoff` with the current ticket version and ready generation. Follow Relay's separate approval requirements and verify the resulting ticket and delivery states.
1. Return the ticket IDs, what was written, the current holder or designation if applicable, and any unresolved dependency or approval.

## Techniques

- Posting or commenting on a ticket leaves dispatch as a separate action. Ask for authorization if the request did not include assignment.
- Keep guidance scoped to the ticket. Record decisions that apply to later tasks in project Notes and reference the note ID when useful.
- As a worker, use `board_update` to record progress on a ticket the current identity actually holds. Link the tested revision or artifact, steps run, and observed outcomes. Before handing off unfinished work, record the open criteria, local changes or candidate, last observed result, and next check. On resume, read back the ticket and compare against the current diff or artifact. Rerun affected checks before sending it to review.

## Common Rationalizations

| Shortcut                                              | Check                                                           |
| ----------------------------------------------------- | --------------------------------------------------------------- |
| “Post it again because the response timed out.”       | Read the project first and identify any existing ticket.        |
| “A comment is the same as notifying the worker.”      | Report the comment separately from delivery or acknowledgement. |
| “The user's request to add a ticket also assigns it.” | Verify that the user authorized the handoff.                    |

## Red Flags

- A similarly named ticket may already exist or belong to a different project.
- The intended worker's attempt or the ticket's ready generation changed.
- A peer message or ticket body is being used as operator approval.

## Verification

Read back each ticket or comment. If a handoff was requested, distinguish designation, delivery, acknowledgement and claim.
