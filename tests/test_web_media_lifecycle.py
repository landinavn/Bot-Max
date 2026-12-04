import sqlite3

import pytest

from media_lifecycle_runtime import digest
from media_lifecycle_web import pending_web_refs
from private_media import PREFIX


def test_web_graph_protects_active_reuse_and_open_download_windows(tmp_path):
    business = tmp_path / 'business.sqlite3'
    registry = tmp_path / 'private.sqlite3'
    with sqlite3.connect(business) as db:
        db.executescript("""
            CREATE TABLE web_postcards(id,owner,state,ready_at,asset_id);
            CREATE TABLE web_service_drafts(id,owner,stage,ready_at,asset,source_work,source_draft,audio_work);
            CREATE TABLE account_data_works(public_id,account_id,order_id,asset_id);
            INSERT INTO web_postcards VALUES('old-card','owner','ready',10,'image');
            INSERT INTO web_postcards VALUES('new-card','owner','ready',200000,'fresh-image');
            INSERT INTO web_service_drafts VALUES('music','owner','held',NULL,'output','card-work',NULL,'audio-work');
            INSERT INTO web_service_drafts VALUES('song','owner','ready',10,'audio',NULL,NULL,NULL);
            INSERT INTO account_data_works VALUES('card-work','owner','old-card','image');
            INSERT INTO account_data_works VALUES('audio-work','owner','song','audio');
        """)
    with sqlite3.connect(registry) as db:
        db.executescript("""
            CREATE TABLE media_objects(id,owner_id,order_id,operation_id,owner_namespace,state);
            INSERT INTO media_objects VALUES('image','owner','old-card','one','account','ready');
            INSERT INTO media_objects VALUES('audio','owner','song','two','account','ready');
            INSERT INTO media_objects VALUES('fresh-image','owner','new-card','three','account','ready');
            INSERT INTO media_objects VALUES('output','owner','music','four','account','ready');
            INSERT INTO media_objects VALUES('orphan','owner','unknown','five','account','ready');
        """)
    expected = lambda *values: {digest(PREFIX + value) for value in values}
    assert pending_web_refs(business, registry, now=250000) == expected('image','audio','fresh-image','output','orphan')
    assert pending_web_refs(business, registry, now=300000) == expected('image','audio','output','orphan')
    with sqlite3.connect(business) as db:
        db.execute("UPDATE web_service_drafts SET stage='ready',ready_at=200001 WHERE id='music'")
    assert pending_web_refs(business, registry, now=460000) == expected('orphan')


