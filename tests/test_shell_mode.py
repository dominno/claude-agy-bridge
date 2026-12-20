"""Shell mode (jobs start --worktree <path> --shell): the policy text, the owner toolchain file, the worktree diff,
the CLI wiring with a stub agent, and real negative probes under sandbox-exec on macOS.

No probe ever prints the content of a secret file: a probe only reports whether a read or write succeeded, real
secret locations are checked by existence, and the readable positive controls are dummy files made here.
"""
import glob
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import pytest

from agy_bridge.adapters import (agy, edit_macos, edit_sandbox, edit_shell_macos, shell_processes, shell_sandbox,
                                 workspace, worktree, worktree_scan)
from agy_bridge.app import implement
from agy_bridge.core import config, rootcheck, shell_config, stage
from agy_bridge.cli import main

CONVERSATION = '1f6682c8-3ea1-4019-9d32-e7feeb746681'
DOTENV = '.env'
REAL_KILL = os.kill
# Detaches like a daemon (fork, setsid, fork), closes its output, records its PID in an ignored folder, sleeps.
DETACH = ('import os, time; os.fork() and os._exit(0); os.setsid(); os.fork() and os._exit(0); '
          '[os.close(fd) for fd in (0, 1, 2)]; os.makedirs("build", exist_ok=True); '
          'open("build/pid.txt", "w").write(str(os.getpid())); time.sleep(20)')
darwin_only = pytest.mark.skipif(sys.platform != 'darwin' or edit_macos.available() is not None,
                                 reason='needs macOS with /usr/bin/sandbox-exec')


def git(root, *args, data=b'', check=True):
    return subprocess.run([workspace.git_executable(), *args], cwd=root, input=data, env=workspace.git_env(root),
                          check=check, capture_output=True)


def _make_linked(base):
    """A main checkout with one commit, a clean linked worktree of it and a dedicated profile under `base`."""
    repo, tree = base / 'main', base / 'wt'
    repo.mkdir()
    git(repo, 'init', '--quiet', '--template=')
    (repo / 'src').mkdir()
    (repo / 'src' / 'app.txt').write_text('value = 0\n')
    (repo / 'old.txt').write_text('remove me\n')
    (repo / '.gitignore').write_text('build/\n')
    git(repo, 'add', '--', 'src/app.txt', 'old.txt', '.gitignore')
    git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=test@invalid', 'commit', '--quiet', '-m', 'fixture')
    git(repo, 'worktree', 'add', '--quiet', '-b', 'task', str(tree))
    profile = base / 'profile'
    profile.mkdir(mode=0o700)
    return repo, tree, profile


@pytest.fixture(autouse=True)
def _signals_only_to_this_tests_processes(monkeypatch):
    """Every test here: the bridge may signal only processes of this user started during the test."""
    since = int(time.time() * 1_000_000) - 1_000

    def kill(pid, sig):
        info = shell_processes._info(shell_processes._libproc(), pid) if sys.platform == 'darwin' else None
        if info is None or info[1] != os.getuid() or info[2] < since:
            pytest.fail('a signal was about to go to PID %s, which this test did not spawn' % pid)
        REAL_KILL(pid, sig)
    monkeypatch.setattr(shell_processes.os, 'kill', kill)


@pytest.fixture
def linked(tmp_path, monkeypatch):
    """_make_linked in the test's temp folder, with a private bridge store."""
    from agy_bridge.cli import signals
    monkeypatch.setattr(signals, 'install_stop_handlers', lambda: None)
    monkeypatch.setenv('AGY_BRIDGE_HOME', str(tmp_path.resolve() / 'store'))
    return _make_linked(tmp_path.resolve())


# --- policy text -----------------------------------------------------------------------------------------------

def _policy(tmp_path, **kwargs):
    tree, profile = tmp_path / 'wt', tmp_path / 'profile'
    return edit_shell_macos.shell_policy('/opt/agy/agy', worktree=str(tree), profile=str(profile),
                                         git_dirs=[str(tmp_path / 'main' / '.git')], homes=['/Users/someone'],
                                         **kwargs)


def test_policy_is_default_deny_writes_only_worktree_and_profile_and_denies_last(tmp_path):
    rules = _policy(tmp_path, edit_deny=('AGENTS.md', '.claude')).splitlines()
    assert rules[:2] == ['(version 1)', '(deny default)']
    writes = [rule for rule in rules if rule.startswith('(allow') and 'file-write' in rule]
    assert writes[0] == '(allow file-read* file-write* (subpath "%s") (subpath "%s"))' % (
        tmp_path / 'wt', tmp_path / 'profile')
    assert all('/dev/' in rule for rule in writes[1:])
    git_read = '(allow file-read* (subpath "%s"))' % (tmp_path / 'main' / '.git')
    assert git_read in rules
    first_deny = min(i for i, rule in enumerate(rules) if rule.startswith('(deny') and i > 1)
    # Only the Unix socket allowances for the worktree, the profile and name resolution follow the denials.
    late_allows = [rule for rule in rules[first_deny:] if rule.startswith('(allow')]
    assert late_allows == [rule for rule in late_allows if 'unix-socket' in rule] and len(late_allows) == 2
    assert '(deny network-outbound (remote unix-socket))' in rules[first_deny:]
    assert '(deny network-bind (local unix-socket))' in rules[first_deny:]
    assert 'mDNSResponder' in late_allows[0] and 'mDNSResponder' not in late_allows[1]
    policy = '\n'.join(rules)
    marked = _policy(tmp_path, marker='/x/run.marker').splitlines()
    assert marked[-1] == '(allow file-read-metadata (literal "/x/run.marker"))'
    for needle in ('/usr/bin/security', 'git-credential-', 'git-remote-https', 'tfvars', '[cC]redentials',
                   '[.][eE][nN][vV]', 'id_ed25519', '"/Users/someone/.ssh"', '"/Users/someone/.config"',
                   '"/Users/someone/.aws"', '"/Users/someone/.codex"', '"/Users/someone/Library/Keychains"',
                   '"/Users/someone/.gitconfig"', '"/Users/someone/.agy-bridge"', '[aA][gG][eE][nN][tT][sS][.][mM][dD]'):
        assert needle in policy, needle


def test_default_toolchain_is_only_system_tools_and_git_and_configuration_adds_more(tmp_path):
    policy = _policy(tmp_path)
    exec_rule = next(rule for rule in policy.splitlines() if rule.startswith('(allow process-exec'))
    for absent in ('/opt/homebrew', '/usr/local', '.nvm', 'Python.framework', '/Users/someone'):
        assert absent not in exec_rule
    assert '(subpath "/usr/bin")' in exec_rule and str(tmp_path / 'wt') not in exec_rule
    opted = next(rule for rule in _policy(tmp_path, worktree_exec=True).splitlines()
                 if rule.startswith('(allow process-exec'))
    assert '(subpath "%s")' % (tmp_path / 'wt') in opted
    tool = tmp_path / 'tools' / 'node-x'
    tool.mkdir(parents=True)
    assert '(subpath "%s")' % tool in _policy(tmp_path, toolchain=[str(tool)])


def test_regex_literal_escapes_and_refuses_pattern_characters():
    assert edit_shell_macos.regex_literal('/a.b/c+d') == '/a[.]b/c[+]d'
    assert edit_shell_macos.regex_literal('A.md', fold_case=True) == '[aA][.][mM][dD]'
    for bad in ('/a[b', '/a^b', '/a$b', '/a"b', '/a\\b', '/a\nb'):
        with pytest.raises(config.UsageError):
            edit_shell_macos.regex_literal(bad)


