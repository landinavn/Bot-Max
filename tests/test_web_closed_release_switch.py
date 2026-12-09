from pathlib import Path
from types import SimpleNamespace
import json
import runpy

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
