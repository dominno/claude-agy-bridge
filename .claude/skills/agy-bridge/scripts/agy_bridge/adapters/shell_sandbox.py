"""The shell-mode sandbox adapter (jobs start --worktree <path> --shell): allowance validation, the wrapped AGY
command, its startup probe, and the processes of a turn (adapters/shell_processes.py). macOS (sandbox-exec) only.

Policy text lives in adapters/edit_shell_macos.py; profile validation and process supervision are shared with the
snapshot mode in adapters/edit_sandbox.py.
"""
from __future__ import annotations

import os
import sys
import time

from ..core import config, rootcheck
from ..port.edit_sandbox import CleanupError, DeadlineExceeded  # noqa: F401
from . import edit_macos, edit_sandbox, edit_shell_macos, shell_processes
from .edit_runtime import execution_deadline

# Folders a toolchain or read-only entry may never be, or be above: whole system areas, shared roots and the
# places where other people's or other tools' data lives. An entry inside one of them is fine
# (/Library/Frameworks/Python.framework, /opt/runtimes/node-22).
BROAD_ROOTS = ('/Applications', '/Library', '/Library/Application Support', '/Library/Frameworks', '/System',
               '/Users', '/Volumes', '/bin', '/etc', '/home', '/opt', '/private', '/private/etc',
               '/private/tmp', '/private/var', '/private/var/folders', '/sbin', '/tmp', '/usr', '/usr/local', '/var',
               '/var/folders')
# Inside a home: these and everything below them are refused, and so is every folder directly in the home.
HOME_REFUSED_BELOW = ('Library', '.local/share', '.local/lib', '.local/state', '.cache')


def _shell_macos():
    if sys.platform != 'darwin':
        raise edit_sandbox.Unavailable('implementation sandbox unavailable: shell mode (--worktree --shell) is '
                                       'implemented only for macOS sandbox-exec')
    edit_sandbox._macos()


def _inside(path, folder):
    return path == folder or path.startswith(folder.rstrip('/') + '/')


def _home_of(path, homes):
    return next((home for home in homes if _inside(path, home)), None)


def _allowance_root(path, kind, homes):
    """A program names its folder. Outside the home folders a `bin` folder names the installation above it (its
    lib/, a venv's pyvenv.cfg); inside a home nothing widens: name the installation folder itself."""
    if kind == 'toolchain':
        if os.path.isfile(path):
            path = os.path.dirname(path)
        if os.path.basename(path) == 'bin' and not _home_of(os.path.realpath(path), homes):
            path = os.path.dirname(path)
    return path


_CS_DARWIN_USER_TEMP_DIR = 65537


def _user_temp():
    """This user's own temporary folder (not TMPDIR, which a caller can set)."""
    try:
        return os.path.realpath(os.confstr(_CS_DARWIN_USER_TEMP_DIR)).rstrip('/')
    except (AttributeError, ValueError, OSError, TypeError):
        import tempfile
        return os.path.realpath(tempfile.gettempdir())


def _refusal(value, homes, profile):
    """Why one resolved or given allowance path is refused, or None."""
    bridge = os.path.realpath(config.bridge_home())
    protected = [*homes, bridge, *BROAD_ROOTS] + ([profile] if profile else [])
    if value == '/' or any(_inside(item, value) for item in protected) or _inside(value, '/System/Volumes'):
        return 'a system or shared root, a home folder, the profile or a folder above them'
    if any(_inside(value, root) for root in ('/private/var/folders', '/var/folders')):
        temp = _user_temp()
        if value == temp or not _inside(value, temp):
            return 'the per-user temporary and cache folders (only a folder inside the temporary folder may be named)'
    home = _home_of(value, homes)
    if home is not None:
        relative = value[len(home):].strip('/')
        if '/' not in relative or any(_inside(relative, item) for item in HOME_REFUSED_BELOW):
            return 'a folder directly in a home folder, or inside ~/Library or a shared tool data folder'
    private = [bridge] + [os.path.join(item, name) for item in homes
                          for name in edit_macos.PRIVATE_HOME_FOLDERS + edit_shell_macos.PRIVATE_HOME_FILES]
    if any(_inside(value, item) for item in private) or any(
            part.lower().startswith('.env') for part in value.split('/')):
        return 'a private or secret-shaped path'
    return None


def _allowance(path, kind, profile):
    """The validated paths (as given, resolved) for one configured entry."""
    label = '--toolchain' if kind == 'toolchain' else '--read-only'
    if not isinstance(path, str) or not os.path.isabs(path) or not os.path.exists(path):
        raise config.UsageError('%s path must be absolute and exist: %s' % (label, path))
    homes = sorted(set(rootcheck.real_homes()) | {os.path.realpath(home) for home in rootcheck.real_homes()})
    given = _allowance_root(os.path.abspath(path), kind, homes)
    real = os.path.realpath(given)
    for value in (given, real):
        edit_macos.quote(value)
        edit_shell_macos.regex_literal(value)
        reason = _refusal(value, homes, profile)
        if reason:
            raise config.UsageError('%s may not name %s: %s' % (label, reason, value))
    return [given] if given == real else [given, real]