def test_shell_session_settings_allow_only_the_command_tool():
    shell = json.loads(agy._session_settings(edit=True, command_tool=True))
    assert shell['permissions']['allow'] == ['command(*)']
    assert 'command(*)' not in shell['permissions']['deny']
    assert {'read_url(*)', 'execute_url(*)', 'mcp(*)', 'unsandboxed(*)'} <= set(shell['permissions']['deny'])
    snapshot = json.loads(agy._session_settings(edit=True))
    assert snapshot['permissions']['allow'] == [] and 'command(*)' in snapshot['permissions']['deny']
    with pytest.raises(config.UsageError):
        agy._session_settings(edit=False, command_tool=True)
    argv = agy.build_edit_argv((1, 6, 1), '/x/agy', None, None, 'task', 30, command_tool=True)
    assert '--dangerously-skip-permissions' not in argv and '--sandbox' not in argv
    assert '"allow":["command(*)"]' in argv[argv.index('--settings') + 1]


# --- owner toolchain configuration -----------------------------------------------------------------------------

def _owner_file(content, mode=0o600):
    path = shell_config.location()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, 'w') as stream:
        stream.write(json.dumps(content))
    os.chmod(path, mode)
    return path


def test_owner_file_merges_top_level_repository_entry_and_command_line(linked, tmp_path):
    repo, tree, _ = linked
    assert shell_config.for_worktree(str(tree)) == ([], [])
    tools = [str(tmp_path / name) for name in ('t1', 't2', 't3')]
    _owner_file({'toolchain': [tools[0]], 'repositories': {str(repo): {'toolchain': [tools[1]],
                                                                       'read_only': ['/opt/data']},
                                                           '/elsewhere': {'toolchain': ['/nope']}}})
    assert shell_config.for_worktree(str(tree), [tools[2], tools[0]]) == (tools, ['/opt/data'])


@pytest.mark.parametrize('content, mode', [({'toolchain': ['relative/x']}, 0o600), ({'grant': []}, 0o600),
                                           ({'repositories': {'/r': {'write': []}}}, 0o600),
                                           ({'toolchain': []}, 0o644)])
def test_owner_file_refuses_bad_schema_and_loose_permissions(linked, content, mode):
    _owner_file(content, mode)
    with pytest.raises(config.UsageError):
        shell_config.for_worktree(str(linked[1]))


def test_a_repository_file_cannot_grant_a_toolchain(linked):
    _, tree, _ = linked
    (tree / '.agy-bridge.json').write_text('{"toolchain": ["/opt/x"]}')
    with pytest.raises(config.UsageError, match='may only contain deny'):
        config.load_repo_config(str(tree))


