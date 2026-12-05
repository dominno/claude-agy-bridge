"""Owner-controlled, exact-byte R5 exceptions. Repository configuration cannot add these."""
import hashlib
import json
import os
import stat
import warnings

from . import config, rootcheck


def location():
    if os.path.exists(config.TEST_MARKER) and os.environ.get('AGY_BRIDGE_TEST_MODE') == '1':
        override = os.environ.get('AGY_BRIDGE_R5_ALLOW')
        if override:
            return os.path.abspath(override)
        return os.path.join(config.bridge_home(), 'r5-allow.json')
    # Do not let a caller-controlled HOME redirect owner authorization.
    import pwd
    return os.path.join(pwd.getpwuid(os.getuid()).pw_dir, '.agy-bridge', 'r5-allow.json')


def repository(root):
    root = os.path.realpath(root)
    marker = os.path.join(root, '.git')
    if os.path.isfile(marker):
        try:
            text = rootcheck._git_path_file(marker)
            if text.startswith('gitdir:'):
                target = os.path.abspath(os.path.join(root, text[7:].strip()))
                if rootcheck._linked_worktree(target, marker):
                    return os.path.dirname(os.path.dirname(os.path.dirname(target)))
        except OSError:
            pass
    return root


def _safe_location(path):
    if not rootcheck._unlinked_path(path):
        raise ValueError('symlink in owner-list path')
    parent = os.path.dirname(os.path.abspath(path))
    for folder in rootcheck._chain(parent):
        if os.path.lexists(os.path.join(folder, '.git')):
            raise ValueError('owner list is inside a repository')


def load(strict=False):
    path = location()
    try:
        _safe_location(path)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & ~0o600 or st.st_size > 1024 * 1024:
                raise ValueError('owner list must be an owner-only regular file (0600 or stricter)')
            entries = json.loads(stream.read(1024 * 1024 + 1))
        if not isinstance(entries, list) or any(not isinstance(e, dict) or
                any(not isinstance(e.get(k), str) for k in ('repo', 'path', 'rule', 'sha256', 'reason', 'added', 'by'))
                for e in entries):
            raise ValueError('invalid owner-list schema')
        return entries
    except FileNotFoundError:
        return []
    except (OSError, ValueError, UnicodeError):
        if strict:
            raise ValueError('unsafe or invalid R5 owner list')
        warnings.warn('R5 owner list ignored: unsafe or invalid file', UserWarning)
        return []


def save(entries):
    path = location()
    load(strict=True)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    _safe_location(path)
    # Exclusive temporary plus replace avoids following an existing destination symlink.
    import tempfile
    fd, temporary = tempfile.mkstemp(prefix='.r5-allow-', dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(entries, stream, indent=2)
            stream.write('\n')
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def key(repo, path, rule, value):
    return (repo, path, rule, hashlib.sha256(value).hexdigest())


def keys(entries):
    return {(e['repo'], e['path'], e['rule'], e['sha256']) for e in entries}


def redact(value):
    # Never reveal all of even a short match; escape control characters for terminals.
    if len(value) <= 6:
        return '[redacted]'
    return repr(value[:3])[2:-1] + '…' + repr(value[-3:])[2:-1]
