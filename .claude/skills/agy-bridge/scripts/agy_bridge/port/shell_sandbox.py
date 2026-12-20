"""Port: the shell-mode sandbox (jobs start --worktree <path> --shell): the wrapped AGY command, its startup
probe, the allowances it runs with, and the proven process tree of a turn (signals go only to that tree).

The adapter is agy_bridge.adapters.shell_sandbox (sandbox-exec on macOS). Errors are the implementation
sandbox's (port.edit_sandbox), so the worker maps them the same way.
"""
from __future__ import annotations

from typing import Protocol

from .binding import Slot


class ShellSandbox(Protocol):
    def shell_allowances(self, toolchain=(), read_only=(), *, profile) -> tuple: ...

    def shell_command(self, argv, *, worktree, git_dirs, profile, toolchain=(), read_only=(), extra_deny=(),
                      marker=None, worktree_exec=False) -> list: ...

    def shell_preflight(self, *, exe, should_cancel=None, deadline=None, **paths) -> str: ...

    def shell_private_paths(self, *, profile) -> tuple: ...

    def track(self): ...

    def reap(self, tracker, wait_s=3.0) -> None: ...

    def detached(self, marker, other, since_us) -> list: ...


use = Slot('shell sandbox')
bind = use.bind
