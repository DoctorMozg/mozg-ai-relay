# Independent Review Panel

Select compatible, authorized Claude Code, Codex and Pi/OpenRouter profiles. Choose a model for each role using the task and the user's suggestions. Preview the combined crew with an exact candidate commit before saving it. Give all selected reviewers the same review brief and pinned source revision.

Use a fresh session and a separate worktree for each reviewer. Restrict Relay messaging so they can report directly to the orchestrator. Keep drafts and finished reports out of shared Board tickets, Notes and other shared inputs until all independent reviews have returned. If a reviewer needs clarification, share the updated brief with all reviewers using the same candidate. If the brief or candidate changes materially, start a fresh review.

Collect the original reports before synthesizing. Verify overlap by examining the cited code and legitimate local test evidence. Keep disagreements, partial reports and failed checks visible. Attribute each finding to its reviewer and actual model. Base conclusions on evidence rather than a vote.

The Pi driver requires a workspace-capable profile. A disposable worktree separates the candidate checkout from the reviewer's local changes. A blind review additionally requires a separately verified input boundary.
