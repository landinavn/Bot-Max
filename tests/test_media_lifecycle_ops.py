import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
from unittest.mock import Mock

import pytest

from config import Config
from media_legacy_inventory import BUCKET, _write_details, database_references, summarize
from media_safe_backup import backup
from media_scratch import LEASE, ROOT_VARIABLE, sweep, temporary_media


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    root.mkdir(mode=0o700)
    monkeypatch.setenv(ROOT_VARIABLE, str(root))
    return root


def test_sweep_preserves_active_batches_and_unmanaged_paths(scratch, tmp_path):
    outside = tmp_path / "source.jpg"
    outside.write_bytes(b"synthetic")
    (scratch / "draft.jpg").write_bytes(b"durable")
    live = next(scratch.iterdir())
    (scratch / "batch-symlink").symlink_to(tmp_path, target_is_directory=True)
    with temporary_media(prefix="local-") as directory:
        os.utime(Path(directory) / LEASE, (1, 1))
        assert sweep(apply=True, now=200000) == dict(
            active=1, young=0, eligible=0, removed=0, unverified=2, errors=0)
        assert Path(directory).is_dir()
    assert live.read_bytes() == b"durable"
    assert outside.read_bytes() == b"synthetic"


def test_abrupt_exit_is_detectable_and_removal_is_idempotent(scratch):
    child = (
        "import os; from pathlib import Path; from media_scratch import temporary_media; "
        "batch=temporary_media(prefix='crash-'); path=Path(batch.__enter__()); "
        "(path/'photo.jpg').write_bytes(b'image'); os._exit(0)"
    )
    subprocess.run([sys.executable, "-c", child], check=True)
    directory, = scratch.iterdir()
    (directory / "external").symlink_to(scratch.parent, target_is_directory=True)
    os.utime(directory / LEASE, (1, 1))
    assert sweep(now=200000)["eligible"] == 1
    assert directory.exists()
    assert sweep(apply=True, now=200000)["removed"] == 1
    assert sweep(apply=True, now=200000)["removed"] == 0


def test_invalid_directory_permissions_rejected(scratch):
    scratch.chmod(0o755)
    with pytest.raises(ValueError):
        sweep(apply=True)


def test_allowlisted_backup_can_restore_sqlite_and_omits_temporary_files(tmp_path):
    tmp_path.joinpath("client.jpg").write_bytes(b"synthetic media")
    tmp_path.joinpath("media.sqlite3.required").write_text("111\n")
    for name in ("database.sqlite3", "media.sqlite3"):
        with sqlite3.connect(tmp_path / name) as db:
            db.execute("CREATE TABLE probe (value TEXT)")
            db.execute("INSERT INTO probe VALUES ('synthetic')")
    buffer = io.BytesIO()
    backup(buffer, tmp_path / "database.sqlite3", tmp_path / "media.sqlite3")
    with tarfile.open(fileobj=io.BytesIO(buffer.getvalue()), mode="r:gz") as archive:
        assert set(archive.getnames()) == {"database.sqlite3", "private_media.sqlite3", "private_media.sqlite3.required"}
        assert all(member.mode == 0o600 for member in archive)
        restored = tmp_path / "restored.sqlite3"
        restored.write_bytes(archive.extractfile("database.sqlite3").read())
        with sqlite3.connect(restored) as db:
            assert db.execute("SELECT value FROM probe").fetchone() == ("synthetic",)


def test_legacy_inventory_preserves_protected_and_ambiguous_references(tmp_path):
    dbfile = tmp_path / "orders.sqlite3"
    base = f"https://storage.yandexcloud.net/{BUCKET}"
    with sqlite3.connect(dbfile) as db:
        db.execute("CREATE TABLE postcard_requests (status TEXT, result_url TEXT, data TEXT)")
        db.executemany("INSERT INTO postcard_requests VALUES (?,?,?)", [
            ("delivered", base + "/vision-boards/done.png", "{}"),
            ("delivered", base + "/vision-boards/shared.png", "{}"),
            ("submitting", None, json.dumps({"input": base + "/vision-boards/shared.png?sig=hidden"})),
            ("manual", None, json.dumps({"input": base + "/legacy-inputs/child.png"})),
        ])
        db.execute("CREATE TABLE stale_import (result_url TEXT)")
        db.execute("INSERT INTO stale_import VALUES (?)", (base + "/videos/unknown.mp4",))
        db.execute("CREATE TABLE ded_moroz_avatar (reference_url TEXT)")
        db.execute("INSERT INTO ded_moroz_avatar VALUES (?)", (base + "/studio/default.png",))
    keys = ("vision-boards/done.png", "vision-boards/shared.png", "legacy-inputs/child.png",
            "videos/unknown.mp4", "studio/default.png", "old.zip", "some-other-key")
    sdk = Mock()
    sdk.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": key, "Size": 10} for key in keys[:3]]},
        {"Contents": [{"Key": key, "Size": 10} for key in keys[3:]]},
    ]
    config = Config(token="fake", photo_path=Path("unused"))
    refs = database_references(dbfile, config)
    details = []
    report = summarize(sdk, refs, {"service": set(), "evidence": {"old.zip"}}, details)
    assert report["classes"] == {
        "completed": 1, "active": 2, "referenced_unverified": 1, "service": 1, "evidence": 1, "unmatched": 1,
    }
    assert report["objects"] == 7
    assert "some-other-key" not in repr(report)
    assert "hidden" not in repr(details)
    sdk.get_paginator.assert_called_once_with("list_objects_v2")
    sdk.delete_object.assert_not_called()
    file = tmp_path / "private-report.jsonl"
    _write_details(file, details)
    assert file.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        _write_details(file, details)


def test_studio_backup_preserves_order_media_but_excludes_interrupted_transfers(tmp_path):
    studio = tmp_path / "studio"
    child = studio / "order-test"
    child.mkdir(parents=True)
    (child / "result.mp4").write_bytes(b"synthetic durable")
    (child / (".legacy-" + "0" * 32)).write_bytes(b"synthetic partial")
    (child / (".frame-" + "0" * 32 + ".png")).write_bytes(b"synthetic partial")
    source = tmp_path / "db.sqlite3"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE probe (value TEXT)")
    buffer = io.BytesIO()
    backup(buffer, source, studio=studio)
    with tarfile.open(fileobj=io.BytesIO(buffer.getvalue()), mode="r:gz") as archive:
        assert set(archive.getnames()) == {"database.sqlite3", "studio_files/order-test/result.mp4"}
