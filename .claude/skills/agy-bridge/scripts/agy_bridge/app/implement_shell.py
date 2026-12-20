"""Shell mode: one AGY job with its command tool, working directly in an existing linked git worktree.

`jobs start --worktree <path> --shell -- <task>` validates a clean linked worktree, records its HEAD as the base,
and starts the usual detached worker. AGY runs under the shell Seatbelt policy (adapters/edit_shell_macos.py) with
its working directory in the worktree. The result is the worktree's diff against the base, recorded like a snapshot
patch (patch-<sha256>.diff, `jobs patch`); the files stay in the worktree, and `jobs apply --sha256` only confirms
that the worktree still holds exactly the reviewed diff. The lead verifies and commits the reviewed diff on a fresh
checkout, never in the agent's worktree. The snapshot mode stays the default.

During the turn the worker records its own process tree (children of the worker and their children, by parent
PID, user and start time). After the turn it stops only recorded processes, and fails the job when one stays.
A process that left the tree before it was recorded (fork, setsid, fork) is never signalled: the turn's policy
lets its processes stat one marker file, and a running process under that policy after the turn fails the job
closed (worktree_untrusted: discard the worktree). All of this happens before anything is exported. The whole worktree, ignored paths included, is inventoried before
the turn and compared after it: Git metadata, denied customization names, links and executables left outside the
reviewed diff refuse the job; other ignored-path changes are reported in the job status.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import uuid
import zlib

from ..core import config, shell_config, stage
from ..port import edit_sandbox, job_store, model_runner, safety, shell_sandbox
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
            'check_configured': False, 'worktree_exec': shell_config.worktree_exec(info['root'])}
    return task, info, plan


def submit(args):
    """Create a queued-ready shell-mode job and return its folder; None after a dry run (the plan is printed)."""
    task, info, plan = _plan(args)
    model = config.validate_model(args.model)
    profile = implement_work._profile(args.profile, info['root']) if args.profile else None
    tools, reads = shell_sandbox.use().shell_allowances(plan['toolchain'], plan['read_only'], profile=profile)
    if args.dry_run:
        import json
        print(json.dumps(dict(plan, sandbox_toolchain=tools, sandbox_read_only=reads), ensure_ascii=True, indent=2))
        return None
    if profile is None:
        raise config.UsageError('--profile must name a dedicated home using an absolute path')
    store = job_store.use()
    root = store.store_root(create=True)
    store_path = str(root.resolve())
    for folder in (info['root'], profile):
        if os.path.commonpath((store_path, folder)) in (store_path, folder):
            raise config.UsageError('the bridge job store, the worktree and the profile must be separate folders')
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


def _markers(job, state):
    """The run's marker file (the turn's processes may stat it) and an existing sibling they may not."""
    name = state.get('process_marker')
    return (str(Path(job) / name), str(Path(job) / (name + '.other'))) if name else (None, None)


def _new_marker(job, state):
    name = 'process-%s.marker' % uuid.uuid4().hex
    for item in (name, name + '.other'):
        job_store.use().write(job, item, b'')
    state.update(process_marker=name, turn_started_us=int(time.time() * 1_000_000) - 1_000)
    return _markers(job, state)[0]


def _check_detached(job, state):
    """Fail closed when a process under the turn's policy still runs outside the recorded tree (never signalled)."""
    marker, other = _markers(job, state)
    if marker and shell_sandbox.use().detached(marker, other, state['turn_started_us']):
        state.update(worktree_untrusted=True, failure_kind='survivor_untrusted')
        raise WorktreeRefused('a process of the job detached from the turn and is still running; it was not '
                                'stopped because it cannot be proven to be the job\'s. Treat the worktree as '
                                'untrusted: discard it and start again in a fresh worktree')


def _stop_turn(job, state, tracker):
    """Stop the turn's recorded processes, then check for detached ones."""
    if tracker is not None:
        shell_sandbox.use().reap(tracker)
    _check_detached(job, state)


def _paths(state, marker=None):
    return {'worktree': state['worktree'], 'git_dirs': state['git_dirs'], 'profile': state['profile'],
            'toolchain': state['toolchain'], 'read_only': state['read_only'], 'extra_deny': state['extra_deny'],
            'marker': marker, 'worktree_exec': state.get('worktree_exec', False)}


def _export(state):
    return worktree_port.use().export(state['worktree'], state['base_commit'], state['extra_deny'],
                                      state['owner_repository'])


class WorktreeRefused(config.UsageError):
    """The worktree may not be trusted or reviewed; never swallowed when a turn also stopped."""
    fatal = True


INVENTORY_LIMIT = 256 * 1024 * 1024