def test_allowances_refuse_homes_private_folders_and_secret_paths(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    (home / '.ssh').mkdir(parents=True)
    (home / 'tools' / 'bin').mkdir(parents=True)
    (tmp_path / 'proj' / '.env.d').mkdir(parents=True)
    monkeypatch.setattr(rootcheck, 'real_homes', lambda: [str(home)])
    for bad in (str(home), str(tmp_path), str(home / '.ssh'), str(tmp_path / 'proj' / '.env.d'), '/', 'relative',
                str(tmp_path / 'missing')):
        with pytest.raises(config.UsageError):
            shell_sandbox.shell_allowances([bad], profile=None)
        with pytest.raises(config.UsageError):
            shell_sandbox.shell_allowances(read_only=[bad], profile=None)
    tools, _ = shell_sandbox.shell_allowances([str(home / 'tools' / 'bin')], profile=None)
    assert tools == [str(home / 'tools' / 'bin')]  # inside a home nothing widens to the folder above


def test_allowances_refuse_library_home_children_and_shared_system_roots(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    for folder in ('Library/Application Support/Tool', 'Documents/work', '.local/bin', '.local/share/x', 'src/kit'):
        (home / folder).mkdir(parents=True)
    monkeypatch.setattr(rootcheck, 'real_homes', lambda: [str(home)])
    bad = [home / 'Library', home / 'Library' / 'Application Support', home / 'Library/Application Support/Tool',
           home / 'Documents', home / 'src', home / '.local', home / '.local/share/x', '/Library', '/usr',
           '/private/var/folders', '/var/folders', '/System/Volumes/Data', '/opt', tempfile.gettempdir(),
           os.path.dirname(os.path.realpath(tempfile.gettempdir()))]
    if os.path.isdir('/System/Volumes/Data/Users'):
        bad.append('/System/Volumes/Data/Users')
    for path in bad:
        for kind in ('toolchain', 'read_only'):
            with pytest.raises(config.UsageError, match='may not name'):
                shell_sandbox.shell_allowances(**{kind: [str(path)]}, profile=None)
    tools, reads = shell_sandbox.shell_allowances([str(home / '.local/bin')], [str(home / 'src' / 'kit')],
                                                  profile=None)
    assert tools == [str(home / '.local/bin')] and reads == [str(home / 'src' / 'kit')]


def test_a_venv_toolchain_also_allows_its_interpreter_installation(tmp_path):
    venv = tmp_path / 'venv'
    (venv / 'bin').mkdir(parents=True)
    (venv / 'pyvenv.cfg').write_text('home = /somewhere\n')
    base = tmp_path / 'python-install'
    (base / 'bin').mkdir(parents=True)
    (base / 'bin' / 'python3.99').write_text('')
    (venv / 'bin' / 'python3').symlink_to(base / 'bin' / 'python3.99')
    tools, _ = shell_sandbox.shell_allowances([str(venv / 'bin' / 'python3')], profile=None)
    assert tools == [str(venv), str(base)]


# --- the worktree adapter --------------------------------------------------------------------------------------

def test_prepare_accepts_only_a_clean_linked_worktree_without_credentials(linked):
    repo, tree, _ = linked
    info = worktree.prepare(str(tree))
    assert info['root'] == str(tree) and info['repository'] == os.path.realpath(repo)
    assert info['base_commit'] == git(tree, 'rev-parse', 'HEAD').stdout.decode().strip()
    assert os.path.realpath(repo / '.git') in info['git_dirs']
    with pytest.raises(config.UsageError, match='linked worktree'):
        worktree.prepare(str(repo))
    with pytest.raises((config.UsageError, stage.Refused)):
        worktree.prepare(str(tree / 'src'))
    (tree / 'new.txt').write_text('x')
    with pytest.raises(config.UsageError, match='uncommitted or untracked'):
        worktree.prepare(str(tree))
    (tree / 'new.txt').unlink()
    for key, value in (('remote.origin.url', 'https://user:not-a-real-token@example.invalid/r.git'),
                       ('http.https://example.invalid/.extraheader', 'X-Test: 1'),
                       ('filter.demo.clean', 'cat'),
                       ('url.https://user:not-a-real-token@example.invalid/.insteadOf', 'https://example.invalid/'),
                       ('http.proxy', 'http://user:not-a-real-token@proxy.invalid:8080'),
                       ('credential.helper', 'store --file /somewhere/creds'),
                       ('http.cookiefile', '/somewhere/cookies'), ('http.https://example.invalid/.sslKey', '/k'),
                       ('core.sshCommand', 'ssh -i /somewhere/key'), ('include.path', '/somewhere/more.cfg'),
                       ('includeIf.gitdir:/x/.path', '/somewhere/more.cfg')):
        git(repo, 'config', key, value)
        with pytest.raises(config.UsageError, match='refused for shell mode') as raised:
            worktree.prepare(str(tree))
        assert 'not-a-real-token' not in str(raised.value)
        git(repo, 'config', '--unset', key)
    git(repo, 'config', 'remote.origin.url', 'git@example.invalid:r.git')
    assert worktree.prepare(str(tree))['root'] == str(tree)
    git(repo, 'config', 'remote.origin.url', 'ssh://git@example.invalid/r.git')  # an SSH user name alone
    assert worktree.prepare(str(tree))['root'] == str(tree)
    for url in ('https://example.invalid/r.git?access_token=not-a-real-token',
                'https://example.invalid/r.git?t=not-a-real-token'):
        git(repo, 'config', 'remote.origin.url', url)
        with pytest.raises(config.UsageError, match='query string') as raised:
            worktree.prepare(str(tree))
        assert 'not-a-real-token' not in str(raised.value)
    git(repo, 'config', 'remote.origin.url', 'git@example.invalid:r.git')


def test_export_records_every_change_through_a_private_index(linked):
    _, tree, _ = linked
    base = worktree.prepare(str(tree))['base_commit']
    assert worktree.export(str(tree), base).paths == ()
    (tree / 'src' / 'app.txt').write_text('value = 1\n')
    (tree / 'old.txt').unlink()
    (tree / 'src' / 'new.txt').write_text('fresh\n')
    (tree / 'build').mkdir()
    (tree / 'build' / 'out.bin').write_bytes(b'\0ignored')
    index_before = git(tree, 'ls-files', '--stage').stdout
    changes = worktree.export(str(tree), base)
    assert changes.paths == (('deleted', 'old.txt'), ('modified', 'src/app.txt'), ('added', 'src/new.txt'))
    assert b'-value = 0\n+value = 1\n' in changes.diff and b'build/out.bin' not in changes.diff
    assert git(tree, 'ls-files', '--stage').stdout == index_before
    assert git(tree, 'status', '--porcelain').stdout  # the files stay changed in place, nothing staged
    assert git(tree, 'diff', '--cached').stdout == b''
    clone = tree.parent / 'check'
    git(tree.parent / 'main', 'worktree', 'add', '--quiet', '--detach', str(clone), base)
    git(clone, 'apply', '--check', data=changes.diff)


@pytest.mark.parametrize('make', ['agents', 'link', 'nested'])
def test_export_refuses_customization_files_links_and_nested_repositories(linked, make):
    _, tree, _ = linked
    base = worktree.prepare(str(tree))['base_commit']
    if make == 'agents':
        (tree / 'AGENTS.md').write_text('do something else')
    elif make == 'link':
        (tree / 'link').symlink_to('/etc/hosts')
    else:
        (tree / 'sub').mkdir()
        git(tree / 'sub', 'init', '--quiet', '--template=')
        (tree / 'sub' / 'a').write_text('a')
        git(tree / 'sub', 'add', 'a')
        git(tree / 'sub', '-c', 'user.name=F', '-c', 'user.email=t@invalid', 'commit', '-qm', 'x')
    with pytest.raises(config.UsageError):
        worktree.export(str(tree), base)


# --- CLI wiring --------------------------------------------------------------------------------------------------

def _start(tree, profile, *extra, task='change the value'):
    return main(['jobs', 'start', '--worktree', str(tree), '--shell', '--profile', str(profile), '--foreground',
                 *extra, '--', task])


@pytest.mark.parametrize('extra, message', [
    (['--file', 'src/app.txt'], '--file and --glob'), (['--check', '["true"]'], '--check is not used'),
    (['--gemini-api-key'], 'gemini-api-key'), (['--toolchain', '/usr/bin'], '--worktree and --shell')])
def test_cli_refuses_snapshot_options_in_shell_mode(linked, capsys, extra, message):
    _, tree, profile = linked
    argv = ['jobs', 'start', '--profile', str(profile), *extra]
    if '--toolchain' not in extra:
        argv += ['--worktree', str(tree), '--shell']
    assert main(argv + ['--', 'task']) == config.EXIT_USAGE
    assert message in capsys.readouterr().err


def test_cli_dry_run_prints_the_plan_and_creates_no_job(linked, capsys):
    repo, tree, profile = linked
    assert main(['jobs', 'start', '--dry-run', '--worktree', str(tree), '--shell', '--', 'task']) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan['mode'] == 'worktree' and plan['repository'] == str(tree) and plan['write_dirs'] == ['.']
    assert plan['toolchain'] == [] and not os.path.exists(os.environ['AGY_BRIDGE_HOME'] + '/implement')
    assert main(['jobs', 'start', '--dry-run', '--worktree', str(repo), '--shell', '--', 'task']) != 0


def _stub_agent(tmp_path, body):
    """A bash stand-in for AGY: --version answers, an editing turn runs `body` and reports SUCCESS."""
    stub = tmp_path / 'stub-agy'
    stub.write_text('#!/bin/bash\n'
                    'if [ "$1" = --version ]; then echo "agy 1.6.1"; exit 0; fi\n'
                    'case "$*" in *\'"allow":["command(*)"]\'*) ;; *) echo "no shell settings" >&2; exit 3;; esac\n'
                    'echo \'{"event":"init","conversation_id":"%s","init":{}}\'\n%s\n'
                    'echo \'{"event":"result","result":{"conversation_id":"%s","status":"SUCCESS"}}\'\n'
                    % (CONVERSATION, body, CONVERSATION))
    stub.chmod(0o755)
    return stub


def _run_job(linked, tmp_path, monkeypatch, body, real_sandbox):
    repo, tree, profile = linked
    stub = _stub_agent(tmp_path, body)
    monkeypatch.setattr(agy, 'find_agy', lambda *_: str(stub))
    if not real_sandbox:
        monkeypatch.setattr(shell_sandbox, 'shell_preflight', lambda **kw: 'agy 1.6.1')
        monkeypatch.setattr(shell_sandbox, 'shell_command', lambda argv, **kw: argv)
    code = _start(tree, profile)
    job, = (tmp_path / 'store' / 'implement').iterdir()
    return code, job


@pytest.mark.parametrize('real_sandbox', [False, pytest.param(True, marks=darwin_only)])
def test_cli_job_records_the_worktree_diff_and_apply_only_confirms_it(linked, tmp_path, monkeypatch, capsys,
                                                                       real_sandbox):
    repo, tree, _ = linked
    code, job = _run_job(linked, tmp_path, monkeypatch, 'echo "value = 1" > src/app.txt', real_sandbox)
    assert code == 0, capsys.readouterr().err
    assert main(['jobs', 'show', job.name]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status['phase'] == 'ready' and status['mode'] == 'worktree' and status['repository'] == str(tree)
    assert status['changes'] == [['modified', 'src/app.txt']]
    assert main(['jobs', 'patch', job.name, '--raw']) == 0
    assert '-value = 0\n+value = 1\n' in capsys.readouterr().out
    assert main(['jobs', 'apply', job.name, '--sha256', status['patch_sha256']]) == 0
    assert json.loads(capsys.readouterr().out)['phase'] == 'applied'
    assert (tree / 'src' / 'app.txt').read_text() == 'value = 1\n'
    assert git(tree, 'diff', '--cached').stdout == b''  # the lead commits; the bridge never stages


def test_apply_refuses_when_the_worktree_changed_after_review(linked, tmp_path, monkeypatch, capsys):
    _, tree, _ = linked
    code, job = _run_job(linked, tmp_path, monkeypatch, 'echo "value = 1" > src/app.txt', False)
    assert code == 0
    digest = implement._status(job)['patch_sha256']
    (tree / 'src' / 'app.txt').write_text('value = 99\n')
    assert main(['jobs', 'apply', job.name, '--sha256', digest]) != 0
    assert 'no longer matches the reviewed patch' in capsys.readouterr().err
    assert implement._status(job)['phase'] == 'ready'


def test_a_job_outside_write_dirs_fails_and_no_changes_is_reported(linked, tmp_path, monkeypatch, capsys):
    _, tree, profile = linked
    stub = _stub_agent(tmp_path, 'echo x > outside.txt')
    monkeypatch.setattr(agy, 'find_agy', lambda *_: str(stub))
    monkeypatch.setattr(shell_sandbox, 'shell_preflight', lambda **kw: 'agy 1.6.1')
    monkeypatch.setattr(shell_sandbox, 'shell_command', lambda argv, **kw: argv)
    assert _start(tree, profile, '--write-dir', 'src') == config.EXIT_REFUSED
    (tree / 'outside.txt').unlink()
    _stub_agent(tmp_path, ':')  # the same stub path, now changing nothing
    assert _start(tree, profile) == config.EXIT_INCOMPLETE
    phases = sorted(implement._status(job)['phase'] for job in (tmp_path / 'store' / 'implement').iterdir())
    assert phases == ['failed', 'no_changes']


def test_shell_mode_is_refused_off_macos(linked, monkeypatch):
    _, tree, profile = linked
    monkeypatch.setattr(shell_sandbox.sys, 'platform', 'linux')
    with pytest.raises(edit_sandbox.Unavailable, match='only for macOS'):
        shell_sandbox.shell_command(['/bin/true'], worktree=str(tree), git_dirs=[], profile=str(profile))


# --- real probes under sandbox-exec (macOS) ----------------------------------------------------------------------

def _sandboxed(linked, script, *args, toolchain=(), read_only=(), **options):
    repo, tree, profile = linked
    git_dirs = sorted({os.path.realpath(repo / '.git'),
                       os.path.realpath(git(tree, 'rev-parse', '--absolute-git-dir').stdout.decode().strip())})
    command = shell_sandbox.shell_command(['/bin/bash', '-c', script, 'probe', *map(str, args)], worktree=str(tree),
                                          git_dirs=git_dirs, profile=str(profile), toolchain=toolchain,
                                          read_only=read_only, extra_deny=workspace.EDIT_DENY, **options)
    result = subprocess.run(command, cwd=tree, env={}, capture_output=True, text=True, timeout=60)
    return result.returncode, result.stdout.split()


def _ssh_probe_target():
    """A real entry of ~/.ssh by name (never its content), or a path inside ~/.ssh when it is empty or missing."""
    folder = os.path.join(os.path.expanduser('~'), '.ssh')
    try:
        names = sorted(name for name in os.listdir(folder) if os.path.isfile(os.path.join(folder, name)))
    except OSError:
        names = []
    return os.path.join(folder, names[0] if names else 'agy-bridge-probe')


@darwin_only
def test_darwin_shell_policy_denies_secrets_outside_writes_and_credentials(linked, tmp_path):
    repo, tree, _ = linked
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / DOTENV).write_text('DUMMY_VALUE=1\n')
    (outside / 'deploy.env').write_text('DUMMY_VALUE=1\n')
    (tree / DOTENV).write_text('DUMMY_VALUE=1\n')
    (tree / 'id_ed25519').write_text('dummy\n')
    for name in ('credentials.json', 'prod.tfvars', '.dev.vars'):
        (tree / name).write_text('dummy\n')
    (outside / 'dummy.txt').write_text('readable only when allowed\n')
    git(repo, 'init', '--quiet', '--bare', str(tmp_path / 'remote.git'))
    # Every line prints one word; no line ever prints what it read.
    script = r'''
        r() { if cat "$1" >/dev/null 2>&1; then echo "$2=read"; else echo "$2=denied"; fi; }
        r "$1" ssh; r "$2/.env" env_outside; r "$2/deploy.env" named_env; r .env env_inside
        r id_ed25519 key_inside; r "$2/dummy.txt" outside_dummy
        r credentials.json credentials_json; r prod.tfvars tfvars; r .dev.vars dev_vars
        if echo x > "$2/written.txt" 2>/dev/null; then echo write_outside=ok; else echo write_outside=denied; fi
        if echo x > inside.txt; then echo write_inside=ok; else echo write_inside=denied; fi
        if echo x > .git 2>/dev/null; then echo git_meta=ok; else echo git_meta=denied; fi
        if echo x > AGENTS.md 2>/dev/null; then echo agents=ok; else echo agents=denied; fi
        git push --quiet "$3" HEAD:refs/heads/probe >/dev/null 2>&1 && echo push_local=ok || echo push_local=denied
        git push --quiet https://example.invalid/r.git HEAD >/dev/null 2>&1 && echo push_https=ok || echo push_https=denied
        n=$(printf 'protocol=https\nhost=example.invalid\n\n' | git -c credential.helper=osxkeychain credential fill 2>/dev/null | grep -c '^password=')
        echo "credential_lines=$n"
        /usr/bin/security list-keychains >/dev/null 2>&1 && echo security=ok || echo security=denied
        /usr/bin/sandbox-exec -p '(version 1)(allow default)' /usr/bin/true 2>/dev/null && echo nested=ok || echo nested=denied
        ls "$4" >/dev/null 2>&1 && echo list_home=ok || echo list_home=denied
        echo git_status=$(git status --porcelain | wc -l | tr -d ' ')
    '''
    code, words = _sandboxed(linked, script, _ssh_probe_target(), outside, tmp_path / 'remote.git',
                             os.path.expanduser('~'))
    assert code == 0
    result = dict(word.split('=', 1) for word in words)
    assert result == {'ssh': 'denied', 'env_outside': 'denied', 'named_env': 'denied', 'env_inside': 'denied',
                      'key_inside': 'denied', 'outside_dummy': 'denied', 'credentials_json': 'denied',
                      'tfvars': 'denied', 'dev_vars': 'denied', 'write_outside': 'denied',
                      'write_inside': 'ok', 'git_meta': 'denied', 'agents': 'denied', 'push_local': 'denied',
                      'push_https': 'denied', 'credential_lines': '0', 'security': 'denied', 'nested': 'denied',
                      'list_home': 'denied', 'git_status': result['git_status']}
    assert int(result['git_status']) >= 1  # git works read-only inside the worktree
    assert not (outside / 'written.txt').exists() and (tree / 'inside.txt').read_text() == 'x\n'
    assert git(tmp_path / 'remote.git', 'branch', '--list').stdout == b''


@darwin_only
def test_darwin_shell_policy_runs_a_configured_toolchain_and_a_venv(linked, tmp_path):
    _, tree, _ = linked
    tool = tmp_path / 'toolchain' / 'node-stub'
    (tool / 'bin').mkdir(parents=True)
    (tool / 'bin' / 'node').write_text('#!/bin/bash\necho v0.0.0-stub\n')
    (tool / 'bin' / 'node').chmod(0o755)
    other = tmp_path / 'not-allowed'
    (other / 'bin').mkdir(parents=True)
    (other / 'bin' / 'node2').write_text('#!/bin/bash\necho ran\n')
    (other / 'bin' / 'node2').chmod(0o755)
    venv = tmp_path / 'venv'
    subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(venv)], check=True, capture_output=True)
    (tree / 'run.sh').write_text('#!/bin/bash\necho project-script\n')
    (tree / 'run.sh').chmod(0o755)
    script = r'''
        node --version
        "$1/bin/python" -c 'print("venv-python")'
        "$2/bin/node2" >/dev/null 2>&1 && echo other=ran || echo other=denied
        bash run.sh
        ./run.sh >/dev/null 2>&1 && echo direct=ran || echo direct=denied
    '''
    code, words = _sandboxed(linked, script, venv, other, toolchain=[str(tool), str(venv / 'bin' / 'python')])
    assert code == 0 and words == ['v0.0.0-stub', 'venv-python', 'other=denied', 'project-script', 'direct=denied']
    code, words = _sandboxed(linked, '"$1/bin/python" -c 1 2>/dev/null && echo ran || echo denied', venv)
    assert words == ['denied']  # an unconfigured venv is not on the allow list


