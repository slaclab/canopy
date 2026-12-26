"""The SDK's copy of the CHAR array frames must stay byte-identical to canopy's file.

``fixtures/hare-char-arrays.json`` holds the frames Hare sends for CA CHAR arrays,
recorded by ``test_char_arrays.py``; canopy-sdk-js vendors a byte copy at
``packages/client/test-vectors/hare-char-arrays.json`` and tests its reading of the
``numbers`` key against that copy. A copy that drifts lets the SDK pass against frames
this server no longer sends, so this test compares the raw bytes.

The sibling checkout only exists on a developer machine, so the test reads its root
from ``CANOPY_SCHEMA_SIBLINGS`` (an ``os.pathsep``-separated list) and is skipped when
the variable is unset.
"""

import os
from pathlib import Path

import pytest

SIBLINGS_ENV = "CANOPY_SCHEMA_SIBLINGS"
CANOPY_FILE = Path(__file__).parent / "fixtures" / "hare-char-arrays.json"
SDK_COPY = "packages/client/test-vectors/hare-char-arrays.json"


def _sibling_roots() -> list[Path]:
    raw = os.environ.get(SIBLINGS_ENV, "").strip()
    if not raw:
        pytest.skip(f"{SIBLINGS_ENV} not set; sibling sdk checkout unavailable")
    return [Path(part) for part in raw.split(os.pathsep) if part.strip()]


def test_char_array_frames_match_the_sdk():
    roots = _sibling_roots()
    candidates = [root / SDK_COPY for root in roots if (root / SDK_COPY).is_file()]
    assert candidates, f"{SDK_COPY} not found under any root in {SIBLINGS_ENV}={roots}"
    expected = CANOPY_FILE.read_bytes()
    for path in candidates:
        assert path.read_bytes() == expected, f"the SDK's CHAR array frames differ from canopy's: {path}"
