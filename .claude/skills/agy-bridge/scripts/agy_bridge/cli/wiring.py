"""The composition root: bind each port to the adapter that implements it. Only this module names adapters."""
from __future__ import annotations

from ..port import edit_sandbox, launcher, model_runner


def wire() -> None:
    from ..adapters import agy, edit_apply, jobstore, sandbox, shell_sandbox, workspace, worktree
    from ..adapters import edit_sandbox as edit_sandbox_adapter
    from ..adapters import launcher as launcher_adapter
    from ..port import grading_sandbox, job_store, patch_apply
    from ..port import shell_sandbox as shell_sandbox_port
    from ..port import workspace as workspace_port
    from ..port import worktree as worktree_port

    model_runner.bind(agy)
    grading_sandbox.bind(sandbox)
    edit_sandbox.bind(edit_sandbox_adapter)
    job_store.bind(jobstore)
    workspace_port.bind(workspace)
    worktree_port.bind(worktree)
    shell_sandbox_port.bind(shell_sandbox)
    patch_apply.bind(edit_apply)
    launcher.bind(launcher_adapter)