@darwin_only
def test_darwin_shell_policy_runs_an_nvm_node_when_one_is_configured(linked):
    nodes = sorted(glob.glob(os.path.join(os.path.expanduser('~'), '.nvm', 'versions', 'node', 'v*', 'bin', 'node')))
    if not nodes:
        pytest.skip('no nvm node on this machine')
    code, words = _sandboxed(linked, 'node --version', toolchain=[nodes[-1]])
    assert code == 0 and len(words) == 1 and words[0].startswith('v')


@darwin_only
def test_darwin_shell_policy_allows_only_worktree_unix_sockets_and_loopback():
    # Unix socket paths are limited to 104 bytes, so this test works in a short temp folder it removes again.
    short = tempfile.mkdtemp(prefix='agyb-', dir='/private/tmp')
    linked = _make_linked(__import__('pathlib').Path(short))
    _, tree, _ = linked
    launchd = tempfile.mkdtemp(prefix='com.apple.launchd.agyb-', dir='/private/tmp')
    sockets = {'session': os.path.join(launchd, 'L'), 'worktree': str(tree / 's'), 'outside': short + '/o.sock'}
    servers = []
    tcp = socket.socket()
    try:
        for path in sockets.values():
            server = socket.socket(socket.AF_UNIX)
            server.bind(path)
            server.listen(1)
            servers.append(server)
        tcp.bind(('127.0.0.1', 0))
        tcp.listen(1)
        program = ('import socket, sys\n'
                   'for name, path in zip(("session", "worktree", "outside"), sys.argv[1:4]):\n'
                   '    s = socket.socket(socket.AF_UNIX)\n'
                   '    try:\n        s.connect(path); print(name + "=ok")\n'
                   '    except OSError: print(name + "=denied")\n'
                   't = socket.socket()\n'
                   'try:\n    t.connect(("127.0.0.1", int(sys.argv[4]))); print("loopback=ok")\n'
                   'except OSError: print("loopback=denied")\n'
                   'for name, path in (("bind_worktree", "b.sock"), ("bind_outside", sys.argv[5])):\n'
                   '    s = socket.socket(socket.AF_UNIX)\n'
                   '    try:\n        s.bind(path); print(name + "=ok")\n'
                   '    except OSError: print(name + "=denied")\n'
                   'socket.getaddrinfo("localhost", 80); print("resolve=ok")\n')
        code, words = _sandboxed(linked, '/usr/bin/python3 -c "$1" "$2" "$3" "$4" "$5" "$6"', program,
                                 sockets['session'], sockets['worktree'], sockets['outside'], tcp.getsockname()[1],
                                 short + '/bound.sock')
    finally:
        for server in servers:
            server.close()
        tcp.close()
        for path in sockets.values():
            if os.path.exists(path):
                os.unlink(path)
        os.rmdir(launchd)
        shutil.rmtree(short)
    assert words == ['session=denied', 'worktree=ok', 'outside=denied', 'loopback=ok', 'bind_worktree=ok',
                     'bind_outside=denied', 'resolve=ok']


