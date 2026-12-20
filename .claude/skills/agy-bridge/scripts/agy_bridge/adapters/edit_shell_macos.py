"""macOS Seatbelt policy for shell mode: AGY runs commands with its working directory in an existing git worktree.

Pure argv and policy builders, beside adapters/edit_macos.py (the snapshot mode). The policy is default-deny like
the snapshot agent policy and adds what a shell needs: process creation, execution of an allow-listed toolchain
(by default only the operating system tools and the system Git; the owner adds more in ~/.agy-bridge/shell.json or
with --toolchain), read-only access to the worktree's Git directories and to owner-named read-only paths, and writes
only to the worktree and the dedicated profile. Denials come last so no allowance can widen them: private home
folders and files, secret-shaped files (.env*, *.env, private keys) anywhere, writes to Git metadata and to agent
customization files, credential tools (security, ssh, Git credential helpers and HTTP transports), and every
host Unix socket except those in the worktree and the profile and name resolution.
"""
from __future__ import annotations

import os
import re

from ..core import config
from . import edit_macos

# Built-in toolchain: operating system tools and the system Git (on macOS /usr/bin/git runs the Command Line Tools
# or Xcode copy). Everything else is configuration. Never a home folder.
DEFAULT_TOOLCHAIN = ('/usr/bin', '/bin', '/usr/sbin', '/sbin', '/usr/libexec', '/Library/Developer/CommandLineTools',
                     '/Applications/Xcode.app/Contents/Developer')
# Programs that reach credentials, other users or the login session. A deny beats every toolchain allowance.
DENIED_TOOLS = ('/usr/bin/security', '/usr/bin/ssh', '/usr/bin/scp', '/usr/bin/sftp', '/usr/bin/ssh-add',
                '/usr/bin/ssh-agent', '/usr/bin/ssh-keygen', '/usr/bin/ssh-keyscan', '/usr/bin/osascript',
                '/usr/bin/open', '/usr/bin/sudo', '/usr/bin/su', '/usr/bin/login', '/bin/launchctl',
                '/usr/bin/sandbox-exec', '/usr/bin/dscl', '/usr/sbin/sshd')
# Git transports and credential helpers by file name, wherever they are installed.
DENIED_TOOL_NAMES = r'/(git-credential-[^/]*|git-remote-https?|git-remote-ftps?|git-remote-ext|ssh)$'
# Private files under each real home beside edit_macos.PRIVATE_HOME_FOLDERS (default-deny hides them already;
# these denials win even when a configured path would contain them).
PRIVATE_HOME_FILES = ('.npmrc', '.pypirc', '.gitconfig', '.git-credentials', '.netrc', '.pgpass', '.zsh_history',
                      '.bash_history', '.agy-bridge', 'Library/Group Containers', 'Library/Containers',
                      'Library/Mail', 'Library/Messages', 'Library/Safari')
# Secret-shaped files anywhere (read and write), case-insensitive: .env, .env.local, .envrc, prod.env, npmrc,
# private keys and credential files. A folder named like this (a `.env` folder) is covered with its content.
SECRET_ANYWHERE = (r'(^|/)[.][eE][nN][vV][^/]*(/|$)', r'[^/][.][eE][nN][vV]$', r'(^|/)[.]?[nN][pP][mM][rR][cC]$',
                   r'(^|/)(id_rsa|id_dsa|id_ecdsa|id_ed25519)[^/]*$', r'(^|/)[.](netrc|pypirc|git-credentials)$',
                   # Common credential files of other tools; other names stay readable (see THREAT_MODEL.md).
                   r'(^|/)[cC]redentials[^/]*[.]json$', r'[.]tfvars([.]json)?$', r'[.]tfstate([.][^/]*)?$',
                   r'(^|/)[.]dev[.]vars$', r'(^|/)[.]vault-token$', r'(^|/)[.]secrets?(/|$)')
# Key and certificate files where people keep their own (homes, temp, volumes); system CA bundles stay readable.
SECRET_USER_AREAS = (r'^(/Users|/home|/private/tmp|/private/var/folders|/Volumes)/.*'
                     r'[.]([pP][eE][mM]|[kK][eE][yY]|[pP]12|[pP][fF][xX]|[pP]8|keychain|keychain-db)$')
