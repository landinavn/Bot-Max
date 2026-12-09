import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "switch_interface", Path(__file__).resolve().parents[1] / "ops/web-owner/switch-interface.py"
)
switch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(switch)


def release(root, label):
    files = {
        f"assets/index-{label}.js": f"console.log('{label}');".encode(),
        f"assets/index-{label}.css": f"/* {label} */".encode(),
        switch.ENTRY.as_posix(): (
            f'<script src="/account/assets/index-{label}.js"></script>'
            f'<link rel="stylesheet" href="/account/assets/index-{label}.css">'
        ).encode(),
    }
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    return {name: switch.checksum(body) for name, body in files.items()}


@pytest.fixture
def installed(tmp_path, monkeypatch):
    static, state, bundle = (tmp_path / name for name in ("served", "state", "bundle"))
    state.mkdir()
    monkeypatch.setattr(switch, "STATIC", static)
    monkeypatch.setattr(switch, "STATE", state)
    monkeypatch.setattr(switch, "ROOT", bundle)
    monkeypatch.setattr(switch, "checked_file", Path.read_bytes)
    monkeypatch.setattr(switch.time, "sleep", lambda delay: None)
    meta = {
        "candidate_commit": "0" * 40,
        "previous": release(static, "old"),
        "files": release(bundle, "new"),
    }
    entry = static / switch.ENTRY
    private = b"x-robots-tag: noindex\r\ncache-control: private, no-store"

    def probe(path, password=None):
        if path in switch.PUBLIC:
            return 200, b"", path.encode()
        if path == "/api/v1/me":
            return 401, private, b""
        if password is None:
            return 401, b'www-authenticate: basic "owner"\r\n' + private, b""
        asset = path.removeprefix("/account/")
        path = static / asset if asset.startswith("assets/") else entry
        return (200, private, path.read_bytes()) if path.exists() else (404, private, b"")

    return meta, entry, probe


def test_switches_assets_before_entry_and_rolls_back(installed, monkeypatch):
    meta, entry, probe = installed
    original = entry.read_bytes()
    write = switch.atomic_write

    def write_in_order(path, data, mode):
        if path == entry and data != original:
            assert all((entry.parents[1] / name).is_file()
                       for name in meta["files"] if name.startswith("assets/"))
        write(path, data, mode)

    monkeypatch.setattr(switch, "atomic_write", write_in_order)
    switch.change("apply", meta, "pw", probe)
    assert switch.checksum(entry.read_bytes()) == meta["files"][switch.ENTRY.as_posix()]
    switch.change("rollback", meta, "pw", probe)
    assert entry.read_bytes() == original


def test_post_switch_error_restores_html(installed):
    meta, entry, probe = installed
    original = entry.read_bytes()

    def unhealthy_candidate(path, password=None):
        if path == "/account/orders" and entry.read_bytes() != original:
            return 503, b"", b""
        return probe(path, password)

    with pytest.raises(switch.Refused, match="503.*Previous interface restored and verified"):
        switch.change("apply", meta, "pw", unhealthy_candidate)
    assert entry.read_bytes() == original


def test_updated_live_baseline_is_refused(installed):
    meta, entry, probe = installed
    entry.write_bytes(entry.read_bytes() + b"\n")
    modified = entry.read_bytes()
    with pytest.raises(switch.Refused, match="SHA-256 mismatch"):
        switch.change("apply", meta, "pw", probe)
    assert entry.read_bytes() == modified
    assert not list(switch.STATE.glob("*.html"))


def test_rollback_restores_files_even_when_proxy_is_unavailable(installed):
    meta, entry, probe = installed
    original = entry.read_bytes()
    switch.change("apply", meta, "pw", probe)

    def offline(path, password=None):
        return 503, b"", b""

    with pytest.raises(switch.Refused, match="Previous HTML restored.*503"):
        switch.change("rollback", meta, "pw", offline)
    assert entry.read_bytes() == original
