# Run a managed relay team

A managed project keeps a desired team, launches workers through their native harnesses, and tracks the Board and Notes across attempts. The relay operator sets up local authority first. A static orchestrator can then use MCP to manage the projects and profiles it has been granted.

## Set up local authority

Put `managed.toml` beside `roster.toml`, normally in `~/.config/mz-relay` (or `$XDG_CONFIG_HOME/mz-relay`). An absolute `MZ_RELAY_HOME` makes that directory the config directory and places state and sockets under its `state/` and `run/` directories. Set the same relay home for the daemon and the orchestrator's MCP server.

Make `managed.toml` and each capability file regular files owned by your user with mode `0600` or `0400`. Create two distinct random proofs, one per file, with a single whitespace-free value per file. Put only the filenames in TOML. Use `MZ_RELAY_ORCHESTRATOR_AUTH_FILE` to point the static orchestrator's MCP process at the absolute path to its proof. Set `MZ_RELAY_NAME=planner` in the orchestrator's MCP environment and pass the matching `--harness` value to `mz-relay mcp`. The daemon checks that identity as well as the proof, project, repository, profile and action. The local UI uses the separate operator proof through the daemon. Keep both proofs out of worker profiles, archives and Git.

For the sample, add the static orchestrator and enable both required extensions in `roster.toml`. Set `harness` to the orchestrator's actual harness. If you use Claude or Codex for the static planner, also set `claude_config_dir` or `codex_thread`, respectively. Merge these settings into an existing roster without duplicating tables.

```toml
version = 1

[extensions]
enabled = ["board", "notes"]

[agents.planner]
harness = "opencode"
label = "corporate"
zone = "company-a"
role = "planner"
description = "Manages the demo team and hands off Board tickets."
tools = "full"
```

Replace the example paths and model IDs with values for your machine. Each executable must be under an approved executable root. Repository aliases point to local checkouts. The `environment` arrays contain variable **names** for the daemon to pass to the harness.

```toml
operator_capability = "operator.key"
executable_roots = ["/srv/relay/bin"]
guide_roots = ["/srv/relay/guides"]
skill_roots = ["/srv/relay/repo/.agents/skills", "/srv/relay/skills"]

[repositories]
local = "/srv/relay/repo"

[profiles.claude-dev]
harness = "claude"
executable = "/srv/relay/bin/claude"
account = "env"
model = "claude-model-id"
label = "corporate"
zone = "company-a"
environment = ["ANTHROPIC_API_KEY"]
tools = "full"
scope = "workspace"

[profiles.codex-review]
harness = "codex"
executable = "/srv/relay/bin/codex"
account = "/srv/relay/accounts/codex"
model = "codex-model-id"
label = "corporate"
zone = "company-a"
tools = "full"
scope = "read_only"

[profiles.pi-dev]
harness = "pi"
executable = "/srv/relay/bin/pi"
account = "anthropic"
model = "pi-model-id"
label = "corporate"
zone = "company-a"
environment = ["ANTHROPIC_API_KEY"]
tools = "full"
scope = "workspace"

[profiles.opencode-dev]
harness = "opencode"
executable = "/srv/relay/bin/opencode"
account = "env"
model = "anthropic/opencode-model-id"
label = "corporate"
zone = "company-a"
environment = ["ANTHROPIC_API_KEY"]
tools = "full"
scope = "workspace"

[profiles.agy-dev]
harness = "agy"
executable = "/srv/relay/bin/agy"
account = "env"
model = "gemini-4-neon-high"
label = "corporate"
zone = "company-a"
environment = ["GEMINI_API_KEY"]
tools = "full"
scope = "workspace"

[orchestrators.planner]
capability = "planner.key"
projects = ["demo-*"]
profiles = ["claude-dev", "codex-review", "pi-dev", "opencode-dev", "agy-dev"]
repositories = ["local"]
actions = ["create", "team_save", "start", "status", "dispatch", "save", "export"]
```

These profiles illustrate the config format. Check each account, CLI and model on the intended host before relying on it.

