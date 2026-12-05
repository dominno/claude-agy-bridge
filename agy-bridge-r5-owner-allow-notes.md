# R5 owner allow delivery

Base: `8153630` (linked-worktree-root merge). `git log --oneline -5`, branch inventory and repository search found no prior R5 owner-list implementation. No sync, merge, commit, main-checkout source reads, secrets or network operations performed. This generic bridge tree has no AGENTS.md, CLAUDE.md or course memory page; the supplied project instructions were used. Notes are here rather than at repo root per the standing preamble.

## Implementation

`core/r5_allow.py` loads and maintains the external list; production resolves the OS account home (ignores caller-controlled HOME). Test overrides require the established package marker plus test-mode environment flag. Unsafe ownership, permissions, symlinks, repository ancestors, nonregular files, oversized files and malformed schema fail closed. Writes use owner-only exclusive temporary files and replacement. Invalid existing lists are not overwritten.

`scan.exact_matches` exposes the same scanner matches without changing ordinary scanning. Shared staging filters only authorized exact matches, preserving binary/path/task/filename restrictions and refusing remaining matches. Diagnostics identify owner-authorized matches without values. Delegate and implement both call this staging path; queued execution and dry runs use those same preparation paths.

`r5-allow add -C REPO --file PATH --reason TEXT [--yes]`, `list`, and `remove INDEX` maintain entries. Add previews first/last three bytes with terminal escaping and confirms unless --yes. List displays metadata and hashes, not matched bytes. Removal uses one-based indices. Validated worktrees map to their main checkout.

Documentation: SKILL.md, THREAT_MODEL.md, CHANGELOG.md updated as explicitly requested by the brief; no standing-order changes.

## Checks

- Tests written first; initial collection failed because r5_allow did not exist.
- `python3 -m pytest ...`: system python3 has no pytest. Used `python` from the brief's authorized existing environment.
- `python -m pytest -q tests/test_r5_allow.py`: **7 passed** (exact match, additional match, changed match, wrong repo/path/rule, unsafe mode/symlink/repository list, add/list/remove and confirmation, real linked worktree with main-entry staging).
- `python -m pytest -q tests/test_scan.py tests/test_stage.py tests/test_cli_refusals.py`: **367 passed, 2 skipped, 1 failed**. Existing `test_r6_scratch_places_inside_system_trees_still_work` cannot create `/var/tmp/...` in this sandbox (EPERM).
- Initial full-suite attempt interrupted after discovering the hygiene ban on dynamic imports (fixed with normal imports), and accidental concurrent focused runs sharing the test marker. Superseded by a sequential full run below.
- `git diff --check`: passed.

## Lead runs

Outside the restricted executor sandbox, from this worktree:

```sh
python -m pytest -q tests/test_scan.py tests/test_stage.py tests/test_cli_refusals.py
python -m pytest -q
```

The lead independently reviews this delivery and commits/merges it; this executor does not self-verify in the ledger. Real owner-list maintenance is not performed by this delivery.

## Acceptance

- Done: exact repository/path/rule/matched-byte authorization; changed and extra matches refuse.
- Done: secure external owner list with fail-closed warnings, test-only override and main-checkout identity.
- Done: add/list/remove commands, confirmation and redacted match previews.
- Done: shared staging integration covering delegate/implement/queue/dry-run preparation.
- Done: requested documentation and tests-first implementation.
- Not done: unrestricted full-suite green result and independent lead verification (sandbox-dependent checks need the lead).

## Final sequential full suite

`python -m pytest -q`: **1721 passed, 52 skipped, 3 failed**, 383.57 seconds. Captured local output: `/private/tmp/agy-r5-full-suite.log`.

Failures:

- `tests/test_implement_macos.py::test_darwin_agent_sandbox_blocks_host_reads_writes_and_exec`: `sandbox-exec: sandbox_apply: Operation not permitted`.
- `tests/test_implement_macos.py::test_darwin_offline_check_runs_without_network_or_host_files`: offline sandbox cannot confirm executable startup under this sandbox.
- `tests/test_stage.py::test_r6_scratch_places_inside_system_trees_still_work`: mkdir under `/var/tmp` is forbidden (EPERM).

The dynamic-import hygiene issue in the interrupted first attempt is fixed. Permission acceptance was additionally tightened to reject special bits as well as all group/other access and owner execute. The only remaining suite failures require unrestricted host execution; no suite pass is claimed.

Final focused check after permission tightening: `python -m pytest -q tests/test_r5_allow.py tests/test_hygiene.py`: **72 passed**. Final `git diff --check`: passed.
