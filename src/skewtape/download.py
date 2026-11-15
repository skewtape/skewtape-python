"""Files from a bundle: a download that resumes and checks its sha256, and the
check of a whole folder against its CHECKSUMS.sha256.

The History snapshot and the monthly deltas ship as files behind links that
work for an hour: a Builder or Pro key asks for them (sk.download.file and
sk.download.bundle, through POST /v1/downloads/{bundle}/url), and the
dashboard hands them out too. This module takes the link itself.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from pathlib import Path

import httpx

from .errors import SkewtapeError

CHUNK = 1 << 20


class ChecksumError(SkewtapeError):
    """A downloaded file's sha256 is not the one expected; .path names it."""

    def __init__(self, path: Path, expected: str, actual: str):
        super().__init__(f"{path}: sha256 {actual} is not the expected {expected}")
        self.path = path
        self.expected = expected
        self.actual = actual


def download_file(
    url: str,
    dest: str | os.PathLike[str],
    *,
    sha256: str | None = None,
    client: httpx.Client | None = None,
    on_progress: Callable[[int, int | None], None] | None = None,
) -> Path:
    """Download url to dest, resuming a partial download (dest with a .part
    suffix) with a Range request, and verify sha256 when given. Returns dest.
    A dest that exists with the expected sha256 is not downloaded again; a
    .part that already holds the whole file (the host answers 416 to the
    range) goes straight to the check."""
    dest = Path(dest)
    if dest.exists() and sha256 and _sha256_of(dest) == sha256.lower():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    own = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(60.0), follow_redirects=True)
    try:
        for _ in range(2):
            headers = {"Range": f"bytes={have}-"} if have else {}
            restart = False
            with client.stream("GET", url, headers=headers) as resp:
                complete = False
                if have and resp.status_code == 416:
                    # 416 on a resume: the .part is whole when the file's size
                    # (Content-Range: bytes */N) is what it holds; otherwise it
                    # is longer than the file or another file's, so start over.
                    if _unsatisfied_total(resp) == have:
                        complete = True
                    else:
                        restart = True
                elif have and resp.status_code == 200:
                    # The server ignored the range: start over.
                    have = 0
                elif have and resp.status_code != 206:
                    raise SkewtapeError(f"download {url}: HTTP {resp.status_code} on resume", status=resp.status_code)
                elif not have and resp.status_code != 200:
                    raise SkewtapeError(f"download {url}: HTTP {resp.status_code}", status=resp.status_code)
                if not complete and not restart:
                    total = _total_size(resp, have)
                    mode = "ab" if have else "wb"
                    done = have
                    with open(part, mode) as f:
                        for chunk in resp.iter_bytes(CHUNK):
                            f.write(chunk)
                            done += len(chunk)
                            if on_progress:
                                on_progress(done, total)
            if not restart:
                break
            part.unlink(missing_ok=True)
            have = 0
    finally:
        if own:
            client.close()
    if sha256:
        actual = _sha256_of(part)
        if actual != sha256.lower():
            part.unlink(missing_ok=True)
            raise ChecksumError(dest, sha256.lower(), actual)
    os.replace(part, dest)
    return dest


def verify_checksums(folder: str | os.PathLike[str], checksums: str = "CHECKSUMS.sha256") -> list[Path]:
    """Check every file a bundle's CHECKSUMS.sha256 lists ("<sha256>  <path>",
    one per line). Returns the paths checked; raises ChecksumError on the first
    mismatch and SkewtapeError on a listed file that is missing or on a path
    that leaves the folder (absolute, or with a .. segment)."""
    folder = Path(folder)
    checked: list[Path] = []
    for line in (folder / checksums).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        digest, _, rel = line.partition(" ")
        rel = rel.strip().lstrip("*")
        if Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise SkewtapeError(f"{checksums} names {rel}, a path outside the folder")
        path = folder / rel
        if not path.exists():
            raise SkewtapeError(f"{path}: listed in {checksums} and missing")
        actual = _sha256_of(path)
        if actual != digest.lower():
            raise ChecksumError(path, digest.lower(), actual)
        checked.append(path)
    return checked


def _sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _unsatisfied_total(resp: httpx.Response) -> int | None:
    """The file's size from a 416's Content-Range: bytes */N."""
    rng = resp.headers.get("Content-Range", "")
    if rng.startswith("bytes */"):
        try:
            return int(rng[len("bytes */") :])
        except ValueError:
            return None
    return None


def _total_size(resp: httpx.Response, have: int) -> int | None:
    rng = resp.headers.get("Content-Range")
    if rng and "/" in rng:
        try:
            return int(rng.rsplit("/", 1)[1])
        except ValueError:
            return None
    length = resp.headers.get("Content-Length")
    if length:
        try:
            return have + int(length)
        except ValueError:
            return None
    return None