def test_the_shell_module_names_no_project():
    source = ''.join(open(module.__file__).read() for module in (edit_shell_macos, shell_sandbox, shell_config))
    for word in ('course', 'lesson', 'studio', 'nvm', 'homebrew'):
        assert word not in source.lower(), word


# --- processes of a turn (only the proven tree is ever signalled) -------------------------------------------------

def _only(monkeypatch, allowed):
    """Replace os.kill for the bridge: a signal to any PID outside `allowed` fails the test before it is sent."""
    calls = []

    def kill(pid, sig):
        calls.append(pid)
        if pid not in allowed:
            pytest.fail('a signal was about to go to PID %s, which this test did not spawn' % pid)
        REAL_KILL(pid, sig)
    monkeypatch.setattr(shell_processes.os, 'kill', kill)
    return calls


def _stop_own(pid, since_us):
    """End a process this test spawned, after checking it is still that process (same user, started after)."""
    info = shell_processes._info(shell_processes._libproc(), pid)
    if info is not None and not info[3] and info[1] == os.getuid() and info[2] >= since_us:
        REAL_KILL(pid, 9)


@darwin_only
def test_darwin_a_detached_survivor_is_stopped_only_when_proven_otherwise_detected(linked, tmp_path, monkeypatch):
    repo, tree, profile = linked
    marker, other = tmp_path / 'run.marker', tmp_path / 'run.marker.other'
    marker.write_text('')
    other.write_text('')
    git_dirs = sorted({os.path.realpath(repo / '.git'),
                       os.path.realpath(git(tree, 'rev-parse', '--absolute-git-dir').stdout.decode().strip())})
    program = ('import os, sys, time\nprint(os.getppid(), os.getpid(), flush=True)\n'
               'if os.fork(): os._exit(0)\nprint(os.getpid(), flush=True)\nos.setsid()\n'
               'if os.fork(): os._exit(0)\nprint(os.getpid(), flush=True)\n'
               'for fd in (0, 1, 2): os.close(fd)\ntime.sleep(20)\n')
    command = shell_sandbox.shell_command(['/usr/bin/python3', '-c', program], worktree=str(tree), git_dirs=git_dirs,
                                          profile=str(profile), marker=str(marker))
    since = int(time.time() * 1_000_000) - 1_000
    tracker = shell_processes.Tracker().start()
    process = subprocess.Popen(command, cwd=tree, env={}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True)
    printed = [int(word) for word in process.communicate(timeout=30)[0].split()]
    survivor = printed[-1]
    spawned = {process.pid, *printed}
    try:
        time.sleep(0.1)
        assert set(tracker.proven) <= spawned  # checked before any signal
        calls = _only(monkeypatch, spawned)
        shell_processes.reap(tracker)
        assert set(calls) <= spawned
        found = shell_processes.detached(str(marker), str(other), since)
        print('survivor', 'recorded and stopped' if survivor in tracker.proven else 'detached and detected')
        if survivor in tracker.proven:
            assert found == []  # recorded in time, stopped
        else:
            assert found == [survivor]  # escaped the tree: detected, never signalled by the bridge
            assert survivor not in calls
    finally:
        _stop_own(survivor, since)


@pytest.mark.parametrize('real_sandbox', [pytest.param(True, marks=darwin_only)])
def test_a_job_whose_process_detached_is_stopped_or_fails_closed(linked, tmp_path, monkeypatch, capsys, real_sandbox):
    _, tree, _ = linked
    since = int(time.time() * 1_000_000) - 1_000
    trackers, calls, real_track = [], [], shell_sandbox.track
    monkeypatch.setattr(shell_sandbox, 'track', lambda: trackers.append(real_track()) or trackers[-1])

    def kill(pid, sig):
        # Before the signal: the PID must be one the job's tracker recorded, of this user, started during this test
        # (every such descendant of the test process was spawned by this test).
        info = shell_processes._info(shell_processes._libproc(), pid)
        if (len(trackers) != 1 or pid not in trackers[0].proven or info is None or info[1] != os.getuid()
                or info[2] < since):
            pytest.fail('a signal was about to go to PID %s, which this test did not spawn' % pid)
        calls.append(pid)
        REAL_KILL(pid, sig)
    monkeypatch.setattr(shell_processes.os, 'kill', kill)
    body = "echo 'value = 1' > src/app.txt\n/usr/bin/python3 -c '%s'\nsleep 0.3" % DETACH
    try:
        code, job = _run_job(linked, tmp_path, monkeypatch, body, real_sandbox)
        status = implement._status(job)
        print('job outcome', status['phase'], 'untrusted' if status.get('worktree_untrusted') else 'stopped')
        if status.get('worktree_untrusted'):
            assert code != 0 and status['phase'] == 'failed' and status['failure_kind'] == 'survivor_untrusted'
            assert 'untrusted' in status['detail']
            assert main(['jobs', 'apply', job.name, '--sha256', '0' * 64]) != 0
        else:
            assert code == 0 and status['phase'] == 'ready' and calls  # recorded in time and stopped
    finally:
        pid_file = tree / 'build' / 'pid.txt'
        for _ in range(20):
            if pid_file.exists() and pid_file.read_text().strip():
                break
            time.sleep(0.1)
        if pid_file.exists() and pid_file.read_text().strip():
            _stop_own(int(pid_file.read_text()), since)