def test_local_web_cleanup_preserves_paid_and_unknown_sources(tmp_path, monkeypatch):
    from hashlib import sha256
    from unittest.mock import Mock

    from media_lifecycle_jobs import sweep, web_file_backends
    from media_retention import RetentionError
    from media_lifecycle_runtime import APPLY, STATE, ManagedLedger, _lock
    from media_lifecycle_web import local_web_store, minimize_unpaid_drafts, register_web_file, web_retention_snapshot
    from media_retention_storage import exact_local_remover

    business = tmp_path / 'business.sqlite3'
    registry = tmp_path / 'registry.sqlite3'
    root = tmp_path / 'media'
    root.mkdir(mode=0o700)
    uploads = tmp_path / 'uploads'
    uploads.mkdir(mode=0o700)
    ledger_path = tmp_path / 'ledger.sqlite3'
    ledger = ManagedLedger(ledger_path, initialize=True)
    ledger.initialize_managed()
    monkeypatch.setenv(STATE, str(ledger_path))
    monkeypatch.setenv(APPLY, 'true')
    with sqlite3.connect(business) as db:
        db.executescript('''
            CREATE TABLE web_postcards(id,owner,state,ready_at,asset_id,editor,cancelled,expires,reservation_id);
            CREATE TABLE web_service_drafts(id,owner,stage,ready_at,asset,source_work,source_draft,audio_work);
            CREATE TABLE account_data_works(public_id,account_id,order_id,asset_id);
            CREATE TABLE web_media_delivery(owner,order_id,available_until,product);
            CREATE TABLE web_postcard_jobs(draft_id);
            CREATE TABLE web_checkout_drafts(draft_id);
            INSERT INTO web_postcards VALUES('unpaid','owner','draft',NULL,'future',1,0,50,NULL);
            INSERT INTO web_postcards VALUES('paid','owner','draft',NULL,'future',1,0,50,NULL);
            INSERT INTO web_postcards VALUES('referenced','owner','draft',NULL,'future',1,0,50,NULL);
            INSERT INTO web_checkout_drafts VALUES('paid');
            INSERT INTO web_service_drafts VALUES('musical','owner','held',NULL,'future',NULL,'referenced','song-work');
            INSERT INTO account_data_works VALUES('song-work','owner','song','00000000000000000000000000000003');
            INSERT INTO web_service_drafts VALUES('song','owner','ready',10,'00000000000000000000000000000003',NULL,NULL,NULL);
            INSERT INTO web_service_drafts VALUES('video','owner','ready',10,'00000000000000000000000000000004',NULL,NULL,NULL);
            INSERT INTO web_media_delivery VALUES('owner','song',90,'song'),('owner','video',90,'musical_card'),
                ('owner','unpaid',NULL,'postcards'),('owner','paid',NULL,'postcards'),('owner','referenced',NULL,'postcards');
            ALTER TABLE web_postcards ADD COLUMN wish TEXT DEFAULT 'synthetic';
            ALTER TABLE web_postcards ADD COLUMN photo TEXT DEFAULT '';
            ALTER TABLE web_postcards ADD COLUMN photo_sha256 TEXT DEFAULT 'synthetic';
            ALTER TABLE web_postcards ADD COLUMN photo_size INTEGER DEFAULT 100;
            ALTER TABLE web_service_drafts ADD COLUMN discarded_at INTEGER;
            ALTER TABLE web_service_drafts ADD COLUMN updated INTEGER;
            ALTER TABLE web_service_drafts ADD COLUMN details TEXT;
            ALTER TABLE web_service_drafts ADD COLUMN occasion TEXT;
            ALTER TABLE web_service_drafts ADD COLUMN style TEXT;
            ALTER TABLE web_service_drafts ADD COLUMN lyrics TEXT;
            ALTER TABLE web_service_drafts ADD COLUMN tags TEXT;
            ALTER TABLE web_service_drafts ADD COLUMN title TEXT;
            ALTER TABLE web_service_drafts ADD COLUMN reservation TEXT;
            ALTER TABLE web_service_drafts ADD COLUMN provider_job TEXT;
            ALTER TABLE web_service_drafts ADD COLUMN source_bound_at INTEGER;
            ALTER TABLE web_service_drafts ADD COLUMN audio_bound_at INTEGER;
            ALTER TABLE web_media_delivery ADD COLUMN processed_at INTEGER;
        ''')
    records = [('unpaid',1),('paid',2),('song',3),('video',4),('referenced',5),('mismatched',6)]
    files = {}
    with sqlite3.connect(registry) as db:
        db.execute('CREATE TABLE media_objects(id,owner_id,order_id,operation_id,owner_namespace,state)')
        for order, number in records:
            name = f'{number:032x}'
            path = (root if order in ('song', 'video') else uploads) / name
            data = f'synthetic {number}'.encode()
            path.write_bytes(data)
            path.chmod(0o600)
            files[order] = path
            register_web_file(path.parent, name, 'owner', sha256(data).hexdigest(), path.stat())
            db.execute('INSERT INTO media_objects VALUES(?,?,?, ?,\'account\',\'ready\')', (name,'owner',order,'test'))
    held, ready = web_retention_snapshot(business, registry, now=100)
    assert {digest(PREFIX + files[label].name) for label in ('unpaid','video')} == ready.keys()
    stores = web_file_backends([root, uploads], None)
    assert stores.keys() == {local_web_store(root), local_web_store(uploads)}
    with pytest.raises(RetentionError):
        web_file_backends([root], tmp_path)
    with pytest.raises(RetentionError):
        web_file_backends([uploads, uploads], None)
    remove = Mock(side_effect=exact_local_remover(root, evidence=True))
    stores[local_web_store(root)] = remove
    with _lock(exclusive=True):
        results = sweep(ledger, {}, held, {'postcards','song','musical_card'}, stores, 100,
                        web_ready=ready, apply=True, refresh=lambda: ({}, held, {}, ready))
    assert results['deleted'] == 2
    assert not files['unpaid'].exists() and not files['video'].exists()
    assert all(files[label].exists() for label in ('song','paid','referenced','mismatched'))
    assert remove.call_count == 1
    hold = {digest(PREFIX + files['unpaid'].name)}
    assert minimize_unpaid_drafts(business, registry, now=100, products={'postcards'}, held=hold) == 0
    assert minimize_unpaid_drafts(business, registry, now=100, products={'song'}, held=set()) == 0
    assert minimize_unpaid_drafts(business, registry, now=100, products={'postcards'}, held=set()) == 1
    assert minimize_unpaid_drafts(business, registry, now=100, products={'postcards'}, held=set()) == 0
    with sqlite3.connect(business) as db:
        assert db.execute('SELECT id,wish,photo_sha256 FROM web_postcards ORDER BY id').fetchall() == [
            ('paid', 'synthetic', 'synthetic'), ('referenced', 'synthetic', 'synthetic'), ('unpaid', '', None),
        ]
