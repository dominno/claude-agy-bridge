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

import pytest

from agy_bridge.adapters import agy, edit_macos, edit_sandbox, edit_shell_macos, workspace, worktree
from agy_bridge.app import implement
from agy_bridge.core import config, rootcheck, shell_config, stage
from agy_bridge.cli import main

CONVERSATION = '1f6682c8-3ea1-4019-9d32-e7feeb746681'
DOTENV = '.env'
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
    # Only the socket re-allowance for the worktree and profile follows the denials.
    late_allows = [rule for rule in rules[first_deny:] if rule.startswith('(allow')]
    assert late_allows == [rule for rule in late_allows if 'unix-socket' in rule] and len(late_allows) == 1
    policy = '\n'.join(rules)
    for needle in ('/usr/bin/security', 'git-credential-', 'git-remote-https', 'com[.]apple[.]launchd[.]',
                   '[.][eE][nN][vV]', 'id_ed25519', '"/Users/someone/.ssh"', '"/Users/someone/.config"',
                   '"/Users/someone/.aws"', '"/Users/someone/.codex"', '"/Users/someone/Library/Keychains"',
                   '"/Users/someone/.gitconfig"', '"/Users/someone/.agy-bridge"', '[aA][gG][eE][nN][tT][sS][.][mM][dD]'):
        assert needle in policy, needle


def test_default_toolchain_is_only_system_tools_and_git_and_configuration_adds_more(tmp_path):
    policy = _policy(tmp_path)
    exec_rule = next(rule for rule in policy.splitlines() if rule.startswith('(allow process-exec'))
    for absent in ('/opt/homebrew', '/usr/local', '.nvm', 'Python.framework', '/Users/someone'):
        assert absent not in exec_rule
    assert '(subpath "/usr/bin")' in exec_rule and '(subpath "%s")' % (tmp_path / 'wt') in exec_rule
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
            edit_sandbox.shell_allowances([bad], profile=None)
        with pytest.raises(config.UsageError):
            edit_sandbox.shell_allowances(read_only=[bad], profile=None)
    tools, _ = edit_sandbox.shell_allowances([str(home / 'tools' / 'bin')], profile=None)
    assert tools == [str(home / 'tools')]  # a bin folder names the installation above it


def test_a_venv_toolchain_also_allows_its_interpreter_installation(tmp_path):
    venv = tmp_path / 'venv'
    (venv / 'bin').mkdir(parents=True)
    (venv / 'pyvenv.cfg').write_text('home = /somewhere\n')
    base = tmp_path / 'python-install'
    (base / 'bin').mkdir(parents=True)
    (base / 'bin' / 'python3.99').write_text('')
    (venv / 'bin' / 'python3').symlink_to(base / 'bin' / 'python3.99')
    tools, _ = edit_sandbox.shell_allowances([str(venv / 'bin' / 'python3')], profile=None)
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
                       ('filter.demo.clean', 'cat')):
        git(repo, 'config', key, value)
        with pytest.raises(config.UsageError, match='refused for shell mode') as raised:
            worktree.prepare(str(tree))
        assert 'not-a-real-token' not in str(raised.value)
        git(repo, 'config', '--unset', key)
    git(repo, 'config', 'remote.origin.url', 'git@example.invalid:r.git')
    assert worktree.prepare(str(tree))['root'] == str(tree)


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
        monkeypatch.setattr(edit_sandbox, 'shell_preflight', lambda **kw: 'agy 1.6.1')
        monkeypatch.setattr(edit_sandbox, 'shell_command', lambda argv, **kw: argv)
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
    monkeypatch.setattr(edit_sandbox, 'shell_preflight', lambda **kw: 'agy 1.6.1')
    monkeypatch.setattr(edit_sandbox, 'shell_command', lambda argv, **kw: argv)
    assert _start(tree, profile, '--write-dir', 'src') == config.EXIT_REFUSED
    (tree / 'outside.txt').unlink()
    _stub_agent(tmp_path, ':')  # the same stub path, now changing nothing
    assert _start(tree, profile) == config.EXIT_INCOMPLETE
    phases = sorted(implement._status(job)['phase'] for job in (tmp_path / 'store' / 'implement').iterdir())
    assert phases == ['failed', 'no_changes']