# The only host Unix socket outside the worktree and the profile the shell may connect to (name resolution).
SYSTEM_SOCKETS = ('/private/var/run/mDNSResponder',)
_REGEX_UNSAFE = re.compile(r'[\[\]^$"\\\x00-\x1f]')


def regex_literal(path, fold_case=False):
    """An SBPL regex fragment matching `path` literally (metacharacters as one-character classes)."""
    if _REGEX_UNSAFE.search(path):
        raise config.UsageError('sandbox path for a pattern must be free of [ ] ^ $ quotes and controls')
    out = []
    for char in path:
        if char in '.|()*+?{}':
            out.append('[%s]' % char)
        elif fold_case and char.lower() != char.upper():
            out.append('[%s%s]' % (char.lower(), char.upper()))
        else:
            out.append(char)
    return ''.join(out)


def _rule(action, filters):
    return '(%s %s)' % (action, ' '.join(filters))


def _subpaths(paths):
    return ['(subpath %s)' % edit_macos.quote(path) for path in paths]


def toolchain_roots(extra=()):
    """Existing built-in toolchain roots plus the validated configured ones, each as given and resolved."""
    found = []
    for root in [path for path in DEFAULT_TOOLCHAIN if os.path.isdir(path)] + list(extra):
        for value in (os.path.abspath(root), os.path.realpath(root)):
            if value not in found:
                found.append(value)
    return found


def _denials(worktree, profile, homes, edit_deny):
    quote = edit_macos.quote
    rules = ['(deny process-exec %s)' % ' '.join('(literal %s)' % quote(tool) for tool in DENIED_TOOLS),
             '(deny process-exec (regex #"%s"))' % DENIED_TOOL_NAMES]
    inside = '^%s/(.*/)?' % regex_literal(worktree)
    # Git metadata at any depth (the worktree's .git file, a nested repository) and agent customization files.
    rules.append('(deny file-write* (regex #"%s[.][gG][iI][tT](/|$)"))' % inside)
    # One rule per name: SBPL refuses very long string literals.
    for name in edit_deny:
        rules.append('(deny file-write* (regex #"%s%s(/|$)"))' % (inside, regex_literal(name, fold_case=True)))
    for pattern in SECRET_ANYWHERE + (SECRET_USER_AREAS,):
        rules.append('(deny file-read* file-write* (regex #"%s"))' % pattern)
    for home in homes:
        for name in PRIVATE_HOME_FILES:
            target = quote(os.path.join(home, name))
            rules.append('(deny file-read* file-write* (literal %s) (subpath %s))' % (target, target))
    # Unix sockets: none by default (ssh-agent, launchd, databases, editors' helpers), then only those the shell's
    # own test runners and dev servers create in the worktree or the profile, and name resolution.
    rules += ['(deny network-outbound (remote unix-socket))', '(deny network-bind (local unix-socket))']
    own = ['(path-regex #"^%s/")' % regex_literal(path) for path in (worktree, profile)]
    rules.append('(allow network-outbound %s)' % ' '.join(
        ['(remote unix-socket %s)' % item for item in own] +
        ['(remote unix-socket (path-literal %s))' % quote(path) for path in SYSTEM_SOCKETS]))
    rules.append('(allow network-bind %s)' % ' '.join('(local unix-socket %s)' % item for item in own))
    return rules