def _venv_base(root):
    """The interpreter installation a virtual environment runs (its bin/python resolved), when there is one."""
    if not os.path.isfile(os.path.join(root, 'pyvenv.cfg')):
        return None
    for name in ('python3', 'python'):
        program = os.path.join(root, 'bin', name)
        if os.path.isfile(program):
            return os.path.dirname(os.path.dirname(os.path.realpath(program)))
    return None


def shell_allowances(toolchain=(), read_only=(), *, profile):
    """Validated toolchain and read-only path lists for the shell policy (each as given and resolved)."""
    profile = os.path.realpath(profile) if profile else None
    tools, reads = [], []
    for path in toolchain:
        for value in _allowance(path, 'toolchain', profile):
            tools.append(value)
            base = _venv_base(value)
            if base:
                tools += _allowance(base, 'toolchain', profile)
    for path in read_only:
        reads += _allowance(path, 'read_only', profile)
    return list(dict.fromkeys(tools)), list(dict.fromkeys(reads))


def _policy_deny_names(extra_deny):
    return tuple(name for name in extra_deny if not any(char in name for char in '*?[]^$'))


def shell_command(argv, *, worktree, git_dirs, profile, toolchain=(), read_only=(), extra_deny=(), marker=None,
                  worktree_exec=False):
    """Wrap a real AGY argv for shell mode. Call Popen with an empty environment and close_fds=True."""
    _shell_macos()
    worktree = os.path.realpath(worktree)
    if not os.path.isdir(worktree):
        raise config.UsageError('the worktree is not a directory')
    profile = edit_sandbox.validate_profile(profile, repo=worktree)
    if edit_sandbox._nested(worktree, profile) or edit_sandbox._nested(profile, worktree):
        raise config.UsageError('AGY profile and worktree must be separate directories')
    tools, reads = shell_allowances(toolchain, read_only, profile=profile)
    inside = [path for path in tools + reads if _inside(os.path.realpath(path), worktree)]
    if inside:
        raise config.UsageError('a toolchain or read-only path resolves into the writable worktree (%s); programs '
                                'there run only with worktree_exec in the owner file' % inside[0])
    # A given path that is a link inside the worktree could be replaced by the agent; keep only resolved ones there.
    tools, reads = ([path for path in items if not _inside(path, worktree)] for items in (tools, reads))
    if marker is not None and (not os.path.isabs(marker) or not os.path.isfile(marker)):
        raise config.UsageError('the job process marker must be an existing file')
    source = os.path.realpath(argv[0])
    if not os.path.isfile(source) or not os.access(source, os.X_OK):
        raise config.UsageError('AGY binary must be an executable file')
    return edit_shell_macos.shell_command(
        source, argv[1:], worktree=worktree, profile=profile, git_dirs=[os.path.realpath(p) for p in git_dirs],
        homes=rootcheck.real_homes(), toolchain=tools, read_only=reads, edit_deny=_policy_deny_names(extra_deny),
        marker=os.path.realpath(marker) if marker else None, worktree_exec=bool(worktree_exec))


def shell_preflight(*, exe, should_cancel=None, deadline=None, **paths):
    """Probe `agy --version` under the shell policy, like edit_sandbox.preflight() for the snapshot mode."""
    started = time.monotonic()
    end = execution_deadline(started, edit_sandbox.PREFLIGHT_TIMEOUT_S, deadline)
    command = shell_command([exe, '--version'], **paths)
    try:
        code, detail = edit_sandbox._run(command, os.path.realpath(paths['worktree']), {},
                                         edit_sandbox.PREFLIGHT_TIMEOUT_S, should_cancel, end)
    except OSError as exc:
        raise edit_sandbox._unavailable('could not start sandbox-exec: %s' % exc.strerror) from None
    if code == 124 and deadline is not None and time.monotonic() >= deadline:
        raise DeadlineExceeded('job deadline reached during the AGY version probe')
    if code:
        raise edit_sandbox._unavailable('AGY version probe returned %s (%s)' % (code, detail.strip()[-300:]))
    return detail


def shell_private_paths(*, profile):
    """Prefixes AGY's own file tools must not touch in shell mode (beside the OS policy)."""
    homes = rootcheck.real_homes()
    paths = [os.path.realpath(profile), os.path.realpath(config.bridge_home()), '/etc', '/private/etc', '/dev',
             *(os.path.join(home, folder) for home in homes
               for folder in edit_macos.PRIVATE_HOME_FOLDERS + edit_shell_macos.PRIVATE_HOME_FILES)]
    return tuple(path.rstrip('/') + '/' for path in dict.fromkeys(paths))


def track():
    """Start recording the proven process tree of a turn (descendants of this worker)."""
    return shell_processes.Tracker().start()


def reap(tracker, wait_s=3.0):
    """Stop the recorded processes of the turn; never signals anything the tracker does not prove."""
    shell_processes.reap(tracker, wait_s)


def detached(marker, other, since_us):
    """Detection only: processes under the turn's policy that left the recorded tree. Never signalled."""
    return shell_processes.detached(marker, other, since_us)