Every profile needs a `zone`. Relay applies the roster's directional zone rules to managed workers using their profile's zone, alongside the existing peer grants. Use a separate profile and worker for each employer or tenant. For local inference, two profiles can select the same provider and model and declare `local = true`, with separate zones and native sessions. Keep the default `local = false` for cloud providers, including the Pi profile above. See [Trust zones](../../../README.md#trust-zones).

| Harness         | What the managed driver expects                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Claude Code     | CLI `2.1.332` or `2.1.337` and an exact model ID. Use an absolute signed-in Claude config directory as `account`, or use `account = "env"` with `ANTHROPIC_API_KEY` in the profile's environment allowlist.                                                                                                                                                                                                                                                                                                                     |
| Codex           | An existing absolute account directory, used as `CODEX_HOME`, and an exact model ID. The App Server checks the account, model and workspace sandbox. Native preload depends on the harness catalog for the worker checkout.                                                                                                                                                                                                                                                                                                     |
| Pi              | The provider ID in `account` and the exact model ID in `model`. The managed driver rejects `read_only` for either `tools` or `scope`.                                                                                                                                                                                                                                                                                                                                                                                           |
| OpenCode        | V2 CLI `2.4.2`, `account = "env"`, scoped provider environment and a `provider/model` selector with an optional `#variant`.                                                                                                                                                                                                                                                                                                                                                                                                     |
| Antigravity CLI | CLI `1.5.27` or newer driven over `agy acp`. Use an existing absolute `.gemini` directory for a signed-in account (verified live in `make live-agy`), or `account = "env"` with `GEMINI_API_KEY` (or `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_LOCATION`) for an isolated per-attempt directory (live `account = "env"` runs are UNTESTED). Supports full model slugs and optional `#effort` on `model`; `read_only` profiles enforce a per-attempt fail-closed `PreToolUse` hook (`agy-managed-ro`) plus ACP permission denial. |

For a native Claude login, set `account` to the directory that `claude auth status` reports as `configDirectory`, such as `/srv/relay/accounts/claude/.claude`. Relay checks the login and uses a fresh worker session in its assigned workspace. Keep the home in the same trust zone as the project. Managed Claude has a scoped tool list without shell execution. Choose a shell-capable profile for roles that must run tests or create Git commits.

### Restrict who can send to an agent

In `roster.toml`, add an `[inbound]` table and set `advisor = ["system-designer"]` in it to restrict `advisor` to the registered caller `system-designer`. Use exact roster names or stable managed worker IDs.

An empty list blocks every peer. A recipient with no entry keeps its existing routing rules. The caller still needs its ordinary outbound permission. Replies use the same rules in their own direction, including the inbound list if the reply recipient has one.

- Static callers must send through their registered MCP connection with the matching `[orchestrators.<name>]` capability from `managed.toml`. A caller that needs only messaging can use empty `projects`, `profiles`, `repositories` and `actions` arrays. A static Pi caller using the native send tool cannot prove this capability. Managed callers use their current authenticated worker attempt.
- Managed ticket dispatch requires the caller's existing dispatch grant and also checks the recipient's inbound list before creating the outbox entry and again when draining it.
- To send a message to a restricted recipient or approve a held message for that recipient, sign in to the local web UI or use `mz-relay send --operator NAME 'message'` or `mz-relay approve --operator ID`. Both require a local operator capability configured in `managed.toml`. The UI reads the proof on the server and passes it to the daemon for validation.

The list governs new sends and dispatch retries. Messages already in Relay's queue retain their status. A malformed roster edit leaves the last valid roster active. A local process that claims a static recipient's name can still register an inbox or delivery route for it. Managed recipients authenticate their registration. The policy assumes peer processes cannot read the operator's or another caller's credentials or modify Relay's local data.

## Enroll a static worker for automatic wake

Run enrollment from the operator terminal with the local operator capability.
Choose an existing roster identity and native session from its account and
workspace. The repository alias in `managed.toml` must point to the workspace
in the roster. The profile must match the harness, display label, zone and
`local` setting. For Codex and Claude, use a session UUID and set `account`
to the absolute path of the roster's Codex home or Claude config directory.

Relay checks who owns the session. It rejects ambiguous routes, IDs saved
under another identity (even one that is offline), and identities or sessions
with a persisted Codex cutover. If another online registration could use
the same account and Relay cannot verify its session, disconnect that
registration or establish its native binding before retrying. Resolve a
retained session through the identity that owns it.

Replace the example roster name, repository alias and profile with your own.

```sh
mz-relay wake enroll build-agent --repository main --profile local-codex --session "$session_id"
mz-relay wake stop build-agent
mz-relay wake enable build-agent
```

For Codex 0.173.0 and Claude Code 2.1.332, enrollment checks the executable
version and local sign-in separately. On wake, Relay resumes the enrolled
session UUID and supplies the MCP configuration with the worker's roster name.

OpenCode V2 wake supports 2.4.4. Use an `opencode` profile with `account = "env"`
and the same canonical workspace in the repository alias, roster `cwd`, and
existing session. Relay finds OpenCode data under the operator's default
`~/.local/share`. Configure the provider through the OpenCode account or the
profile environment. For a named planner, add the matching `[planner]` entry
to `roster.toml` and pass the absolute path to its managed capability file.

```sh
mz-relay wake enroll planner --repository main --profile local-opencode \
  --session "$session_id" --orchestrator-auth-file "$planner_proof_path"
```

An ordinary static OpenCode watcher omits `--orchestrator-auth-file`. Relay
verifies the session ID, workspace and profile model, then connects the
workspace's Relay MCP before starting the turn on a private loopback server.
A missing session leaves the Board notices pending. Relay reads the current
enrollment and planner capability before each launch.

Antigravity CLI (`agy`) wake supports `1.5.27`. Use a canonical conversation UUID
present in `<agy_home>/antigravity-cli/conversation_summaries.db` for the roster
workspace, with either `account = "env"` (and `GEMINI_API_KEY` or GCP ADC env vars)
or an absolute `.gemini` account matching `agy_home`. Named planners can pass
`--orchestrator-auth-file`. On wake, Relay resumes the conversation over a private
`agy acp` process with the scoped Relay MCP server, permission policy and
(for `read_only` agents) an isolated per-turn `PreToolUse` hook. Verified live
against a signed-in Antigravity CLI `1.5.27` account in `make live-agy`.

For push delivery to an open OpenCode V2 session, install the adapter as
`index.ts` in a dedicated plugin directory using `mz-relay install opencode --dest`.
Add the directory to `plugins` in the workspace's OpenCode configuration. Set
`MZ_RELAY_NAME`, `MZ_RELAY_OPENCODE_SESSION`, and `MZ_RELAY_OPENCODE_WORKSPACE`
in the process that runs the OpenCode server. The workspace is the canonical
path to that session's directory. Set `MZ_RELAY_ORCHESTRATOR_AUTH_FILE` for a
named planner and configure the matching Relay MCP connection for that workspace.

The stop command pauses future launches and leaves the current process
running. Re-enrollment keeps that pause in place until you enable wake again.

## Create, save and start the team

The sample uses dedicated Git worktrees. Before starting the team, create an owner-only `worktrees/` directory in the Relay state directory, outside the source checkout and Git store. With `MZ_RELAY_HOME` set, this is `$MZ_RELAY_HOME/state/worktrees`. Otherwise it is `${XDG_STATE_HOME:-$HOME/.local/state}/mz-relay/worktrees` for the local OS account. Use mode `0700` for the directory.

Start the daemon from a local operator terminal and keep it open. If a relay daemon is already running for this relay home, stop it with `mz-relay stop` before starting the UI. If the browser fails to open, visit the UI’s loopback address directly. Use `--ui-port PORT` to select a loopback port. The Managed view can create projects, edit teams, start workers and handle recovery and archives.

```bash
mz-relay daemon --ui
```

For automation, call these MCP tools from the authenticated static orchestrator. Use a fresh UUID or ULID for each new `operation_id`. If a call times out, retry with the same ID and arguments to recover its receipt. On a revision conflict, read status and review the current team before submitting a new mutation.

1. Create the project with `project_create`. Pass `slug`, `title`, `repo_alias`, `zone` and `operation_id`. For this config, use a slug such as `demo-team`, the alias `local` and the zone `company-a`. The orchestrator and worker profiles belong to the project zone.
1. Save the desired team with `project_team_save`. Pass `project` (the slug), the full `workers` array, the returned revision as `expected_revision`, and `operation_id`. Keep `slot_key` values stable across saves to preserve worker identities.
1. Queue launches with `project_start`. Pass `project`, the saved `expected_revision`, and `operation_id`. The returned jobs are launch receipts.
1. Poll `project_status` with `project` and follow `next_cursor` as `after` when present. Check job, process, native session and presence state, and wait for `ready` before dispatching.

This is the `workers` array for the sample team. Put the required review skill at `/srv/relay/repo/.agents/skills/review/SKILL.md`. The Codex reviewer uses the existing checkout, and the resolved file must appear as enabled at that exact path in its Codex skill catalog. Relay uses the first matching root. Keep the checkout root first so a shared copy cannot shadow it. For a run without preload, omit the reviewer's skill list.

```json
[
  {
    "slot_key": "builder",
    "harness": "claude",
    "profile_id": "claude-dev",
    "role": "implementer",
    "workspace": {"mode": "worktree", "base_ref": "HEAD"},
    "grants": {"actions": ["claim", "update", "note"]}
  },
  {
    "slot_key": "reviewer",
    "harness": "codex",
    "profile_id": "codex-review",
    "role": "reviewer",
    "grants": {"actions": ["review", "note"]},
    "skills": [{"skill_id": "review", "mode": "preload", "required": true}]
  },
  {
    "slot_key": "queue-worker",
    "harness": "pi",
    "profile_id": "pi-dev",
    "role": "implementer",
    "workspace": {"mode": "worktree"},
    "grants": {"actions": ["claim", "update"]}
  },
  {
    "slot_key": "researcher",
    "harness": "opencode",
    "profile_id": "opencode-dev",
    "role": "researcher",
    "workspace": {"mode": "worktree"},
    "grants": {"actions": ["update", "claim", "note"]},
    "skills": [{"skill_id": "research", "mode": "request", "required": false}]
  },
  {
    "slot_key": "analyst",
    "harness": "agy",
    "profile_id": "agy-dev",
    "role": "analyst",
    "workspace": {"mode": "worktree"},
    "grants": {"actions": ["claim", "update", "note"]}
  }
]
```

The project's zone determines Board and Notes access. Additional grants control worker actions (`claim`, `update`, `review`, `note`) and allowed peer recipients (`send_peers`). Workspace rules come from the selected profile and its harness. The reviewer above has a read-only workspace and can still submit Board reviews and Notes. With `workspace.mode = "current"`, the worker uses the existing checkout, including local changes. With `"worktree"`, it uses an attempt-specific Git worktree outside the checkout under the relay state directory. Set `base_ref` only for a worktree. If omitted, the worktree starts from `HEAD`.

Resolve `guides` relative to the configured guide roots and use skill IDs such as `review` for `review/SKILL.md` under a skill root. `preload` asks the harness to admit the skill natively. `request` adds a request to the initial prompt. A missing required skill or unavailable required preload fails the launch. An unavailable optional skill produces a warning and the launch can continue.

## Compose a crew from templates

Relay ships three crew templates. **Development crew** splits research, test writing, implementation, review and blind review. **Independent review panel** gives Claude Code, Codex and Pi with OpenRouter the same review brief and pinned revision. Reviewers work separately and report to the orchestrator, who compares their findings after all reviews are in. **Task crew** provides repeatable analyst, producer and reviewer slots, plus an advisor and a web researcher for shared help.

The template MCP tools are available to managed orchestrators with existing `team_save` authority. Use `crew_template_list` to discover templates and `crew_template_get` to read the guides, source slots and content digest. Call `crew_template_profiles` with the project, template and slot to see compatible profiles within your scope. Pick the profile and model for each worker based on the task and the operator's preferences. For a Pi slot constrained to OpenRouter, choose a matching local Pi profile with the requested model.

Call `crew_template_preview` with the project, current `expected_revision`, `template_digests` keyed by template ID, and the selected `slots`. Each slot names its `template_id`, `source_slot`, a unique crew `slot_key`, and the selected `profile_id`. You can reuse a source slot with a different crew key or combine slots from different templates. Add an optional slot `rationale` to explain a model choice in the preview.

For example, give the development code writer the crew key `dev-code`, then add `after: ["dev-code"]` to a reviewer selected from the independent panel. Use `dependency_bindings` to map an existing source prerequisite to another selected slot or to declare a completed handoff with an `evidence` reference. The orchestrator uses the preview order to send each worker a direct Relay assignment when its inputs are ready. For independent code review, wait for the candidate commit and set the review crew's `base_ref` to that commit so each reviewer starts from identical code in a separate worktree.

Review the proposed workers, models, handoffs, grants, and changes to the existing team. Use the `existing_slots` map to mark matching slots `keep` or explicitly `replace` a conflicting definition. Resolve any blockers and preview again. Blind review requires a separately verified context boundary. A fresh session or worktree alone does not establish that boundary. Preview does not save workers or start attempts. After reviewing the preview, pass its `workers` list to `project_team_save`, with the preview's `revision` as `expected_revision` and a new `operation_id`. Start the saved team separately with `project_start`. Preview again if a selected profile changes before saving or launching.

### Plan a task on the Board

Use `relay-plan` from a static orchestrator with `team_save`, `start`, and `dispatch` authority over an existing managed project. Enable `human_decisions` for that orchestrator. The workflow proposes a crew from authorized profiles, resolves the user's questions, and previews the pinned revision, roles, grants and ticket prerequisites. Approve the exact preview in **Held for you**. Relay saves the team, creates the graph and queues worker launches together. Use the normal Board dispatch flow for each ready handoff.

For non-code work, research the task first and select the lenses and verification criteria that fit it. Give repeated roles distinct slot keys and describe their outputs in their tickets. Use `reviewer_slot` to grant the selected reviewer project-level Board review access, then verify their verdict on the agreed deliverable. A shared advisor or web researcher can launch without a ticket. The preview lists each member's routes to those helpers and each helper's routes back to the crew. Relay installs the routes and enables native Claude web tools for the approved web researcher when the plan is applied. Confirm the selected account can use those tools before dispatching web research.

For development-crew implementation, the selected test writer claims the RED prerequisite and reports the test commit, command, and observed result. The coder works within its approved paths and requests a linked test ticket through Relay for changes to accepted tests or new tests. The test writer claims that ticket and supplies evidence. The coder submits the pinned candidate and GREEN result, and the independent reviewer approves that exact commit. Relay checks the pinned diff and recorded evidence before moving the implementation ticket to Done. When a meaningful RED result is unavailable, an operator can record a reason using **Record RED exception** in the test ticket’s **Status** panel.

For selected implementation tickets, use `reviewer_slots` to require a unanimous panel. Choose separate authorized model vendors and ensure each worker has access to the same pinned candidate, baseline diff and acceptance evidence. For example, use a Claude reviewer, a Codex reviewer and a Pi/OpenRouter reviewer with a model from a third vendor. The plan preview shows each selected model and vendor. Each reviewer submits one `board_review` with the current `review_round`, `candidate_commit`, decision and notes. While a round is open the ticket lists pending reviewers. Once all reviews arrive, the Board shows every verdict and note together. A rejection returns the ticket for fixes. A revised submission requires fresh reviews from the entire panel.

Downstream RED work uses the accepted predecessor commit returned by `board_claim`. Divergent accepted code prerequisites block the next protected claim until there is a shared accepted baseline. Projects containing plan tickets require an archive format that preserves the approvals and evidence. The current save and export commands refuse those projects.

### Install a local template

Add an absolute folder to the optional top-level `template_roots` array in `managed.toml`. Put a line such as `template_roots = ["/srv/relay/crew-templates"]` before the TOML tables.

Under that root, create one directory per template. Start from the bundled manifest and keep `schema_version = 1`. For a template with ID `docs-review`, use `docs-review/template.toml`, give the template a title and description, and set `guide` to the relative path of the orchestrator's Markdown file. Each `[[slots]]` entry gives the slot a `slot_key`, a `role`, and a relative Markdown path in `brief`. [Example manifest](../src/mz_relay/crew_templates_data/review-panel/template.toml)

Keep all Markdown files inside the package. Give the orchestrator an order of work and acceptance checks, and give each slot a focused assignment. Slots can specify `harness`, `provider`, an `after` array of other source slot keys, and `workspace_write = true` for roles that edit files. Use distinct IDs for local templates so catalog entries remain unambiguous. Install templates from authors you trust because their briefs become instructions for workers. Profile selection and authority come from the relay host and the orchestrator's current scope.

## Hand off, claim and review work

The static orchestrator can call `board_post` with `project`, `title`, `body` and `acceptance` when its roster zone matches the project. Managed project commands also require their existing orchestrator capability. Keep dependencies clear or already satisfied for a ticket you want workers to claim now.

To require operator approval for an orchestrator's dispatches, set `human_decisions = true` and `dispatch_approval = true` in that orchestrator's `managed.toml` entry. Before dispatching, call `decision_request` with `kind = "approval"`, the Board `ticket`, the same `operation_id` you will use for dispatch, and a `dispatch` object containing `worker_id`. Include `attempt_id` in that object to bind approval to one attempt. The signed-in operator sees the proposed action and inputs in **Held for you**.

A zone rule of `hold` also requires this approval. Enable `human_decisions` for orchestrators that need to request it. A rule of `deny` refuses the dispatch, including requests that would start an idle worker.

After approval, call `project_dispatch` with the matching project, ticket, worker and operation ID. You can also pass the decision's `id` as `decision_id`. An exact retry returns the existing dispatch while it is still authorized. Relay checks current dispatch authority again before delivery.

- For a designated handoff, call `project_dispatch` with `project`, `ticket_id`, the ready worker's relay `worker_id` from status, and `operation_id`. The receipt returns the designated worker, attempt and handoff message ID. The target claims that exact ticket with `board_claim` and `id`. Other workers cannot claim the reservation. Inspect delivery and recipient ACK separately from the ticket state.
- For queue work, post a separate unreserved ticket and wait for the Pi `queue-worker` to be ready. Set `queue_worker_id` to its relay worker ID from status, then send an operator request such as `mz-relay send "$queue_worker_id" 'Claim one ticket from demo-team using mcp__relay__board_claim with only the project argument.'` Confirm `mcp__relay__board_claim` appears in the managed Pi worker's direct MCP catalog. With no ticket ID, the Board selects the highest-priority eligible ready ticket. Call the read-only `board_get` tool with the independent ticket's `id`. Check for `in_progress` and `held by` the Pi worker, with no `designated for` line. Call `board_get` on the other ticket to confirm it still names the designated worker.
- The assignee uses `board_update` (`mcp__relay__board_update` for the managed Pi worker) with the ticket `id`, a `note` recording the result and evidence, and `state = "review"`. A different worker with the review grant calls `board_review` with `id` and `decision = "approve"` or `"reject"`. Rejection requires a `note` explaining what needs work.
- Use `notes_search` with `project` and an optional `query` to recover prior decisions. Use `notes_add` with `project`, `title` and `body` to leave a durable decision for later attempts.

To clear finished work from the Board, open a Done or Cancelled ticket and choose **Archive task**. Use **Archived** to browse the selected project's archived tasks and **Restore task** to return one to its original state on the Board. Archiving preserves the ticket ID, history and dependencies. Agents can read an archived ticket by ID with `board_get`.

### Watch a Board ticket

As an operator, open the ticket and select **Add watcher** under **Watchers**. Choose an agent that can read the ticket. Use **Remove** next to a watcher to end its subscription. An agent with ticket write access can call `board_watch` with the ticket `id`, the agent's exact Relay name as `watcher`, and `watching = true` or `false`.

Each committed ticket update, including a comment, creates a notice for each watcher. Relay uses the watcher's current delivery and wake configuration. The notice carries a ticket reference. Call `board_watcher_notices` for pending updates, `board_get` for ticket content, and `board_watcher_ack` with the handled `notice_id`.

### Route a static Board ticket with planner authority

In the signed-in Board view, choose **New project…** and enter `planner-board` as the project name. Set **Trust zone** to the zone shared by the planner and the static worker. Choose **Create**, then post the ticket in `planner-board`.

In `roster.toml`, add `[planner]` with `principal = "planner"` and `project = "planner-board"` to give the sample planner tools for that Board project.

On the planner's host, start its named MCP process with the existing `[orchestrators.planner]` capability and the private proof file described above. Start the proof-scoped static planner yourself. If the planner only uses the Board, you can leave `profiles`, `repositories` and `actions` empty. To require approval, include `"planner-board"` in `projects` and set `human_decisions = true` and `dispatch_approval = true` in the planner's `managed.toml` entry before the first handoff.

1. Read `board_planner_notices` for the ticket version and `ready_generation`, then read the ticket with `board_get`. Once you've handled the notice, acknowledge it with `board_planner_ack`, passing the notice `id` and `ticket_id`. To edit the ticket, pass its `id`, `expected_version`, a `reason` and the changed fields to `board_planner_edit`. Use the current version and generation for the handoff.
1. Choose a worker with Board claim access. The planner's outbound rules and the worker's inbound rules must allow the route. Call `board_planner_handoff` with the ticket `id`, `expected_version`, `ready_generation` and the exact static roster name as `worker`.
1. When approval is required and the handoff lacks matching approval, Relay rejects it and includes the operation ID in the error. Call `decision_request` with `kind = "approval"`, a `question`, a short `context` explaining the handoff, the `ticket`, that `operation_id`, and `dispatch` containing `worker_id`, `ticket_version` and `ready_generation`. The operator sees the request in **Held for you**. Check the outcome with `decision_result` using `project = "planner-board"` and the operation ID. Once approved, repeat the handoff with the same inputs and pass the decision ID as `decision_id`. A change to the ticket version, generation or worker requires fresh approval.
1. The worker reads its reservation with `board_reservation` and passes the ticket's `id` to `board_claim`. Repeat the exact handoff to recover its reservation receipt.

When a notice names a ticket in `review`, choose an independent agent with the Board review grant or a static agent with the `reviewer` role. Call `board_planner_review` with the ticket `id`, `expected_version` from the notice and the exact reviewer ID as `worker`. Relay queues one request for the submission under the planner's usual peer routing policy. A repeat with the same reviewer returns the original receipt. The reviewer reads the ticket and records the verdict with `board_review`. Acknowledge the planner notice once the request is queued. Routes that require approval need operator handling.

## Schedule recurring Board work

Run the schedule commands from a local operator terminal while the daemon is running with its operator capability configured. Choose a managed worker in the project with Board claim and update grants. Copy its exact ID from project status into `worker_id`. This example uses a one-hour interval.

```sh
mz-relay schedule create hourly-check demo-team "$worker_id" 3600 'Check the build and report regressions on the Board.'
mz-relay schedule runs hourly-check
mz-relay schedule pause hourly-check
mz-relay schedule resume hourly-check
```

The `runs` output shows the Board ticket ID once a ticket is assigned. Retry a failed run only while the schedule is enabled and after any active run has finished. Copy the failed run's ID and current generation into `run_id` and `generation`.

```sh
mz-relay schedule retry "$run_id" "$generation"
```

## Set up a worker pool

Sign in to the Dashboard, select the managed project and open **Worker pools**. Choose **New pool**, enter a name such as `build-pool`, and select an existing team slot as the template. Set **Minimum** to `1` and **Maximum** to `4`. Check **Enabled**, then choose **Save pool**.

With these settings, Relay works toward one ready worker and can use up to four slots. Check the ready, starting and occupied counts before adding capacity with **Additional workers** and **Scale up**. Each slot keeps its own worker ID, distinct from the template's ID and the other pool IDs. For dispatch, copy the ID of the ready worker you want. When you lower the cap or disable the pool, workers that enter draining can finish work Relay has already admitted. Relay blocks new work for those workers.

An orchestrator can call `project_pool_scale` if the operator explicitly grants `pool_scale` in `managed.toml` and scopes the grant to the pool's project, repository and profile.

## Wake managed workers for inbox messages

Configure the local operator capability and add a top-level `inbox_wake_workers` array to the private `managed.toml`. Use the exact managed `worker_id` values from project status. To prevent a pending inbox wake from launching a worker, remove its ID from the array.

A deliverable message can start a worker that has never run or was cleanly released. Warm workers keep their session. The message stays in the inbox for normal authenticated delivery or pickup. Run `mz-relay status` to see the worker's wake status when one is available. Relay allows up to three wake attempts per pending batch, including setup failures. It retries only when it can prove the failure happened before spawn. Uncertain, stopped or lost attempts still need explicit restart approval.

## Restart or restore

The Keeper starts the 300-second idle timer for managed Codex, Claude, Pi and OpenCode sessions once it can verify that the native session is idle and its work has drained. New work resets the timer, and live ticket claims defer release. Set a positive `keep_alive_s` in the worker's managed profile to change the interval. After the Keeper confirms release, status shows `released`. An authorized `project_start` can then start a fresh attempt. Static sessions, including workers enrolled for automatic wake, keep their own lifecycle.

The managed operator API supports `stop` with `project`, `expected_revision`, `worker_id` and `attempt_id`. It closes work admission for that attempt immediately. After the keeper verifies the stop, status shows `stopped` and a replacement needs explicit restart approval.

When an attempt fails, is lost or is explicitly stopped, inspect its status and any retained work before using **Restart** in the Managed view. **Confirm restart** approves one replacement attempt for the selected worker, current attempt and project revision. A stale or already used approval fails. If the view has changed, refresh it and check the new attempt before confirming.

`project_save` takes `project` and `operation_id` and returns a local `checkpoint_id`. `project_export` takes the same fields and returns an `export_id` for a portable archive. The operator can save a checkpoint, download an export, or select **Restore archive** from the Managed view.

The version 2 archive carries the project zone, desired team, Board, Notes, and Git HEAD and local branch/tag pointers. Git objects, staged or unstaged changes, untracked files, local authority files, provider account files and live sessions stay out of the archive. Keep secrets out of prompts, tickets and notes, which travel with the archive. Keep needed Git commits available separately. Restore can recreate pointers only to commits already in the destination's Git store, under a restore namespace. It leaves the checkout and existing refs alone. Before restoring, configure the destination's roster, repository alias and profiles in the archived zone. Supply the referenced guides and required skills. Register each static agent named by an archived peer grant in the destination roster. Restore refuses older archive versions, an existing project, local Notes for the same slug, or a worker, ticket, attempt or note ID that is already in use. Use a separate Relay home for a restore rehearsal. After restore, check for missing or conflicting refs and reconcile the dormant worker records before approving a restart.

## Read Dashboard statistics

The Dashboard opens on all projects for the last seven days. Choose a project or a 24-hour or 30-day range to narrow the charts. Use linked rows to open a related ticket, message or agent. Ticket stages show the current Board, including a separate archived count. Timing summaries use records with both timestamps available. Relay traffic and static agent activity without a project association appear in **All projects**.

Relay keeps up to 30 days of new statistics history in its local databases. Uptime measures agent presence during observed time. Gaps in collection stay outside that calculation. Token usage is estimated from counter changes between samples grouped by the reported model, with ambiguous changes grouped as **Unattributed model**. The first sample and samples after a gap of more than five minutes establish a new baseline. Existing Board records and retained delivery events can show activity from before collection began.

**Lifetime tokens by agent** shows recorded session totals for the selected project. The time range applies to usage by model and other historical charts. A context observation can appear before Relay records a token increase.

## Verify release artifacts

### Offline package smoke

Use an x86-64 GNU/Linux build host with Python 3.12 or later, uv, Bash, curl and GNU coreutils. Install the Rust 1.97.1 x86-64 GNU toolchain with rustup under `$HOME/.rustup`. Install GCC, the host C development files and GNU binutils. The script uses `gcc`, `ld.bfd` and `ar` under `/usr/bin` and requires `/usr/bin/cc` to resolve to GCC. The default build needs HTTPS access to the pinned release downloads and locked Cargo dependencies.

From the repository root, build the actual wheel, then build the native PyApp from that wheel. The PyApp builder pins Rust and records provenance in `mz-relay.json` beside the binary. It can fetch pinned release inputs and Cargo dependencies during the build. To supply the release archives locally, pass `--source-archive` with `--source-sha256`, and `--distribution-archive` with `--distribution-sha256`.

```bash
release_dir=$(mktemp -d /tmp/mzr.XXXXXX)
uv build --wheel --out-dir "$release_dir" plugins/mz-relay
wheel=$(find "$release_dir" -maxdepth 1 -name 'mz_relay-*.whl')
wheel_sha=$(sha256sum "$wheel" | cut -d ' ' -f 1)
bash plugins/mz-relay/scripts/build_pyapp.sh \
  --wheel "$wheel" --wheel-sha256 "$wheel_sha" --output "$release_dir/mz-relay"
```

Run smoke against each artifact on a fresh, short work path outside the checkout. The commands below work from the repository root. For release evidence, copy the runner and artifacts into a cold namespace with loopback available, external networking disabled and the source checkout inaccessible. There, invoke the copied runner with Python 3.12 or newer and keep Git and, for the wheel, uv on PATH. The runner's `--offline` flag disables Python installer network use. Each report records the artifact hash and check results.

```bash
uv run python plugins/mz-relay/scripts/smoke_package.py wheel "$wheel" \
  --work-dir "$release_dir/wheel-cold" --report "$release_dir/wheel-smoke.json" --offline
uv run python plugins/mz-relay/scripts/smoke_package.py pyapp "$release_dir/mz-relay" \
  --work-dir "$release_dir/pyapp-cold" --report "$release_dir/pyapp-smoke.json" --offline
```

The smoke exercises the installed CLI, daemon and UI, bundled adapters, and archive round trip with local fixtures. The reviewed wheel and PyApp each passed nine checks in a cold, loopback-only namespace on Linux x86-64 GNU with glibc 2.39. Use glibc 2.39 as the verified deployment baseline for that build. Other environments remain unverified. Keep `wheel-smoke.json` and `pyapp-smoke.json` with the cold-environment record. Match each report's `artifact_sha256` to the corresponding `wheel_sha256` or `binary_sha256` in `mz-relay.json`. Run `readelf --version-info` on the matching binary to check its glibc symbol requirements.

### Four-provider release gate

Run this opt-in check with a dedicated `managed.toml` containing one authorized profile for each harness. Relay selects profiles by their `harness` field. The test uses the executable, account, model, scoped environment names and `local` setting from each profile. It configures a temporary daemon and repository with its own permissions and a single zone for the synthetic mixed-team scenario. Keep credentials in the designated account or environment.

Pass the expected Codex provider separately because its profile names the account directory and model. The check expects Anthropic for Claude Code, the configured account for Pi, and the provider prefix in the OpenCode model ID.

```bash
uv run make live-managed MANAGED_CONFIG=/absolute/path/to/managed.toml EXPECTED_CODEX_PROVIDER=openai
```

The gate requires the canonical mixed-team scenario and live evidence from Claude Code, Codex, Pi and OpenCode. It checks native skill availability and admission, real model turns, and the managed team workflow. A missing profile, skipped scenario or missing evidence blocks release acceptance. Offline tests and package smoke cover local behavior. The offline Codex catalog fixture check only established skill discovery under Codex CLI `0.172.0`. Native admission and live acceptance for the four providers remain unverified.
