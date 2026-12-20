"""Port: an existing linked git worktree as the workspace of a shell-mode job (validation, HEAD and the diff).

The adapter is agy_bridge.adapters.worktree.
"""
from __future__ import annotations

from typing import Protocol

from .binding import Slot


class Worktree(Protocol):
    def prepare(self, path) -> dict: ...

    def check_config(self, root) -> None: ...

    def head(self, root): ...

    def export(self, root, base_commit, extra_deny=(), owner_repo=None): ...

    def snapshot(self, root) -> dict: ...

    def prescan(self, root, before) -> list: ...

    def nested_repositories(self, snapshot) -> list: ...

    def scan(self, root, base_commit, before, exported, extra_deny=()) -> dict: ...


use = Slot('worktree')
bind = use.bind
