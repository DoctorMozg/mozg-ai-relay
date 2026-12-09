---
name: relay-setup
description: Use when the user asks to "set up Relay", "connect this session to Relay", or "check my Relay identity".
---

# Relay setup

## Overview

Connect this host session to an existing Relay installation or guide its first local setup. Verify the actual MCP identity before declaring setup complete.

## When to Use

- Set up Relay after installing the plugin.
- Connect a new Claude Code, Codex or Antigravity CLI (`agy`) session to a local roster.
- Diagnose missing Relay tools, an unexpected identity, or missing managed authority.

For planning and running a managed team, use the companion `relay-crew` skill.

## Core Process

1. Identify the current host and intended Relay roster name. Start with the session's existing Relay MCP connection if available. Call `peers` and check which identity Relay marks as the caller or reports in MCP initialization. Never infer that identity from a thread title or model name alone.
1. Run `mz-relay doctor` using the trusted installed launcher. When needed, locate `bin/mz-relay` relative to this installed skill's plugin root. A checkout launcher needs Python 3.12+ on Linux. If the launcher is missing, identify the install or runtime prerequisite before continuing.
1. Use the configuration path reported by diagnostics. If there is no roster, confirm the intended roster name, host and workspace, then create the smallest matching roster for the user-approved setup. Consult the plugin's `data/roster.example.toml` for structure. If a roster exists, preserve its existing entries and preview any proposed identity or policy change. Validate the intended file with `mz-relay roster check`.
1. Bind the approved identity to this host. For Claude Code, use the plugin's `relay_name` setting or an existing unambiguous roster match. For the Codex plugin, set `MZ_RELAY_NAME` in the environment that actually owns the MCP server. If using an explicit personal Codex MCP entry, generate it with `mz-relay snippet codex --name NAME` and use a single active Relay MCP entry. For Antigravity CLI (`agy`), install the plugin with `agy plugin install` or generate a `mcp_config.json` entry with `mz-relay snippet agy --name NAME`, and set `MZ_RELAY_NAME` or match by `cwd`. Refresh the host connection after any change.
1. Configure managed access only when requested. Follow the plugin's `docs/managed-relay.md`. Confirm repository scope, worker profiles and capabilities with the local operator. Reuse existing authorized profiles and proof files. Keep credential values out of chat, generated manifests and diagnostic output.
1. Repeat the MCP identity check in the refreshed session. For managed crew setup, also check that the authorized session sees `project_status` and `crew_template_list`. Describe any remaining host refresh or operator action precisely.

## Techniques

- Read the doctor output to distinguish a missing roster, invalid configuration and a daemon that is simply absent.
- For a shared Codex app-server, check the server's environment. A variable exported in an unrelated terminal does not change an existing server process.
- Use roster configuration for session identity and `managed.toml` for managed authority. An MCP connection by itself grants neither team-save nor start access.

## Common Rationalizations

| Shortcut                                           | Check                                                             |
| -------------------------------------------------- | ----------------------------------------------------------------- |
| “The plugin installed, so Relay is ready.”         | Call `peers` and verify the reported caller.                      |
| “The folder name must be my Relay name.”           | Confirm the host binding against the roster.                      |
| “The crew tools are missing, so grant everything.” | Ask the operator to confirm the exact project and actions needed. |

## Red Flags

- MCP reports a different caller from the requested roster name.
- The host has two Relay MCP entries for the same intended identity.
- Setup would overwrite an existing roster, copy secrets, or widen an existing capability.

## Verification

Report the verified caller identity, host, roster validation result and whether managed discovery is available. If the terminal checks pass but the host connection is stale, report setup as pending a refresh.