def shell_policy(agy, *, worktree, profile, git_dirs, homes, toolchain=(), read_only=(), edit_deny=(), marker=None,
                 worktree_exec=False):
    """The default-deny SBPL for one AGY process with a shell. Every path must be a validated real path.

    Programs run only from the toolchain (read-only paths are read, never run or mapped as code). The writable
    worktree is executable only with
    `worktree_exec` (owner opt-in): a program written by the agent there or in the profile never runs by default,
    and scripts run through their interpreter (`bash x.sh`, `node x.js`). `marker` is an existing file only this
    job's processes may stat; the bridge finds and stops every process of the job by it (sandbox_check)."""
    homes = sorted(set(homes) | {os.path.realpath(home) for home in homes})
    tools = toolchain_roots(toolchain)
    quote = edit_macos.quote
    rules = ['(version 1)', '(deny default)',
             '(allow process-info* (target same-sandbox))', '(allow signal (target same-sandbox))',
             '(allow sysctl-read)', '(allow network*)', '(allow process-fork)', '(allow pseudo-tty)',
             '(allow mach-lookup (global-name "com.apple.system.logger") (global-name "com.apple.trustd.agent"))',
             _rule('allow process-exec', ['(literal %s)' % quote(agy)] + _subpaths(
                 (*tools, *((worktree,) if worktree_exec else ())))),
             '(allow file-read* file-map-executable (literal %s))' % quote(agy)]
    rules.append(_rule('allow file-read* file-map-executable', _subpaths(edit_macos.SYSTEM_READ + tuple(tools))))
    rules.append(_rule('allow file-read*', ['(literal %s)' % quote(path) for path in edit_macos.SYSTEM_LITERALS]))
    ancestors = edit_macos._ancestors((agy, worktree, profile, *git_dirs, *tools, *read_only))
    rules.append(_rule('allow file-read-metadata', ['(literal %s)' % quote(path) for path in ancestors]))
    if git_dirs or read_only:
        rules.append(_rule('allow file-read*', _subpaths(tuple(git_dirs) + tuple(read_only))))
    rules.append(_rule('allow file-read* file-write*', _subpaths((worktree, profile))))
    if worktree_exec:
        rules.append(_rule('allow file-map-executable', _subpaths((worktree,))))
    rules.append('(allow file-read* file-write* file-ioctl (literal "/dev/null") (literal "/dev/tty") '
                 '(literal "/dev/ptmx") (literal "/dev/stdin") (literal "/dev/stdout") (literal "/dev/stderr") '
                 '(regex #"^/dev/ttys[0-9]+$") (subpath "/dev/fd"))')
    rules += _denials(worktree, profile, homes, edit_deny)
    rules += edit_macos._home_denials(homes)
    if marker:
        rules.append('(allow file-read-metadata (literal %s))' % quote(marker))
    return '\n'.join(rules)


def shell_path(toolchain=()):
    """PATH for the shell: each configured toolchain's bin folder (or the folder itself), then the system tools."""
    entries = []
    for root in toolchain:
        candidate = os.path.join(root, 'bin')
        entries.append(candidate if os.path.isdir(candidate) else root)
    entries += edit_macos.SYSTEM_PATH.split(':')
    return ':'.join(dict.fromkeys(path for path in entries if os.path.isdir(path)))


def shell_environment(profile, temp, path):
    """NAME=VALUE words for /usr/bin/env. Git never prompts, reads no system or global config, takes no locks."""
    values = {'HOME': profile, 'PATH': path, 'LANG': 'C.UTF-8', 'TERM': 'dumb', 'USER': 'agy', 'LOGNAME': 'agy',
              'SHELL': '/bin/bash', 'TMPDIR': temp + '/', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
              'GIT_TERMINAL_PROMPT': '0', 'GIT_OPTIONAL_LOCKS': '0', 'GIT_ASKPASS': '/usr/bin/false',
              'SSH_ASKPASS': '/usr/bin/false', 'GIT_NO_LAZY_FETCH': '1', 'PYTHONDONTWRITEBYTECODE': '1'}
    return ['%s=%s' % item for item in values.items()]


def shell_command(agy, args, *, worktree, profile, git_dirs, homes, toolchain=(), read_only=(), edit_deny=(),
                  marker=None, worktree_exec=False):
    """Wrap the real AGY binary (or a stand-in) for shell mode; all paths are validated real paths."""
    temp = edit_macos._private_temp(profile)
    policy = shell_policy(agy, worktree=worktree, profile=profile, git_dirs=git_dirs, homes=homes,
                          toolchain=toolchain, read_only=read_only, edit_deny=edit_deny, marker=marker,
                          worktree_exec=worktree_exec)
    env = shell_environment(profile, temp, shell_path(toolchain))
    return [edit_macos.ENV, *env, edit_macos.SANDBOX_EXEC, '-p', policy, agy, *args]
