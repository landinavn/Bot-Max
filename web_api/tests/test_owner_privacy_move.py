import importlib.util
import shutil
from pathlib import Path

import pytest

from privacy.errors import RegistryUnavailable
from privacy.repository import WorkingPrivacyRepository
from web_api.tests.test_owner_cabinet import configure
from web_api.owner_cabinet import configured_cabinet


@pytest.fixture
def mover():
    path = Path(__file__).resolve().parents[2] / 'ops/linked-wallet/move-web-privacy.py'
    spec = importlib.util.spec_from_file_location('offline_registry_move', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def offline_fixture(tmp, mover):
    root, backup = tmp/'source', tmp/'backup'
    root.mkdir(mode=0o700)
    backup.mkdir(mode=0o700)
    identity = WorkingPrivacyRepository.initialize(root/mover.PARTS[0]).identity()
    for name in mover.PARTS:
        shutil.copyfile(root/name, backup/name)
        (backup/name).chmod(0o600)
    return root, backup, identity


def test_move_resumes_after_partial_rename(tmp_path, mover, monkeypatch):
    root, backup, identity = offline_fixture(tmp_path, mover)
    assert mover.move(root) == 'ready'
    source_inodes = {(root/name).stat().st_ino for name in mover.PARTS}
    rename = Path.rename

    def stop_after_first(self, target):
        if self == root/mover.PARTS[1]:
            raise OSError('synthetic interruption')
        return rename(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'rename', stop_after_first)
        with pytest.raises(OSError):
            mover.move(root, backup, apply=True)
    assert mover.move(root) == 'resume_required'
    with pytest.raises(ValueError, match='backup'):
        mover.move(root, apply=True)
    assert mover.move(root, backup, apply=True) == 'moved'
    assert mover.move(root) == 'already_moved'
    assert {(root/'privacy'/name).stat().st_ino for name in mover.PARTS} == source_inodes
    assert WorkingPrivacyRepository(root/'privacy'/mover.PARTS[0]).identity() == identity


@pytest.mark.parametrize('defect', ['partial', 'wrong-backup', 'sidecar', 'symlink'])
def test_move_refuses_unsafe_or_unverified_input(tmp_path, mover, defect):
    root, backup, _ = offline_fixture(tmp_path, mover)
    dest = root/'privacy'
    if defect == 'partial':
        dest.mkdir(mode=0o700)
        (root/mover.PARTS[2]).rename(dest/mover.PARTS[2])
    elif defect == 'wrong-backup':
        (backup/mover.PARTS[2]).write_text('unrelated')
    elif defect == 'sidecar':
        (root/'privacy.sqlite3-journal').touch(mode=0o600)
    else:
        dest.symlink_to(backup, target_is_directory=True)
    with pytest.raises((ValueError, RegistryUnavailable)):
        mover.move(root, backup, apply=True)
    assert (root/mover.PARTS[0]).exists()
    assert not (root/mover.MARKER).exists()


@pytest.mark.asyncio
async def test_cabinet_rejects_replaced_unsafe_or_missing_split_registry(tmp_path, monkeypatch):
    root = tmp_path/'root'
    configure(root, monkeypatch.setenv, 465, tmp_path/'unused')
    await configured_cabinet().prepare()
    private = root/'privacy'
    private.mkdir(mode=0o700)
    for old in root.glob('privacy.sqlite3*'):
        old.rename(private/old.name)
    monkeypatch.setenv('WEB_PRIVACY_REGISTRY', str(private/'privacy.sqlite3'))
    assert configured_cabinet().load_privacy()
    private.chmod(0o710)
    with pytest.raises(RegistryUnavailable):
        configured_cabinet()
    private.chmod(0o700)
    other = root/'moved'
    private.rename(other)
    private.symlink_to(other, target_is_directory=True)
    with pytest.raises(ValueError, match='separate absolute'):
        configured_cabinet()
    private.unlink()
    other.rename(private)
    (private/'privacy.sqlite3').unlink()
    with pytest.raises(ValueError, match='Restore'):
        await configured_cabinet().prepare()
    assert not (private/'privacy.sqlite3').exists()
    (root/'accounts.sqlite3').rename(root/'external.sqlite3')
    (root/'accounts.sqlite3').symlink_to(root/'external.sqlite3')
    with pytest.raises(ValueError, match='canonical data directory'):
        configured_cabinet()