def _inventory(job, state):
    """The job's pre-turn inventory: taken once, before the first turn, and kept for every later turn."""
    name = state.get('inventory_file')
    if name:
        data = safety.read(str(job), name, INVENTORY_LIMIT)
        if hashlib.sha256(data).hexdigest() != state.get('inventory_sha256'):
            raise WorktreeRefused('the job inventory does not match its record; start a new job')
        return {entry[0]: tuple(entry[1:]) for entry in json.loads(zlib.decompress(data))}
    snapshot = worktree_port.use().snapshot(state['worktree'])
    nested = worktree_port.use().nested_repositories(snapshot)
    if nested:
        raise WorktreeRefused('the worktree holds a nested Git repository (%s); shell mode accepts only worktrees '
                              'without nested repositories' % nested[0])
    data = zlib.compress(json.dumps(sorted([rel, *values] for rel, values in snapshot.items())).encode('ascii'))
    digest = hashlib.sha256(data).hexdigest()
    job_store.use().write(job, 'inventory-%s.json.z' % digest, data)
    state.update(inventory_file='inventory-%s.json.z' % digest, inventory_sha256=digest)
    job_store.use().save(job, state)
    return snapshot


def _refuse(state, refused):
    if refused:
        state['worktree_refused'] = refused[:5]
        raise WorktreeRefused('the job left refused entries outside the reviewed diff (ignored paths included): '
                              + '; '.join(refused[:5]))


def _inventoried(state, scan):
    """Run a worktree scan; a scan that cannot finish (an unreadable folder, too many entries) refuses the job."""
    try:
        return scan()
    except (config.UsageError, OSError) as exc:
        reason = 'the worktree could not be scanned: %s' % stage.printable(str(exc))
        state['worktree_refused'] = [reason[:300]]
        raise WorktreeRefused(reason) from None


def _save(job, state, before=None, tracker=None):
    """Stop the turn, then, in this order: nested repositories (no Git yet), the Git configuration, the export,
    and the whole-worktree scan. The scan runs even when the export failed, so its refusal is never skipped."""
    _stop_turn(job, state, tracker)
    worktree = worktree_port.use()
    if before is not None:
        _refuse(state, _inventoried(state, lambda: worktree.prescan(state['worktree'], before)))
    worktree.check_config(state['worktree'])
    try:
        changes, failure = _export(state), None
    except config.UsageError as exc:
        changes, failure = None, exc
    if before is not None:
        exported = [path for _, path in changes.paths] if changes is not None else None
        found = _inventoried(state, lambda: worktree.scan(state['worktree'], state['base_commit'], before, exported,
                                                          state['extra_deny']))
        state.update(ignored_changes=found['reported'], ignored_changes_total=found['reported_total'])
        _refuse(state, found['refused'])
    if failure is not None:
        raise failure
    _validate_scope(state, (path for _, path in changes.paths))
    implement_work._checkpoint(job, state, changes)
    return changes


def _check_trusted(state):
    """A worktree a job left refused entries in, or where a process escaped, is never resumed or applied."""
    if state.get('worktree_untrusted') or state.get('worktree_refused'):
        raise WorktreeRefused('the worktree of this job is untrusted (%s); discard it and start again in a fresh '
                              'worktree' % ('a process detached from the turn' if state.get('worktree_untrusted')
                                            else 'refused entries outside the reviewed diff'))


def _check_head(state):
    if worktree_port.use().head(state['worktree']) != state['base_commit']:
        raise config.UsageError('the worktree HEAD moved away from the job base commit %s; start a new job'
                                % state['base_commit'])


def _turn(run, exe, version, marker):
    state = run.state
    remaining = run.deadline - time.monotonic()
    if remaining <= 0:
        raise _Finished(run.finish('timed_out', config.EXIT_TIMEOUT))
    state.update(phase='running', attempt=1)
    run.save()
    sandbox = shell_sandbox.use()
    paths = _paths(state, marker)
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
    inventory = {}

    def save_partial():
        try:
            _save(job, state, inventory.get('before'), inventory.get('tracker'))
        except edit_sandbox.CleanupError:
            state['failure_kind'] = 'cleanup_unconfirmed'

    def body():
        if run.should_cancel():
            return _finish(job, state, 'canceled', 130)
        _check_trusted(state)
        _check_head(state)
        worktree_port.use().check_config(state['worktree'])
        implement_work._profile(state['profile'], state['worktree'])
        agy = model_runner.use()
        exe = agy.find_agy(state['worktree'])
        version = agy.parse_version(shell_sandbox.use().shell_preflight(
            exe=exe, should_cancel=run.should_cancel, deadline=run.deadline, **_paths(state)))
        agy.require_edit_version(version)
        marker = _new_marker(job, state)
        inventory['before'] = _inventory(job, state)
        inventory['tracker'] = shell_sandbox.use().track()
        result = _turn(run, exe, version, marker)
        implement_work._after_turn(run, None, result, None,
                                   save=lambda: _save(job, state, inventory['before'], inventory['tracker']))
        return run.finish('ready', 0)

    return implement_work.guarded(run, body, save_partial)


def confirm(job, state):
    """`jobs apply` for a shell-mode job: no process under the turn's policy is running (checked, never
    signalled), and the reviewed diff must still be exactly what the worktree holds (exported again just before
    the job is marked applied)."""
    _check_trusted(state)
    _check_detached(job, state)
    _check_head(state)
    worktree_port.use().check_config(state['worktree'])
    changes = _export(state)
    if hashlib.sha256(changes.diff).hexdigest() != state['patch_sha256']:
        raise config.UsageError('the worktree no longer matches the reviewed patch; review it again with '
                                'agy-bridge jobs patch (after a resume) or start a new job')
    return _finish(job, state, 'applied', 0)
