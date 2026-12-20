"""Shell mode: one AGY job with its command tool, working directly in an existing linked git worktree.

`jobs start --worktree <path> --shell -- <task>` validates a clean linked worktree, records its HEAD as the base,
and starts the usual detached worker. AGY runs under the shell Seatbelt policy (adapters/edit_shell_macos.py) with
its working directory in the worktree. The result is the worktree's diff against the base, recorded like a snapshot
patch (patch-<sha256>.diff, `jobs patch`); the files stay in the worktree, and `jobs apply --sha256` only confirms
that the worktree still holds exactly the reviewed diff. The lead commits. The snapshot mode stays the default.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
import time
import uuid

from ..core import config, shell_config
from ..port import edit_sandbox, job_store, model_runner, safety
from ..port import worktree as worktree_port
from . import implement_work
from .implement_work import _Finished, _Run, _finish, _validate_scope

PROMPT = (
    'You are working in a git worktree: the current directory. Implement the task by editing its files. You may run '
    'commands in this worktree, such as tests, builds and linters. Network access is for your model provider only: '
    'do not download, install or fetch anything. Do not run Git commands that change history, the index, branches '
    'or remotes (commit, add, stash, checkout, reset, push); the reviewer commits. Secret files, private keys and '
    'folders outside the worktree are unreadable by design; do not try to work around that. Keep changes within %s. '
    'When you finish, summarize the files you changed and the commands you ran with their results.\n\n')


def _refuse_snapshot_options(args):
    if not (args.worktree and args.shell):
        raise config.UsageError('--worktree and --shell go together: shell mode runs AGY with commands in an '
                                'existing linked worktree (see references/IMPLEMENT.md, "Shell mode")')
    if args.file or args.glob:
        raise config.UsageError('--file and --glob select a snapshot; with --worktree AGY works in the whole worktree')
    if args.check:
        raise config.UsageError('--check is not used with --worktree: AGY runs checks in its shell, and you run the '
                                'checks again on the reviewed diff')
    if args.gemini_api_key:
        raise config.UsageError('--gemini-api-key is refused with --shell (commands would see the key); use a '
                                'signed-in dedicated profile')


def _plan(args):
    _refuse_snapshot_options(args)
    task = ' '.join(args.task).strip()
    if not task:
        raise config.UsageError('give the implementation task after "--"')
    info = worktree_port.use().prepare(os.path.abspath(args.worktree))
    toolchain, read_only = shell_config.for_worktree(info['root'], args.toolchain, args.read_only)
    write_dirs = [value if value == '.' else safety.relative(value.rstrip('/')) for value in args.write_dir] or ['.']
    plan = {'mode': 'worktree', 'repository': info['root'], 'worktree': info['root'],
            'base_commit': info['base_commit'],
            'git_dirs': info['git_dirs'], 'write_dirs': write_dirs, 'toolchain': toolchain, 'read_only': read_only,
            'turn_timeout_s': config.parse_duration(args.turn_timeout),
            'job_timeout_s': config.parse_duration(args.job_timeout, max_seconds=24 * 3600, label='job timeout',
                                                   ascii_lowercase_only=True),
            'check_configured': False}
    return task, info, plan


def submit(args):
    """Create a queued-ready shell-mode job and return its folder; None after a dry run (the plan is printed)."""
    task, info, plan = _plan(args)
    model = config.validate_model(args.model)
    profile = implement_work._profile(args.profile, info['root']) if args.profile else None
    sandbox = edit_sandbox.use()
    tools, reads = sandbox.shell_allowances(plan['toolchain'], plan['read_only'], profile=profile)
    if args.dry_run:
        import json
        print(json.dumps(dict(plan, sandbox_toolchain=tools, sandbox_read_only=reads), ensure_ascii=True, indent=2))
        return None
    if profile is None:
        raise config.UsageError('--profile must name a dedicated home using an absolute path')
    store = job_store.use()
    root = store.store_root(create=True)
    if os.path.commonpath((str(root.resolve()), info['root'])) == info['root']:
        raise config.UsageError('the bridge job store may not be inside the worktree')
    job = root / uuid.uuid4().hex
    state = dict(plan, job_id=job.name, phase='prepared', created_at=time.time(), task=task, manifest=[],
                 extra_deny=list(info['extra_deny']), owner_repository=info['repository'], profile=profile,
                 check=None, model=model, use_api_key=False, conversation_id=None, attempt=0)
    with tempfile.TemporaryDirectory(prefix='.prepare-', dir=root) as temporary:
        store.save(Path(temporary), state)
        with safety.directory(str(root)) as parent:
            try:
                os.stat(job.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                os.rename(Path(temporary).name, job.name, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            else:
                raise config.UsageError('implementation job ID already exists')
    return job


def _paths(state):
    return {'worktree': state['worktree'], 'git_dirs': state['git_dirs'], 'profile': state['profile'],
            'toolchain': state['toolchain'], 'read_only': state['read_only'], 'extra_deny': state['extra_deny']}


def _export(state):
    return worktree_port.use().export(state['worktree'], state['base_commit'], state['extra_deny'],
                                      state['owner_repository'])


def _save(job, state):
    changes = _export(state)
    _validate_scope(state, (path for _, path in changes.paths))
    implement_work._checkpoint(job, state, changes)
    return changes


def _check_head(state):
    if worktree_port.use().head(state['worktree']) != state['base_commit']:
        raise config.UsageError('the worktree HEAD moved away from the job base commit %s; start a new job'
                                % state['base_commit'])


def _turn(run, exe, version):
    state = run.state
    remaining = run.deadline - time.monotonic()
    if remaining <= 0:
        raise _Finished(run.finish('timed_out', config.EXIT_TIMEOUT))
    state.update(phase='running', attempt=1)
    run.save()
    sandbox = edit_sandbox.use()
    paths = _paths(state)
    scopes = 'the whole worktree' if state['write_dirs'] == ['.'] else ', '.join(state['write_dirs'])
    prompt = PROMPT % scopes + state['task']
    return model_runner.use().run_edit_agy(
        exe, state['worktree'], {}, state['model'], min(remaining, state['turn_timeout_s']), state['conversation_id'],
        prompt, on_conversation=run.record_conversation, version=version,
        wrap=lambda argv: sandbox.shell_command(argv, **paths), should_cancel=run.should_cancel,
        on_activity=run.record_activity, deadline=run.deadline,
        private_paths=sandbox.shell_private_paths(profile=state['profile']), command_tool=True)


def work(job):
    """The worker body for a shell-mode job: one AGY turn, then the worktree diff as the reviewable patch."""
    state = job_store.use().load(job)
    run = _Run(job, state, time.monotonic() + state['job_timeout_s'])

    def body():
        if run.should_cancel():
            return _finish(job, state, 'canceled', 130)
        _check_head(state)
        implement_work._profile(state['profile'], state['worktree'])
        agy = model_runner.use()
        exe = agy.find_agy(state['worktree'])
        version = agy.parse_version(edit_sandbox.use().shell_preflight(
            exe=exe, should_cancel=run.should_cancel, deadline=run.deadline, **_paths(state)))
        agy.require_edit_version(version)
        result = _turn(run, exe, version)
        implement_work._after_turn(run, None, result, None, save=lambda: _save(job, state))
        return run.finish('ready', 0)

    return implement_work.guarded(run, body, lambda: _save(job, state))


def confirm(job, state):
    """`jobs apply` for a shell-mode job: the reviewed diff must still be exactly what the worktree holds."""
    _check_head(state)
    changes = _export(state)
    if hashlib.sha256(changes.diff).hexdigest() != state['patch_sha256']:
        raise config.UsageError('the worktree no longer matches the reviewed patch; review it again with '
                                'agy-bridge jobs patch (after a resume) or start a new job')
    return _finish(job, state, 'applied', 0)
