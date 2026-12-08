"""The files in tests/data are copies. Fail when a copy drifts from its original.

The originals live in the main repository, outside this package. When the
package is tested from an sdist (no repository around it) the check is skipped.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import DATA, REPO

COPIES = [
    ("token_vectors.json", "internal/token/testdata/vectors.json"),
    ("webhook_signature_vectors.json", "internal/webhook/testdata/signature_vectors.json"),
    ("extra_token_vectors.json", "sdk/go/testdata/extra_token_vectors.json"),
    ("edge_placement_vectors.json", "sdk/go/testdata/edge_placement_vectors.json"),
]


def _read(path: Path) -> bytes:
    # Compare content, not line endings: a checkout may convert LF to CRLF.
    return path.read_bytes().replace(b"\r\n", b"\n")


@pytest.mark.parametrize("copy, original", COPIES, ids=[c for c, _ in COPIES])
def test_copy_matches_the_canonical_file(copy: str, original: str) -> None:
    canonical = REPO / original
    if not (REPO / "api" / "openapi.yaml").is_file():
        pytest.skip("not inside the purpleUMe repository")
    if not canonical.is_file():
        if original.startswith("sdk/go/"):
            pytest.skip("%s is not present (sibling SDK)" % original)
        pytest.fail("canonical vector file is missing: %s" % original)
    assert _read(DATA / copy) == _read(canonical), (
        "tests/data/%s differs from %s: copy the canonical file again and make the tests pass" % (copy, original)
    )
