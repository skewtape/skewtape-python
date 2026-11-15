"""No Skewtape value in the SDK (ADR-0016, ARCHITECTURE 13.4): the CI guard.

Every hex address (20 bytes) or code (32 bytes), with its 0x or without, and
every quoted base58 Solana address in the hand-written source and the
package's README (which ships with it) must be a venue contract listed in
skewtape_values.json with its source, or all zeros; and no value it denies
may appear anywhere, the generated client included (its examples are the
public docs pages' sample ids, which the spec carries). A value planted in a
copy of the source or the README fails it."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "skewtape"
README = Path(__file__).resolve().parents[1] / "README.md"
VALUES = json.loads((Path(__file__).with_name("skewtape_values.json")).read_text())

# A run of exactly 40 or 64 hex digits, its 0x optional, bounded by
# characters that are not hex digits.
_HEX = re.compile(r"(?<![0-9a-fA-F])(?:0x)?([0-9a-fA-F]{64}|[0-9a-fA-F]{40})(?![0-9a-fA-F])")
_BASE58 = re.compile(r"""["']([1-9A-HJ-NP-Za-km-z]{32,44})["']""")


def scan(root: Path, readme: Path | None = None) -> list[str]:
    """Findings under root and in the README: in the hand-written source and
    the README a value not allowed; anywhere, the generated client included,
    a denied one."""
    allowed = {v["value"].lower() for v in VALUES["allowed"]}
    denied = [v["value"].lower() for v in VALUES["denied"]]
    findings: list[str] = []
    paths = [p for p in sorted(root.rglob("*")) if p.is_file() and p.suffix in {".py", ".json", ".txt", ".md", ".pyi"}]
    for path in paths + ([readme] if readme else []):
        text = path.read_text(encoding="utf-8", errors="replace")
        rel = path.relative_to(root) if path.is_relative_to(root) else Path(path.name)
        low = text.lower()
        findings += [f"{rel}: holds the denied value {d}" for d in denied if d in low]
        if rel.parts[0] == "_generated":
            continue
        for m in _HEX.finditer(text):
            value = "0x" + m.group(1).lower()
            if value not in allowed and set(m.group(1)) != {"0"}:
                findings.append(f"{rel}: {m.group(0)} is not a listed venue contract")
        for m in _BASE58.finditer(text):
            if m.group(1).lower() not in allowed:
                findings.append(f"{rel}: {m.group(1)} looks like a Solana address and is not listed")
    return findings


def test_no_skewtape_value_in_the_package() -> None:
    assert scan(PACKAGE, README) == []


def test_a_planted_value_fails(tmp_path: Path) -> None:
    """The guard is live: a builder code, a fee account or a denied value
    planted in a copy of the source each fail it."""
    for planted in (
        'DEFAULT_BUILDER = "0x' + "ab" * 32 + '"\n',
        'FEE_RECIPIENT = "0x' + "cd" * 20 + '"\n',
        'FEE_ACCOUNT = "' + "CktRuQ2mttgRGkXJtyksdKHjUdc2C4TgDzyB98oEzy8" + '"\n',
        'CODE = "0x' + VALUES["denied"][0]["value"] + "00" * 24 + '"\n',
        'BUILDER = "' + "ab12" * 16 + '"\n',
        "FEE_RECIPIENT = 'cd34" + "cd" * 18 + "'\n",
    ):
        copy = tmp_path / f"copy{len(list(tmp_path.iterdir()))}"
        shutil.copytree(PACKAGE, copy)
        (copy / "planted.py").write_text(planted)
        assert scan(copy), f"the guard missed {planted!r}"
    # A code pasted into the README fails it too.
    readme = tmp_path / "README.md"
    readme.write_text(README.read_text() + "\nroute(..., builder=\"0x" + "ef" * 32 + "\")\n")
    assert scan(PACKAGE, readme)
    # A denied value is found in the generated client too.
    copy = tmp_path / "generated"
    shutil.copytree(PACKAGE, copy)
    (copy / "_generated" / "planted.py").write_text("X = 0x" + VALUES["denied"][0]["value"] + "\n")
    assert scan(copy)


def test_the_list_names_its_sources() -> None:
    for v in VALUES["allowed"]:
        assert v["source"].startswith("https://") and v["what"]
