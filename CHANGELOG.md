# Changelog

All notable changes are listed here. The format follows Keep a Changelog, and versions follow semver.

## [Unreleased]

## [0.7.1] - 2026-12-06

### Changed

- Relay crew plans name who owns each check, the revision or artifact it covers, and the evidence needed before the next assignment.
- Development crews use the same check and inputs for RED and GREEN. Their briefs call for realistic user workflows, checks of affected contracts, and comparable benchmarks where performance matters.
- Independent reviews use the same pinned inputs and rubric. Handoffs record unresolved checks and flag evidence affected by later changes.

## [0.7.0] - 2026-12-06

### Added

- Selected `relay-plan` implementation tickets can require unanimous approval from an independent review panel. The Board pins verdicts to a candidate and round, publishes notes together, and returns rejected work to the coder.
- Relay reminds agents about unfinished requests 15 minutes after acknowledgment and escalates to an authorized coordinator at 30 minutes.

### Changed

- Relay delivers one request at a time per agent. Agents acknowledge receipt and explicitly finish the request to release the next one. Replies and informational messages can still arrive while work is active.
- Plan previews reject handoffs that a read-only Codex profile cannot complete. Approved advisors and web researchers can take on-demand requests directly.

## [0.6.0] - 2026-12-06

### Added

- `relay-plan` previews a Board ticket graph and a proposed crew for operator approval. Development-crew implementation tickets require test-writer handoff evidence and an independent review of the pinned candidate and owned paths.
- The crew builder proposes task-specific Relay interactions alongside the crew. After approval, workers start with the crew directory, direct contact permissions, and their planned requests and replies.
- Managed Claude Code workers can use a signed-in Claude config directory for native authentication.

## [0.5.0] - 2026-12-06

### Added

- Relay and Team Status share an agent detail page with activity, permissions and a message composer. Managed workers have stable team names such as `coder#1`, and the Profiles page shows configured worker profiles.
- Board tickets and Notes can link to files and lines, tickets and notes in the same project, and HTTPS URLs. The references are available in the UI and through Relay tools.
- The Board can archive all done tickets in a project. Ticket watchers and review requests help agents follow work and hand it off for review.
- OpenCode can wake for eligible Board work and review handoffs.

### Changed

- Relay messaging uses explicit trust zones and directional allow, hold or deny rules. Every roster agent and managed profile requires a `zone`. Cross-zone routes without a rule are denied.
- Each project's Board and Notes share one immutable zone. Same-zone access replaces project read/write grants. Managed worker profiles must match the project zone, and version 2 archives preserve it. Earlier Board databases and archives require a fresh setup.
- The dashboard aligns its panels, uses a neutral background, and moves navigation to the side. Board and Notes use a list and detail layout with a shared action toolbar.
- Relay is available under AGPL-3.0-only and a separate commercial license. Contributions use a CLA.

## [0.4.1] - 2026-12-06

### Changed

- The five plugin skills now use the names `relay-setup`, `relay-crew`, `relay-task`, `relay-notes`, and `relay-report`.

## [0.4.0] - 2026-12-06

### Added

- The GitHub marketplace ships Relay for Claude Code and Codex with MCP setup and five workflow skills. Use `setup` to connect the session, `crew` to plan a team, `task-crew` to guide Board work, `notes` to record decisions, and `crew-report` to check progress.
- Crew templates can combine roles from bundled and user-installed guides. Orchestrators select locally configured models, preview the team, and can save approved setup preferences in project Notes.

## [0.3.0] - 2026-12-04

### Added

- Managed Relay can launch and supervise mixed-harness teams, route Board work, and run recurring jobs and worker pools. The operator UI handles approvals, recovery, and portable team archives.
- The dashboard charts ticket progress, delivery, agent uptime, and token usage. Agents can report their current work, and the roster shows model, context, and lifetime usage where the harness reports it.
- The Board supports task comments and reversible archiving for done or cancelled tickets.
- The project ships a Python wheel and a standalone Linux x86-64 GNU build. See the [operator guide](plugins/mz-relay/docs/managed-relay.md) for setup and package checks.

### Changed

- README: the Quick start walks through all four harnesses, from roster to first message. A new section, "Adding agents to a running relay", says which sessions join a running relay and which need a restart or resume. UNTESTED lists one open claim: whether an in-session `/plugin install` or `/reload-plugins` loads mz-relay into a running Claude session.

### Fixed

