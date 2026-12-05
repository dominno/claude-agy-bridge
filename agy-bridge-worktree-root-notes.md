# agy-bridge linked worktree delivery

Base: `77f996d` (also local main and origin/main); no sync or merge attempted. Searched branches and tracked source: fix absent. This generic bridge checkout has no AGENTS.md, CLAUDE.md, course wiki or delegation ledger; supplied standing context was followed. No main checkout was opened.

## Changes

External gitdir markers now require a real, non-symlinked `worktrees/<name>` metadata directory, bounded regular commondir/gitdir files, a matching common Git directory (HEAD and objects), and an exact back-link to this checkout's .git. Internal markers retain their previous behavior. Existing root restrictions are unchanged.

Added real-worktree jobs/delegate tests, forged-pointer and symlink negatives, and a fake-AGY implement → implement-patch → implement-apply test. That lifecycle uses a distinct worktree HEAD and dirty input, verifies the base commit and patch baseline, then asserts only the worktree changes. Existing staging/apply code needed no changes. Sandbox launch is stubbed for this lifecycle; it does not prove a live AGY sandbox invocation.

Updated SKILL.md, threat model and CHANGELOG.

## Checks

- Before implementation: new stage regression: 1 failed (genuine worktree refused), 7 passed.
- `.venv/bin/python -m pytest -q tests/test_cli_refusals.py tests/test_stage.py tests/test_implement_workspace.py`: 239 passed, 3 skipped, 1 failed. Failure is existing `test_r6_scratch_places_inside_system_trees_still_work`: sandbox denies mkdir under /var/tmp.
- `.venv/bin/python -m pytest -q`: 1710 passed, 52 skipped, 3 failed in 340.08s. All failures are existing environment-dependent tests: `test_darwin_agent_sandbox_blocks_host_reads_writes_and_exec` (sandbox-exec sandbox_apply: Operation not permitted), `test_darwin_offline_check_runs_without_network_or_host_files` (nested sandbox cannot launch), and `test_r6_scratch_places_inside_system_trees_still_work` (/var/tmp mkdir denied). All new regression tests pass.
- `git diff --check`: passed.

The local .venv was absent. Created it with python3 -m venv and copied pytest and dependencies from the existing local uv cache; no network or external writes. uv itself could not access its cache lock area in this sandbox.

## Lead runs

Run outside this sandbox to verify the /var/tmp case and any other sandbox-dependent tests:

```sh
.venv/bin/python -m pytest -q tests/test_cli_refusals.py tests/test_stage.py tests/test_implement_workspace.py
.venv/bin/python -m pytest -q
```

## Acceptance

- Done: genuine linked worktree accepted for jobs/delegate and implement.
- Done: arbitrary targets, incorrect back-links, symlinked target/parent and metadata, and incorrect common directory refused; existing normal/internal-marker tests retained.
- Done: fake-AGY lifecycle exports a patch and applies only to the selected worktree, preserving main checkout.
- Done: implementation and documentation updates.
- Not done: completely green requested checks outside sandbox; lead commands above.
- Done: delivery notes under courses/phase4/briefs as required by standing preamble (overrides brief's repo-root notes location).

No commit, push, paid call, queue operation or independent verification performed.