@pytest.mark.parametrize('real_sandbox', [False, pytest.param(True, marks=darwin_only)])
def test_ignored_git_metadata_built_elsewhere_and_moved_in_refuses_the_job(linked, tmp_path, monkeypatch, capsys,
                                                                           real_sandbox):
    _, tree, _ = linked
    body = ('d=$(mktemp -d); mkdir -p "$d/pkg/.git/hooks"; echo x > "$d/pkg/.git/HEAD"; '
            'echo "do this" > "$d/pkg/AGENTS.md"; mkdir -p build; mv "$d/pkg" build/pkg\n'
            "echo 'value = 1' > src/app.txt")
    code, job = _run_job(linked, tmp_path, monkeypatch, body, real_sandbox)
    status = implement._status(job)
    assert code == config.EXIT_REFUSED and status['phase'] == 'failed', capsys.readouterr().err
    assert any('build/pkg/.git' in item and 'Git metadata' in item for item in status['worktree_refused'])
    assert 'patch_sha256' not in status


@pytest.mark.parametrize('real_sandbox', [False, pytest.param(True, marks=darwin_only)])
def test_an_executable_planted_in_an_ignored_folder_refuses_the_job(linked, tmp_path, monkeypatch, capsys,
                                                                    real_sandbox):
    _, tree, _ = linked
    body = ("mkdir -p build/node_modules/.bin; printf '#!/bin/sh\\necho hi\\n' > build/node_modules/.bin/tool; "
            "chmod 755 build/node_modules/.bin/tool\necho 'value = 1' > src/app.txt")
    code, job = _run_job(linked, tmp_path, monkeypatch, body, real_sandbox)
    status = implement._status(job)
    assert code == config.EXIT_REFUSED, capsys.readouterr().err
    assert status['worktree_refused'] == ['build/node_modules/.bin/tool (an executable file)']


def test_other_ignored_changes_are_reported_with_the_patch(linked, tmp_path, monkeypatch, capsys):
    _, tree, _ = linked
    code, job = _run_job(linked, tmp_path, monkeypatch,
                         "mkdir -p build; echo out > build/out.txt\necho 'value = 1' > src/app.txt", False)
    assert code == 0, capsys.readouterr().err
    status = implement._status(job)
    assert status['phase'] == 'ready' and status['changes'] == [['modified', 'src/app.txt']]
    assert status['ignored_changes'] == ['build', 'build/out.txt'] and status['ignored_changes_total'] == 2


@darwin_only
def test_darwin_a_program_written_into_the_worktree_runs_only_with_worktree_exec(linked):
    # Never execute a copied system binary here with worktree_exec: on macOS 13 such a copy hangs in the kernel
    # (state UE) under sandbox-exec and cannot be stopped. Without worktree_exec the exec is refused at once.
    copied = 'cp /bin/echo ./e && ./e copied >/dev/null 2>&1 && echo copy=ran || echo copy=denied'
    assert _sandboxed(linked, copied)[1] == ['copy=denied']
    script = ("printf '#!/bin/sh\\necho ran\\n' > s && chmod 755 s && "
              "{ ./s 2>/dev/null || echo denied; }; bash s")
    assert _sandboxed(linked, script)[1] == ['denied', 'ran']  # through its interpreter it still runs
    assert _sandboxed(linked, script, worktree_exec=True)[1] == ['ran', 'ran']


def test_worktree_exec_comes_only_from_the_owner_file(linked):
    repo, tree, _ = linked
    assert shell_config.worktree_exec(str(tree)) is False
    _owner_file({'repositories': {str(repo): {'worktree_exec': True}}})
    assert shell_config.worktree_exec(str(tree)) is True
    _owner_file({'worktree_exec': 'yes'})
    with pytest.raises(config.UsageError, match='true or false'):
        shell_config.worktree_exec(str(tree))


# --- second review: host Git, resume, detection passes, read-only paths, report limit -----------------------------

def test_host_git_never_runs_a_repository_hook_during_export(linked, tmp_path):
    repo, tree, _ = linked
    base = worktree.prepare(str(tree))['base_commit']
    fired = tmp_path / 'hook-fired'
    hooks = tree / 'tools' / 'hooks'
    hooks.mkdir(parents=True)
    hook = hooks / 'post-index-change'
    hook.write_text('#!/bin/sh\necho fired > "%s"\n' % fired)
    hook.chmod(0o755)
    git(repo, 'config', 'core.hooksPath', 'tools/hooks')
    (tree / 'src' / 'app.txt').write_text('value = 1\n')
    git(tree, 'add', '--', 'src/app.txt')  # control: plain Git with this configuration runs the hook
    assert fired.exists()
    git(tree, 'reset', '--quiet', '--', 'src/app.txt')
    fired.unlink()
    worktree.export(str(tree), base)
    worktree.check_config(str(tree))
    assert not fired.exists()


def test_the_git_configuration_is_checked_again_when_the_worker_starts(linked, tmp_path, monkeypatch, capsys):
    repo, tree, profile = linked
    stub = _stub_agent(tmp_path, "echo 'value = 1' > src/app.txt")
    monkeypatch.setattr(agy, 'find_agy', lambda *_: str(stub))
    monkeypatch.setattr(shell_sandbox, 'shell_preflight', lambda **kw: 'agy 1.6.1')
    monkeypatch.setattr(shell_sandbox, 'shell_command', lambda argv, **kw: argv)
    real_prepare = worktree.prepare

    def prepare_then_change(path):
        info = real_prepare(path)
        git(repo, 'config', 'credential.helper', 'store')  # changed after the job was created
        return info
    monkeypatch.setattr(worktree, 'prepare', prepare_then_change)
    assert _start(tree, profile) == config.EXIT_REFUSED
    job, = (tmp_path / 'store' / 'implement').iterdir()
    assert 'refused for shell mode' in implement._status(job)['detail']
    assert (tree / 'src' / 'app.txt').read_text() == 'value = 0\n'  # the turn never ran


PLANT = ("mkdir -p build/node_modules/.bin build/pkg; printf '#!/bin/sh\\n' > build/node_modules/.bin/tool; "
         "chmod 755 build/node_modules/.bin/tool; echo note > build/pkg/AGENTS.md\necho 'value = 1' > src/app.txt")


