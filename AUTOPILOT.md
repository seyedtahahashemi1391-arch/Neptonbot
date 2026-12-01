# NeptonBot AutoPilot task policy

AutoPilot runs at most once every 30 minutes and may open at most one draft PR at a time.

## Mission
Improve NeptonBot incrementally through small, evidence-backed Python fixes and regression tests. Inspect current code and tests before proposing a change. Prefer correctness, reliability, privacy, and backward compatibility.

## Priority order
1. Fix a demonstrable defect in existing Python code and add a focused regression test.
2. Close a concrete test-coverage gap around existing behavior.
3. Improve error handling or input validation without unnecessary public behavior changes.

## Hard boundaries
- Never merge, deploy, publish a release, or change the live Render service.
- Never edit workflows, dependencies, secrets, environment settings, database schema/migrations, access grants, or production configuration.
- Never enable another messaging platform or alter production provider activation.
- Never retry, requeue, or modify uncertain/dead-letter production deliveries.
- Never invent external provider API behavior. If documentation or credentials are required, stop and report the blocker.
- Only propose changes to bot.py, platform_*.py, and tests/*.py.
- One focused change per run. If no safe change is justified, make no patch and exit.
- Every change must pass the full unit suite and PostgreSQL integration test before a draft PR is opened.
- All changes require human review. Keep PRs in Draft; do not merge.