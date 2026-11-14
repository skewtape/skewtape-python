from __future__ import annotations

from pathlib import Path

import httpx
import pytest

import skewtape
from conftest import MockAPI, sha256


def test_download_verifies_and_resumes(api: MockAPI, tmp_path: Path) -> None:
    content = bytes(range(256)) * 40
    api.files["/files/fills.parquet"] = content
    client = httpx.Client(transport=api.transport())
    dest = tmp_path / "fills.parquet"
    # A partial download left behind: the rest comes through a Range request.
    (tmp_path / "fills.parquet.part").write_bytes(content[:3000])
    got = skewtape.download_file("https://files.example/files/fills.parquet", dest, sha256=sha256(content), client=client)
    assert got == dest
    assert dest.read_bytes() == content
    assert not (tmp_path / "fills.parquet.part").exists()
    assert api.requests[-1].headers["Range"] == "bytes=3000-"
    # Already there with the right digest: no request.
    before = len(api.requests)
    skewtape.download_file("https://files.example/files/fills.parquet", dest, sha256=sha256(content), client=client)
    assert len(api.requests) == before


def test_download_rejects_a_bad_checksum(api: MockAPI, tmp_path: Path) -> None:
    api.files["/files/x.bin"] = b"hello"
    client = httpx.Client(transport=api.transport())
    with pytest.raises(skewtape.ChecksumError) as info:
        skewtape.download_file("https://files.example/files/x.bin", tmp_path / "x.bin", sha256="00" * 32, client=client)
    assert info.value.actual == sha256(b"hello")
    assert not (tmp_path / "x.bin").exists()
    assert not (tmp_path / "x.bin.part").exists(), "a wrong file is not kept for a resume"


def test_verify_checksums(tmp_path: Path) -> None:
    (tmp_path / "markets.parquet").write_bytes(b"m")
    (tmp_path / "manifest.json").write_bytes(b"{}")
    lines = [f"{sha256(b'm')}  markets.parquet", f"{sha256(b'{}')}  manifest.json"]
    (tmp_path / "CHECKSUMS.sha256").write_text("\n".join(lines) + "\n")
    assert [p.name for p in skewtape.verify_checksums(tmp_path)] == ["markets.parquet", "manifest.json"]
    (tmp_path / "markets.parquet").write_bytes(b"changed")
    with pytest.raises(skewtape.ChecksumError) as info:
        skewtape.verify_checksums(tmp_path)
    assert info.value.path.name == "markets.parquet"
    (tmp_path / "markets.parquet").unlink()
    with pytest.raises(skewtape.SkewtapeError, match="missing"):
        skewtape.verify_checksums(tmp_path)


def test_a_complete_part_file_is_accepted_on_416(api: MockAPI, tmp_path: Path) -> None:
    content = bytes(range(256)) * 20
    api.files["/files/a.bin"] = content
    client = httpx.Client(transport=api.transport())
    dest = tmp_path / "a.bin"
    # A crash after the last write: the .part is whole, the host answers 416 to the range.
    (tmp_path / "a.bin.part").write_bytes(content)
    got = skewtape.download_file("https://files.example/files/a.bin", dest, sha256=sha256(content), client=client)
    assert got == dest and dest.read_bytes() == content
    assert not (tmp_path / "a.bin.part").exists()
    assert api.requests[-1].headers["Range"] == f"bytes={len(content)}-"
    # Without a digest the whole .part is taken as is.
    (tmp_path / "c.bin.part").write_bytes(content)
    api.files["/files/c.bin"] = content
    assert skewtape.download_file("https://files.example/files/c.bin", tmp_path / "c.bin", client=client).read_bytes() == content
    # A whole .part with the wrong bytes fails the check and is removed.
    api.files["/files/b.bin"] = b"right"
    (tmp_path / "b.bin.part").write_bytes(b"wrong")
    with pytest.raises(skewtape.ChecksumError):
        skewtape.download_file("https://files.example/files/b.bin", tmp_path / "b.bin", sha256=sha256(b"right"), client=client)
    assert not (tmp_path / "b.bin.part").exists() and not (tmp_path / "b.bin").exists()


def test_verify_checksums_refuses_paths_that_leave_the_folder(tmp_path: Path) -> None:
    (tmp_path / "CHECKSUMS.sha256").write_text(f"{sha256(b'x')}  ../outside.parquet\n")
    with pytest.raises(skewtape.SkewtapeError, match="outside the folder"):
        skewtape.verify_checksums(tmp_path)
    (tmp_path / "CHECKSUMS.sha256").write_text(f"{sha256(b'x')}  /etc/hosts\n")
    with pytest.raises(skewtape.SkewtapeError, match="outside the folder"):
        skewtape.verify_checksums(tmp_path)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.parquet").write_bytes(b"x")
    (tmp_path / "CHECKSUMS.sha256").write_text(f"{sha256(b'x')}  sub/a.parquet\n")
    assert [p.name for p in skewtape.verify_checksums(tmp_path)] == ["a.parquet"]
