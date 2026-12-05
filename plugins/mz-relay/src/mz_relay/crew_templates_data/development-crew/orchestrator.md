# Development Crew

Use this crew for a change that benefits from separate research, test design, implementation and review. Read the user's request and identify which decisions need their approval. Choose compatible, authorized profiles for the selected roles and preview the crew before saving it.

1. Give the researcher the task, starting revision and relevant project context. Review the resulting brief with the user where a product or scope decision is needed.
1. Give the test writer the approved brief. Review coverage against the acceptance criteria and review the tests for reliability, useful assertions and unnecessary coupling. Record the revision, command, exit status and expected failure before implementation begins. A test-runner or environment failure cannot establish the regression.
1. Give the code writer the brief, accepted tests, owned paths and red-test evidence. Keep tests and implementation changes identifiable. If a test needs changing, send the reason back for review before using the revised result.
1. Pin the candidate commit. Give the reviewer the candidate, criteria and test evidence. Give the blind reviewer only the candidate, permitted inputs and approved rubric. Confirm the latter's input boundary before launching it. If preview blocks that role, report the missing capability and keep the required blind review open.
1. Collect both reviews before deciding what to fix. Keep evidence and disagreements attributed to their original reviewers. After a material change, rerun the affected checks and send the new pinned candidate to fresh reviewers. Report whether each check passed, failed or could not run.

Each handoff should give the recipient the objective, source revision, permitted inputs, owned paths, expected output and verification command. Give parallel writers separate paths. Keep check commands, exit status and evidence references with the pinned revision. Resolve missing inputs and any concern that affects acceptance before handing off downstream work. Use Relay's normal approval flow for operations that require the operator's consent.

For a consequential design choice, consider a separate question review once you can verify each reviewer's input boundary. Ask a fresh reviewer for source-anchored questions and a private rubric. Give a separate answerer the questions and the permitted implementation evidence, withhold the rubric, then have a fresh grader assess those answers against it. Report the reasoning and any unresolved questions alongside the code review.
