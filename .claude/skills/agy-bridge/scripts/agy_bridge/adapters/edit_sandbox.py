"""Isolated processes for implementation jobs and their test commands (the implementation sandbox adapter).

Linux uses Bubblewrap (built here); macOS uses sandbox-exec with the policies built in adapters/edit_macos.py.
Profile validation, process supervision and the error contract are shared by both backends.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import selectors
import signal
import stat
import sys
import tempfile
import time

from ..core import config, rootcheck
from ..port import process
from ..port.edit_sandbox import CleanupError, DeadlineExceeded, InfrastructureError, Unavailable  # noqa: F401
from . import edit_macos, edit_shell_macos, host_tools
from .edit_runtime import GUEST_DEV, GUEST_PRIVATE_PATHS, GUEST_PROC, GUEST_PROFILE, GUEST_TMP, execution_deadline


GUEST_TREE = '/workspace'
GUEST_AGY = '/opt/agy/bin/agy'
SYSTEM_PATH = '/usr/bin:/bin:/usr/sbin:/sbin'
TEST_OUTPUT_TAIL = 8192
MAX_BWRAP_STATUS_BYTES = 4096
PREFLIGHT_TIMEOUT_S = 15


def _unavailable(detail):
    return Unavailable('implementation sandbox unavailable: ' + detail)


def _private_directory(path, label):
    path = os.path.abspath(path)
    resolved = os.path.realpath(path)
    try:
        info = os.lstat(path)
    except OSError:
        raise config.UsageError('%s must be an existing private directory' % label) from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise config.UsageError('%s must be an owned, non-symlink directory with mode 0700' % label)
    return resolved


def _nested(left, right):
    return os.path.commonpath((left, right)) == left


def validate_profile(path, repo=None):
    """Accept an explicitly selected standalone AGY profile, outside the source repo."""
    profile = _private_directory(path, 'AGY profile')
    for home in rootcheck.real_homes():
        if _nested(profile, home):
            raise config.UsageError('AGY profile must be separate from the login home')
        if any(_nested(os.path.join(home, name), profile) for name in ('.gemini', '.ssh', '.aws', '.config', '.codex', '.claude')):
            raise config.UsageError('AGY profile must be separate from personal tool and credential directories')
    if repo is not None:
        repo = os.path.realpath(repo)
        if _nested(repo, profile) or _nested(profile, repo):
            raise config.UsageError('AGY profile must be outside the source repository')
    for name in ('.agents', 'AGENTS.md', 'GEMINI.md', '.gemini/AGENTS.md', '.gemini/GEMINI.md',
                 '.gemini/antigravity-cli/skills', '.gemini/antigravity-cli/plugins',
                 '.gemini/antigravity-cli/hooks.json', '.gemini/antigravity-cli/mcp_config.json',
                 '.gemini/antigravity-cli/mcp_servers.json'):
        if os.path.lexists(os.path.join(profile, name)):
            raise config.UsageError('AGY profile must be dedicated to implementation and free of customizations (%s)' % name)
    for name in ('.gemini', '.gemini/antigravity-cli', '.gemini/antigravity-cli/settings.json'):
        if os.path.islink(os.path.join(profile, name)):
            raise config.UsageError('AGY profile contains a symlink at %s' % name)
    _check_settings(profile)
    _check_default_config(profile)
    return profile


def _read_json(path, label, empty=None):
    """Parse a small regular profile file without following links; None when it is missing."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise config.UsageError('could not safely open dedicated AGY profile %s' % label) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
            raise config.UsageError('dedicated AGY profile %s must be a regular file up to 64 KiB' % label)
        with os.fdopen(fd, 'rb', closefd=False) as file:
            data = file.read(65537)
        value = json.loads(data) if data.strip() or empty is None else empty
    except (ValueError, RecursionError):
        raise config.UsageError('dedicated AGY profile %s must contain a JSON object' % label) from None
    finally:
        os.close(fd)
    if not isinstance(value, dict):
        raise config.UsageError('dedicated AGY profile %s must contain a JSON object' % label)
    return value


# What AGY 1.5.17 writes to .gemini/config on its first run (measured on macOS): an empty MCP file, its built-in
# swarm plugin switch, a migration marker and the default CLI project. Anything else there is a customization.
DEFAULT_CONFIG_ENTRIES = {'.migrated', 'config.json', 'mcp_config.json', 'projects'}
DEFAULT_PLUGINS = ({}, {'swarm': {'enabled': True}})
DEFAULT_PROJECT = {'id': 'default-cli-project', 'name': 'CLI Project', 'projectResources': {}}


