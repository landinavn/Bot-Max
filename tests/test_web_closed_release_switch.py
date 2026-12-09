from pathlib import Path
from types import SimpleNamespace
from hashlib import sha256
from io import BytesIO
import json
import runpy
import tarfile

import pytest


@pytest.fixture
def switch():
    script = Path(__file__).parents[1] / 'ops' / 'web-commercial' / 'switch-closed-release.py'
    return runpy.run_path(str(script))['deploy'].__globals__


def test_closed_switch_restores_both_pointers_and_never_touches_data(switch, tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    journal = state / 'release.json'
    links, targets, previous = [], [], []
    for kind in ('application', 'static'):
        root = tmp_path / kind
        old, new = root / 'releases' / 'old', root / 'releases' / 'new'
        old.mkdir(parents=True)
        new.mkdir()
        link = root / 'current'
        link.symlink_to(old)
        links.append(link)
        previous.append(old)
        targets.append(new)
    authority = tmp_path / 'rights.sqlite3'
    authority.write_bytes(b'unchanged persistent ledger')
    monkeypatch.setitem(switch, 'canonical', lambda path, **_: path.stat())
    monkeypatch.setitem(switch, 'command', lambda *args: SimpleNamespace(returncode=0))
    actions = []
    monkeypatch.setitem(switch, 'system', lambda action: actions.append(action))

    def refuse(*_):
        assert [link.resolve() for link in links] == targets
        raise switch['Refused']('new_backend_is_not_ready')

    monkeypatch.setitem(switch, 'readiness', refuse)
    with pytest.raises(switch['Refused'], match='new_backend_is_not_ready'):
        switch['deploy'](journal, links, targets, ())
    assert actions == ['restart', 'restart']
    assert [link.resolve() for link in links] == previous
    assert not journal.exists() and len(list(state.glob('release.rolled-back-*.json'))) == 1
    assert authority.read_bytes() == b'unchanged persistent ledger'

    monkeypatch.setitem(switch, 'readiness', lambda *_: None)
    switch['deploy'](journal, links, targets, ())
    assert [link.resolve() for link in links] == targets
    saved = json.loads(journal.read_text())
    switch['revert'](saved, links)
    assert [link.resolve() for link in links] == previous
    assert authority.read_bytes() == b'unchanged persistent ledger'


def test_closed_rollout_refuses_payment_and_media_deletion_switches(switch, tmp_path):
    environment = tmp_path / 'env'
    environment.write_text('WEB_CLOSED_SALES_APPROVED=false\nWEB_CLOSED_PROVIDER_APPROVED="false"\n')
    switch['ensure_closed'](environment)
    for flag in ('WEB_CLOSED_PROVIDER_APPROVED', 'WEB_CLOSED_SALES_APPROVED', 'BOTMAX_MEDIA_PERMANENT_DELETE'):
        environment.write_text(f'  {flag}  =true\n')
        with pytest.raises(switch['Refused'], match='paid_or_destructive_mode_enabled'):
            switch['ensure_closed'](environment)


def test_staging_uses_pinned_files_and_never_extracts_foreign_paths(switch, tmp_path, monkeypatch):
    root = tmp_path / 'releases'
    root.mkdir()
    sha = 'a' * 40
    candidate = root / sha
    build = {'closed-account/index.html': b'html', 'assets/site.js': b'static'}
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'commit': sha, 'files': {k: sha256(v).hexdigest() for k,v in build.items()}}))
    archive = tmp_path / 'static.tar.gz'
    monkeypatch.setitem(switch, 'canonical', lambda path, **_: path.stat())

    def pack(contents):
        with tarfile.open(archive, 'w:gz') as package:
            for name, body in contents.items():
                member = tarfile.TarInfo(name)
                member.size = len(body)
                package.addfile(member, BytesIO(body))
        return switch['checksum'](archive)

    expected = pack({**build, '../unexpected': b'bad'})
    with pytest.raises(switch['Refused'], match='invalid_static_archive'):
        switch['stage_static'](candidate, sha, manifest, archive, expected)
    assert not list(root.iterdir()) and not (tmp_path / 'unexpected').exists()
    expected = pack({**build, 'assets/site.js': b'changed'})
    with pytest.raises(switch['Refused'], match='static_file_checksum_mismatch'):
        switch['stage_static'](candidate, sha, manifest, archive, expected)
    assert not list(root.iterdir())
    expected = pack(build)
    for _ in range(2):
        switch['stage_static'](candidate, sha, manifest, archive, expected)
        assert {k: (candidate / k).read_bytes() for k in build} == build
        assert (candidate / 'closed-account').stat().st_mode & 0o005 == 0o005
