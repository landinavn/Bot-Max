"""Owner installation keeps MAX and public deployment state outside the transaction."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pwd
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

OPS = Path(__file__).resolve().parents[1] / 'ops/web-owner'
SPEC = importlib.util.spec_from_file_location('owner_install', OPS / 'install.py')
install = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(install)


def sha(body):
    return hashlib.sha256(body).hexdigest()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    cfg = b'server_name app.wish-bot.ru;\nserver_name app.wish-bot.ru;\n' + install.PRIVATE_ANCHOR
    vhost = tmp_path / 'wish-app'
    vhost.write_bytes(cfg)
    for name in ('STATE', 'UNITS', 'NGINX', 'BUNDLE'):
        folder = tmp_path / name.lower()
        folder.mkdir()
        monkeypatch.setattr(install, name, folder)
    for name in (install.SERVICE, install.SOCKET):
        (install.BUNDLE / name).write_bytes((OPS / name).read_bytes())
    monkeypatch.setattr(install, 'VHOST', vhost)
    monkeypatch.setattr(install, 'VHOST_SHA', sha(cfg))
    monkeypatch.setattr(install, 'verify_staged', Mock())
    monkeypatch.setattr(install, 'public_ready', Mock())
    monkeypatch.setattr(install, 'production_matches', Mock())
    monkeypatch.setattr(install, 'check_regular', Mock())
    monkeypatch.setattr(install, 'bounded', lambda fn: fn())
    monkeypatch.setattr(install, 'call', Mock(return_value=SimpleNamespace(stdout=b'$6$synthetic\n')))
    monkeypatch.setattr(install.subprocess, 'run', Mock())
    monkeypatch.setattr(install.grp, 'getgrnam', Mock(return_value=SimpleNamespace(gr_gid=0)))
    monkeypatch.setattr(install.getpass, 'getpass', Mock(return_value='synthetic-private-passphrase'))

    def write(path, data, mode, **kwargs):
        path.write_bytes(data)
        path.chmod(mode)

    monkeypatch.setattr(install, 'atomic_write', write)
    return cfg


def test_installer_inserts_only_on_verified_host(setup):
    changed = install.patched_vhost(setup)
    assert changed.replace(install.APPLIED_LINE, b'') == setup
    with pytest.raises(install.Refused):
        install.patched_vhost(setup.replace(b'app.wish-bot.ru', b'other.example.test'))


@pytest.mark.parametrize('bad_readiness', [False, True])
def test_owner_activation_then_rollback_retains_previous_config_and_data(setup, tmp_path, monkeypatch, bad_readiness):
    def health(*_):
        if bad_readiness:
            raise install.Refused('bad private HTTP response')
    monkeypatch.setattr(install, 'verify_ready', health)
    data = tmp_path / 'owned.sqlite3'
    data.write_bytes(b'independent Web records')
    if bad_readiness:
        with pytest.raises(install.Refused, match='bad private HTTP response'):
            install.activate({}, tmp_path, 'a' * 64)
    else:
        install.activate({}, tmp_path, 'a' * 64)
        assert install.APPLIED_LINE in install.VHOST.read_bytes()
        assert (install.UNITS / install.SOCKET).exists()
        install.restore({})
    assert install.VHOST.read_bytes() == setup
    assert not list(install.UNITS.iterdir())
    assert len(list(install.STATE.glob('rolled-back-*.json'))) == 1
    assert data.read_bytes() == b'independent Web records'
    controls = [call.args for call in install.call.call_args_list if call.args[0] == 'systemctl']
    assert all('botmax.service' not in args for args in controls)


def test_rollback_preserves_later_unrelated_nginx_edits(setup):
    (install.STATE / 'vhost.before').write_bytes(setup)
    (install.STATE / 'active.json').write_text(json.dumps({'new': 'x', 'mode': 0o644}))
    modified = setup + b'# separate later change'
    install.VHOST.write_bytes(modified)
    with pytest.raises(install.Refused, match='Nginx changed'):
        install.restore({})
    assert install.VHOST.read_bytes() == modified
    install.call.assert_not_called()


@pytest.mark.skipif(os.geteuid() != 0, reason='The test must drop to a real unprivileged UID and GID')
def test_staged_python_executes_without_write_access_as_service_user():
    account = pwd.getpwnam('nobody')
    with TemporaryDirectory(prefix='botmax-venv-permissions-') as name:
        root = Path(name)
        root.chmod(0o755)
        venv = root / 'venv'
        subprocess.run((sys.executable, '-m', 'venv', '--without-pip', str(venv)), check=True, umask=0o077)
        config = venv / 'pyvenv.cfg'
        interpreter = venv / 'bin/python'
        target = interpreter.resolve(strict=True)
        target_identity = target.stat()
        identity = dict(user=account.pw_uid, group=account.pw_gid, extra_groups=[])
        command = (str(interpreter), '-IB', '-c',
                   'import os, sys; from pathlib import Path; '
                   f'assert os.geteuid() == {account.pw_uid}; '
                   'path = Path(sys.prefix) / "pyvenv.cfg"; '
                   'assert path.read_text() and not os.access(path, os.W_OK); '
                   'assert not os.access(sys.prefix, os.W_OK)')
        with pytest.raises(PermissionError):
            subprocess.run(command, check=True, **identity)
        install.provision_venv_access(venv, account.pw_gid)
        subprocess.run(command, check=True, **identity)
        for path, mode in ((venv, 0o750), (venv / 'bin', 0o750), (config, 0o640)):
            info = path.stat()
            assert (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (0, account.pw_gid, mode)
        after = target.stat()
        assert (after.st_ino, after.st_uid, after.st_gid, after.st_mode) == (
            target_identity.st_ino, target_identity.st_uid, target_identity.st_gid, target_identity.st_mode,
        )