def _check_default_config(profile):
    root = os.path.join(profile, '.gemini/config')
    if not os.path.lexists(root):
        return
    refused = config.UsageError('AGY profile must be dedicated to implementation and free of customizations '
                                '(.gemini/config differs from the AGY defaults)')
    if os.path.islink(root) or not os.path.isdir(root) or not set(os.listdir(root)) <= DEFAULT_CONFIG_ENTRIES:
        raise refused
    marker = os.path.join(root, '.migrated')
    if os.path.lexists(marker) and (not stat.S_ISREG(os.lstat(marker).st_mode) or os.lstat(marker).st_size):
        raise refused
    if (_read_json(os.path.join(root, 'mcp_config.json'), 'MCP configuration', empty={}) or {}).get('mcpServers'):
        raise refused
    settings = _read_json(os.path.join(root, 'config.json'), 'configuration') or {}
    if set(settings) - {'plugins'} or settings.get('plugins', {}) not in DEFAULT_PLUGINS:
        raise refused
    projects = os.path.join(root, 'projects')
    if os.path.lexists(projects):
        if os.path.islink(projects) or not os.path.isdir(projects) or \
                not set(os.listdir(projects)) <= {'default-cli-project.json'}:
            raise refused
        if _read_json(os.path.join(projects, 'default-cli-project.json'), 'project') not in (None, DEFAULT_PROJECT):
            raise refused


def _check_settings(profile):
    settings = _read_json(os.path.join(profile, '.gemini/antigravity-cli/settings.json'), 'settings')
    if settings is None:
        return
    active_extensions = ('hooks', 'mcpServers', 'customModelsConfig', 'sandboxProxy', 'statusLine', 'title')
    if any(settings.get(key) for key in active_extensions):
        raise config.UsageError('dedicated AGY profile settings may not enable hooks, external tools or custom endpoints')


def agent_environment(*, use_api_key=False):
    """Build the exact Popen environment for agent_command. Secrets stay out of argv."""
    if not use_api_key:
        return {}
    api_key = os.environ.get('GEMINI_API_KEY')
    if not api_key:
        raise config.UsageError('API key authentication requires GEMINI_API_KEY in the environment')
    return {'GEMINI_API_KEY': api_key}


def _bwrap_args(network):
    if not sys.platform.startswith('linux'):
        raise _unavailable('implement requires Linux with Bubblewrap or macOS with sandbox-exec')
    tool = host_tools.executable('bwrap', '/usr/bin:/bin')
    if tool is None:
        raise _unavailable('Bubblewrap was not found in /usr/bin or /bin')
    argv = [tool, '--unshare-all', '--unshare-user', '--disable-userns', '--die-with-parent',
            '--new-session', '--cap-drop', 'ALL', '--proc', GUEST_PROC, '--dev', GUEST_DEV, '--tmpfs', GUEST_TMP]
    if network:
        argv.insert(2, '--share-net')
    else:
        argv += ['--clearenv']
    for name, value in {'HOME': GUEST_PROFILE, 'PATH': SYSTEM_PATH, 'LANG': 'C.UTF-8', 'TERM': 'dumb',
                        'USER': 'agy', 'LOGNAME': 'agy', 'TMPDIR': GUEST_TMP}.items():
        argv += ['--setenv', name, value]
    for directory in ('/lib', '/lib64', '/lib32', '/usr/lib', '/usr/lib64', '/usr/lib32', '/usr/libexec'):
        if os.path.isdir(directory):
            argv += ['--ro-bind', os.path.realpath(directory), directory]
    if network:
        for path in ('/etc/ld.so.cache', '/etc/resolv.conf', '/etc/nsswitch.conf',
                     '/etc/ssl/certs/ca-certificates.crt', '/etc/pki/tls/certs/ca-bundle.crt',
                     '/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem'):
            if os.path.isfile(path):
                argv += ['--ro-bind', os.path.realpath(path), path]
    else:
        for directory in ('/bin', '/sbin', '/usr/bin', '/usr/sbin', '/usr/share/nodejs', '/usr/share/java',
                          '/usr/share/python-wheels', '/usr/share/perl', '/usr/share/perl5', '/usr/share/git-core',
                          '/usr/share/zoneinfo'):
            if os.path.isdir(directory):
                argv += ['--ro-bind', os.path.realpath(directory), directory]
    return argv


