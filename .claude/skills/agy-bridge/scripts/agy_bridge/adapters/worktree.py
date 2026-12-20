"""An existing linked git worktree as the workspace of a shell-mode job (the worktree adapter).

prepare() accepts a clean linked worktree (never the main checkout) whose local Git configuration names no
credentials and no filter drivers; export() records everything the job changed since its base commit as a binary
Git patch, through a private temporary index so the worktree's own index, branch and files are never touched.
Git runs on the host with no system or global configuration, no fsmonitor, no external diff and no textconv.
"""
from __future__ import annotations

import os
import re
import tempfile

from ..core import config, r5_allow, rootcheck, stage
from . import workspace, worktree_scan

snapshot = worktree_scan.snapshot

GIT_TIMEOUT_S = 300
_OID = re.compile(rb'[0-9a-f]{40}|[0-9a-f]{64}')
_RAW = re.compile(rb':([0-7]{6}) ([0-7]{6}) ([0-9a-f]+) ([0-9a-f]+) ([ADMT])')
_KINDS = {b'A': 'added', b'D': 'deleted', b'M': 'modified', b'T': 'modified'}
# User information after a URL scheme, anywhere in a value or a key (url.<base>.insteadOf keys hold URLs). An SSH
# user name alone (ssh://git@host) is harmless; any user information in another scheme, or a password, is refused.
_USERINFO = re.compile(r'(?<![a-z0-9+.-])(?!(?:ssh|git\+ssh|ssh\+git)://[^/?#\s:@]*@)[a-z][a-z0-9+.-]*://[^/?#\s]*@',
                       re.IGNORECASE)
# A credential in a URL query string (?access_token=..., &private_token=..., ?sig=...).
_QUERY_SECRET = re.compile(r'://[^\s]*[?&][^=&#\s]*(token|key|secret|passw|auth|sig|credential)[^=&#\s]*=',
                           re.IGNORECASE)
_HTTP_SECRETS = ('extraheader', 'cookiefile', 'sslkey', 'sslcert', 'sslcertpasswordprotected', 'proxysslkey',
                 'proxysslcert')


class Error(config.UsageError):
    pass


def _git(args, root, home, **kwargs):
    env = workspace.git_env(home)
    env.update(kwargs.pop('env', {}))
    fixed = ['-c', 'core.quotepath=off']  # hooks and fsmonitor are off for every host Git call (workspace.run_git)
    return workspace.run_git(fixed + list(args), root, env, timeout=GIT_TIMEOUT_S, **kwargs)


def _line(result):
    return result.stdout.strip().decode('utf-8', 'surrogateescape')


def _config_refusal(listing):
    """The first local Git setting that could hand out credentials, read another config file or run a program on
    the host, else None. The sandbox can read the repository's Git configuration, so nothing secret may be in it."""
    for entry in listing.split(b'\0'):
        key, _, value = entry.decode('utf-8', 'replace').partition('\n')
        key = key.lower()
        name = stage.printable(_QUERY_SECRET.sub('://<url>?<redacted>=', _USERINFO.sub('<url>@', key)))
        if _USERINFO.search(key) or _USERINFO.search(value):
            return '%s carries user information in a URL (a token or password)' % name
        if _QUERY_SECRET.search(key) or _QUERY_SECRET.search(value):
            return '%s carries a credential in a URL query' % name
        if key.startswith(('include.', 'includeif.')):
            return '%s includes another configuration file' % name
        if key.startswith('credential.') or key.startswith('http.') and key.rsplit('.', 1)[-1] in _HTTP_SECRETS:
            return '%s configures credentials, cookies, a client key or an extra header' % name
        if key in ('core.sshcommand', 'core.askpass') or re.fullmatch(r'filter\..+\.(clean|smudge|process)', key):
            return '%s names a program that would run on the host' % name
    return None


def prepare(path):
    """Validate an existing, clean, linked worktree and return its root, Git directories and base commit."""
    if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isdir(path):
        raise Error('--worktree must name an existing directory by absolute path')
    root = rootcheck.canonical_path(path)
    stage.check_root(root)
    with tempfile.TemporaryDirectory(prefix='agy-worktree-git-') as home:
        top = _line(_git(['rev-parse', '--show-toplevel'], root, home))
        if not top or os.path.realpath(top) != os.path.realpath(root):
            raise Error('--worktree must be the top folder of a git worktree')
        git_dir = os.path.realpath(_line(_git(['rev-parse', '--absolute-git-dir'], root, home)))
        common = os.path.realpath(os.path.join(root, _line(_git(['rev-parse', '--git-common-dir'], root, home))))
        if git_dir == common:
            raise Error('--worktree must be a linked worktree (git worktree add), not the main checkout')
        base = _line(_git(['rev-parse', '--verify', 'HEAD'], root, home))
        _check_config(root, home)
        status = _git(['status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignore-submodules=none'],
                      root, home).stdout
        if status:
            raise Error('--worktree has uncommitted or untracked changes; commit or stash them first so the '
                        'job diff holds only the agent\'s changes')
    if not _OID.fullmatch(base.encode('ascii', 'replace')):
        raise Error('--worktree has no commit at HEAD')
    return {'root': root, 'git_dirs': sorted({git_dir, common}), 'base_commit': base,
            'repository': os.path.realpath(r5_allow.repository(root)),
            'extra_deny': tuple(dict.fromkeys((*config.load_extra_deny(root), *workspace.EDIT_DENY)))}


