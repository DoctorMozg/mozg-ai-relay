# Changelog

All notable changes are listed here. The format follows Keep a Changelog, and versions follow semver.

## [Unreleased]

### Changes

- Relicense from AGPL-3.0-only to MIT and drop the commercial license and CLA ([#12](https://github.com/DoctorMozg/mozg-ai-relay/pull/12))

### Fixes

- `make validate` no longer fails on the claude.ai `bin/` folder warning, and still fails on every other warning and error ([#13](https://github.com/DoctorMozg/mozg-ai-relay/pull/13))

## [0.7.1] - 2026-12-06

### Changes

- Name the owner, the covered revision or artifact and the required evidence for each check in Relay crew plans ([#8](https://github.com/DoctorMozg/mozg-ai-relay/pull/8))
- Use the same check and inputs for RED and GREEN in development crews, and repeat the RED check on the final candidate when RED evidence exists ([#8](https://github.com/DoctorMozg/mozg-ai-relay/pull/8))
- Call for realistic user workflows where feasible, checks of affected contracts and comparable benchmarks where performance matters in development crew briefs ([#8](https://github.com/DoctorMozg/mozg-ai-relay/pull/8))
- Give independent reviewers the same pinned inputs and rubric ([#8](https://github.com/DoctorMozg/mozg-ai-relay/pull/8))
- Record the checked revision and unresolved checks in each handoff and flag evidence affected by later changes ([#8](https://github.com/DoctorMozg/mozg-ai-relay/pull/8))

## [0.7.0] - 2026-12-06

### Features

- Add unanimous approval by an independent review panel for selected `relay-plan` implementation tickets; reviewers check the same commit independently ([#7](https://github.com/DoctorMozg/mozg-ai-relay/pull/7))
- Pin Board review verdicts to a candidate and round, publish all notes together when the round closes, return rejected work to the coder with the full findings, and start a fresh round for a revised candidate ([#7](https://github.com/DoctorMozg/mozg-ai-relay/pull/7))
- Remind an agent about an unfinished request 15 minutes after acknowledgment and escalate to an authorized coordinator at 30 minutes ([#7](https://github.com/DoctorMozg/mozg-ai-relay/pull/7))

### Changes

- Deliver one request at a time per agent: acknowledging confirms receipt, `ack(id, finished=true)` releases the next request; replies and informational messages still arrive while work is active ([#6](https://github.com/DoctorMozg/mozg-ai-relay/pull/6))
- Let approved advisors and web researchers take on-demand requests directly ([#6](https://github.com/DoctorMozg/mozg-ai-relay/pull/6))
- Reject plan previews with handoffs that a read-only Codex profile cannot complete ([#7](https://github.com/DoctorMozg/mozg-ai-relay/pull/7))

## [0.6.0] - 2026-12-06

### Features

- Add `relay-plan` skill that turns a brief into a Board ticket graph and a proposed crew (roles, dependencies, likely handoffs) for operator approval ([463c3bb](https://github.com/DoctorMozg/mozg-ai-relay/commit/463c3bbe41f91ca92d19ee1683d7a29d0e5ea8a6))
- Require test-writer RED evidence, the coder's GREEN result and an independent review of the pinned candidate and owned paths for development-crew implementation tickets ([463c3bb](https://github.com/DoctorMozg/mozg-ai-relay/commit/463c3bbe41f91ca92d19ee1683d7a29d0e5ea8a6))
- Allow other plans to use task-specific specialists and shared helpers such as an advisor or a web researcher ([463c3bb](https://github.com/DoctorMozg/mozg-ai-relay/commit/463c3bbe41f91ca92d19ee1683d7a29d0e5ea8a6))
- Propose task-specific Relay interactions with the crew; after approval, workers start with the crew directory, direct contact permissions and their planned requests and replies ([463c3bb](https://github.com/DoctorMozg/mozg-ai-relay/commit/463c3bbe41f91ca92d19ee1683d7a29d0e5ea8a6))
- Allow managed Claude Code workers to use a signed-in Claude config directory for native authentication ([463c3bb](https://github.com/DoctorMozg/mozg-ai-relay/commit/463c3bbe41f91ca92d19ee1683d7a29d0e5ea8a6))

## [0.5.0] - 2026-12-06

### Breaking changes

- Require a `zone` on every roster agent and managed profile ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))
- Replace `hold_corporate_to_personal` with directional rules under `policy.zone_routes`; cross-zone routes without a rule are denied ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))
- Replace project read/write grants with same-zone access; managed worker profiles must match the project zone ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))
- Require a fresh Board and Notes store; earlier Board databases and archives need a fresh setup (keep the old state directory for reference) ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))
- Use version 2 project archives, which preserve the project zone ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))

### Features

- Add trust zones with allow, hold or deny rules in each direction; each project's Board and Notes share one immutable zone ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))
- Add an agent detail page shared by Relay and Team Status with activity, permissions and a message composer ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))
- Add stable team names such as `coder#1` for managed workers and show configured worker profiles on the Profiles page ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))
- Add links from Board tickets and Notes to files and lines, tickets and notes in the same project, and HTTPS URLs, in the UI and through Relay tools ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))
- Add archiving of all done tickets in a project ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))
- Add ticket watchers and review requests ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))
- Add OpenCode wake for eligible Board work and review handoffs ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))
- Add AGPL-3.0-only licensing alongside a separate commercial license; contributions use a CLA ([#4](https://github.com/DoctorMozg/mozg-ai-relay/pull/4))

### Improvements

- Align dashboard panels, use a neutral background and move navigation to the side ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))
- Use a list and detail layout with a shared action toolbar in Board and Notes ([896d509](https://github.com/DoctorMozg/mozg-ai-relay/commit/896d509cb6137e9b4d30163eadeae24d2650ce87))

### Changes

- Document the CLA Actions policy in `CONTRIBUTING.md` ([#5](https://github.com/DoctorMozg/mozg-ai-relay/pull/5))

## [0.4.1] - 2026-12-06

### Changes

- Rename the five plugin skills to `relay-setup`, `relay-crew`, `relay-task`, `relay-notes` and `relay-report` ([f843ff3](https://github.com/DoctorMozg/mozg-ai-relay/commit/f843ff320ec3b76625f991a691425adc44afa33b))

## [0.4.0] - 2026-12-06

### Features

- Add the Relay plugin to the GitHub marketplace for Claude Code and Codex, with MCP setup and five workflow skills: `setup` connects the session, `crew` plans a team, `task-crew` guides Board work, `notes` records decisions, `crew-report` checks progress ([25d89e5](https://github.com/DoctorMozg/mozg-ai-relay/commit/25d89e56d168126e9c5547a10498a374cb15d4b1))
- Add crew templates that combine roles from bundled and user-installed guides; orchestrators select locally configured models, preview the team and can save approved setup preferences in project Notes ([#3](https://github.com/DoctorMozg/mozg-ai-relay/pull/3))

## [0.3.0] - 2026-12-04

### Features

- Add managed Relay that launches and supervises mixed-harness teams ([1896ac0](https://github.com/DoctorMozg/mozg-ai-relay/commit/1896ac06cc2ef01fe7fa57548c9371aee609ddb1))
- Route Board work to managed workers through the planner ([9f750d2](https://github.com/DoctorMozg/mozg-ai-relay/commit/9f750d280b378727054777a813d85f31e30b9abd))
- Add recurring worker tasks ([3e7b606](https://github.com/DoctorMozg/mozg-ai-relay/commit/3e7b6064e8c3e654a13207b588f3a7b2a222b506))
- Add managed worker pools ([cd6d8cd](https://github.com/DoctorMozg/mozg-ai-relay/commit/cd6d8cd126bec41aefa89b3501e41855a9fb9e22))
- Add operator UI controls for approvals and team recovery ([9132962](https://github.com/DoctorMozg/mozg-ai-relay/commit/9132962d0be6ff6b55203608b2f4de1b761d4228))
- Add portable team archives ([f906a9e](https://github.com/DoctorMozg/mozg-ai-relay/commit/f906a9e360ac7838f4eae3afad2b85719e1452b8))
- Add dashboard charting ticket progress, delivery, agent uptime and token usage ([90c91af](https://github.com/DoctorMozg/mozg-ai-relay/commit/90c91af0390b2b2538f0fddb2d89f63c3e55eb05))
- Add agent work reports so agents can report their current work ([7f9cc63](https://github.com/DoctorMozg/mozg-ai-relay/commit/7f9cc6319481d3c338a3474d593ff3c4f122f7b3))
- Show model, context and lifetime usage in the roster where the harness reports it ([e12dc13](https://github.com/DoctorMozg/mozg-ai-relay/commit/e12dc1369eee3664c14fccbe119fe788664441e6))
- Add Board task comments ([34e16cb](https://github.com/DoctorMozg/mozg-ai-relay/commit/34e16cbfc97b6e8979ddae4c778b3edcdae4ada4))
- Add reversible archiving for done or cancelled Board tickets ([90c91af](https://github.com/DoctorMozg/mozg-ai-relay/commit/90c91af0390b2b2538f0fddb2d89f63c3e55eb05))
- Ship a Python wheel; see the [operator guide](plugins/mz-relay/docs/managed-relay.md) for setup and package checks ([1d392e7](https://github.com/DoctorMozg/mozg-ai-relay/commit/1d392e70c0d9aec7f474895370ae736af1125a1f))
- Ship a standalone Linux x86-64 GNU build ([9c6d1f7](https://github.com/DoctorMozg/mozg-ai-relay/commit/9c6d1f7fd588fbf4ff7692bdf15bdcdcbf506644))

### Changes

- README: walk the Quick start through all four harnesses, from roster to first message; add the section "Adding agents to a running relay" on which sessions join a running relay and which need a restart or resume; UNTESTED lists one open claim: whether an in-session `/plugin install` or `/reload-plugins` loads mz-relay into a running Claude session ([1251c6f](https://github.com/DoctorMozg/mozg-ai-relay/commit/1251c6fe692f0156d130459c2340239be05fc9c5))

### Fixes

- Fix Codex delivery to target an exact thread UUID, so title changes and duplicate names do not break routing ([8ad94cd](https://github.com/DoctorMozg/mozg-ai-relay/commit/8ad94cddfdeff5f51d1f38b3923f2f1ead6b00aa))
- Keep the relay UI, Board and Notes available with an explicit empty roster while all agents are stopped ([90c91af](https://github.com/DoctorMozg/mozg-ai-relay/commit/90c91af0390b2b2538f0fddb2d89f63c3e55eb05))
- Mark a queued message whose sender has left the roster `undeliverable` at once with the reason "sender <name> is no longer in the roster"; it was retried every 2 s until its ttl ran out ([4caf029](https://github.com/DoctorMozg/mozg-ai-relay/commit/4caf029add1885e4120d9b4fae204c1c2dd8339a))
- Delete the approval-review threads Codex starts in the work dir of `make live-codex`, so a run no longer leaves sessions in the real `CODEX_HOME` ([4caf029](https://github.com/DoctorMozg/mozg-ai-relay/commit/4caf029add1885e4120d9b4fae204c1c2dd8339a))

## [0.2.1] - 2026-11-15

### Features

- Add `make live-ui`: headless Chrome, driven over `--remote-debugging-pipe`, signs in through the launch page of `mz-relay ui` and keeps the live stream across a relayd restart ([61577f8](https://github.com/DoctorMozg/mozg-ai-relay/commit/61577f81fa6b81d415cf05c2d7784426ca467ee2))
- Add a short brief of each enabled extension's tools to the agents' relay instructions ([4cebf35](https://github.com/DoctorMozg/mozg-ai-relay/commit/4cebf354d5952b304a82d68b9850e404aedbac62))

### Changes

- README: list no open claim in UNTESTED; the late async `Stop` is replayed live in `make live-claude`, the web UI is driven in `make live-ui`, and a board lease lapses on the system clock in `tests/test_board.py` ([948ba88](https://github.com/DoctorMozg/mozg-ai-relay/commit/948ba88bf8f4b9ffcc1cf7510bd25d12c71278a9))
- README: base the data-protection caution about personal accounts on Anthropic's consumer and commercial terms as checked on 2026-11-15, with links ([948ba88](https://github.com/DoctorMozg/mozg-ai-relay/commit/948ba88bf8f4b9ffcc1cf7510bd25d12c71278a9))
- Live tests: read the board from a read-only peer turn in each harness ([2ae4235](https://github.com/DoctorMozg/mozg-ai-relay/commit/2ae4235495eddc064fe9d38958613a3c1a0318f0))
- Live tests: pass the Codex MCP entry as `-c` flags instead of editing `config.toml` ([f31b4de](https://github.com/DoctorMozg/mozg-ai-relay/commit/f31b4de14edcfa098c83252ed82603be8cc21f23))
- Live tests: delete live Claude session transcripts when the sessions close ([c995cff](https://github.com/DoctorMozg/mozg-ai-relay/commit/c995cff4929560101877b73ca98fd15940df0929))

### Fixes

- Fix web UI sign-in from the launch page: the token page sets the cookie and refreshes to `/` instead of redirecting, because a redirect inside the `file://` page's navigation arrived without the `Strict` cookie ([61577f8](https://github.com/DoctorMozg/mozg-ai-relay/commit/61577f81fa6b81d415cf05c2d7784426ca467ee2))
- Fix Claude startup hanging on the `SessionStart` waiter when Claude Code failed to background it; with native messaging the waiter now exits at once ([6cda63b](https://github.com/DoctorMozg/mozg-ai-relay/commit/6cda63be1651eaefcf470be5a5556af0038c8d55))
- Record a late async `Stop` as the end of its own turn by `prompt_id`, so the next peer turn stays gated ([f9823e8](https://github.com/DoctorMozg/mozg-ai-relay/commit/f9823e8b40f41aeca0624e5c7e1cddd25f0480fb))
- Allow the extension tools registered by relayd in Pi's read-only gate ([4be6d99](https://github.com/DoctorMozg/mozg-ai-relay/commit/4be6d99425e69c3d326b79cf6fcd47e57c6bb5ec))
- Set `timeout: 86400` on the `SessionStart` and `Stop` waiters; without it Claude Code stopped them after 600 s and an idle session lost its fallback delivery ([6915ef8](https://github.com/DoctorMozg/mozg-ai-relay/commit/6915ef884247a68db71976c4ca136f35729ba46d))
- Show "live" in the web UI only after the server has reached relayd, on resumed streams too ([31205c7](https://github.com/DoctorMozg/mozg-ai-relay/commit/31205c73934bfffbc7f10ae66f61a3dd7daedbc3))

## [0.2.0] - 2026-11-14

### Features

- Add `mz-relay ui`, a web page on 127.0.0.1 with agents and their presence, the message timeline with filters, a live event stream, review of held messages (approve or deny), a composer and an inbox for the user; sign-in uses a one-time token that only the starting terminal sees, and requests are checked for Host, Origin, content type and size ([6386ce3](https://github.com/DoctorMozg/mozg-ai-relay/commit/6386ce38966dc51997d5db32287a55e9ddc99c77))
- Add the `user` sender: `mz-relay send`, `inbox` and `ack` let a person in a terminal message agents by roster name; agents see the sender marked as human ([1561aed](https://github.com/DoctorMozg/mozg-ai-relay/commit/1561aed2ca6d2bb9edb58cf46d895615c262793f))
- Add a relayd event feed (message status changes, presence, extension changes) served through a long-polling `watch` op; the UI's live stream reads it ([bd2c79c](https://github.com/DoctorMozg/mozg-ai-relay/commit/bd2c79c18a341a172a66f6168344f1ae11d837f2))
- Add an extension framework: a module under `mz_relay.ext` exporting `EXTENSION`, enabled by `[extensions] enabled = [...]` in the roster; each extension gets its own SQLite file, migrations, agent tools named `<ext>_<tool>` (mutating ones hidden from `read_only` agents), user actions reachable only from the terminal and the UI, and the relay's event feed ([d3b5459](https://github.com/DoctorMozg/mozg-ai-relay/commit/d3b545940fd84e76eb86ae87577f27cf44af01ad))
- Register extension tools in the Pi adapter after it registers ([53e9e42](https://github.com/DoctorMozg/mozg-ai-relay/commit/53e9e42c4aca48fe148c07d4223ae48e2b1815dc))
- Add the `board` extension: per-project task lists where agents post tasks with acceptance criteria and dependencies, claim the top ready task under a 30-minute lease, and report and send work to review; only an agent with role `reviewer`, not the holder, reviews ([d14680d](https://github.com/DoctorMozg/mozg-ai-relay/commit/d14680dffd0a7cff22033f197f24ab16db444be4))
- Add Board user actions: create projects, set per-project access (`none`, `read`, `write`, default plus per-agent grants), approve, cancel, reassign and reprioritize from `mz-relay board` ([52f7cf2](https://github.com/DoctorMozg/mozg-ai-relay/commit/52f7cf213b76facd3ddd7e1038179f399edf4f8a))
- Add a board tab to the UI ([26db5e8](https://github.com/DoctorMozg/mozg-ai-relay/commit/26db5e8e211206228fb1b41375e7530ef7e2ba61))
- Add the `notes` extension: a per-project decision log (`notes_add`, `notes_search`) under the board's project access, with `mz-relay notes list|delete` and a notes tab in the UI ([2e0042f](https://github.com/DoctorMozg/mozg-ai-relay/commit/2e0042fd7960f1c9c5a965c2807fc10baf98da16))
- Add `make live-board`: two real Claude accounts take a board task from post to done and read each other's note ([2e3a86f](https://github.com/DoctorMozg/mozg-ai-relay/commit/2e3a86f342331d2557616fde6fee6606758ac2d4))

### Changes

- README: mark the OpenCode `config` hook, the agent markers of `approve`, `deny` and `context extend`, and the `codex queue` stderr caveat as tested; the UNTESTED section lists the two claims still open ([b874f7e](https://github.com/DoctorMozg/mozg-ai-relay/commit/b874f7e5c94c1b07ac2d7c51b638b9c2485aa267))
- README: add mermaid diagrams for the message flow and the architecture, path and delivery tables, GitHub alerts, and the read-only residuals as a list; add a hero banner (`assets/hero/mz-relay.webp`) to the plugin README ([effd53d](https://github.com/DoctorMozg/mozg-ai-relay/commit/effd53d0f2fa0c55e66512194d40f4eb262b45a9))

## [0.1.1] - 2026-11-14

### Features

- Add `mz-relay approve|deny <id> --source NAME` to pick one of several held messages that share an id; without it, `approve` names the other senders ([f654b1b](https://github.com/DoctorMozg/mozg-ai-relay/commit/f654b1b534c18eb0ccec2cf04f23e1a105ecfd8d))
- Report a state or runtime directory owned by another uid as an error in `mz-relay doctor`; relayd refuses such a directory ([e4353f4](https://github.com/DoctorMozg/mozg-ai-relay/commit/e4353f41d0f78acafe6d8a82a2fdddd64d6e6a50))
- Warn in `mz-relay doctor`, for a `read_only` Codex agent, about each `<CODEX_HOME>/<name>.config.toml` profile whose `sandbox_mode` is not `read-only`; `codex --profile <name>` layers it over `config.toml` ([d9a6e34](https://github.com/DoctorMozg/mozg-ai-relay/commit/d9a6e3407dd54a80e4edb6b90764efe2108b667a))

### Changes

- README: a Codex started with `-c` is reachable; relayd queues by thread id, which reaches the thread before its first turn and with `-c` (tested on Codex 0.169.0); only a hand-typed `codex queue --thread <name>` needs a thread that has had a turn ([f308aee](https://github.com/DoctorMozg/mozg-ai-relay/commit/f308aeef96b4ae722b178aa954f9fef5d28efa08))
- Tested versions: Claude 2.1.325, Codex 0.169.0; every live test and the demo passed against them, with Pi 1.5.2 and OpenCode 1.19.5 ([23ab49b](https://github.com/DoctorMozg/mozg-ai-relay/commit/23ab49b7495e94e517530bf8a1836d55a5ceb3f6))
- Add `mz-relay-oc[<pid>]` and a level to OpenCode adapter log lines, like the Pi adapter's; read `MZ_RELAY_RECONNECT_MS` with `Number`, as Pi does ([ea2cd9e](https://github.com/DoctorMozg/mozg-ai-relay/commit/ea2cd9e78f6e455703e2f193d5a058d6ae252bcb))
- Add a store schema 2 index on `messages(context_id, created_at)` for `log --context`; a schema 1 database is migrated when relayd opens it ([f1083de](https://github.com/DoctorMozg/mozg-ai-relay/commit/f1083debfc1a60a5edc95172d964fa5e017228e9))

### Fixes

- Fix the MCP server to register again on each tool call after a failed start (no roster yet, relayd down, unknown name) instead of answering `unavailable` until its process ends; the first answer after a late registration carries the session brief ([dde17a1](https://github.com/DoctorMozg/mozg-ai-relay/commit/dde17a1f7247d04955c20f3a35eb3a7813940528))
- Fix a Claude session's first peer message being dropped: Claude 2.1.325 writes `sessions/<pid>.json` about half a second before it adds `status`, and such an entry now reads as busy instead of invalid ([e4353f4](https://github.com/DoctorMozg/mozg-ai-relay/commit/e4353f41d0f78acafe6d8a82a2fdddd64d6e6a50))
- Add `env_vars` for `MZ_RELAY_HOME`, `MZ_RELAY_PYTHON` and the XDG variables to `mz-relay snippet codex`, which Codex otherwise drops from the MCP server's environment ([e4353f4](https://github.com/DoctorMozg/mozg-ai-relay/commit/e4353f41d0f78acafe6d8a82a2fdddd64d6e6a50))
- Fix the demo to answer Codex's startup pickers (update offer, daemon choice, hook review) with the key that changes no setting instead of typing `/rename` into them, and start Codex with `--disable daemon_auto_start` so the demo's `MZ_RELAY_HOME` reaches its MCP server ([23ab49b](https://github.com/DoctorMozg/mozg-ai-relay/commit/23ab49b7495e94e517530bf8a1836d55a5ceb3f6))
- Fix a heartbeat on an unchanged registration re-arming a pull-only message for one extra delivery pass ([f654b1b](https://github.com/DoctorMozg/mozg-ai-relay/commit/f654b1b534c18eb0ccec2cf04f23e1a105ecfd8d))
- Nack a failed `promptAsync` in the OpenCode adapter with the error name only, so error data that echoes the request cannot reach relayd.log ([ea2cd9e](https://github.com/DoctorMozg/mozg-ai-relay/commit/ea2cd9e78f6e455703e2f193d5a058d6ae252bcb))
- Close a `session_shutdown` that lands while the Pi adapter's socket is still opening instead of leaving the socket and presence running, and count the 1 MiB line limit in bytes ([ea2cd9e](https://github.com/DoctorMozg/mozg-ai-relay/commit/ea2cd9e78f6e455703e2f193d5a058d6ae252bcb))
- Show line separators (U+2028, U+2029) and bidi controls in peer text as U+FFFD in `mz-relay held`, `approve`, `deny` and `log`, like other control characters ([f1083de](https://github.com/DoctorMozg/mozg-ai-relay/commit/f1083debfc1a60a5edc95172d964fa5e017228e9))
- Make `mz-relay log --context ""` a usage error (exit 2) instead of a relayd error (exit 1) ([f1083de](https://github.com/DoctorMozg/mozg-ai-relay/commit/f1083debfc1a60a5edc95172d964fa5e017228e9))
- Install `mz-relay install opencode` under `$XDG_CONFIG_HOME/opencode/` when that is set, where OpenCode looks for it ([f1083de](https://github.com/DoctorMozg/mozg-ai-relay/commit/f1083debfc1a60a5edc95172d964fa5e017228e9))

## [0.1.0] - 2026-11-14

### Features

- Add relay core and pull messaging: `relayd` behind an owner-only Unix socket with a SQLite WAL store, the TOML roster, message kinds `request`, `inform`, `reply` and `done`, per-agent routes (`may_send_to`), reply chains with a hop budget, the stdio MCP server with the `send`, `inbox`, `ack` and `peers` tools, and the `version`, `daemon`, `stop`, `roster check`, `status`, `peers`, `held`, `approve` and `deny` commands; corporate to personal messages are held until the user approves them in a terminal ([a7ac272](https://github.com/DoctorMozg/mozg-ai-relay/commit/a7ac2725ec41220ce7c254038ba7a376ef42aec1))
- Add Claude adapter, waiter and gate: delivery to the session's inbox socket confirmed through the transcript, an `asyncRewake` waiter as fallback, and a `PreToolUse` gate for `tools = "read_only"` agents; the plugin ships `.mcp.json`, `hooks/hooks.json` and the `relay_name` option ([e3c3dfe](https://github.com/DoctorMozg/mozg-ai-relay/commit/e3c3dfef8fc354bd06ffdd237a98985500a8aec0))
- Add Pi and OpenCode adapters: a Pi extension and an OpenCode plugin that receive messages on a per-process socket, `mz-relay install pi|opencode` and `mz-relay snippet opencode --name N`; read-only is enforced by a tool allowlist in Pi and the `mz-relay-peer` agent in OpenCode ([9da2479](https://github.com/DoctorMozg/mozg-ai-relay/commit/9da247923884b19b8a64a7b910ac8fd7410f98ab))
- Add Codex adapter: delivery with `codex queue --thread` confirmed through the rollout file, thread lookup by `/rename` name, and `mz-relay snippet codex --name N` ([436d626](https://github.com/DoctorMozg/mozg-ai-relay/commit/436d626e5974c93561890d9770396c0c03eab9c1))
- Add guards, TTL expiry and notices: `turn_cap`, `inbox_cap`, `hop_exceeded` and `context_closed` refusals, `done` closing a context, `mz-relay context extend <ctx> [--by N]`, expiry of undelivered messages after `default_ttl_s`, and notices to the sender about messages that ended undeliverable, expired or denied ([dda5a4a](https://github.com/DoctorMozg/mozg-ai-relay/commit/dda5a4a912d5aca8415d0bb21fa446660e6a7205))
- Add `mz-relay log [--context C] [--limit N]`: recent messages with route, kind, status, reason and preview ([62ce54f](https://github.com/DoctorMozg/mozg-ai-relay/commit/62ce54fc472ac8aa0b6abda8db7d3298ec499412))
- Add `mz-relay doctor`: checks paths, roster, relayd, Claude config dirs, Codex threads and sandbox, harness versions against the tested ones, and the recorded install ([04160a5](https://github.com/DoctorMozg/mozg-ai-relay/commit/04160a5573d182220808e376a9c50e07accd7cd7))
- Add demo `plugins/mz-relay/scripts/demo.py` running an architect, a builder and a reviewer on two Claude accounts and Codex, and `make live-demo` to check it against the real harnesses ([c8ca31a](https://github.com/DoctorMozg/mozg-ai-relay/commit/c8ca31aea4f16bcde7bf3600a0f0f3ab94507f51))
- Add root README with the architecture, per-harness install, roster, guards, read-only table, threat model and the list of untested behaviour ([332aa0b](https://github.com/DoctorMozg/mozg-ai-relay/commit/332aa0befef5901d070a86c64b60468f1ad05f63))