def _macos():
    """True on darwin, where sandbox-exec replaces Bubblewrap; refuse a Mac without sandbox-exec."""
    if sys.platform != 'darwin':
        return False
    detail = edit_macos.available()
    if detail:
        raise _unavailable(detail)
    return True


def agent_private_paths(*, tree, profile):
    """Directory prefixes AGY's own file tools must not touch (its session deny list)."""
    if _macos():
        return edit_macos.agent_private_paths(os.path.realpath(profile), os.path.realpath(tree))
    return GUEST_PRIVATE_PATHS


def _workspace_args(tree):
    return ['--bind', tree, GUEST_TREE, '--chdir', GUEST_TREE, '--remount-ro', '/']


def agent_command(argv, *, tree, profile):
    """Wrap a real AGY argv. Call Popen with agent_environment and close_fds=True."""
    tree = _private_directory(tree, 'implementation workspace')
    profile = validate_profile(profile)
    if _nested(tree, profile) or _nested(profile, tree):
        raise config.UsageError('AGY profile and implementation workspace must be separate directories')
    source = os.path.realpath(argv[0])
    if not os.path.isfile(source) or not os.access(source, os.X_OK):
        raise config.UsageError('AGY binary must be an executable file')
    if _macos():
        return edit_macos.agent_command(source, argv[1:], tree=tree, profile=profile)
    command = _bwrap_args(network=True)
    command += ['--ro-bind', source, GUEST_AGY, '--bind', profile, GUEST_PROFILE,
                '--setenv', 'PATH', '/opt/agy/bin']
    return command + _workspace_args(tree) + ['--', GUEST_AGY, *argv[1:]]


def _test_command(argv, tree, status_fd=None):
    command = _bwrap_args(network=False) + ['--tmpfs', GUEST_PROFILE] + _workspace_args(tree)
    if status_fd is not None:
        command += ['--json-status-fd', str(status_fd)]
    return command + ['--', *argv]


def _terminate(proc):
    if proc.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    try:
        proc.wait(timeout=2)
    except process.TimeoutExpired:
        raise CleanupError('implementation sandbox did not exit after SIGKILL and the cleanup deadline') from None


def _run(argv, tree, env, timeout_s, should_cancel, deadline=None, *, pass_fds=(), verify_exit=None):
    started = time.monotonic()
    end = execution_deadline(started, timeout_s, deadline)
    if should_cancel is not None and should_cancel():
        return 130, 'cancelled'
    if time.monotonic() >= end:
        return 124, 'execution deadline reached before launch'
    # Popen's context manager performs an unbounded wait on a normal exception.
    # Close the stream explicitly, even when a killed process cannot be reaped.
    proc = process.spawn(argv, cwd=tree, env=env, stdin=process.DEVNULL, stdout=process.PIPE,
                         stderr=process.STDOUT, start_new_session=True, close_fds=True, pass_fds=pass_fds)
    tail = bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while selector.get_map() or proc.poll() is None:
                if should_cancel is not None and should_cancel():
                    return 130, 'cancelled'
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return 124, 'timeout after %ss' % round(end - started, 3)
                for key, _ in selector.select(min(remaining, 0.1)):
                    data = os.read(key.fd, 65536)
                    if not data:
                        selector.unregister(key.fileobj)
                        continue
                    tail.extend(data)
                    if len(tail) > TEST_OUTPUT_TAIL:
                        del tail[:-TEST_OUTPUT_TAIL]
        if verify_exit is not None:
            verify_exit(proc.returncode)
        return proc.returncode, tail.decode('utf-8', 'replace')
    finally:
        try:
            _terminate(proc)
        finally:
            proc.stdout.close()


MIN_BWRAP = host_tools.MIN_BWRAP  # shared with the grading sandbox; --disable-userns needs Bubblewrap 0.8.0


def bwrap_version(tool, tree):
    """The (major, minor, patch) that `bwrap --version` reports, or None when it cannot be run or parsed."""
    try:
        code, output = _run([tool, '--version'], tree, {}, PREFLIGHT_TIMEOUT_S, None)
    except (OSError, Unavailable):
        return None
    return host_tools.parse_bwrap_version(output) if code == 0 else None


def check_bwrap_version(tree):
    """Refuse a Bubblewrap older than MIN_BWRAP on Linux; an unknown version proceeds to the startup probe."""
    if not sys.platform.startswith('linux'):
        return
    tool = host_tools.executable('bwrap', '/usr/bin:/bin')
    if tool is None:
        return  # _bwrap_args names the missing tool
    detail = host_tools.bwrap_too_old(bwrap_version(tool, tree), 'implement')
    if detail:
        raise Unavailable(detail)


