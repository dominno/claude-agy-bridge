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
# Any query parameter in a URL (a credential can hide under a short name such as ?t=).
_QUERY_SECRET = re.compile(r'[a-z][a-z0-9+.-]*://[^\s?#]*\?[^\s#]*=', re.IGNORECASE)
# The configuration sections the bridge tolerates: everything else (filter, include, includeIf, credential,
# protocol, sendemail, gpg, submodule, difftool, mergetool, uploadpack, receive, an unknown tool's section, ...)
# is refused, because a section the bridge does not know may name a program or hold a secret.
_SECTIONS = ('core', 'remote', 'branch', 'user', 'extensions', 'gc', 'pull', 'push', 'fetch', 'init', 'worktree',
             'pack', 'index', 'feature', 'color', 'advice', 'rebase', 'merge', 'diff', 'status', 'log', 'commit',
             'tag', 'rerere', 'alias', 'i18n', 'help', 'apply', 'blame', 'column', 'url', 'http', 'lfs', 'safe')
# Inside those sections, a key whose last part names a program, a proxy, a helper, a driver or a secret is refused.
_NAMED = re.compile(r'(command|cmd|program|proxy|helper|driver|pass|password|passwd|token|secret|askpass|'
                    r'uploadpack|receivepack|vcs|textconv|external|cookiefile|extraheader|sslkey|sslcert|'
                    r'sslcertpasswordprotected|hook)$')
# And these, by full name: they run a program, move the work tree or fetch on their own.
_KEYS = re.compile(r'core\.(worktree|gitproxy|alternaterefscommand|alternaterefsprefixes|sshcommand|askpass|'
                   r'fsmonitorhookversion)|remote\..+\.(promisor|partialclonefilter)|extensions\.partialclone|'
                   r'merge\..+\.(driver|name)|diff\..+\.(command|textconv|cachetextconv)|core\.(pager|editor)|'
                   r'lfs\.(customtransfer\..+|standalonetransferagent)')
# Settings that would hide a change from the export: a sparse checkout (git add -A skips paths outside it), file
# modes ignored (a chmod +x on a tracked file would not show) and line-ending conversion (a CR-only rewrite would
# not show). Each is accepted only with the value that keeps Git seeing every change.
_SEEN = {'core.sparsecheckout': False, 'core.sparsecheckoutcone': False, 'index.sparse': False,
         'core.filemode': True, 'core.autocrlf': False}
# A remote helper that runs a command (ext::) or talks over file descriptors (fd::).
_HELPER_URL = re.compile(r'(?<![a-z0-9+-])(ext|fd)::', re.IGNORECASE)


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
        key, newline, value = entry.decode('utf-8', 'replace').partition('\n')
        key = key.lower()
        name = stage.printable(_QUERY_SECRET.sub('://<url>?<redacted>=', _USERINFO.sub('<url>@', key)))
        if _USERINFO.search(key) or _USERINFO.search(value):
            return '%s carries user information in a URL (a token or password)' % name
        if _QUERY_SECRET.search(key) or _QUERY_SECRET.search(value):
            return '%s carries a query string in a URL (it may hold a credential)' % name
        if not key:
            continue
        if key.split('.', 1)[0] not in _SECTIONS:
            return ('%s is in a configuration section shell mode does not accept (it may name a program, include '
                    'another file or hold a credential)' % name)
        if _NAMED.search(key.rsplit('.', 1)[-1]) or _KEYS.fullmatch(key):
            return '%s names a program, a proxy, a helper, a driver, a lazy fetch or a secret' % name
        if _HELPER_URL.search(key) or _HELPER_URL.search(value):
            return '%s names a remote helper that runs a command (ext:: or fd::)' % name
        if key in _SEEN and _boolean(value if newline else 'true') is not _SEEN[key]:
            return '%s would hide changes from the reviewed diff (sparse checkout, file modes or line endings)' % name
    return None


def _boolean(value):
    """Git's boolean spelling as True or False, None for anything else (such as autocrlf=input)."""
    value = value.strip().lower()
    return True if value in ('true', 'yes', 'on', '1') else False if value in ('false', 'no', 'off', '0', '') else None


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
        if _OID.fullmatch(base.encode('ascii', 'replace')):
            _refuse_submodules(root, home, base)
        status = _git(['status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignore-submodules=all'],
                      root, home).stdout
        if status:
            raise Error('--worktree has uncommitted or untracked changes; commit or stash them first so the '
                        'job diff holds only the agent\'s changes')
    if not _OID.fullmatch(base.encode('ascii', 'replace')):
        raise Error('--worktree has no commit at HEAD')
    return {'root': root, 'git_dirs': sorted({git_dir, common}), 'base_commit': base,
            'repository': os.path.realpath(r5_allow.repository(root)),
            'extra_deny': tuple(dict.fromkeys((*config.load_extra_deny(root), *workspace.EDIT_DENY)))}


def _refuse_submodules(root, home, base):
    """Shell mode does not take repositories with submodules: Git would run a second Git inside each one, with
    that repository's own configuration (filters, hooks) on the host."""
    listing = _git(['ls-tree', '-r', '-z', '--full-tree', base], root, home).stdout
    for entry in listing.split(b'\0'):
        meta, _, path = entry.partition(b'\t')
        name = path.decode('utf-8', 'surrogateescape')
        if meta.startswith(b'160000 ') or name == '.gitmodules' or name.endswith('/.gitmodules'):
            raise Error('the repository has submodules (%s); shell mode accepts only repositories without them'
                        % stage.printable(name))


def _repository_config(root, home):
    """The configuration Git reads for this worktree, without the bridge's own command-line settings."""
    parts = _git(['config', '--list', '-z', '--show-scope'], root, home).stdout.split(b'\0')
    return b'\0'.join(entry for scope, entry in zip(parts[0::2], parts[1::2]) if scope != b'command')


def _check_config(root, home):
    refusal = _config_refusal(_repository_config(root, home))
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


def prescan(root, before):
    """Refusals found without running Git: nested repositories new or changed since `before`."""
    return worktree_scan.nested_git(before, snapshot(root))


def nested_repositories(snapshot_value):
    """Nested `.git` entries in a snapshot (the worktree's own top-level `.git` excepted)."""
    return worktree_scan.nested_git({}, {rel: value for rel, value in snapshot_value.items() if rel != '.git'})


def scan(root, base_commit, before, exported, extra_deny=()):
    """Compare the whole worktree (ignored paths included) with the `before` snapshot. Returns {'refused': [...],
    'reported': [...], 'reported_total': n}: what the Git export did not cover, refused or only reported."""
    after = snapshot(root)
    exported = set(exported or ())
    base_paths = tracked(root, base_commit)
    for rel in list(base_paths):
        parts = rel.split('/')
        base_paths.update('/'.join(parts[:end]) for end in range(1, len(parts)))
    covered = set(exported)
    for rel in exported:
        parts = rel.split('/')
        covered.update('/'.join(parts[:end]) for end in range(1, len(parts)))
    # A path tracked at the base counts as covered only while its type and mode are unchanged: a change Git did not
    # export (a mode it was told to ignore, a path outside a sparse checkout) is then scanned like any other.
    covered.update(rel for rel in base_paths
                   if rel in before and rel in after and before[rel][:2] == after[rel][:2])
    deny = tuple(dict.fromkeys((*extra_deny, *workspace.EDIT_DENY)))
    refused, reported, total = worktree_scan.changes(before, after, covered, deny)
    return {'refused': refused, 'reported': reported, 'reported_total': total}
