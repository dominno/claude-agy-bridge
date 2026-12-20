"""Owner-held toolchain and read-only allowances for shell mode (`jobs start --worktree <path> --shell`).

The file is ~/.agy-bridge/shell.json (resolved from the password database, never a caller-set HOME). It lives
outside every repository on purpose: a repository is untrusted input in shell mode (a prompt injection in its
files can steer the agent), so a file inside it must never widen the sandbox it runs under. The repository's own
.agy-bridge.json may only add deny rules, as before.

    {
      "toolchain": ["/opt/tools/node-22"],
      "read_only": [],
      "repositories": {
        "/home/me/src/project": {"toolchain": ["/home/me/src/project/.venv"], "read_only": [],
                                 "worktree_exec": false}
      }
    }

`toolchain` entries are directories (or a program inside one) the shell may read and execute; `read_only` entries
are extra paths it may read. A `repositories` key is the main checkout of a repository; its entries apply to every
linked worktree of it. Built-in defaults are only the operating system tools and the system Git.

`worktree_exec` (default false, top level or per repository) lets the shell execute programs from the worktree
itself. Off, a program the agent writes into the worktree (or a copied system binary) never runs; scripts still
run through their interpreter (`bash script.sh`, `node script.js`).
"""
from __future__ import annotations

import json
import os
import stat

from . import config, r5_allow, rootcheck

NAME = 'shell.json'
KINDS = ('toolchain', 'read_only')
EXEC = 'worktree_exec'
MAX_ENTRIES = 64
MAX_BYTES = 256 * 1024


def location():
    if os.path.exists(config.TEST_MARKER) and os.environ.get('AGY_BRIDGE_TEST_MODE') == '1':
        return os.path.join(config.bridge_home(), NAME)
    import pwd
    return os.path.join(pwd.getpwuid(os.getuid()).pw_dir, '.agy-bridge', NAME)


def _paths(value, where):
    if not isinstance(value, list) or len(value) > MAX_ENTRIES or any(
            not isinstance(item, str) or '\0' in item or not os.path.isabs(item) or os.path.normpath(item) != item
            for item in value):
        raise config.UsageError('%s in %s must be a list of up to %d absolute normalized paths'
                                % (where, NAME, MAX_ENTRIES))
    return list(value)


def _section(data, where):
    if not isinstance(data, dict) or set(data) - set(KINDS) - {EXEC}:
        raise config.UsageError('%s in %s may only contain toolchain, read_only and %s' % (where, NAME, EXEC))
    section = {kind: _paths(data.get(kind, []), where + '.' + kind) for kind in KINDS}
    if not isinstance(data.get(EXEC, False), bool):
        raise config.UsageError('%s.%s in %s must be true or false' % (where, EXEC, NAME))
    section[EXEC] = data.get(EXEC, False)
    return section


def _read(path):
    r5_allow._safe_location(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & ~0o600
                or info.st_size > MAX_BYTES):
            raise config.UsageError('%s must be an owner-only regular file (mode 0600 or stricter) up to 256 KiB'
                                    % NAME)
        return json.loads(stream.read(MAX_BYTES + 1))


def load():
    """The parsed owner file, or the empty configuration when it does not exist."""
    try:
        data = _read(location())
    except FileNotFoundError:
        return {'toolchain': [], 'read_only': [], EXEC: False, 'repositories': {}}
    except (OSError, ValueError, UnicodeError) as exc:
        raise config.UsageError('%s could not be read safely: %s' % (NAME, type(exc).__name__)) from None
    if not isinstance(data, dict) or set(data) - {'toolchain', 'read_only', EXEC, 'repositories'}:
        raise config.UsageError('%s may only contain toolchain, read_only, %s and repositories' % (NAME, EXEC))
    result = _section({key: data[key] for key in (*KINDS, EXEC) if key in data}, 'top level')
    repositories = data.get('repositories', {})
    if not isinstance(repositories, dict):
        raise config.UsageError('repositories in %s must be an object keyed by repository path' % NAME)
    result['repositories'] = {}
    for key, section in repositories.items():
        _paths([key], 'a repositories key')
        result['repositories'][os.path.realpath(key)] = _section(section, 'repositories entry')
    return result


def for_worktree(worktree, extra_toolchain=(), extra_read_only=()):
    """Toolchain and read-only lists for one worktree: the owner file (top level and its repository's entry), then
    the ones the owner passed on the command line. Duplicates are dropped; order is kept."""
    data, section = _for(worktree)
    merged = {}
    for kind, extra in (('toolchain', extra_toolchain), ('read_only', extra_read_only)):
        merged[kind] = list(dict.fromkeys([*data[kind], *section[kind], *extra]))
    return merged['toolchain'], merged['read_only']


def _for(worktree):
    data = load()
    repo = os.path.realpath(r5_allow.repository(rootcheck.canonical_path(worktree)))
    return data, data['repositories'].get(repo, {'toolchain': [], 'read_only': [], EXEC: False})


def worktree_exec(worktree):
    """True when the owner file lets the shell execute programs from this worktree (top level or its repository)."""
    data, section = _for(worktree)
    return bool(data[EXEC] or section[EXEC])