def preflight(*, tree, profile, exe, should_cancel=None, deadline=None):
    """Probe AGY under the smaller of the local startup limit and the job deadline."""
    check_bwrap_version(tree)
    started = time.monotonic()
    end = execution_deadline(started, PREFLIGHT_TIMEOUT_S, deadline)
    job_limited = deadline is not None and deadline <= started + PREFLIGHT_TIMEOUT_S
    if job_limited and time.monotonic() >= end:
        raise DeadlineExceeded('job deadline reached before the AGY version probe')
    command = agent_command([exe, '--version'], tree=tree, profile=profile)
    try:
        code, detail = _run(command, tree, {}, PREFLIGHT_TIMEOUT_S, should_cancel, end)
    except OSError as exc:
        raise _unavailable('could not start %s: %s' % ('sandbox-exec' if _macos() else 'Bubblewrap', exc.strerror)) from None
    if code == 124 and job_limited:
        raise DeadlineExceeded('job deadline reached during the AGY version probe')
    if code:
        raise _unavailable('AGY version probe returned %s (%s)' % (code, detail.strip()[-300:]))
    return detail


def _verify_test_exit(status_file, returncode):
    # Bubblewrap closes this status descriptor in its child, then writes the
    # terminal exit record from the monitor only after a successful exec.
    status_file.seek(0)
    data = status_file.read(MAX_BWRAP_STATUS_BYTES + 1)
    error = InfrastructureError('offline check sandbox could not confirm that its executable started')
    try:
        if len(data) > MAX_BWRAP_STATUS_BYTES:
            raise error
        start, end = (json.loads(line) for line in data.splitlines())
    except (ValueError, RecursionError):
        raise error from None
    if (not isinstance(start, dict) or type(start.get('child-pid')) is not int or start['child-pid'] < 1 or
            not isinstance(end, dict) or type(end.get('exit-code')) is not int or
            not 0 <= end['exit-code'] <= 255 or end['exit-code'] != returncode):
        raise error


def _macos_test(argv, tree, timeout_s, should_cancel, end):
    # sandbox-exec has no status channel: its own failures print a `sandbox-exec:` line and exit nonzero.
    with tempfile.TemporaryDirectory(prefix='agy-check-home-') as scratch:
        command = edit_macos.check_command(argv, tree=tree, scratch=os.path.realpath(scratch))
        if command is None:
            raise InfrastructureError('offline check sandbox could not resolve the check executable')
        code, output = _run(command, tree, {}, timeout_s, should_cancel, end)
        if edit_macos.launch_failed(code, output):
            raise InfrastructureError('offline check sandbox could not confirm that its executable started')
        return code, output


def run_test(argv, *, tree, timeout_s, should_cancel=None, deadline=None):
    """Run one trusted argv in a writable disposable test tree, offline."""
    end = execution_deadline(time.monotonic(), timeout_s, deadline)
    tree = _private_directory(tree, 'test workspace')
    if not argv:
        raise config.UsageError('test command is empty')
    if argv[0].startswith('/') and Path(argv[0]).parent not in map(Path, SYSTEM_PATH.split(':')):
        raise config.UsageError('use a system test executable or a workspace-relative path')
    try:
        if _macos():
            return _macos_test(argv, tree, timeout_s, should_cancel, end)
        with tempfile.TemporaryFile() as status_file:
            status_fd = status_file.fileno()
            return _run(_test_command(argv, tree, status_fd), tree, {}, timeout_s, should_cancel, end,
                        pass_fds=(status_fd,), verify_exit=lambda rc: _verify_test_exit(status_file, rc))
    except OSError:
        raise InfrastructureError('could not start or supervise the offline check sandbox') from None
    except Unavailable as exc:
        if isinstance(exc, (InfrastructureError, CleanupError)):
            raise
        raise InfrastructureError(str(exc)) from None


def preflight_test(*, tree, timeout_s, should_cancel=None, deadline=None):
    """Verify offline check infrastructure with a trusted system executable."""
    code, output = run_test(['/bin/true'], tree=tree, timeout_s=min(timeout_s, PREFLIGHT_TIMEOUT_S),
                            should_cancel=should_cancel, deadline=deadline)
    if code not in (0, 124, 130):
        raise InfrastructureError('the offline check sandbox probe failed')
    return code, output


# Shell mode (jobs start --worktree <path> --shell): AGY runs commands in an existing worktree. macOS only for now.

