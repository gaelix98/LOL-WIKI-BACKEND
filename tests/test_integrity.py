import hashlib
from pathlib import Path

import pytest

from lolwiki.ingestion.integrity import sha256_file, verify_snapshot


@pytest.mark.parametrize("content", [b"", b"abc", b"\xff\r\n\x00"])
def test_hashes_original_bytes(tmp_path: Path, content: bytes):
    path = tmp_path / "snapshot.json"
    path.write_bytes(content)
    assert sha256_file(path) == hashlib.sha256(content).hexdigest()
    assert path.read_bytes() == content


def test_missing_snapshot(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        sha256_file(tmp_path / "missing.json")


def test_verify_snapshot(tmp_path: Path):
    path = tmp_path / "item.json"
    path.write_bytes(b'{"cost":100}')
    recorded = sha256_file(path)
    assert verify_snapshot(path, recorded) is None


def test_verify_changed_snapshot_leaves_it_untouched(tmp_path: Path):
    path = tmp_path / "item.json"
    path.write_bytes(b'{"cost":100}')
    recorded = sha256_file(path)
    path.write_bytes(b'{"cost":101}')
    with pytest.raises(ValueError):
        verify_snapshot(path, recorded)
    assert path.read_bytes() == b'{"cost":101}'


def test_verify_missing_snapshot(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        verify_snapshot(tmp_path / "missing.json", "0" * 64)
