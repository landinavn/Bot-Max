from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from botocore.exceptions import ClientError
import pytest

from media_legacy_plan import SHARE, SOURCES, build_plan, recheck, _read, _write
from media_retention import DAY, PRODUCTS, Ledger, Policy, RetentionError, observe_delivery
from media_retention_storage import version_remover


def receipt(*, owner=7, kind="image", token="synthetic-media"):
    attachment = SimpleNamespace(type=kind, payload=SimpleNamespace(token=token))
    response = SimpleNamespace(message=SimpleNamespace(
        recipient=SimpleNamespace(chat_type="dialog", user_id=owner),
        body=SimpleNamespace(mid="synthetic-mid", attachments=[attachment]),
    ))
    return response, attachment


@pytest.fixture
def ledger(tmp_path):
    tmp_path.chmod(0o700)
    return Ledger(tmp_path / "retention.sqlite", Policy(True, PRODUCTS), initialize=True)


@pytest.mark.parametrize("product", sorted(PRODUCTS))
def test_each_product_uses_same_durable_delivery_and_cleanup(ledger, product):
    ledger.begin("op1", product, 7, 100)
    ledger.advance("op1", "active", 100)
    entry = ("managed_local", "test-image", "rev-1")
    ledger.attach("op1", *entry)
    deliveries = [receipt(kind="image")]
    assert ledger.delivered("op1", deliveries, 101)
    ledger.close("op1", 102)
    checkpoint = ledger.restore_checkpoint()

    restarted = Ledger(ledger.path, ledger.policy)
    storage_bytes = {"test-image": b"synthetic"}
    max_attachment_bytes = bytes(storage_bytes["test-image"])
    def delete(path, revision):
        assert revision == "rev-1"
        return storage_bytes.pop(path, None) is not None

    assert restarted.sweep(102, {"managed_local": delete}, apply=True)["deleted"] == 1
    assert restarted.sweep(103, {"managed_local": delete}, apply=True)["deleted"] == 0
    assert max_attachment_bytes == b"synthetic" and not storage_bytes
    assert restarted.suppress_restore(*entry)
    with pytest.raises(RetentionError):
        restarted.restore_blocks([entry], checkpoint)
    assert restarted.restore_blocks([entry], restarted.restore_checkpoint()) == (True,)


@pytest.mark.parametrize("state", ["draft", "active", "paid", "delivery_failed", "provider_unknown"])
def test_open_states_and_failed_or_foreign_receipts_cannot_delete(ledger, state):
    ledger.begin("op1", "postcards", 7, 100)
    ledger.attach("op1", "managed_local", "test", "1")
    if state != "draft":
        ledger.advance("op1", state, 101)
    assert not ledger.delivered("op1", [receipt(owner=8)], 102)
    assert not ledger.delivered("op1", [(None, receipt()[1])], 102)
    assert not ledger.delivered("op1", [(receipt()[0], receipt(token="different")[1])], 102)
    if state == "provider_unknown":
        with pytest.raises(RetentionError):
            ledger.advance("op1", "paid", 102)
    backend = Mock(return_value=True)
    assert ledger.sweep(50 * DAY, {"managed_local": backend}, apply=True)["retained"] == 1
    backend.assert_not_called()


def test_hold_and_paid_upsell_keep_shared_result_past_grace(ledger):
    entry = ("managed_local", "test", "1")
    ledger.begin("op1", "postcards", 7, 100)
    ledger.advance("op1", "paid", 101)
    asset = ledger.attach("op1", *entry)
    ledger.delivered("op1", [receipt()], 102)
    ledger.close("op1", 103, continuation_seconds=60)
    backend = Mock(return_value=True)
    assert ledger.sweep(162, {"managed_local": backend}, apply=True)["retained"] == 1
    ledger.begin("upsell", "musical_card", 7, 162)
    ledger.advance("upsell", "paid", 162)
    assert ledger.attach("upsell", *entry) == asset
    assert ledger.sweep(999, {"managed_local": backend}, apply=True)["retained"] == 1
    ledger.delivered("upsell", [receipt(kind="video")], 1000)
    ledger.close("upsell", 1000)
    ledger.protect(asset, "incident")
    assert ledger.sweep(1001, {"managed_local": backend}, apply=True)["retained"] == 1
    backend.assert_not_called()


def test_lost_delete_response_fences_and_concurrent_retry_deletes_once(ledger):
    entry = ("managed_local", "test", "generation")
    ledger.begin("op1", "postcards", 7, 1)
    ledger.advance("op1", "active", 1)
    ledger.attach("op1", *entry)
    ledger.delivered("op1", [receipt()], 2)
    ledger.close("op1", 3)
    error = Mock(side_effect=TimeoutError)
    assert ledger.sweep(3, {"managed_local": error}, apply=True)["retry"] == 1
    assert ledger.suppress_restore(*entry)
    restarted = Ledger(ledger.path, ledger.policy)
    restarted.begin("different-op", "animation", 7, 4)
    with pytest.raises(RetentionError):
        restarted.attach("different-op", *entry)
    backend = Mock(return_value=True)
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(Ledger(ledger.path, ledger.policy).sweep, 5,
                            {"managed_local": backend}, apply=True) for _ in range(2)]
        assert sum(job.result()["deleted"] for job in jobs) == 1
    backend.assert_called_once_with("test", "generation")


