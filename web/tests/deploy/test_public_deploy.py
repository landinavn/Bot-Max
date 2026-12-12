"""Synthetic filesystem rehearsal; no real Nginx, services, hosts or customer data."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
from types import SimpleNamespace

import pytest

spec=importlib.util.spec_from_file_location('public_deploy',Path(__file__).parents[2]/'deploy/deploy-public.py')
d=importlib.util.module_from_spec(spec);spec.loader.exec_module(d)


def bundle(tmp,*,unsafe=None):
    archive=tmp/'site.tar.gz'
    data=b'SYNTHETIC PUBLIC FILE'
    names=['index.html']+[f'page-{i}/index.html' for i in range(17)]
    rows=[dict(file=n,bytes=len(data),sha256=d.digest(data)) for n in names]
    with tarfile.open(archive,'w:gz') as tar:
        for name in names:
            info=tarfile.TarInfo(name);info.size=len(data)
            if unsafe=='link' and name=='index.html':
                info.type=tarfile.SYMTYPE;info.linkname='/etc/passwd';info.size=0
                tar.addfile(info)
            else:tar.addfile(info,io.BytesIO(data))
        if unsafe=='extra':
            info=tarfile.TarInfo('../outside.txt');info.size=3;tar.addfile(info,io.BytesIO(b'bad'))
    meta=dict(schema=1,mode='production',origin='https://app.wish-bot.ru',webOrdering=False,
        sourceCommit='a'*40,archiveSha256=d.digest(archive.read_bytes()),archiveBytes=archive.stat().st_size,
        publicRoutes=['/']+[f'/page-{i}/' for i in range(17)],privateRoutes=['/account'],
        unpackedBytes=sum(r['bytes'] for r in rows),files=rows)
    return archive,meta


@pytest.mark.parametrize('unsafe',['link','extra'])
def test_unsafe_tar_never_writes_outside_release(tmp_path,unsafe):
    archive,meta=bundle(tmp_path,unsafe=unsafe)
    target=tmp_path/'new';target.mkdir()
    with pytest.raises(ValueError):d.extract_checked(archive,target,meta)
    assert not (tmp_path/'outside.txt').exists()


def test_file_hash_mismatch_is_rejected(tmp_path):
    archive,meta=bundle(tmp_path);meta['files'][0]['sha256']='b'*64
    target=tmp_path/'new';target.mkdir()
    with pytest.raises(ValueError,match='checksum'):d.extract_checked(archive,target,meta)


def test_http_check_requires_exact_public_legal_texts(tmp_path, monkeypatch):
    routes = ('/legal/offer/', '/legal/privacy/', '/legal/cookies/', '/legal/photo-rules/', '/contacts/')
    body = b'Approved synthetic legal text'
    files = [dict(file=route.strip('/')+'/index.html',sha256=d.digest(body)) for route in routes]
    calls = []

    def request(route, _):
        calls.append(route)
        return (403 if route == '/legal/photo-rules/' else 200), '', body

    monkeypatch.setattr(d, 'http_probe', request)
    with pytest.raises(RuntimeError, match='/legal/photo-rules/'):
        d.verify_http(dict(files=files, publicRoutes=[]), tmp_path)
    assert calls == list(routes[:4])


@pytest.mark.parametrize('failure',[None,'http','config','reload','disk','hashinput','candidate','current'])
def test_switch_and_rollback_preserve_old_release_without_copying(tmp_path,monkeypatch,failure):
    archive,meta=bundle(tmp_path)
    current=tmp_path/'www/current';current.parent.mkdir()
    old=tmp_path/'old';old.mkdir();(old/'kept.txt').write_text('OLD SYNTHETIC RELEASE')
    raw_target = '../old'
    current.symlink_to(raw_target)
    vhost=tmp_path/'wish-app'
    original=b'server {\nserver_name app.wish-bot.ru;\n# original protected routes\n}\n'
    vhost.write_bytes(original)
    candidate=tmp_path/'candidate'
    candidate.write_text('server {\nserver_name app.wish-bot.ru;\nroot '+str(current)+';\n}\n')
    state=tmp_path/'state';releases=tmp_path/'releases'
    for k,v in dict(VHOST=vhost,CURRENT=current,STATE=state,RELEASES=releases).items():monkeypatch.setattr(d,k,v)
    monkeypatch.setattr(d.os,'geteuid',lambda:0)
    # Directories are intentionally owned by the real test user; emulate root ownership check only.
    real_stat=Path.stat
    def root_stat(self,*args,**kwargs):
        value=real_stat(self,*args,**kwargs)
        if self in (state,releases):
            return SimpleNamespace(st_uid=0,st_mode=value.st_mode)
        return value
    monkeypatch.setattr(Path,'stat',root_stat)
    monkeypatch.setattr(d.shutil,'which',lambda name:'/synthetic/'+name)
    calls=[]
    def run(command):
        calls.append(command)
        if failure=='config' and command==['nginx','-t'] and len(calls)==2:raise RuntimeError('synthetic config failure')
        if failure=='reload' and command==['systemctl','reload','nginx'] and calls.count(command)==1:raise RuntimeError('synthetic reload failure')
        return SimpleNamespace(stdout=b'',returncode=0)
    monkeypatch.setattr(d,'run',run)
    monkeypatch.setattr(d,'verify_http',lambda *_: (_ for _ in ()).throw(RuntimeError('synthetic HTTP failure')) if failure=='http' else None)
    metadata=tmp_path/'metadata.json';metadata.write_text(json.dumps(meta))
    expected_release = tmp_path/'foreign' if failure == 'current' else old
    plan=tmp_path/'plan.json';plan.write_text(json.dumps(dict(schema=1,host=d.HOST,reviewed_private_and_acme=True,
        current_vhost_sha256=d.digest(original),candidate_vhost_sha256=d.digest(candidate.read_bytes()),
        current_link_resolved_target=str(expected_release))))
    args=SimpleNamespace(archive=str(archive),metadata=str(metadata),metadata_sha256=d.digest(metadata.read_bytes()),
        plan=str(plan),plan_sha256=d.digest(plan.read_bytes()),candidate_vhost=str(candidate))
    if failure=='disk':
        monkeypatch.setattr(d.shutil,'disk_usage',lambda _:SimpleNamespace(free=meta['unpackedBytes']+d.MARGIN-1))
    if failure=='hashinput':
        archive.write_bytes(archive.read_bytes()+b'CHANGED')
    if failure=='candidate':
        candidate.write_text('CHANGED')
    if failure:
        expected_error=ValueError if failure in ('disk','hashinput','candidate','current') else RuntimeError
        with pytest.raises(expected_error):d.deploy(args)
        assert current.resolve()==old and vhost.read_bytes()==original
        assert str(current.readlink()) == raw_target
        assert not releases.exists() or list(releases.iterdir())==[]
    else:
        d.deploy(args)
        assert current.resolve().parent==releases and vhost.read_bytes()==candidate.read_bytes()
    assert (old/'kept.txt').read_text()=='OLD SYNTHETIC RELEASE'
    assert not any('botmax' in ' '.join(c) for c in calls)
    assert all(c in (['nginx','-t'],['systemctl','reload','nginx']) for c in calls)


def test_readiness_waits_for_new_worker_and_rejects_bad_tls(tmp_path, monkeypatch):
    body = b'new homepage'
    checks = iter([d.HTTPProbeError('/', 7), (200, '', b'old homepage'), (200, '', body)])
    pauses = []

    def probe(*_):
        item = next(checks)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(d, 'http_probe', probe)
    monkeypatch.setattr(d.time, 'sleep', pauses.append)
    d.wait_ready(tmp_path, d.digest(body))
    assert pauses == [0.5, 1]
    checks = iter([d.HTTPProbeError('/', 60)])
    with pytest.raises(d.HTTPProbeError, match='curl exit 60'):
        d.wait_ready(tmp_path, d.digest(body))
    assert pauses == [0.5, 1]


def test_readiness_gives_final_http_reason_with_bounded_retries(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(d.time, 'sleep', lambda delay: None)

    def stale(path, _directory):
        calls.append(path)
        return 200, 'x-robots-tag: noindex', b'old'

    monkeypatch.setattr(d, 'http_probe', stale)
    with pytest.raises(RuntimeError, match='five checks: GET / returned 200, noindex=True, expected body=False'):
        d.wait_ready(tmp_path, d.digest(b'new'))
    assert calls == ['/'] * 5


def test_stats_readiness_waits_for_the_new_proxy_even_if_root_already_switched(tmp_path, monkeypatch):
    body = b'new homepage'
    attempts = iter([(404, '', b''), (400, 'no-store, x-robots-tag: noindex', b'')])
    monkeypatch.setattr(d, 'http_probe', lambda *_: (200, '', body))
    monkeypatch.setattr(d, 'collector_probe', lambda *_: next(attempts))
    pauses = []
    monkeypatch.setattr(d.time, 'sleep', pauses.append)
    d.wait_ready(tmp_path, d.digest(body), stats=True)
    assert pauses == [0.5]


@pytest.mark.parametrize('bad_http', [False, True])
def test_static_only_switch_and_rollback_keep_the_installed_collector_and_vhost(tmp_path, monkeypatch, bad_http):
    archive, meta = bundle(tmp_path)
    state, releases, old = (tmp_path / name for name in ('state', 'releases', 'old'))
    old.mkdir()
    (old/'index.html').write_bytes(b'old homepage')
    current = tmp_path/'current'
    current.symlink_to(old)
    vhost = tmp_path/'vhost'
    vhost.write_text(f'server {{\nserver_name app.wish-bot.ru;\nroot {current};\n}}\n')
    vhost_before = vhost.stat().st_ino, vhost.read_bytes()
    for key, value in dict(VHOST=vhost, CURRENT=current, STATE=state, RELEASES=releases).items():
        monkeypatch.setattr(d, key, value)
    monkeypatch.setattr(d.os, 'geteuid', lambda: 0)
    real_stat = Path.stat

    def as_root(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if path in (state, releases) or path.is_relative_to(state):
            return SimpleNamespace(st_uid=0, st_mode=info.st_mode)
        return info

    monkeypatch.setattr(Path, 'stat', as_root)
    monkeypatch.setattr(d.shutil, 'which', lambda name: '/synthetic/' + name)
    calls = []
    monkeypatch.setattr(d, 'run', calls.append)

    def verify(*_, stats=False):
        assert stats
        if bad_http:
            raise RuntimeError('synthetic new homepage failure')

    monkeypatch.setattr(d, 'verify_http', verify)
    metadata = tmp_path/'metadata.json'
    metadata.write_text(json.dumps(meta))
    plan = tmp_path/'plan.json'
    config_hash = d.digest(vhost_before[1])
    plan.write_text(json.dumps(dict(schema=1, host=d.HOST, reviewed_private_and_acme=True,
        current_link_resolved_target=str(old), current_vhost_sha256=config_hash,
        candidate_vhost_sha256=config_hash, public_stats=True)))
    args = SimpleNamespace(archive=archive, metadata=metadata, metadata_sha256=d.digest(metadata.read_bytes()),
        plan=plan, plan_sha256=d.digest(plan.read_bytes()), candidate_vhost=vhost, keep_vhost=True)
    if bad_http:
        with pytest.raises(RuntimeError, match='synthetic new homepage failure'):
            d.deploy(args)
    else:
        journal = d.deploy(args)
        assert current.resolve().parent == releases
        ready = []
        monkeypatch.setattr(d, 'wait_ready', lambda directory, sha, **kw: ready.append((directory,sha,kw)))
        d.rollback_static(journal)
        assert ready == [(journal, d.digest(b'old homepage'), {'stats': True})]
    assert current.resolve() == old
    assert (vhost.stat().st_ino, vhost.read_bytes()) == vhost_before
    assert calls == [['nginx', '-t']]
