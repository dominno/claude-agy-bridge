# R5 owner allow list in implement-apply

Base: `4c751e8`; worktree/branch: `agy-bridge-r5-apply-path`.

The apply adapter scanned Git postimages with `stage._check_text`, losing the
owner authorization already used by staging and implementation workspace scans.
It now passes the job's source repository (from the apply intent binding) through
patch review to `stage.check_owner_text`. No port changes are required.

Authorization uses the existing exact repository, path, rule and matched-byte
SHA-256 keys. The shared helper reloads the owner list at apply time, so neither
a new match nor changed match bytes inherit authorization from an old key.
The scan runs before saving the apply intent or publishing source files, including
when reconstructing an interrupted apply.

`test_owner_r5_stage_implement_apply` runs CLI dry-run staging, foreground
implementation with an executable fake agent, then hash-confirmed CLI apply on
an owner-listed `src/action-journal.test.ts` fixture. It covers:

- An unchanged listed match in an edited file: apply succeeds.
- A changed match with only the original key remaining: apply refuses.
- An additional match with only the original key remaining: apply refuses.
- Revoked owner authorization: apply refuses.

Negative candidates are authorized during implementation, then their keys are
removed before apply to exercise the apply scan independently. Each refusal
checks that the source is unchanged and no apply intent was written. Existing
coverage also refuses unlisted input at staging before starting an agent.

Validation:

```text
python -m pytest -q tests/test_r5_allow.py tests/test_implement_lifecycle.py tests/test_implement_workspace.py tests/test_jobstore.py
155 passed, 1 skipped, 14 warnings in 42.31s
```

`git diff --check` passes. The warnings report expected owner-authorized matches.
An initial run also reported a linked-worktree test failure; that test passed on
its focused rerun and in the final requested run. The full suite and macOS
sandbox tests remain for the lead's host validation as requested.
