"""Channel Access writes, checked by what an IOC then holds.

A text written to a CHAR array has to arrive as its characters. Sent as an EPICS
string instead, an IOC parses it as a number: "12abc" leaves the single byte 12, and
"abc" is refused. Every other write is left to the IOC as it is, so the cases cover
those too.

The writes go through a real `EpicsConnector` to a soft IOC (the EPICS base one that
``epicscorelibs`` carries). Its records are preset and read back by a second client,
caproto, so what a case reports does not depend on the connector's own reads.

This host may already serve a control system on the default EPICS ports, so the whole
run happens in a helper process confined to loopback on ports chosen here. The helper
is this file, run as a script with ``--helper``.
"""

import os
import sys
import json
import socket
import asyncio
import tempfile
import subprocess
from pathlib import Path

import pytest

from canopy.epics.base import PVWriteFailed
from canopy.epics.config import EpicsConfig
from canopy.epics.gateway import build_connector

if __name__ != "__main__":
    from tests.canopy.epics.test_conformance_epics import _isolated_env

    pytest.importorskip("aioca")
    pytest.importorskip("caproto", reason="the records are preset and read back with caproto")

_HELPER_TIMEOUT_S = 120
_IOC_START_TIMEOUT_S = 30.0

_DATABASE = """
record(waveform, "$(P)CHARS") { field(FTVL, "CHAR") field(NELM, "16") }
record(waveform, "$(P)LONG_CHARS") { field(FTVL, "CHAR") field(NELM, "64") }
record(waveform, "$(P)ONE_CHAR") { field(FTVL, "CHAR") field(NELM, "1") }
record(waveform, "$(P)DOUBLES") { field(FTVL, "DOUBLE") field(NELM, "4") }
record(waveform, "$(P)STRINGS") { field(FTVL, "STRING") field(NELM, "4") }
record(ao, "$(P)DOUBLE") { field(PREC, "3") }
record(longout, "$(P)LONG") {}
record(stringout, "$(P)STRING") {}
record(mbbo, "$(P)ENUM") { field(ZRST, "Off") field(ONST, "On") field(TWST, "12abc") }
"""

_IOC_SOURCE = """
import os
import sys
import threading
from epicscorelibs.ioc import start_ioc

start_ioc(database=sys.argv[1], macros="P=" + sys.argv[2])
# stdin is a pipe from the helper, which reads end-of-file however the helper ends.
sys.stdin.read()
os._exit(0)
"""

_HELLO = list(b"hello\0")
_FULL = "0123456789abcdef"  # as many characters as CHARS has elements
_PAST_40 = "a text longer than the 40 characters of an EPICS string"

# case: (record, value it holds before, value put, value it holds after). The value
# after is None for a write that must be refused, which leaves the value before.
CASES = {
    # A text put to a CHAR array arrives as its characters, NUL-terminated.
    "text-chars": ("CHARS", _HELLO, "abc", list(b"abc\0")),
    "text-chars-leading-number": ("CHARS", _HELLO, "12abc", list(b"12abc\0")),
    "text-chars-number": ("CHARS", _HELLO, "12", list(b"12\0")),
    "text-chars-one": ("CHARS", _HELLO, "a", list(b"a\0")),
    "text-chars-empty": ("CHARS", _HELLO, "", [0]),
    "text-chars-latin-1": ("CHARS", _HELLO, "5 \u00b5m", [0x35, 0x20, 0xB5, 0x6D, 0]),
    "text-chars-one-below-full": ("CHARS", _HELLO, _FULL[:-1], [*_FULL[:-1].encode(), 0]),
    "text-chars-full": ("CHARS", _HELLO, _FULL, list(_FULL.encode())),
    "text-chars-past-40": ("LONG_CHARS", _HELLO, _PAST_40, [*_PAST_40.encode(), 0]),
    "text-chars-too-long": ("CHARS", _HELLO, _FULL + "g", None),
    "text-chars-not-latin-1": ("CHARS", _HELLO, "5 \u20ac", None),
    "text-long-string": ("STRING.VAL$", _HELLO, "12abc", list(b"12abc\0")),
    # An IOC keeps the last of a long-string field's 40 elements for a NUL.
    "text-long-string-full": ("STRING.VAL$", _HELLO, _PAST_40[:39], [*_PAST_40[:39].encode(), 0]),
    "text-long-string-too-long": ("STRING.VAL$", _HELLO, _PAST_40[:40], None),
    # Numbers put to a CHAR array are its bytes.
    "number-chars": ("CHARS", _HELLO, 65, [65]),
    "list-chars": ("CHARS", _HELLO, [1, 0, 255], [1, 0, 255]),
    # A text put to any other channel is left to the IOC to convert.
    "text-one-char": ("ONE_CHAR", [7], "12", [12]),
    "text-double": ("DOUBLE", [1.0], "2.5", [2.5]),
    "text-double-not-a-number": ("DOUBLE", [1.0], "abc", None),
    "text-long": ("LONG", [1], "12", [12]),
    "text-string": ("STRING", ["hello"], "12abc", ["12abc"]),
    "text-enum": ("ENUM", [0], "12abc", ["12abc"]),
    "text-doubles": ("DOUBLES", [1.0, 2.0], "2.5", [2.5]),
    "text-strings": ("STRINGS", ["a", "b"], "12abc", ["12abc"]),
    # So are the other values.
    "number-double": ("DOUBLE", [1.0], 2.5, [2.5]),
    "list-doubles": ("DOUBLES", [1.0, 2.0], [3.0, 4.5, 6.0], [3.0, 4.5, 6.0]),
    "list-strings": ("STRINGS", ["a", "b"], ["12", "abc"], ["12", "abc"]),
}


