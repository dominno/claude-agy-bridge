"""Whole-worktree inventory for shell mode, ignored paths included (the worktree adapter's second half).

The Git export sees only what .gitignore lets through, so an agent with a shell could leave things in ignored
folders (node_modules/.bin, .venv/bin, dist/) that nobody reviews, or build Git metadata or agent customization
files outside the sandbox's path rules and move their parent folder in. snapshot() records every entry's type,
mode, size, mtime, ctime and inode (ctime cannot be set back by an unprivileged process, so a rewrite with the old
mtime still shows); changes() compares two snapshots and splits what the Git diff did not cover into refusals
and a report.
"""
from __future__ import annotations

import fnmatch
import os
import stat
import unicodedata

from ..core import config, stage

MAX_ENTRIES = 2_000_000
REPORT_LIMIT = 20
# Changed files that something could load or run are always listed, past REPORT_LIMIT; more than this many refuse.
SCRIPT_SUFFIXES = ('.js', '.mjs', '.cjs', '.ts', '.mts', '.cts', '.py', '.pth', '.sh', '.bash', '.zsh', '.rb',
                   '.pl', '.php', '.lua', '.so', '.dylib', '.node', '.jar', '.class', '.wasm')
SCRIPT_LIMIT = 200


class Error(config.UsageError):
    pass


def snapshot(root):
    """{relative path: (type, permission bits, size, mtime_ns, ctime_ns, inode)} for every entry under root.

    Links are never followed and the worktree's own top-level .git is recorded but not entered. A folder that
    cannot be listed is refused: an agent could otherwise hide what it left there.
    """
    found = {}
    pending = ['']
    while pending:
        folder = pending.pop()
        try:
            entries = list(os.scandir(os.path.join(root, folder) if folder else root))
        except OSError as exc:
            raise Error('a worktree folder could not be listed (%s): %s'
                        % (type(exc).__name__, stage.printable(folder or '.'))) from None
        for entry in entries:
            rel = folder + '/' + entry.name if folder else entry.name
            info = entry.stat(follow_symlinks=False)
            found[rel] = (stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode), info.st_size, info.st_mtime_ns,
                          info.st_ctime_ns, info.st_ino)
            if len(found) > MAX_ENTRIES:
                raise Error('the worktree holds more than %d entries' % MAX_ENTRIES)
            if stat.S_ISDIR(info.st_mode) and rel != '.git':
                pending.append(rel)
    return found


def _fold(name):
    return unicodedata.normalize('NFKC', name).casefold().rstrip(' .')


def _denied(parts, pattern):
    """A name matches any component; a pattern with "/" matches a leading part of the path."""
    if '/' in pattern:
        return any(fnmatch.fnmatchcase('/'.join(parts[:end]), pattern) for end in range(1, len(parts) + 1))
    return any(fnmatch.fnmatchcase(part, pattern) for part in parts)


def _hazard(rel, entry, before, deny):
    """Why a new or changed entry outside the reviewed diff is refused, or None when it is only reported."""
    parts = [_fold(part) for part in rel.split('/')]
    if '.git' in parts:
        return 'Git metadata'
    if any(_denied(parts, _fold(pattern).strip('/')) for pattern in deny):
        return 'a denied agent customization path'
    kind, mode = entry[0], entry[1]
    if kind == stat.S_IFLNK:
        return 'a symbolic link'
    if kind == stat.S_IFREG and mode & 0o111:
        return 'an executable file'
    if kind == stat.S_IFREG and mode & (stat.S_ISUID | stat.S_ISGID):
        return 'a set-ID file'
    if before is not None and before[0] != kind:
        return 'an entry that changed its type'
    return None


def changes(before, after, covered, deny=()):
    """(refusals, reported, total) for entries that differ between two snapshots and that the Git diff does
    not cover (`covered`: the exported paths and the files tracked at the base commit).

    Folders count only when they are new (their content is compared entry by entry). Removed entries and
    other changes are reported (the first REPORT_LIMIT, plus every script or library file); Git metadata, denied
    names, links, executables and set-ID files are refused, and so are more than SCRIPT_LIMIT script files.
    """
    refusals, reported, total = [], [], 0
    for rel in sorted(set(before) | set(after)):
        old, new = before.get(rel), after.get(rel)
        if old == new or rel in covered:
            continue
        if new is not None and old is not None and new[0] == old[0] == stat.S_IFDIR:
            continue
        reason = _hazard(rel, new, old, deny) if new is not None else None
        if reason:
            refusals.append('%s (%s)' % (stage.printable(rel), reason))
            continue
        total += 1
        script = new is not None and rel.lower().endswith(SCRIPT_SUFFIXES)
        if len(reported) < REPORT_LIMIT or script:
            reported.append(('removed ' if new is None else '') + stage.printable(rel))
        if script and sum(1 for item in reported if item.lower().endswith(SCRIPT_SUFFIXES)) > SCRIPT_LIMIT:
            refusals.append('more than %d script or library files changed in ignored paths' % SCRIPT_LIMIT)
            break
    return refusals, reported, total