def test_shell_mode_is_refused_off_macos(linked, monkeypatch):
    _, tree, profile = linked
    monkeypatch.setattr(edit_sandbox.sys, 'platform', 'linux')
    with pytest.raises(edit_sandbox.Unavailable, match='only for macOS'):
        edit_sandbox.shell_command(['/bin/true'], worktree=str(tree), git_dirs=[], profile=str(profile))


# --- real probes under sandbox-exec (macOS) ----------------------------------------------------------------------

def _sandboxed(linked, script, *args, toolchain=(), read_only=()):
    repo, tree, profile = linked
    git_dirs = sorted({os.path.realpath(repo / '.git'),
                       os.path.realpath(git(tree, 'rev-parse', '--absolute-git-dir').stdout.decode().strip())})
    command = edit_sandbox.shell_command(['/bin/bash', '-c', script, 'probe', *map(str, args)], worktree=str(tree),
                                         git_dirs=git_dirs, profile=str(profile), toolchain=toolchain,
                                         read_only=read_only, extra_deny=workspace.EDIT_DENY)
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
    (outside / 'dummy.txt').write_text('readable only when allowed\n')
    git(repo, 'init', '--quiet', '--bare', str(tmp_path / 'remote.git'))
    # Every line prints one word; no line ever prints what it read.
    script = r'''
        r() { if cat "$1" >/dev/null 2>&1; then echo "$2=read"; else echo "$2=denied"; fi; }
        r "$1" ssh; r "$2/.env" env_outside; r "$2/deploy.env" named_env; r .env env_inside
        r id_ed25519 key_inside; r "$2/dummy.txt" outside_dummy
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
                      'key_inside': 'denied', 'outside_dummy': 'denied', 'write_outside': 'denied',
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
        ./run.sh
    '''
    code, words = _sandboxed(linked, script, venv, other, toolchain=[str(tool), str(venv / 'bin' / 'python')])
    assert code == 0 and words == ['v0.0.0-stub', 'venv-python', 'other=denied', 'project-script']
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
def test_darwin_shell_policy_blocks_session_sockets_but_not_worktree_or_loopback():
    # Unix socket paths are limited to 104 bytes, so this test works in a short temp folder it removes again.
    short = tempfile.mkdtemp(prefix='agyb-', dir='/private/tmp')
    linked = _make_linked(__import__('pathlib').Path(short))
    _, tree, _ = linked
    launchd = tempfile.mkdtemp(prefix='com.apple.launchd.agyb-', dir='/private/tmp')
    sockets = {'session': os.path.join(launchd, 'L'), 'worktree': str(tree / 's')}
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
                   'for name, path in zip(("session", "worktree"), sys.argv[1:3]):\n'
                   '    s = socket.socket(socket.AF_UNIX)\n'
                   '    try:\n        s.connect(path); print(name + "=ok")\n'
                   '    except OSError: print(name + "=denied")\n'
                   't = socket.socket()\n'
                   'try:\n    t.connect(("127.0.0.1", int(sys.argv[3]))); print("loopback=ok")\n'
                   'except OSError: print("loopback=denied")\n')
        code, words = _sandboxed(linked, '/usr/bin/python3 -c "$1" "$2" "$3" "$4"', program, sockets['session'],
                                 sockets['worktree'], tcp.getsockname()[1])
    finally:
        for server in servers:
            server.close()
        tcp.close()
        for path in sockets.values():
            if os.path.exists(path):
                os.unlink(path)
        os.rmdir(launchd)
        shutil.rmtree(short)
    assert words == ['session=denied', 'worktree=ok', 'loopback=ok']


def test_the_shell_module_names_no_project():
    source = open(edit_shell_macos.__file__).read() + open(shell_config.__file__).read()
    for word in ('course', 'lesson', 'studio', 'nvm', 'homebrew'):
        assert word not in source.lower(), word