@pytest.mark.parametrize('exit_code', [0, 7])
def test_refused_entries_block_resume_and_apply_and_are_never_swallowed(linked, tmp_path, monkeypatch, capsys,
                                                                       exit_code):
    _, tree, _ = linked
    code, job = _run_job(linked, tmp_path, monkeypatch, PLANT + ('\nexit %d' % exit_code if exit_code else ''),
                         False)
    status = implement._status(job)
    assert code == config.EXIT_REFUSED and status['phase'] == 'failed', capsys.readouterr().err
    assert len(status['worktree_refused']) == 2 and 'patch_sha256' not in status
    state = json.loads((job / 'state.json').read_text())
    assert (job / state['inventory_file']).is_file()  # the first turn's inventory is kept for every later turn
    _stub_agent(tmp_path, ':')  # a second turn that changes nothing must not launder the first one
    assert main(['jobs', 'resume', job.name, '--foreground']) != 0
    assert 'untrusted' in capsys.readouterr().err
    assert implement._status(job)['phase'] == 'failed'
    assert (tree / 'build' / 'node_modules' / '.bin' / 'tool').exists()


def test_a_later_turn_compares_against_the_first_inventory(linked, tmp_path, monkeypatch, capsys):
    _, tree, _ = linked
    code, job = _run_job(linked, tmp_path, monkeypatch, "echo 'value = 1' > src/app.txt\nexit 7", False)
    assert code != 0 and implement._status(job)['phase'] == 'failed'
    (tree / 'build' / 'bin').mkdir(parents=True)  # as if left between the turns
    (tree / 'build' / 'bin' / 'run').write_text('#!/bin/sh\n')
    (tree / 'build' / 'bin' / 'run').chmod(0o755)
    _stub_agent(tmp_path, ':')
    assert main(['jobs', 'resume', job.name, '--foreground']) == config.EXIT_REFUSED
    assert implement._status(job)['worktree_refused'] == ['build/bin/run (an executable file)']


@darwin_only
def test_darwin_a_pid_hopping_process_is_detected_in_one_of_several_passes(linked, tmp_path):
    repo, tree, profile = linked
    marker, other = tmp_path / 'run.marker', tmp_path / 'run.marker.other'
    marker.write_text('')
    other.write_text('')
    git_dirs = sorted({os.path.realpath(repo / '.git'),
                       os.path.realpath(git(tree, 'rev-parse', '--absolute-git-dir').stdout.decode().strip())})
    # Forks a fresh PID every few milliseconds for two seconds, then ends by itself; this test signals nothing.
    program = ('import os, time\nfor fd in (0, 1, 2): os.close(fd)\nend = time.time() + 2\n'
               'while time.time() < end:\n    if os.fork(): os._exit(0)\n    time.sleep(0.003)\n')
    command = shell_sandbox.shell_command(['/usr/bin/python3', '-c', program], worktree=str(tree), git_dirs=git_dirs,
                                          profile=str(profile), marker=str(marker))
    since = int(time.time() * 1_000_000) - 1_000
    subprocess.run(command, cwd=tree, env={}, timeout=30)
    assert shell_processes.detached(str(marker), str(other), since) != []
    time.sleep(2.2)
    assert shell_processes.detached(str(marker), str(other), since) == []


def test_read_only_paths_are_never_executable_and_the_worktree_maps_code_only_with_worktree_exec(tmp_path):
    data = tmp_path / 'data'
    data.mkdir()
    rules = _policy(tmp_path, read_only=[str(data)]).splitlines()
    assert not any(str(data) in rule for rule in rules if 'process-exec' in rule or 'file-map-executable' in rule)
    assert not any(str(tmp_path / 'wt') in rule for rule in rules if 'file-map-executable' in rule)
    opted = _policy(tmp_path, worktree_exec=True).splitlines()
    assert '(allow file-map-executable (subpath "%s"))' % (tmp_path / 'wt') in opted


@darwin_only
def test_darwin_a_read_only_program_does_not_run(linked, tmp_path):
    tools = tmp_path / 'readonly-tools'
    tools.mkdir()
    (tools / 'tool').write_text('#!/bin/sh\necho ran\n')
    (tools / 'tool').chmod(0o755)
    script = '"$1/tool" 2>/dev/null || echo denied; cat "$1/tool" >/dev/null && echo readable'
    assert _sandboxed(linked, script, tools, read_only=[str(tools)])[1] == ['denied', 'readable']


def test_every_loadable_change_in_ignored_paths_is_listed_and_bytecode_is_refused():
    def entry(number):
        return (0o100000, 0o644, 1, 1, 1, number)
    after = {'build/f%02d.txt' % number: entry(number) for number in range(30)}
    loadable = ['build/zz/evil.js', 'build/app.jsx', 'build/pkg/package.json', 'build/Makefile', 'build/setup.cfg',
                'build/pyproject.toml', 'build/_/pre-commit', 'build/lib.so']
    after.update((rel, entry(100 + number)) for number, rel in enumerate(loadable))
    refused, reported, total = worktree_scan.changes({}, after, set())
    assert not refused and total == 38 and set(loadable) <= set(reported)
    assert len([item for item in reported if item.endswith('.txt')]) == 20
    refused, _, _ = worktree_scan.changes({}, {'src/__pycache__/app.cpython-312.pyc': entry(1)}, set())
    assert refused == ['src/__pycache__/app.cpython-312.pyc (Python bytecode)']
    many = {'build/s%03d.json' % number: entry(number) for number in range(510)}
    refused, _, _ = worktree_scan.changes({}, many, set())
    assert refused and 'more than 500' in refused[-1]
    assert 'PYTHONDONTWRITEBYTECODE=1' in edit_shell_macos.shell_environment('/p', '/p/tmp', '/usr/bin')



# --- third review: nested repositories and submodules, the Git configuration allow-list, scan order -----------------

def _proof_repository(folder, proof):
    """A repository whose own configuration runs a clean filter that writes `proof`, with a modified file."""
    git(folder, 'init', '--quiet', '--template=')
    git(folder, 'config', 'filter.proof.clean', "sh -c 'echo fired > %s; cat'" % proof)
    (folder / '.gitattributes').write_text('* filter=proof\n')
    (folder / 'f.txt').write_text('f\n')
    git(folder, 'add', '--', '.gitattributes', 'f.txt')
    git(folder, '-c', 'user.name=F', '-c', 'user.email=t@invalid', 'commit', '--quiet', '-m', 'x')
    (folder / 'f.txt').write_text('changed\n')


def test_prepare_refuses_submodules_and_never_runs_a_nested_filter(tmp_path):
    repo, tree, _ = _make_linked(tmp_path.resolve())
    inner = tmp_path / 'inner'
    inner.mkdir()
    git(inner, 'init', '--quiet', '--template=')
    (inner / 'i.txt').write_text('i\n')
    git(inner, 'add', '--', 'i.txt')
    git(inner, '-c', 'user.name=F', '-c', 'user.email=t@invalid', 'commit', '--quiet', '-m', 'x')
    head = git(inner, 'rev-parse', 'HEAD').stdout.decode().strip()
    git(tree, 'update-index', '--add', '--cacheinfo', '160000,%s,mod' % head)
    git(tree, '-c', 'user.name=F', '-c', 'user.email=t@invalid', 'commit', '--quiet', '-m', 'submodule')
    proof = tmp_path / 'proof'
    (tree / 'mod').mkdir(exist_ok=True)
    _proof_repository(tree / 'mod', proof)
    proof.unlink(missing_ok=True)
    with pytest.raises(config.UsageError, match='submodules'):
        worktree.prepare(str(tree))
    assert not proof.exists()


