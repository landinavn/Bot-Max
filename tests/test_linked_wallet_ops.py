import os
from pathlib import Path
import socket
import subprocess
import sys

import pytest


OPS = Path(__file__).resolve().parents[1] / 'ops/linked-wallet'


def invoke(script, *arguments):
    return subprocess.run([sys.executable, '-B', str(OPS / script), *map(str, arguments)],
                          text=True, capture_output=True)


def test_same_volume_move_keeps_every_inode_and_data(tmp_path):
    source, target = tmp_path / 'old-studio', tmp_path / 'new-studio'
    source.mkdir()
    content = source / 'synthetic.bin'
    content.write_bytes(b'fixture')
    before = content.stat()
    assert invoke('move-studio.py', source, target).returncode == 0
    assert source.is_dir() and not target.exists()
    assert invoke('move-studio.py', source, target, '--rename-offline').returncode == 0
    moved = target / content.name
    assert not source.exists() and moved.read_bytes() == b'fixture'
    assert (moved.stat().st_ino, moved.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


@pytest.mark.parametrize('external_reference', ['symlink', 'hardlink'])
def test_studio_move_blocks_linked_files(tmp_path, external_reference):
    source = tmp_path / 'studio'
    source.mkdir()
    original = tmp_path / 'outside'
    original.write_bytes(b'fixture')
    path = source / 'reference'
    if external_reference == 'symlink':
        path.symlink_to(original)
    else:
        os.link(original, path)
    result = invoke('move-studio.py', source, tmp_path / 'candidate', '--rename-offline')
    assert result.returncode != 0
    assert source.is_dir() and original.exists()


def test_dead_unix_socket_is_removed_and_live_peer_survives(tmp_path):
    path = tmp_path / 'controller.sock'
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        server.listen(1)
        assert invoke('prepare-sockets.py', path).returncode != 0
        assert path.is_socket()
    assert invoke('prepare-sockets.py', path).returncode == 0
    assert not path.exists()
    path.write_text('fixture')
    assert invoke('prepare-sockets.py', path).returncode != 0
    assert path.is_file()