def _shell_macos():
    if sys.platform != 'darwin':
        raise _unavailable('shell mode (--worktree --shell) is implemented only for macOS sandbox-exec')
    _macos()


def _inside(path, folder):
    return path == folder or path.startswith(folder.rstrip('/') + '/')


def _allowance_root(path, kind):
    """A program names its folder; a `bin` folder names the installation above it (lib/, a venv's pyvenv.cfg)."""
    if kind == 'toolchain':
        if os.path.isfile(path):
            path = os.path.dirname(path)
        if os.path.basename(path) == 'bin':
            path = os.path.dirname(path)
    return path


def _allowance(path, kind, profile):
    """The validated paths (as given, resolved) for one configured entry. Refuses anything that would expose a
    home folder, the bridge's own records, the profile's parents, a private folder or a secret-shaped path."""
    label = '--toolchain' if kind == 'toolchain' else '--read-only'
    if not isinstance(path, str) or not os.path.isabs(path) or not os.path.exists(path):
        raise config.UsageError('%s path must be absolute and exist: %s' % (label, path))
    given = _allowance_root(os.path.abspath(path), kind)
    real = os.path.realpath(given)
    homes = rootcheck.real_homes()
    bridge = os.path.realpath(config.bridge_home())
    protected = [*homes, bridge] + ([profile] if profile else [])
    private = [bridge] + [os.path.join(home, name) for home in homes
                          for name in edit_macos.PRIVATE_HOME_FOLDERS + edit_shell_macos.PRIVATE_HOME_FILES]
    for value in (given, real):
        edit_macos.quote(value)
        edit_shell_macos.regex_literal(value)
        if value == '/' or any(_inside(item, value) for item in protected):
            raise config.UsageError('%s may not name a home folder, the profile or a folder above them: %s'
                                    % (label, value))
        if any(_inside(value, item) for item in private) or any(
                part.lower().startswith('.env') for part in value.split('/')):
            raise config.UsageError('%s may not name a private or secret-shaped path: %s' % (label, value))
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


def shell_command(argv, *, worktree, git_dirs, profile, toolchain=(), read_only=(), extra_deny=()):
    """Wrap a real AGY argv for shell mode. Call Popen with an empty environment and close_fds=True."""
    _shell_macos()
    worktree = os.path.realpath(worktree)
    if not os.path.isdir(worktree):
        raise config.UsageError('the worktree is not a directory')
    profile = validate_profile(profile, repo=worktree)
    if _nested(worktree, profile) or _nested(profile, worktree):
        raise config.UsageError('AGY profile and worktree must be separate directories')
    tools, reads = shell_allowances(toolchain, read_only, profile=profile)
    source = os.path.realpath(argv[0])
    if not os.path.isfile(source) or not os.access(source, os.X_OK):
        raise config.UsageError('AGY binary must be an executable file')
    return edit_shell_macos.shell_command(
        source, argv[1:], worktree=worktree, profile=profile, git_dirs=[os.path.realpath(p) for p in git_dirs],
        homes=rootcheck.real_homes(), toolchain=tools, read_only=reads, edit_deny=_policy_deny_names(extra_deny))


def shell_preflight(*, exe, should_cancel=None, deadline=None, **paths):
    """Probe `agy --version` under the shell policy, like preflight() does for the snapshot mode."""
    started = time.monotonic()
    end = execution_deadline(started, PREFLIGHT_TIMEOUT_S, deadline)
    command = shell_command([exe, '--version'], **paths)
    try:
        code, detail = _run(command, os.path.realpath(paths['worktree']), {}, PREFLIGHT_TIMEOUT_S, should_cancel,
                            end)
    except OSError as exc:
        raise _unavailable('could not start sandbox-exec: %s' % exc.strerror) from None
    if code == 124 and deadline is not None and time.monotonic() >= deadline:
        raise DeadlineExceeded('job deadline reached during the AGY version probe')
    if code:
        raise _unavailable('AGY version probe returned %s (%s)' % (code, detail.strip()[-300:]))
    return detail


def shell_private_paths(*, profile):
    """Prefixes AGY's own file tools must not touch in shell mode (beside the OS policy)."""
    homes = rootcheck.real_homes()
    paths = [os.path.realpath(profile), os.path.realpath(config.bridge_home()), '/etc', '/private/etc', '/dev',
             *(os.path.join(home, folder) for home in homes
               for folder in edit_macos.PRIVATE_HOME_FOLDERS + edit_shell_macos.PRIVATE_HOME_FILES)]
    return tuple(path.rstrip('/') + '/' for path in dict.fromkeys(paths))
