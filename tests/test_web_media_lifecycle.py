import sqlite3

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