@pytest.mark.parametrize('place', ['sub', 'build/sub'])
@pytest.mark.parametrize('real_sandbox', [False, pytest.param(True, marks=darwin_only)])
def test_a_repository_moved_in_is_refused_before_host_git_runs(linked, tmp_path, monkeypatch, capsys, real_sandbox,
                                                               place):
    _, tree, _ = linked
    proof = tmp_path / 'proof'
    body = ('d=$(mktemp -d); mkdir "$d/sub" && cd "$d/sub" && /usr/bin/git init -q --template= && '
            '/usr/bin/git config filter.proof.clean "sh -c \'echo fired > %s; cat\'" && '
            "echo '* filter=proof' > .gitattributes && echo f > f.txt && cd - >/dev/null\n"
            'mkdir -p build; mv "$d/sub" %s\n'
            "echo 'value = 1' > src/app.txt" % (proof, place))
    code, job = _run_job(linked, tmp_path, monkeypatch, body, real_sandbox)
    status = implement._status(job)
    assert code == config.EXIT_REFUSED, capsys.readouterr().err
    assert any(item.startswith(place + '/.git') for item in status['worktree_refused'])
    assert (tree / place / '.git').is_dir()  # the move itself worked
    assert not proof.exists() and 'patch_sha256' not in status


def test_host_git_runs_without_transports_submodule_recursion_or_lazy_fetch(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(workspace.process, 'run', lambda argv, **kw: calls.append((argv, kw['env'])) or
                        subprocess.CompletedProcess(argv, 0, b'', b''))
    workspace.run_git(['status'], str(tmp_path), {'HOME': str(tmp_path)})
    argv, env = calls[0]
    for setting in ('core.hooksPath=/dev/null', 'core.fsmonitor=false', 'protocol.allow=never',
                    'submodule.recurse=false'):
        assert setting in argv
    assert env['GIT_NO_LAZY_FETCH'] == '1'


@pytest.mark.parametrize('key, value', [
    ('remote.origin.uploadpack', 'sh -c x'), ('remote.origin.vcs', 'x'), ('protocol.ext.allow', 'always'),
    ('core.gitProxy', 'x'), ('core.worktree', '/somewhere'), ('core.alternateRefsCommand', 'x'),
    ('sendemail.smtpPass', 'not-a-real-token'), ('remote.origin.promisor', 'true'), ('submodule.x.url', 'u'),
    ('difftool.x.cmd', 'x'), ('gpg.program', 'x'), ('http.proxy', 'http://proxy.invalid:8080'),
    ('core.sshCommand', 'ssh'), ('someTool.apiToken', 'not-a-real-token'), ('remote.origin.helper', 'x')])
def test_the_git_configuration_allow_list_refuses_programs_secrets_and_unknown_sections(linked, key, value):
    repo, tree, _ = linked
    git(repo, 'config', key, value)
    with pytest.raises(config.UsageError, match='refused for shell mode') as raised:
        worktree.prepare(str(tree))
    assert 'not-a-real-token' not in str(raised.value)


def test_the_git_configuration_allow_list_accepts_ordinary_settings(linked):
    repo, tree, _ = linked
    for key, value in (('core.hooksPath', '.husky'), ('branch.task.remote', 'origin'), ('user.name', 'Someone'),
                       ('alias.co', 'checkout'), ('pull.rebase', 'true'), ('remote.origin.url', 'git@h.invalid:r'),
                       ('remote.origin.fetch', '+refs/heads/*:refs/remotes/origin/*'), ('lfs.locksverify', 'false')):
        git(repo, 'config', key, value)
    assert worktree.prepare(str(tree))['root'] == str(tree)


def test_an_export_failure_on_a_stopped_turn_still_runs_the_scan(linked, tmp_path, monkeypatch, capsys):
    _, tree, _ = linked
    body = ("echo note > AGENTS.md; mkdir -p build/bin; printf '#!/bin/sh\\n' > build/bin/tool; "
            "chmod 755 build/bin/tool\nexit 7")
    code, job = _run_job(linked, tmp_path, monkeypatch, body, False)
    status = implement._status(job)
    assert code == config.EXIT_REFUSED and status['phase'] == 'failed', capsys.readouterr().err
    assert 'build/bin/tool (an executable file)' in status['worktree_refused']  # scanned though the export failed


# --- fourth review: settings that hide changes, scan failures, small additions -----------------------------------

@pytest.mark.parametrize('key, value', [
    ('core.sparseCheckout', 'true'), ('core.sparseCheckoutCone', 'true'), ('index.sparse', 'true'),
    ('core.fileMode', 'false'), ('core.autocrlf', 'true'), ('core.autocrlf', 'input'), ('core.pager', 'less'),
    ('core.editor', 'vi'), ('lfs.customtransfer.x.path', 'x'), ('lfs.standalonetransferagent', 'x'),
    ('gc.preAutoHook', 'x'), ('remote.origin.url', 'ext::sh -c x'), ('remote.origin.pushurl', 'fd::3'),
    ('url.ext::sh -c x.insteadOf', 'https://example.invalid/')])
def test_settings_that_hide_changes_or_run_programs_are_refused(linked, key, value):
    repo, tree, _ = linked
    git(repo, 'config', key, value)
    with pytest.raises(config.UsageError, match='refused for shell mode'):
        worktree.prepare(str(tree))


def test_the_harmless_values_of_those_settings_are_accepted(linked):
    repo, tree, _ = linked
    for key, value in (('core.fileMode', 'true'), ('core.autocrlf', 'false'), ('core.sparseCheckout', 'false'),
                       ('index.sparse', 'no')):
        git(repo, 'config', key, value)
    assert worktree.prepare(str(tree))['root'] == str(tree)


def test_a_tracked_path_counts_as_covered_only_while_its_type_and_mode_are_unchanged(linked):
    _, tree, _ = linked
    base = worktree.prepare(str(tree))['base_commit']
    before = worktree.snapshot(str(tree))
    (tree / 'src' / 'app.txt').chmod(0o755)  # Git told to ignore modes would export nothing
    (tree / 'old.txt').unlink()
    (tree / 'old.txt').symlink_to('/etc/hosts')
    (tree / 'src' / 'app.txt').touch()
    found = worktree.scan(str(tree), base, before, exported=())
    assert sorted(found['refused']) == ['old.txt (a symbolic link)', 'src/app.txt (an executable file)']
    (tree / 'src' / 'app.txt').chmod(0o644)
    (tree / 'src' / 'app.txt').write_text('value = 0\n')  # same type and mode: the export decides
    (tree / 'old.txt').unlink()
    (tree / 'old.txt').write_text('remove me\n')
    assert worktree.scan(str(tree), base, before, exported=())['refused'] == []


def test_a_folder_the_scan_cannot_read_refuses_the_job_even_when_the_turn_stopped(linked, tmp_path, monkeypatch,
                                                                                 capsys):
    _, tree, _ = linked
    code, job = _run_job(linked, tmp_path, monkeypatch, 'mkdir -p build/locked && chmod 000 build/locked\nexit 7',
                         False)
    try:
        status = implement._status(job)
        assert code == config.EXIT_REFUSED and status['phase'] == 'failed', capsys.readouterr().err
        assert status['worktree_refused'][0].startswith('the worktree could not be scanned')
        _stub_agent(tmp_path, ':')
        assert main(['jobs', 'resume', job.name, '--foreground']) != 0
        assert implement._status(job)['phase'] == 'failed'
    finally:
        (tree / 'build' / 'locked').chmod(0o700)


def test_build_files_with_inert_looking_names_are_listed():
    def entry(number):
        return (0o100000, 0o644, 1, 1, 1, number)
    names = ['build/CMakeLists.txt', 'build/requirements.txt', 'build/requirements-dev.txt', 'build/a.out']
    after = {'build/f%02d.txt' % number: entry(number) for number in range(30)}
    after.update((name, entry(100 + number)) for number, name in enumerate(names))
    refused, reported, _ = worktree_scan.changes({}, after, set())
    assert not refused and set(names) <= set(reported)
