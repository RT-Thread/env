import subprocess
from types import SimpleNamespace

import pytest

from cmds.cmd_package import cmd_package_upgrade as upgrade


def _clone_indexes(tmp_path, monkeypatch, branch):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path, timeout=15, text=True).strip()

    upstream = tmp_path / 'upstream'
    git('init', str(upstream))
    git('-C', str(upstream), 'symbolic-ref', 'HEAD', 'refs/heads/' + branch)
    (upstream / 'index').write_text('original', encoding='utf-8')
    git('-C', str(upstream), 'add', 'index')
    git('-C', str(upstream), '-c', 'user.name=Test', '-c', 'user.email=test@example.org', 'commit', '-m', 'init')

    packages = tmp_path / 'packages'
    sdk = packages / 'sdk'
    scripts = tmp_path / 'tools' / 'scripts'
    repositories = (packages / 'packages', sdk, scripts)
    remote = tmp_path / 'sdk.git'
    git('clone', '--bare', str(upstream), str(remote))
    for path in repositories:
        git('clone', str(remote if path == sdk else upstream), str(path))
        (path / 'index').write_text('modified', encoding='utf-8')

    roots = {'pkgs_root': str(packages), 'env_root': str(tmp_path)}
    monkeypatch.setattr(upgrade, 'Import', roots.__getitem__)
    monkeypatch.setattr(upgrade, 'need_using_mirror_download', lambda: False)
    monkeypatch.setattr(upgrade, 'get_source', lambda name, use_mirror: SimpleNamespace(url=upstream.as_uri(), branch=branch))
    monkeypatch.setenv('RTTS_PLATFROM', 'STUDIO')
    return git, upstream, remote, repositories


@pytest.mark.parametrize('branch, remove_head', [('main', False), ('master', False), ('stable', False), ('main', True)])
def test_force_upgrade_uses_index_default_branch(tmp_path, monkeypatch, branch, remove_head):
    git, _, remote, repositories = _clone_indexes(tmp_path, monkeypatch, branch)
    _, sdk, _ = repositories
    if remove_head:
        # Simulate a missing origin/HEAD and an unavailable remote default.
        git('-C', str(remote), 'symbolic-ref', 'HEAD', 'refs/heads/missing')
        git('-C', str(sdk), 'config', 'remote.origin.followRemoteHEAD', 'never')
        git('-C', str(sdk), 'remote', 'set-head', 'origin', '--delete')

    assert upgrade.package_upgrade(force_upgrade=True, upgrade_script=True)
    for path in repositories:
        assert (path / 'index').read_text(encoding='utf-8') == 'original'


@pytest.mark.parametrize('delete_master', [True, False])
def test_force_upgrade_after_sdk_default_branch_change(tmp_path, monkeypatch, delete_master):
    git, upstream, remote, (_, sdk, scripts) = _clone_indexes(tmp_path, monkeypatch, 'master')
    git('-C', str(sdk), 'config', 'remote.origin.followRemoteHEAD', 'never')

    git('-C', str(upstream), 'checkout', '-b', 'main')
    (upstream / 'index').write_text('new', encoding='utf-8')
    git('-C', str(upstream), '-c', 'user.name=Test', '-c', 'user.email=test@example.org', 'commit', '-am', 'update')
    git('-C', str(upstream), 'checkout', 'master')
    git('-C', str(remote), 'fetch', 'origin', 'main:main')
    git('-C', str(remote), 'symbolic-ref', 'HEAD', 'refs/heads/main')
    if delete_master:
        git('-C', str(remote), 'branch', '-D', 'master')

    assert upgrade.package_upgrade(force_upgrade=True, upgrade_script=True)
    assert (sdk / 'index').read_text(encoding='utf-8') == 'new'
    assert (scripts / 'index').read_text(encoding='utf-8') == 'original'
    assert git('-C', str(sdk), 'symbolic-ref', 'refs/remotes/origin/HEAD') == 'refs/remotes/origin/main'
    master = git('-C', str(sdk), 'for-each-ref', 'refs/remotes/origin/master')
    assert bool(master) == (not delete_master)