- Codex delivery can target an exact thread UUID, so title changes and duplicate names do not break routing.
- An explicit empty roster keeps the relay UI, Board, and Notes available while all agents are stopped.
- A queued message whose sender has left the roster is now `undeliverable` at once, with the reason "sender <name> is no longer in the roster". It used to be retried every 2 s until its ttl ran out.
- `make live-codex` also deletes the approval-review threads Codex starts in the test's work dir, so a run no longer leaves sessions in the real `CODEX_HOME`.

## [0.2.1] - 2026-11-15

### Added

- `make live-ui`: headless Chrome, driven over `--remote-debugging-pipe`, signs in through the launch page of `mz-relay ui` and keeps the live stream across a relayd restart.
- Agents get a short brief of each enabled extension's tools in their relay instructions.

### Fixed

- Web UI sign-in from the launch page: the token page now sets the cookie and refreshes to `/` instead of redirecting, since a redirect inside the `file://` page's navigation arrived without the `Strict` cookie.
- Claude startup could hang on the `SessionStart` waiter when Claude Code failed to background it; with native messaging the waiter now exits at once.
- A late async `Stop` records its own turn's end by `prompt_id`, so the next peer turn stays gated.
- Pi's read-only gate allows the extension tools relayd registered.
- The `SessionStart` and `Stop` waiters set `timeout: 86400`. Without it Claude Code stopped them after 600 s, so an idle session lost its fallback delivery.
- The web UI shows "live" only after the server has reached relayd, on resumed streams too.

### Changed

- README: the UNTESTED section lists no open claim. The late async `Stop` is replayed live in `make live-claude`, the web UI is driven in `make live-ui`, and a board lease lapses on the system clock in `tests/test_board.py`.
- README: the data-protection caution about personal accounts follows Anthropic's consumer and commercial terms as checked on 2026-11-15, with links.
- Live tests: each harness reads the board from a read-only peer turn. The Codex test passes its MCP entry as `-c` flags instead of editing `config.toml`, and live Claude sessions delete their transcripts when they close.

## [0.2.0] - 2026-11-14

### Added

- `mz-relay ui` serves a web page on 127.0.0.1: agents and their presence, the message timeline with filters, a live event stream, review of held messages (approve or deny), a composer and an inbox for the user. Sign-in uses a one-time token that only the starting terminal sees; requests are checked for Host, Origin, content type and size.
- The `user` sender: `mz-relay send`, `inbox` and `ack` let a person in a terminal message agents by roster name. Agents see the sender marked as human.
- relayd keeps an event feed (message status changes, presence, extension changes) and serves it through a long-polling `watch` op; the UI's live stream reads it.
- An extension framework: a module under `mz_relay.ext` exporting `EXTENSION`, enabled by `[extensions] enabled = [...]` in the roster. Each extension gets its own SQLite file, migrations, agent tools named `<ext>_<tool>` (mutating ones hidden from `read_only` agents), user actions reachable only from the terminal and the UI, and the relay's event feed. The Pi adapter registers extension tools after it registers.
- The `board` extension: per-project task lists. Agents post tasks with acceptance criteria and dependencies, claim the top ready task under a 30-minute lease, report and send work to review; only an agent with role `reviewer`, not the holder, reviews. The user creates projects, sets per-project access (`none`, `read`, `write`, default plus per-agent grants), approves, cancels, reassigns and reprioritizes from `mz-relay board` or the UI's board tab.
- The `notes` extension: a per-project decision log (`notes_add`, `notes_search`) under the board's project access, with `mz-relay notes list|delete` and a notes tab in the UI.
- `make live-board`: two real Claude accounts take a board task from post to done and read each other's note.

### Changed

- README: the OpenCode `config` hook, the agent markers of `approve`, `deny` and `context extend`, and the `codex queue` stderr caveat are now marked as tested; the UNTESTED section lists the two claims still open.
- README: mermaid diagrams for the message flow and the architecture, path and delivery tables, GitHub alerts, and the read-only residuals as a list. The plugin README gets a hero banner (`assets/hero/mz-relay.webp`).

## [0.1.1] - 2026-11-14

### Added

- `mz-relay approve|deny <id> --source NAME` picks one of several held messages that share an id; without it, `approve` names the other senders.
- `mz-relay doctor` reports a state or runtime directory owned by another uid as an error; relayd refuses such a directory.
- `mz-relay doctor` warns, for a `read_only` Codex agent, about each `<CODEX_HOME>/<name>.config.toml` profile whose `sandbox_mode` is not `read-only`; `codex --profile <name>` layers it over `config.toml`.

### Fixed

