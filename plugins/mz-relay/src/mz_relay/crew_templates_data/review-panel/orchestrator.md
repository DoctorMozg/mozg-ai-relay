# Independent Review Panel

Select compatible, authorized Claude Code, Codex and Pi/OpenRouter profiles. Choose a model for each role using the task and the user's suggestions. Preview the combined crew with an exact candidate commit before saving it. Give all selected reviewers the same review brief and pinned source revision.

Use a fresh session and a separate worktree for each reviewer. Restrict Relay messaging so they can report directly to the orchestrator. Keep drafts and finished reports out of shared Board tickets, Notes and other shared inputs until all independent reviews have returned. If a reviewer needs clarification, share the updated brief with all reviewers using the same candidate. If the brief or candidate changes materially, start a fresh review.

For a planned Board panel, direct every reviewer to the same candidate and round. Give reviewers who lack Git tools readable access to the pinned source and diff. They submit their individual verdicts on the Board, which publishes all findings when the round closes. Re-dispatch the full panel after a revised candidate.

For a standalone panel, collect the original reports before synthesizing. Verify overlap by examining the cited code and local test evidence. Keep disagreements, partial reports and failed checks visible, and attribute each finding to its reviewer and actual model.

The Pi driver requires a workspace-capable profile. A disposable worktree separates the candidate checkout from the reviewer's local changes. A blind review additionally requires a separately verified input boundary.