def _check_config(root, home):
    refusal = _config_refusal(_git(['config', '--list', '-z'], root, home).stdout)
    if refusal:
        raise Error('the repository Git configuration is refused for shell mode: ' + refusal)


def check_config(root):
    """Refuse the job when the repository's Git configuration now holds a credential or names a program."""
    with tempfile.TemporaryDirectory(prefix='agy-worktree-git-') as home:
        _check_config(root, home)


def head(root):
    """The worktree's current HEAD commit, or None."""
    with tempfile.TemporaryDirectory(prefix='agy-worktree-git-') as home:
        result = _git(['rev-parse', '--verify', 'HEAD'], root, home, check=False)
    value = result.stdout.strip()
    return value.decode('ascii') if result.returncode == 0 and _OID.fullmatch(value) else None


def _parse_raw(raw):
    """[(kind, path, old_mode, new_mode, old_oid, new_oid)] from `git diff --raw -z`."""
    parts = raw.split(b'\0')
    found = []
    for index in range(0, len(parts) - 1, 2):
        match = _RAW.fullmatch(parts[index])
        if not match:
            raise Error('Git returned an unexpected change list')
        old_mode, new_mode, old_oid, new_oid, status = match.groups()
        path = parts[index + 1].decode('utf-8', 'surrogateescape')
        found.append((_KINDS[status], path, old_mode, new_mode, old_oid.decode(), new_oid.decode()))
    return found


def _blobs(root, home, oids):
    """Blob bytes by object ID through one `git cat-file --batch`."""
    if not oids:
        return {}
    data = _git(['cat-file', '--batch'], root, home, data=''.join(oid + '\n' for oid in oids).encode()).stdout
    found, offset = {}, 0
    for oid in oids:
        end = data.index(b'\n', offset)
        header = data[offset:end].split(b' ')
        if len(header) != 3 or header[0].decode() != oid or header[1] != b'blob':
            raise Error('Git returned an unexpected object')
        size = int(header[2])
        found[oid] = data[end + 1:end + 1 + size]
        offset = end + 2 + size
    return found


def _check_changes(changes, blobs, extra_deny, owner_repo):
    owner_keys = r5_allow.keys(r5_allow.load()) if owner_repo else set()
    seen = {}
    for kind, rel, _old_mode, new_mode, old_oid, new_oid in changes:
        workspace.record_path(rel, extra_deny, seen)
        if kind == 'deleted':
            continue
        if new_mode in (b'120000', b'160000'):
            raise Error('the job added a symbolic link or nested repository: ' + stage.printable(rel))
        data = blobs[new_oid]
        before = blobs.get(old_oid) if kind == 'modified' else None
        refusal = stage.check_terminal_text(rel, data, before) or stage.check_owner_text(
            rel, data, owner_repo, owner_keys=owner_keys)
        if refusal:
            raise Error(stage.describe(refusal[0]))


def export(root, base_commit, extra_deny=(), owner_repo=None):
    """Every change in the worktree against base_commit (tracked and new, .gitignore respected) as Changes."""
    with tempfile.TemporaryDirectory(prefix='agy-worktree-diff-') as home:
        index = {'GIT_INDEX_FILE': os.path.join(home, 'index')}
        _git(['read-tree', base_commit], root, home, env=index)
        _git(['add', '-A', '--', '.'], root, home, env=index)
        common = ['--cached', '--no-renames', '--full-index', '--no-ext-diff', '--no-textconv', base_commit]
        changes = _parse_raw(_git(['diff', '--raw', '-z', '--no-abbrev', *common], root, home, env=index).stdout)
        wanted = sorted({oid for change in changes for oid in change[4:] if set(oid) != {'0'}})
        deny = tuple(dict.fromkeys((*extra_deny, *workspace.EDIT_DENY)))
        _check_changes(changes, _blobs(root, home, wanted), deny, owner_repo)
        if not changes:
            return workspace.Changes((), b'', {})
        patch = _git(['diff', '--binary', '--no-color', '--src-prefix=a/', '--dst-prefix=b/', *common],
                     root, home, env=index).stdout
    if not patch or len(patch) > workspace.MAX_DIFF_BYTES:
        raise Error('worktree diff is missing or exceeds its size limit')
    return workspace.Changes(tuple((kind, rel) for kind, rel, *_ in changes), patch, {})


def tracked(root, base_commit):
    """Every file path tracked at base_commit."""
    with tempfile.TemporaryDirectory(prefix='agy-worktree-git-') as home:
        listing = _git(['ls-tree', '-r', '-z', '--name-only', '--full-tree', base_commit], root, home).stdout
    return {item.decode('utf-8', 'surrogateescape') for item in listing.split(b'\0') if item}


def scan(root, base_commit, before, exported, extra_deny=()):
    """Compare the whole worktree (ignored paths included) with the `before` snapshot. Returns {'refused': [...],
    'reported': [...], 'reported_total': n}: what the Git export did not cover, refused or only reported."""
    covered = tracked(root, base_commit) | set(exported)
    for rel in list(covered):
        parts = rel.split('/')
        covered.update('/'.join(parts[:end]) for end in range(1, len(parts)))
    deny = tuple(dict.fromkeys((*extra_deny, *workspace.EDIT_DENY)))
    refused, reported, total = worktree_scan.changes(before, snapshot(root), covered, deny)
    return {'refused': refused, 'reported': reported, 'reported_total': total}
