import hashlib
import json
import os
import pytest
from agy_bridge.core import r5_allow, stage


def test_exact_and_remaining(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / '.git').mkdir()
    path = tmp_path / 'allow.json'
    monkeypatch.setenv('AGY_BRIDGE_R5_ALLOW', str(path))
    value = b'CANARY_SECRET'
    entry = dict(repo=str(repo), path='a.py', rule='credential-variable',
                 sha256=hashlib.sha256(value).hexdigest(), reason='fixture', added='2026-12-05', by='owner')
    path.write_text(json.dumps([entry]))
    path.chmod(0o600)
    def check(data):
        (repo / 'a.py').write_bytes(data)
        return stage.prepare(str(repo), ['a.py'], [], 'review')
    check(value)
    for data in (value + b' OTHER_SECRET', b'CHANGED_SECRET'):
        with pytest.raises(stage.Refused):
            check(data)
    for key in ('repo', 'path', 'rule'):
        changed = dict(entry, **{key: 'wrong'})
        path.write_text(json.dumps([changed]))
        with pytest.raises(stage.Refused):
            check(value)


@pytest.mark.parametrize('bad', ['mode', 'symlink', 'inside'])
def test_unsafe_list(tmp_path, monkeypatch, bad):
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / '.git').mkdir()
    path = tmp_path / 'allow.json'
    path.write_text('[]')
    path.chmod(0o600)
    if bad == 'mode':
        path.chmod(0o644)
    elif bad == 'symlink':
        link = tmp_path / 'link'
        link.symlink_to(path)
        path = link
    else:
        path = repo / 'allow.json'
        path.write_text('[]')
        path.chmod(0o600)
    monkeypatch.setenv('AGY_BRIDGE_R5_ALLOW', str(path))
    with pytest.warns(UserWarning):
        assert r5_allow.load() == []


def test_commands(h):
    (h.repo / 'src/a.py').write_text('CANARY_SECRET')
    result = h.raw('r5-allow', 'add', '-C', str(h.repo), '--file', 'src/a.py', '--reason', 'fixture', '--yes')
    assert result.returncode == 0, result.stderr
    assert 'CANARY_SECRET' not in result.stdout
    result = h.raw('r5-allow', 'list')
    assert 'fixture' in result.stdout
    assert 'CANARY_SECRET' not in result.stdout
    assert h.raw('r5-allow', 'remove', '1').returncode == 0
    assert 'fixture' not in h.raw('r5-allow', 'list').stdout


def test_worktree_identity(tmp_path, monkeypatch):
    import subprocess
    main = tmp_path / 'main'
    work = tmp_path / 'work'
    subprocess.run(['git', 'init', str(main)], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(main), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                    'commit', '--allow-empty', '-m', 'base'], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(main), 'worktree', 'add', '-b', 'test', str(work)],
                   check=True, capture_output=True)
    assert r5_allow.repository(str(work)) == str(main.resolve())

    owner = tmp_path / 'allow.json'
    monkeypatch.setenv('AGY_BRIDGE_R5_ALLOW', str(owner))
    owner.write_text(json.dumps([dict(repo=str(main.resolve()), path='fixture.py', rule='credential-variable',
        sha256=hashlib.sha256(b'CANARY_SECRET').hexdigest(), reason='fixture', added='2026-12-05', by='owner')]))
    owner.chmod(0o600)
    (work / 'fixture.py').write_bytes(b'CANARY_SECRET')
    stage.prepare(str(work), ['fixture.py'], [], 'review')


def test_add_requires_confirmation(h):
    (h.repo / 'src/a.py').write_text('CANARY_SECRET')
    result = h.raw('r5-allow', 'add', '-C', str(h.repo), '--file', 'src/a.py', '--reason', 'fixture')
    assert result.returncode == 1  # noninteractive stdin ends without authorization
    assert not (h.home / '.agy-bridge/r5-allow.json').exists()


@pytest.mark.parametrize('change', ['value', 'path', 'revoked'])
def test_implementation_copy_rechecks_exact_owner_authorization(tmp_path, monkeypatch, change):
    from agy_bridge.adapters import workspace
    repo = tmp_path / 'repo'
    (repo / '.git').mkdir(parents=True)
    (repo / 'fixture.py').write_text('CANARY_SECRET\n')
    owner = tmp_path / 'allow.json'
    owner.write_text(json.dumps([dict(repo=str(repo), path='fixture.py', rule='credential-variable',
        sha256=hashlib.sha256(b'CANARY_SECRET').hexdigest(), reason='fixture', added='2026-12-05', by='owner')]))
    owner.chmod(0o600)
    monkeypatch.setenv('AGY_BRIDGE_R5_ALLOW', str(owner))
    snapshot = workspace.prepare(str(repo), ['fixture.py'], [], 'review fixture')
    job = tmp_path / 'job'
    job.mkdir()
    work = workspace.materialize(snapshot, job)
    workspace.validate_candidate(work)
    if change == 'value':
        (work.tree / 'fixture.py').write_text('CANARY_SECRET\nOTHER_SECRET\n')
    elif change == 'path':
        (work.tree / 'fixture.py').rename(work.tree / 'other.py')
    else:
        owner.write_text('[]')
    with pytest.raises(workspace.Error, match='key-shaped'):
        workspace.validate_candidate(work)
    with pytest.raises(workspace.Error, match='key-shaped'):
        workspace.export_diff(work)
