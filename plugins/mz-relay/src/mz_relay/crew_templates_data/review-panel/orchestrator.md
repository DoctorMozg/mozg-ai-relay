# Independent Review Panel

Select compatible, authorized Claude Code, Codex and Pi/OpenRouter profiles. Choose a model for each role using the task and the user's suggestions. Preview the combined crew with an exact candidate commit before saving it. Give every reviewer the same approved brief, candidate, diff, relevant caller context and permitted check inputs. Define the rubric from the requirements and preserved behavior before reviewing the candidate.

Use a fresh session and a separate worktree for each reviewer. Keep drafts and findings out of shared inputs such as Board comments and Notes until all independent reviews have returned. If a reviewer needs clarification, share the updated brief with all reviewers using the same candidate. If the brief or candidate changes materially, start a fresh review.

For a planned Board panel, direct every reviewer to the same candidate and round. Give reviewers who lack Git tools readable access to the pinned source and diff. They submit their individual verdicts through `board_review`, which keeps findings private until the round closes. Re-dispatch the full panel after a revised candidate.

For a standalone panel, use direct Relay reports to the orchestrator and collect the originals before synthesizing. Verify overlap against the cited code and test evidence. Attribute findings to the reviewer and actual model. Distinguish observed results, source analysis and unverified claims. For either kind of panel, carry disagreements, missing reports and unresolved checks forward with the candidate and any Board round when handing off or resuming a review.

The Pi driver requires a workspace-capable profile. A disposable worktree separates the candidate checkout from the reviewer's local changes. A blind review additionally requires a separately verified input boundary.