# --------------------------------------------------------------------------- #
# Helper process: isolated environment, soft IOC, one connector for all cases.
# --------------------------------------------------------------------------- #


def _assert_isolated() -> None:
    """Refuse to touch Channel Access unless it is confined to loopback on the test's port."""
    assert os.environ["EPICS_CA_AUTO_ADDR_LIST"] == "NO", "CA address list is not confined"
    assert os.environ["EPICS_CA_ADDR_LIST"] == "127.0.0.1", "CA address list is not loopback"
    assert int(os.environ["EPICS_CA_SERVER_PORT"]) not in (5064, 5065), "CA port belongs to a real control system"


def _held(name: str) -> list:
    """What the record holds now: its current elements, read by the second client."""
    from caproto import ChannelType
    from caproto.sync.client import read

    response = read(name, data_count=0, timeout=2.0, repeater=False)
    if response.data_type == ChannelType.STRING:
        return [item.decode("latin-1") for item in response.data]
    return [item.item() if hasattr(item, "item") else item for item in response.data]


def _preset(name: str, value: list) -> None:
    from caproto.sync.client import write

    if isinstance(value[0], str):
        value = [item.encode("latin-1") for item in value]
    write(name, value, notify=True, timeout=5.0, repeater=False)


async def _wait_for_ioc(ioc: subprocess.Popen, name: str, log) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _IOC_START_TIMEOUT_S
    while True:
        try:
            await asyncio.to_thread(_held, name)
            return
        except Exception as exc:
            if ioc.poll() is not None or loop.time() > deadline:
                log.seek(0)
                raise RuntimeError(f"the soft IOC does not serve {name}:\n{log.read().decode()[-4000:]}") from exc


async def _run_case(connector, prefix: str, case: tuple) -> dict:
    record, before, value, _ = case
    name = prefix + record
    await asyncio.to_thread(_preset, name, before)
    outcome: dict = {"before": await asyncio.to_thread(_held, name), "error": None}
    try:
        await connector.put(name, value)
    except PVWriteFailed as exc:
        outcome["error"] = str(exc)
    outcome["after"] = await asyncio.to_thread(_held, name)
    outcome["read"] = (await connector.get(name)).value
    return outcome


async def _run_helper(database: str) -> dict:
    _assert_isolated()
    prefix = f"CANOPY:PUT:{os.getpid()}:"
    # A Channel Access client starts a detached `caRepeater` when nothing holds the
    # repeater port, and that process outlives the run.
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as repeater_port,
        tempfile.TemporaryFile() as log,
    ):
        repeater_port.bind(("", int(os.environ["EPICS_CA_REPEATER_PORT"])))
        ioc = subprocess.Popen(
            [sys.executable, "-c", _IOC_SOURCE, database, prefix],
            stdin=subprocess.PIPE,  # closed when the helper ends, which ends the IOC too
            stdout=log,
            stderr=log,
        )
        connector = build_connector(EpicsConfig(backend="epics"))
        try:
            await _wait_for_ioc(ioc, prefix + "CHARS", log)
            await connector.start()
            return {case_id: await _run_case(connector, prefix, case) for case_id, case in CASES.items()}
        finally:
            await connector.close()
            ioc.kill()
            ioc.wait()
            ioc.stdin.close()


# --------------------------------------------------------------------------- #
# pytest side
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def outcomes(tmp_path_factory) -> dict:
    """Run every case once in the isolated helper process."""
    folder = tmp_path_factory.mktemp("char-array-put")
    database, result = folder / "put.db", folder / "outcomes.json"
    database.write_text(_DATABASE)
    proc = subprocess.run(
        [sys.executable, __file__, "--helper", str(database), str(result)],
        env=_isolated_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=_HELPER_TIMEOUT_S,
    )
    assert proc.returncode == 0 and result.exists(), (
        f"the helper exited {proc.returncode}\n--- stdout\n{proc.stdout}\n--- stderr\n{proc.stderr}"
    )
    return json.loads(result.read_text())


@pytest.mark.parametrize("case_id", CASES)
def test_put_leaves_the_value(case_id, outcomes):
    _, before, _, after = CASES[case_id]
    outcome = outcomes[case_id]
    if after is None:
        assert outcome["error"], f"the write was not refused, and left {outcome['after']}"
        assert outcome["after"] == outcome["before"]
    else:
        assert outcome["error"] is None
        assert outcome["after"] == after


@pytest.mark.parametrize(
    "case_id", [c for c, (record, _, _, after) in CASES.items() if c.startswith("text-chars") and after is not None]
)
def test_text_put_to_a_char_array_reads_back(case_id, outcomes):
    assert outcomes[case_id]["read"] == CASES[case_id][2]


if __name__ == "__main__":
    assert sys.argv[1] == "--helper", "this file is a pytest module; --helper is for its own use"
    Path(sys.argv[3]).write_text(json.dumps(asyncio.run(_run_helper(sys.argv[2]))))