def test_draft_requires_authoritative_checkout_closure_and_last_activity(ledger):
    ledger.begin("draft", "postcards", 7, 0)
    ledger.attach("draft", "review_only", "historical", "unspecified")
    ledger.touch_draft("draft", DAY)
    with pytest.raises(RetentionError):
        ledger.abandon_draft("draft", 7 * DAY, checkout_closed=True)
    with pytest.raises(RetentionError):
        ledger.abandon_draft("draft", 10 * DAY, checkout_closed=False)
    ledger.abandon_draft("draft", 8 * DAY, checkout_closed=True)
    backend = Mock()
    assert ledger.sweep(8 * DAY, {"review_only": backend}, apply=True)["unsupported"] == 1
    backend.assert_not_called()
    with pytest.raises(RetentionError):
        Ledger(ledger.path).sweep(8 * DAY, {}, apply=True)


async def test_shadow_observations_are_optional_and_do_not_create_cleanup_jobs(ledger, monkeypatch):
    monkeypatch.setenv("BOTMAX_MEDIA_RETENTION_LEDGER", str(ledger.path))
    message, attachment = receipt(kind="video")
    await observe_delivery("animation", "job1", 7, message, attachment)
    await observe_delivery("animation", "job1", 7, message, attachment)
    await observe_delivery("animation", "job2", 8, message, attachment)
    with ledger._connection() as db:
        row, = db.execute("SELECT * FROM observations").fetchall()
        assert row["product"] == "animation" and row["slot"] == 0
        assert "job1" not in repr(dict(row)) and "synthetic" not in repr(dict(row))
        assert not db.execute("SELECT * FROM assets").fetchall()


def test_versioned_s3_adapter_does_not_delete_changed_or_unversioned_data():
    client = Mock()
    missing = ClientError({"Error": {"Code": "NoSuchVersion"},
                           "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
    client.head_object.side_effect = [{"VersionId": "v1"}, missing, missing]
    remover = version_remover(client, "private-synthetic")
    assert remover("test", "v1")
    assert remover("test", "v1")
    client.delete_object.assert_called_once_with(Bucket="private-synthetic", Key="test", VersionId="v1")
    with pytest.raises(ValueError):
        remover("test", "null")
    with pytest.raises(ValueError):
        version_remover(client, "vision-board-bot-images")
    client.head_object.side_effect = None
    client.head_object.return_value = {"VersionId": "v2"}
    with pytest.raises(ValueError):
        remover("test", "v1")
    assert client.delete_object.call_count == 1


def test_legacy_plan_distinguishes_shared_only_from_live_and_held_and_rechecks(tmp_path):
    reviews = {"evidence": {"hold"}, "service": {"logo"}}
    refs = {key: {SHARE} for key in ("isolated", "use", "logo", "hold", "at-race", "db-linked")}
    refs["db-linked"].add(("completed", "postcards"))
    contents = [dict(Key=key, LastModified=datetime(2026, 12, 3, tzinfo=timezone.utc), ETag='"old"', Size=1)
                for key in (*refs, "unmatched")]
    client = Mock()
    client.get_paginator.return_value.paginate.return_value = [{"Contents": contents}]
    incomplete = build_plan(client, refs, reviews, None, 100)
    assert incomplete["counts"]["needs_review"] == 3
    assert incomplete["counts"]["shared_only"] == 5
    assert incomplete["counts"]["unmatched"] == 1
    snapshot = {name: {"observed_at": 100, "complete": True, "keys": ["use"] if name == "fsm" else []}
                for name in SOURCES}
    first = build_plan(client, refs, reviews, snapshot, 101)
    assert first["counts"]["reviewable"] == 2
    assert first["counts"]["external_dependency"] == 1
    assert first["counts"]["protected"] == 2
    tmp_path.chmod(0o700)
    target = tmp_path / "plan.json"
    _write(target, first)
    assert target.stat().st_mode & 0o777 == 0o600
    assert recheck(_read(target), build_plan(client, refs, reviews, snapshot, 102)) == "unchanged_for_review"
    contents[0]["ETag"] = '"new"'
    assert recheck(first, build_plan(client, refs, reviews, snapshot, 103)) == "changed"
    contents[0]["ETag"] = '"old"'
    snapshot["provider_jobs"]["keys"] = ["at-race"]
    assert recheck(first, build_plan(client, refs, reviews, snapshot, 104)) == "changed"
    client.delete_object.assert_not_called()


def test_mixed_delivery_and_an_unverified_product_block_removal(ledger):
    ledger.begin("album", "photosession", 7, 100, expected_slots=2)
    ledger.advance("album", "paid", 101)
    ledger.attach("album", "managed_local", "test-photo", "revision")
    confirmed = receipt()
    assert not ledger.delivered("album", [confirmed, (None, confirmed[1])], 102)
    with pytest.raises(RetentionError):
        ledger.close("album", 103)
    assert not ledger.record_slot("album", 0, *confirmed, 103)
    restarted = Ledger(ledger.path, ledger.policy)
    with pytest.raises(RetentionError):
        restarted.record_slot("album", 1, *confirmed, 104)
    assert restarted.record_slot("album", 1, *receipt(token="second-slot"), 104)
    restarted.close("album", 104)
    unverified = Ledger(ledger.path, Policy(True, frozenset({"song"})))
    remove = Mock(return_value=True)
    assert unverified.sweep(105, {"managed_local": remove}, apply=True)["retained"] == 1
    remove.assert_not_called()
