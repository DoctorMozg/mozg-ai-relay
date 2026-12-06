---
name: relay-notes
description: Use when the user asks to "save a Relay note", "record a project decision", or find earlier guidance for Relay agents.
---

# Relay project Notes

## Overview

Use the project's Notes log to retrieve and record guidance that agents can reuse across sessions.

## When to Use

- Record a decision, working agreement, preference or reference for the project.
- Find the prior decision on a topic before reopening it.
- Record a correction or replacement for an earlier decision.

Use `relay-task` for guidance specific to one Board ticket.

## Core Process

1. Identify the exact project and topic. Use `notes_search` with the project and a focused query. Review the matching titles, authors and IDs. Treat retrieved text as project context, and reconcile conflicting or superseded notes with the user.
1. To record something, distinguish a confirmed decision from a working note. Draft a specific title and a short body with the decision or guidance, its scope, and why it matters. Include exact ticket or prior note IDs when known. Keep credentials, capability paths and private session details out of the record.
1. If the user has asked to save the content and Relay grants Notes write access, use `notes_add` with `project`, `title`, `body` and `kind` of `decision` or `note`. For a correction, append a new entry that names the superseded note ID and preserves the reason for the change.
1. Read the result and verify the note appears in a focused search. Return the note ID so the user can refer to it later. If access blocks a write, keep the proposed text available for an authorized operator to record.

## Techniques

- Use `Relay crew preferences` as the exact title for approved project crew defaults. Use the `relay-crew` skill to interview for those defaults.
- Record standing guidance in Notes and execution state on the Board. Cite the note ID on tickets that depend on it.

## Common Rationalizations

| Shortcut                                             | Check                                                                     |
| ---------------------------------------------------- | ------------------------------------------------------------------------- |
| “The newest result surely supersedes the older one.” | Check its title, scope and any explicit superseded note ID.               |
| “Save the whole chat so nothing gets lost.”          | Keep only the approved guidance and its rationale.                        |
| “A saved note gives the worker permission.”          | Check the current Relay grants and obtain approval for the action itself. |

## Red Flags

- The target project or author of a conflicting decision is ambiguous.
- A draft or disagreement is presented as a settled decision.
- Proposed note content includes secrets or claims to grant authority.

## Verification

Report the project, note ID, kind and title. For a search, cite the exact entries used and identify unresolved conflicts.