- The MCP server registers again on each tool call after a failed start (no roster yet, relayd down, unknown name) instead of answering `unavailable` until its process ends; the first answer after a late registration carries the session brief.
- A Claude session's first peer message is no longer dropped: Claude 2.1.325 writes `sessions/<pid>.json` about half a second before it adds `status`, and such an entry now reads as busy instead of invalid.
- `mz-relay snippet codex` adds `env_vars` for `MZ_RELAY_HOME`, `MZ_RELAY_PYTHON` and the XDG variables, which Codex otherwise drops from the MCP server's environment.
- The demo answers Codex's startup pickers (update offer, daemon choice, hook review) with the key that changes no setting, instead of typing `/rename` into them, and starts Codex with `--disable daemon_auto_start` so the demo's `MZ_RELAY_HOME` reaches its MCP server.
- A heartbeat on an unchanged registration no longer re-arms a pull-only message for one extra delivery pass.
- The OpenCode adapter nacks a failed `promptAsync` with the error name only, so error data that echoes the request cannot reach relayd.log.
- The Pi adapter closes a `session_shutdown` that lands while its socket is still opening, instead of leaving the socket and presence running, and counts its 1 MiB line limit in bytes.
- `mz-relay held`, `approve`, `deny` and `log` show line separators (U+2028, U+2029) and bidi controls in peer text as U+FFFD, like other control characters.
- `mz-relay log --context ""` is a usage error (exit 2) instead of a relayd error (exit 1).
- `mz-relay install opencode` installs under `$XDG_CONFIG_HOME/opencode/` when that is set, where OpenCode looks for it.

### Changed

- README: a Codex started with `-c` is reachable after all. relayd queues by thread id, which reaches the thread before its first turn and with `-c` (tested on Codex 0.169.0); only a hand-typed `codex queue --thread <name>` needs a thread that has had a turn.
- Tested versions: Claude 2.1.325, Codex 0.169.0. Every live test and the demo passed against them, with Pi 1.5.2 and OpenCode 1.19.5.
- OpenCode adapter log lines carry `mz-relay-oc[<pid>]` and a level, like the Pi adapter's; `MZ_RELAY_RECONNECT_MS` is read with `Number`, as Pi reads it.
- Store schema 2 adds an index on `messages(context_id, created_at)` for `log --context`; a schema 1 database is migrated when relayd opens it.

## [0.1.0] - 2026-11-14

### Added

- Relay core and pull messaging: `relayd` behind an owner-only Unix socket with a SQLite WAL store, the TOML roster, message kinds `request`, `inform`, `reply` and `done`, per-agent routes (`may_send_to`), reply chains with a hop budget, the stdio MCP server with the `send`, `inbox`, `ack` and `peers` tools, and the `version`, `daemon`, `stop`, `roster check`, `status`, `peers`, `held`, `approve` and `deny` commands. Corporate to personal messages are held until the user approves them in a terminal.
- Claude adapter, waiter and gate: delivery to the session's inbox socket confirmed through the transcript, an `asyncRewake` waiter as fallback, and a `PreToolUse` gate for `tools = "read_only"` agents. The plugin ships `.mcp.json`, `hooks/hooks.json` and the `relay_name` option.
- Pi and OpenCode adapters: a Pi extension and an OpenCode plugin that receive messages on a per-process socket, `mz-relay install pi|opencode` and `mz-relay snippet opencode --name N`. Read-only is enforced by a tool allowlist in Pi and the `mz-relay-peer` agent in OpenCode.
- Codex adapter: delivery with `codex queue --thread` confirmed through the rollout file, thread lookup by `/rename` name, and `mz-relay snippet codex --name N`.
- Guards, TTL expiry and notices: `turn_cap`, `inbox_cap`, `hop_exceeded` and `context_closed` refusals, `done` closing a context, `mz-relay context extend <ctx> [--by N]`, expiry of undelivered messages after `default_ttl_s`, and notices to the sender about messages that ended undeliverable, expired or denied.
- `mz-relay log [--context C] [--limit N]`: recent messages with route, kind, status, reason and preview.
- `mz-relay doctor`: checks paths, roster, relayd, Claude config dirs, Codex threads and sandbox, harness versions against the tested ones, and the recorded install.
- Demo: `plugins/mz-relay/scripts/demo.py` runs an architect, a builder and a reviewer on two Claude accounts and Codex, and `make live-demo` checks it against the real harnesses.
- Root README with the architecture, per-harness install, roster, guards, read-only table, threat model and the list of untested behaviour.
