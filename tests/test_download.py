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


def test_a_part_longer_than_the_file_starts_over(api: MockAPI, tmp_path: Path) -> None:
    # The file at the URL was rebuilt smaller, or the .part is another file's:
    # the 416's size is not what the .part holds, so the download starts over.
    content = b"the rebuilt, shorter file"
    api.files["/files/r.bin"] = content
    client = httpx.Client(transport=api.transport())
    (tmp_path / "r.bin.part").write_bytes(b"x" * 100)
    got = skewtape.download_file("https://files.example/files/r.bin", tmp_path / "r.bin", client=client)
    assert got.read_bytes() == content
    assert not (tmp_path / "r.bin.part").exists()
    ranged, plain = api.requests[-2:]
    assert ranged.headers["Range"] == "bytes=100-" and "Range" not in plain.headers


def _bundle(api: MockAPI, files: dict[str, bytes]) -> None:
    """A delta whose files, CHECKSUMS.sha256 among them, are on the file host."""
    lines = [f"{sha256(c)}  {p}" for p, c in files.items()]
    files = {**files, "CHECKSUMS.sha256": ("\n".join(lines) + "\n").encode()}
    api.bundles = [
        {
            "id": "skewtape-delta-2026-11",
            "name": "Delta 2026-11",
            "description": "Changes from the October snapshot.",
            "files": [{"path": p, "bytes": len(c), "sha256": sha256(c)} for p, c in files.items()],
        }
    ]
    for p, c in files.items():
        api.files[f"/skewtape-delta-2026-11/{p}"] = c


def test_download_bundle_by_key(sk: skewtape.Skewtape, api: MockAPI, tmp_path: Path) -> None:
    files = {"manifest.json": b"{}", "changes/markets.parquet": b"m" * 300}
    _bundle(api, files)
    plain = httpx.Client(transport=api.transport())
    [b] = sk.download.bundles()
    assert b.id == "skewtape-delta-2026-11"
    seen: list[str] = []
    got = sk.download.bundle("skewtape-delta-2026-11", tmp_path, client=plain, on_progress=lambda p, done, total: seen.append(p))
    assert got == tmp_path
    assert (tmp_path / "changes" / "markets.parquet").read_bytes() == b"m" * 300
    assert sorted(p for _, p in api.links) == ["CHECKSUMS.sha256", "changes/markets.parquet", "manifest.json"]
    assert "changes/markets.parquet" in seen
    for r in api.requests:
        if r.url.host == "files.example":
            assert "X-API-Key" not in r.headers, "the file host never sees the key"
        else:
            assert r.headers["X-API-Key"] == "st_test_key"
    # Run again: every file is there with its sha256, so no link is asked for.
    before = len(api.links)
    sk.download.bundle("skewtape-delta-2026-11", tmp_path, client=plain)
    assert len(api.links) == before


def test_download_file_by_key(sk: skewtape.Skewtape, api: MockAPI, tmp_path: Path) -> None:
    _bundle(api, {"changes/markets.parquet": b"x" * 10})
    plain = httpx.Client(transport=api.transport())
    dest = sk.download.file("skewtape-delta-2026-11", "changes/markets.parquet", tmp_path / "m.parquet", client=plain)
    assert dest.read_bytes() == b"x" * 10
    assert api.links == [("skewtape-delta-2026-11", "changes/markets.parquet")]
    link = sk.download.url("skewtape-delta-2026-11", "changes/markets.parquet")
    assert link.url == "https://files.example/skewtape-delta-2026-11/changes/markets.parquet"
    with pytest.raises(skewtape.NotFoundError, match="lists no file nope.parquet"):
        sk.download.file("skewtape-delta-2026-11", "nope.parquet", tmp_path / "n", client=plain)
    with pytest.raises(skewtape.NotFoundError, match="not among the bundles"):
        sk.download.bundle("skewtape-history-2026-11", tmp_path, client=plain)


def test_download_bundle_refuses_a_path_outside_the_folder(sk: skewtape.Skewtape, api: MockAPI, tmp_path: Path) -> None:
    _bundle(api, {"../escape.bin": b"no"})
    with pytest.raises(skewtape.SkewtapeError, match="a path outside the folder"):
        sk.download.bundle("skewtape-delta-2026-11", tmp_path / "b", client=httpx.Client(transport=api.transport()))
    assert not (tmp_path / "escape.bin").exists()
    assert api.links == []


def test_download_by_key_below_builder(sk: skewtape.Skewtape, api: MockAPI) -> None:
    api.errors["/v1/bundles"] = (
        403,
        {"error": {"code": "forbidden_plan", "message": "Downloads with an API key need the builder plan; a History purchase downloads from the dashboard.", "docs_url": "", "request_id": "req_403", "plan": "builder"}},
    )
    with pytest.raises(skewtape.ForbiddenPlanError) as info:
        sk.download.bundles()
    assert info.value.plan == "builder"
