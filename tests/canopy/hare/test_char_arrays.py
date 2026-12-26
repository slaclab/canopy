"""CA CHAR arrays as numbers, per subscription (``charArrays: "numbers"``).

A ``subscribe`` with ``"charArrays": "numbers"`` holds the named PVs in the
numbers form: the client's ``initial`` and ``diff`` frames also carry
``numbers[pv]``, the bytes of a CA ``DBR_CHAR`` array (0-255, no NUL cut, cut at
``max_array_elements`` with the numeric waveform's ``error``) and ``valueKind``
``waveform``. ``data`` and ``meta`` are the same for every client, and one that
never asks gets frames without a ``numbers`` key.

Every payload of a CHAR array, in either form and over REST, carries
``charArray: true``; no other payload has the key.

``fixtures/hare-char-arrays.json`` holds the frames of one scenario, for clients
to replay in their own tests. They are recorded from this server: the real CA
connector (``caget``/``camonitor``/``caput`` faked at the aioca boundary) behind
the real broker, with a fixed clock. Re-record with ``CANOPY_RECORD_VECTORS=1``
after a deliberate wire change.
"""

import os
import json
import time
import asyncio
from types import SimpleNamespace
from pathlib import Path
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

import pytest

pytest.importorskip("aioca")
pytest.importorskip("p4p")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from canopy.epics.base import Subscription, EventCallback
from canopy.hare.api.v1 import ws as ws_module
from canopy.hare.api.v1 import pvs as pvs_module
from canopy.hare.config import HareConfig
from canopy.contracts.pv import PVMeta, PVValue, ValueKind, CharArrayValue
from canopy.epics.config import EpicsConfig
from canopy.core.security import (
    require_read_access,
    require_write_access,
    ws_require_read_access,
)
from canopy.hare.services import broker as broker_module
from canopy.epics.backends import epics_backend
from canopy.hare.schemas.ws import WSMessageError, SubscribeMessage, parse_ws_message
from canopy.contracts.sample import AlarmSeverity
from canopy.hare.dependencies import get_pv_broker
from tests.canopy.hare.conftest import FakeConnector, FakeWebSocket, settle, _FakeSub
from canopy.hare.services.broker import PVBroker
from canopy.epics.backends.epics_backend import EpicsConnector

VECTORS = Path(__file__).parent / "fixtures" / "hare-char-arrays.json"
RECORD = os.environ.get("CANOPY_RECORD_VECTORS") == "1"

DBR_STRING, DBR_CHAR, DBR_DOUBLE = 0, 4, 6
FIXED_TIME = 1_700_000_100.0
MAX_ELEMENTS = 8
HARE_CONFIG = HareConfig(ws_batch_interval_ms=10, heartbeat_interval_s=100.0, monitor_grace_seconds=0)

TEXT = "CHAR:TEXT"  # a CHAR array with an embedded NUL
LONG = "CHAR:LONG"  # a CHAR array past max_array_elements
WAVE = "WAVE:NUM"  # a numeric waveform
PVS = [TEXT, LONG, WAVE]


class FakeAug:
    """An aioca augmented value: the value (``tolist()``) plus CA metadata; ``scalar`` serves the one element alone."""

    def __init__(self, value, *, datatype, severity=0, status=0, timestamp=1_700_000_000.0, scalar=False):
        self._scalar = scalar
        self._value = value
        self.datatype = datatype
        self.element_count = len(value)
        self.severity = severity
        self.status = status
        self.timestamp = timestamp
        self.enums = None
        self.ok = True

    def tolist(self):
        return self._value[0] if self._scalar else list(self._value)


# What the fake IOC serves: the value a monitor delivers on connect, then one update each.
SEED = {
    TEXT: FakeAug([104, 105, 0, 120, 121, 0, 0, 0], datatype=DBR_CHAR),
    LONG: FakeAug([65, 66, 67, 0, 200, 255, 70, 71, 72], datatype=DBR_CHAR, severity=1, status=4),
    WAVE: FakeAug([1.5, 2.5, 3.5], datatype=DBR_DOUBLE),
}
UPDATE = {
    TEXT: FakeAug([111, 107, 0, 33, 0, 0, 0, 0], datatype=DBR_CHAR, timestamp=1_700_000_001.5),
    LONG: FakeAug(
        [90, 89, 88, 87, 86, 85, 84, 83, 82], datatype=DBR_CHAR, severity=2, status=3, timestamp=1_700_000_001.5
    ),
    WAVE: FakeAug([4.0, 5.0, 6.0], datatype=DBR_DOUBLE, timestamp=1_700_000_001.5),
}
SECOND_UPDATE = {
    TEXT: FakeAug([97, 0, 98, 0, 0, 0, 0, 0], datatype=DBR_CHAR, timestamp=1_700_000_002.0),
}


class _FakeMonitor:
    OPEN = "open"
    state = OPEN

    def close(self) -> None:
        pass


class FakeIoc:
    """The aioca boundary of the real CA connector: caget, camonitor, cainfo, caput."""

    def __init__(self) -> None:
        self.values = dict(SEED)
        self.callbacks: dict[str, list] = {}
        self.puts: list = []

    async def caget(self, name, **_kwargs):
        return self.values[name]

    def camonitor(self, name, callback, **_kwargs):
        self.callbacks.setdefault(name, []).append(callback)
        callback(self.values[name])  # a monitor delivers the current value as it connects
        return _FakeMonitor()

    async def cainfo(self, name, **_kwargs):
        return SimpleNamespace(ok=True, state=2)  # connected

    async def caput(self, name, value, **kwargs):
        self.puts.append((name, value, kwargs["wait"]))
        return SimpleNamespace(ok=True)

    def post(self, name, aug) -> None:
        """Deliver a monitor update, as aioca's worker thread would."""
        self.values[name] = aug
        for callback in self.callbacks.get(name, []):
            callback(aug)


class CharIocConnector(EpicsConnector):
    """The real CA connector with a fixed describe (CA's describe is a separate read)."""

    def _ca_search_afresh(self, name: str, *, min_age_s: float) -> None:
        pass

    async def describe(self, pv: str) -> PVMeta:
        kind = ValueKind.WAVEFORM if pv == WAVE else ValueKind.STRING
        return PVMeta(pv=pv, value_kind=kind, precision=0, writable=True)


@pytest.fixture
def ioc(monkeypatch) -> FakeIoc:
    fake = FakeIoc()
    monkeypatch.setattr(epics_backend, "caget", fake.caget)
    monkeypatch.setattr(epics_backend, "camonitor", fake.camonitor)
    monkeypatch.setattr(epics_backend, "cainfo", fake.cainfo)
    monkeypatch.setattr(epics_backend, "caput", fake.caput)
    clock = SimpleNamespace(time=lambda: FIXED_TIME, time_ns=time.time_ns, monotonic=time.monotonic)
    monkeypatch.setattr(broker_module, "time", clock)
    return fake


def _char_value(pv: str, text: str, raw: bytes) -> CharArrayValue:
    return CharArrayValue(
        pv=pv, value=text, value_kind=ValueKind.STRING, severity=AlarmSeverity.NO_ALARM, ts_ns=1, raw=raw
    )


async def _broker(**epics) -> PVBroker:
    connector = CharIocConnector.from_config(EpicsConfig(backend="epics", max_array_elements=MAX_ELEMENTS, **epics))
    await connector.start()
    return PVBroker(connector, HARE_CONFIG)


async def _settle(broker: PVBroker) -> None:
    await asyncio.sleep(0)  # the connector marshals onto the loop with call_soon_threadsafe
    await settle(broker)


async def _post(ioc: FakeIoc, broker: PVBroker, updates: dict) -> None:
    for name, aug in updates.items():
        ioc.post(name, aug)
    await _settle(broker)


async def _subscribe(broker: PVBroker, client_id: str, message: dict) -> None:
    parsed = parse_ws_message(message)
    assert isinstance(parsed, SubscribeMessage)
    await broker.subscribe(client_id, parsed.pv_names, char_arrays=parsed.char_arrays)
    await _settle(broker)


SUBSCRIBE_NUMBERS = {"type": "subscribe", "pvNames": PVS, "charArrays": "numbers"}
SUBSCRIBE_DEFAULT = {"type": "subscribe", "pvNames": PVS}


def _in_pv_order(frame: dict) -> dict:
    """The frame with its PVs in the order of ``PVS``: the broker's order follows a set and changes between runs."""
    return {
        key: {pv: part[pv] for pv in PVS if pv in part} if key in ("data", "meta", "numbers") else part
        for key, part in frame.items()
    }


async def _record_frames(ioc: FakeIoc) -> dict:
    """Drive the scenario and return every frame the two clients receive."""
    broker = await _broker()
    default_ws, numbers_ws = FakeWebSocket(), FakeWebSocket()
    broker.add_client("default", default_ws)
    broker.add_client("numbers", numbers_ws)

    # The default client seeds every PV; the numbers client is then served
    # from the cache.
    await _subscribe(broker, "default", SUBSCRIBE_DEFAULT)
    await _subscribe(broker, "numbers", SUBSCRIBE_NUMBERS)
    await _post(ioc, broker, UPDATE)
    # The numbers client goes back to the default form, and then sees a diff.
    await _subscribe(broker, "numbers", SUBSCRIBE_DEFAULT)
    await _post(ioc, broker, SECOND_UPDATE)

    assert len(default_ws.sent) == 3, default_ws.sent
    assert len(numbers_ws.sent) == 4, numbers_ws.sent
    default_frames, numbers_frames = ([_in_pv_order(f) for f in ws.sent] for ws in (default_ws, numbers_ws))
    return {
        "description": (
            "Frames of the Hare WebSocket for Channel Access CHAR arrays, as two clients of the same PVs receive "
            'them. The numbers client subscribes with `charArrays: "numbers"`: its frames also carry the bytes of '
            "each CHAR array under `numbers`. The default client subscribes without it. Every payload of a CHAR "
            "array, its text included, has `charArray: true`; no other payload has the key. "
            f"{TEXT} is a CHAR array with an embedded NUL, {LONG} a CHAR array longer than the server's limit of "
            f"{MAX_ELEMENTS} elements (max_array_elements), {WAVE} a numeric waveform. Both clients get an initial "
            "frame and a diff; the numbers client then subscribes again without the option and both get one more "
            "diff. Recorded from the server by tests/canopy/hare/test_char_arrays.py: run it with "
            "CANOPY_RECORD_VECTORS=1 to record again, do not edit by hand."
        ),
        "maxArrayElements": MAX_ELEMENTS,
        "subscribe": {"numbers": SUBSCRIBE_NUMBERS, "default": SUBSCRIBE_DEFAULT},
        "defaultClient": {
            "initial": default_frames[0],
            "diff": default_frames[1],
            "secondDiff": default_frames[2],
        },
        "numbersClient": {
            "initial": numbers_frames[0],
            "diff": numbers_frames[1],
            "downgradeInitial": numbers_frames[2],
            "downgradeDiff": numbers_frames[3],
        },
    }


# --- the contract vectors ------------------------------------------------------ #


async def test_frames_equal_the_contract_vectors(ioc):
    frames = await _record_frames(ioc)
    if RECORD:
        VECTORS.parent.mkdir(exist_ok=True)
        VECTORS.write_text(json.dumps(frames, indent=2) + "\n")
    assert frames == json.loads(VECTORS.read_text())


def test_vectors_have_the_documented_shape():
    """Spot checks of the recorded file, so a re-record cannot drift silently."""
    v = json.loads(VECTORS.read_text())
    numbers_initial = v["numbersClient"]["initial"]
    default_initial = v["defaultClient"]["initial"]

    # The text form in data, for both clients alike.
    assert numbers_initial["data"] == default_initial["data"]
    assert numbers_initial["meta"] == default_initial["meta"]
    assert default_initial["data"][TEXT]["value"] == "hi"
    assert default_initial["data"][TEXT]["valueKind"] == "string"
    assert default_initial["data"][TEXT]["charArray"] is True
    assert "charArray" not in default_initial["data"][WAVE]

    # The bytes, no NUL cut, only for CHAR arrays, only to the numbers client.
    assert set(numbers_initial["numbers"]) == {TEXT, LONG}
    text = numbers_initial["numbers"][TEXT]
    assert text["value"] == [104, 105, 0, 120, 121, 0, 0, 0]
    assert (text["valueKind"], text["charArray"], text["error"]) == ("waveform", True, None)
    long = numbers_initial["numbers"][LONG]
    assert long["value"] == [65, 66, 67, 0, 200, 255, 70, 71]
    assert long["error"] == f"array truncated to {MAX_ELEMENTS} of 9 elements"
    assert long["alarmStatus"] == 4
    # The text form of the cut array is not cut.
    assert default_initial["data"][LONG]["error"] is None
    assert "numbers" not in default_initial

    assert set(v["numbersClient"]["diff"]["numbers"]) == {TEXT, LONG}
    assert v["numbersClient"]["diff"]["data"] == v["defaultClient"]["diff"]["data"]
    assert "numbers" not in v["defaultClient"]["diff"]
    # Back in the default form: no numbers, initial or diff.
    assert "numbers" not in v["numbersClient"]["downgradeInitial"]
    assert v["numbersClient"]["downgradeDiff"] == v["defaultClient"]["secondDiff"]


# --- every payload of a CHAR array is marked, and no other ----------------------- #

STRING, SCALAR = "STR:NAME", "NUM:X"
MIXED = {
    TEXT: SEED[TEXT],
    WAVE: SEED[WAVE],
    STRING: FakeAug(["hi"], datatype=DBR_STRING, scalar=True),
    SCALAR: FakeAug([3.5], datatype=DBR_DOUBLE, scalar=True),
}
MIXED_UPDATE = {
    TEXT: UPDATE[TEXT],
    WAVE: UPDATE[WAVE],
    STRING: FakeAug(["ok"], datatype=DBR_STRING, scalar=True),
    SCALAR: FakeAug([4.5], datatype=DBR_DOUBLE, scalar=True),
}
PAYLOAD_KEYS = {"pv", "value", "valueKind", "severity", "alarmStatus", "tsNs", "connected", "error"}


@pytest.mark.parametrize("asked", [False, True], ids=["nobody-asked", "another-client-asked"])
async def test_the_default_form_marks_char_arrays_only(ioc, asked):
    ioc.values = dict(MIXED)
    broker = await _broker()
    if asked:
        broker.add_client("n", FakeWebSocket())
        await broker.subscribe("n", list(MIXED), char_arrays="numbers")
        await _settle(broker)
    ws = FakeWebSocket()
    broker.add_client("c", ws)
    await broker.subscribe("c", list(MIXED))
    await _settle(broker)
    await _post(ioc, broker, MIXED_UPDATE)

    assert [frame["type"] for frame in ws.sent] == ["initial", "diff"]
    for frame, text in zip(ws.sent, ("hi", "ok")):
        assert (frame["data"][TEXT]["value"], frame["data"][STRING]["value"]) == (text, text)
        assert frame["data"][TEXT]["charArray"] is True
        assert set(frame["data"][TEXT]) == PAYLOAD_KEYS | {"charArray"}
        for pv in (STRING, WAVE, SCALAR):
            assert set(frame["data"][pv]) == PAYLOAD_KEYS


async def test_a_char_array_served_as_a_numeric_waveform_is_marked(ioc):
    broker = await _broker(char_array_as_string=False)
    ws = FakeWebSocket()
    broker.add_client("c", ws)
    await broker.subscribe("c", [TEXT, WAVE])
    await _settle(broker)
    data = ws.sent[0]["data"]
    assert (data[TEXT]["valueKind"], data[TEXT]["charArray"]) == ("waveform", True)
    assert "charArray" not in data[WAVE]


async def test_text_in_flight_when_a_client_asks_for_numbers_is_marked(ioc):
    """Text sent for an earlier subscribe can arrive after the numbers subscribe: the mark tells what it is."""
    broker = await _broker()

    class AsksInTheMiddle(FakeWebSocket):
        """Unsubscribes and asks for numbers while its first diff is on the way to it."""

        async def send_json(self, data) -> None:
            if data["type"] == "diff" and not self.asked:
                self.asked = True
                await broker.unsubscribe("n", [TEXT, STRING])
                await broker.subscribe("n", [TEXT, STRING], char_arrays="numbers")
            await super().send_json(data)

    ioc.values = dict(MIXED)
    ws = AsksInTheMiddle()
    ws.asked = False
    broker.add_client("other", FakeWebSocket())  # holds the PVs, so the numbers subscribe is answered at once
    await broker.subscribe("other", [TEXT, STRING])
    await _settle(broker)
    broker.add_client("n", ws)
    await broker.subscribe("n", [TEXT, STRING])
    await _settle(broker)
    await _post(ioc, broker, MIXED_UPDATE)
    await _settle(broker)

    assert ws.asked
    # The diff of the first subscribe arrives after the answer to the numbers subscribe.
    assert [(frame["type"], "numbers" in frame) for frame in ws.sent] == [
        ("initial", False),
        ("initial", True),
        ("diff", False),
    ]
    for frame in ws.sent:
        assert isinstance(frame["data"][TEXT]["value"], str)
        assert frame["data"][TEXT]["charArray"] is True
        assert "charArray" not in frame["data"][STRING]


# --- a client that never asks gets no numbers ----------------------------------- #


async def test_default_client_frames_carry_no_numbers(ioc):
    """The same frames as the value's DTO alone, with no other key."""
    broker = await _broker()
    ws = FakeWebSocket()
    broker.add_client("c", ws)
    await broker.subscribe("c", PVS)
    await _settle(broker)
    initial = ws.sent[0]
    assert set(initial) == {"type", "data", "meta", "count"}
    for pv in PVS:
        expected = (await broker._connector.get(pv)).model_dump(by_alias=True)
        assert initial["data"][pv] == expected
    await _post(ioc, broker, UPDATE)
    assert set(ws.sent[1]) == {"type", "data", "count", "timestamp"}


async def test_numbers_client_first_gets_bytes_after_its_seed(ioc):
    broker = await _broker()
    ws = FakeWebSocket()
    broker.add_client("n", ws)
    await broker.subscribe("n", [TEXT], char_arrays="numbers")
    await _settle(broker)
    assert ws.sent[0]["numbers"][TEXT]["value"] == [104, 105, 0, 120, 121, 0, 0, 0]


async def test_numbers_only_for_the_pvs_named(ioc):
    broker = await _broker()
    ws = FakeWebSocket()
    broker.add_client("n", ws)
    await broker.subscribe("n", [TEXT], char_arrays="numbers")
    await _settle(broker)
    await broker.subscribe("n", [LONG])
    await _settle(broker)
    assert "numbers" not in ws.sent[1]
    await _post(ioc, broker, UPDATE)
    assert set(ws.sent[2]["numbers"]) == {TEXT}


async def test_a_form_changed_while_a_flush_is_sending_applies_to_its_remaining_frames(ioc):
    """The payloads are snapshotted, but the form is read as each frame is built."""
    broker = await _broker()

    class ReSubscribes(FakeWebSocket):
        async def send_json(self, data) -> None:
            await super().send_json(data)
            if len(self.sent) == 1:
                await broker.subscribe("n", [TEXT], char_arrays="numbers")

    ws = ReSubscribes()
    broker.add_client("other", FakeWebSocket())
    await broker.subscribe("other", [TEXT])
    await _settle(broker)
    broker.add_client("n", ws)
    broker._registry.subscribe("n", [TEXT])
    broker._pending_initial.add(TEXT)  # one flush then sends "n" an initial and a diff
    broker._buffer[TEXT] = _char_value(TEXT, "older", b"\x01\x02")
    await broker._flush()
    assert [frame["type"] for frame in ws.sent] == ["initial", "initial", "diff"]
    assert "numbers" not in ws.sent[0]
    assert ws.sent[2]["numbers"][TEXT]["value"] == [1, 2]


# --- what the numbers form costs ------------------------------------------------ #


@pytest.fixture
def conversions(monkeypatch) -> list[bytes | list[int]]:
    """The arrays converted to numbers, one entry per call of `CharArrayValue.numbers`."""
    converted = []
    convert = CharArrayValue.numbers

    def counted(value: CharArrayValue) -> list[int]:
        converted.append(value.raw)
        return convert(value)

    monkeypatch.setattr(CharArrayValue, "numbers", counted)
    return converted


async def test_no_array_is_converted_when_no_client_asked(ioc, conversions):
    broker = await _broker()
    for name in ("a", "b"):
        broker.add_client(name, FakeWebSocket())
        await _subscribe(broker, name, SUBSCRIBE_DEFAULT)
    await _post(ioc, broker, UPDATE)
    # A client that asked for another PV did not ask for these.
    broker.add_client("other", FakeWebSocket())
    await _subscribe(broker, "other", SUBSCRIBE_DEFAULT)
    await _subscribe(broker, "other", {**SUBSCRIBE_NUMBERS, "pvNames": [WAVE]})
    await _post(ioc, broker, SECOND_UPDATE)
    assert conversions == []


async def test_conversion_stops_when_the_last_client_that_asked_goes_back(ioc, conversions):
    broker = await _broker()
    broker.add_client("n", FakeWebSocket())
    await _subscribe(broker, "n", SUBSCRIBE_NUMBERS)
    assert conversions
    conversions.clear()
    await _subscribe(broker, "n", SUBSCRIBE_DEFAULT)
    await _post(ioc, broker, UPDATE)
    assert conversions == []


async def test_an_update_is_converted_once_for_every_client_that_asked(ioc, conversions):
    broker = await _broker()
    sockets = {name: FakeWebSocket() for name in ("default", "n1", "n2", "n3")}
    for name, ws in sockets.items():
        broker.add_client(name, ws)
        await _subscribe(broker, name, SUBSCRIBE_DEFAULT if name == "default" else SUBSCRIBE_NUMBERS)
    # The three subscribed one after the other to the same cached values.
    assert len(conversions) == 2  # TEXT and LONG
    conversions.clear()

    await _post(ioc, broker, UPDATE)
    assert len(conversions) == 2
    diffs = [sockets[name].sent[-1] for name in ("n1", "n2", "n3")]
    for pv in (TEXT, LONG):
        assert all(diff["numbers"][pv] is diffs[0]["numbers"][pv] for diff in diffs)


async def test_an_array_is_cut_before_it_is_converted(ioc, conversions):
    broker = await _broker()
    broker.add_client("n", FakeWebSocket())
    await broker.subscribe("n", [LONG], char_arrays="numbers")
    await _settle(broker)
    assert [len(raw) for raw in conversions] == [MAX_ELEMENTS]


# --- a changed or dropped form --------------------------------------------------- #


async def test_unsubscribe_forgets_the_form(ioc):
    broker = await _broker()
    ws = FakeWebSocket()
    broker.add_client("n", ws)
    await broker.subscribe("n", [TEXT], char_arrays="numbers")
    await _settle(broker)
    await broker.unsubscribe("n", [TEXT])
    await broker.subscribe("n", [TEXT])
    await _settle(broker)
    assert "numbers" not in ws.sent[-1]


async def test_disconnected_char_value_carries_no_numbers(ioc):
    broker = await _broker()
    ws = FakeWebSocket()
    broker.add_client("n", ws)
    await broker.subscribe("n", [TEXT], char_arrays="numbers")
    await _settle(broker)
    callback = ioc.callbacks[TEXT][0]
    callback(epics_backend.CANothing(TEXT, 192))  # aioca's disconnect notification
    await _settle(broker)
    diff = ws.sent[-1]
    assert diff["type"] == "diff"
    assert diff["data"][TEXT]["connected"] is False
    assert set(diff["data"][TEXT]) == PAYLOAD_KEYS  # no value, so no mark
    assert "numbers" not in diff


# --- the connector attaches the bytes on every path ----------------------------- #


async def test_connector_get_and_monitor_attach_bytes(ioc):
    connector = CharIocConnector.from_config(EpicsConfig(backend="epics", max_array_elements=MAX_ELEMENTS))
    await connector.start()
    got = await connector.get(LONG)
    assert got.value == "ABC"
    assert isinstance(got, CharArrayValue)
    assert got.numbers() == [65, 66, 67, 0, 200, 255, 70, 71]
    assert got.numbers_payload()["error"] == f"array truncated to {MAX_ELEMENTS} of 9 elements"
    assert set(got.model_dump(by_alias=True)) == PAYLOAD_KEYS | {"charArray"}

    seen: list[PVValue] = []
    await connector.subscribe(TEXT, seen.append)
    ioc.post(TEXT, UPDATE[TEXT])
    await asyncio.sleep(0)
    assert seen[-1].value == "ok"
    assert seen[-1].numbers() == [111, 107, 0, 33, 0, 0, 0, 0]
    assert seen[-1].numbers_payload()["error"] is None

    wave = await connector.get(WAVE)
    assert type(wave) is PVValue


async def test_bytes_attached_when_char_arrays_are_numeric(ioc):
    connector = CharIocConnector.from_config(
        EpicsConfig(backend="epics", char_array_as_string=False, max_array_elements=MAX_ELEMENTS)
    )
    got = await connector.get(TEXT)
    assert got.value_kind is ValueKind.WAVEFORM
    assert got.numbers() == [104, 105, 0, 120, 121, 0, 0, 0]


def test_bytes_are_masked_to_0_255():
    connector = CharIocConnector.from_config(EpicsConfig(backend="epics"))
    got = connector._ca_to_pvvalue("X", FakeAug([-1, -128, 65], datatype=DBR_CHAR))
    assert got.numbers() == [255, 128, 65]


# --- the wire: subscribe message and the /ws endpoint --------------------------- #


def test_subscribe_message_takes_char_arrays():
    assert parse_ws_message(SUBSCRIBE_NUMBERS).char_arrays == "numbers"
    assert parse_ws_message(SUBSCRIBE_DEFAULT).char_arrays is None
    assert parse_ws_message({"type": "unsubscribe", "pvNames": ["A"], "charArrays": "numbers"}).type == "unsubscribe"


def test_subscribe_message_rejects_other_forms():
    with pytest.raises(WSMessageError):
        parse_ws_message({"type": "subscribe", "pvNames": ["A"], "charArrays": "text"})


class _CharFakeConnector(FakeConnector):
    """The conftest fake, serving a CHAR value with bytes attached."""

    async def get(self, pv: str, *, timeout: float | None = None) -> PVValue:
        return _char_value(pv, "hi", b"hi\x00\x00")

    async def subscribe(self, pv: str, on_event: EventCallback) -> Subscription:
        self.callbacks[pv] = on_event
        on_event(await self.get(pv))
        return _FakeSub(pv, self.callbacks)


def _app(broker: PVBroker) -> FastAPI:
    """The Hare routes on ``broker``, which runs while the app does: its flush sends every first frame."""

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await broker.start()
        try:
            yield
        finally:
            await broker.stop()

    app = FastAPI(lifespan=lifespan)
    app.include_router(ws_module.router)
    app.include_router(pvs_module.router)
    app.dependency_overrides[get_pv_broker] = lambda: broker
    app.dependency_overrides[ws_require_read_access] = lambda: None
    app.dependency_overrides[require_read_access] = lambda: None
    app.dependency_overrides[require_write_access] = lambda: None
    return app


def _next_initial(ws, *, numbers: bool) -> dict:
    """The next ``initial`` frame carrying a value in the form asked; a flush may send others around it.

    A ping bounds the wait: its pong comes back whether or not the frame does.
    """
    for _ in range(200):
        ws.send_json({"type": "ping"})
        while (frame := ws.receive_json())["type"] != "pong":
            if frame["type"] == "initial" and frame["data"] and ("numbers" in frame) is numbers:
                return frame
        time.sleep(0.01)
    raise AssertionError(f"no initial frame with numbers={numbers}")


def test_ws_endpoint_passes_the_form():
    broker = PVBroker(_CharFakeConnector(), HARE_CONFIG)
    with TestClient(_app(broker)) as client:
        with client.websocket_connect("/ws/pvs") as ws:
            assert ws.receive_json()["type"] == "heartbeat"
            ws.send_json({"type": "subscribe", "pvNames": ["C:1"], "charArrays": "numbers"})
            frame = _next_initial(ws, numbers=True)
            assert frame["data"]["C:1"]["value"] == "hi"
            assert frame["numbers"]["C:1"]["value"] == [104, 105, 0, 0]
            assert frame["numbers"]["C:1"]["charArray"] is True
            ws.send_json({"type": "subscribe", "pvNames": ["C:1"]})
            frame = _next_initial(ws, numbers=False)
            assert frame["data"]["C:1"]["value"] == "hi"
        # A GET is the payload of the default form: the text, marked, and never the bytes.
        assert client.get("/pvs/C:1").json() == frame["data"]["C:1"]


def test_rest_marks_char_arrays_only(ioc):
    ioc.values = dict(MIXED)
    connector = CharIocConnector.from_config(EpicsConfig(backend="epics", max_array_elements=MAX_ELEMENTS))
    with TestClient(_app(PVBroker(connector, HARE_CONFIG))) as client:
        bodies = {pv: client.get(f"/pvs/{pv}").json() for pv in MIXED}
        schema = client.app.openapi()
    assert bodies[TEXT]["charArray"] is True
    assert set(bodies[TEXT]) == PAYLOAD_KEYS | {"charArray"}
    for pv in (STRING, WAVE, SCALAR):
        assert set(bodies[pv]) == PAYLOAD_KEYS
    assert "charArray" in schema["components"]["schemas"]["CharArrayValue"]["properties"]
    assert "charArray" not in schema["components"]["schemas"]["PVValue"]["properties"]


def test_a_pong_follows_the_answer_to_every_message_before_its_ping():
    broker = PVBroker(_CharFakeConnector(), HARE_CONFIG)
    with TestClient(_app(broker)) as client, client.websocket_connect("/ws/pvs") as other:
        other.send_json({"type": "subscribe", "pvNames": ["C:1"]})
        _next_initial(other, numbers=False)  # Hare holds the value now, so it answers the next subscribe at once
        with client.websocket_connect("/ws/pvs") as ws:
            ws.send_json({"type": "subscribe", "pvNames": ["C:1"], "charArrays": "numbers"})
            ws.send_json({"type": "ping"})
            before = []
            while (frame := ws.receive_json())["type"] != "pong":
                before.append(frame)
    assert any("numbers" in frame for frame in before)


# --- writes: a numeric-list PUT reaches the CA connector as that list ------------ #


def test_numeric_list_put_to_a_char_pv_reaches_the_connector(ioc):
    connector = CharIocConnector.from_config(EpicsConfig(backend="epics", max_array_elements=MAX_ELEMENTS))
    broker = PVBroker(connector, HARE_CONFIG)
    with TestClient(_app(broker)) as client:
        response = client.put(f"/pvs/{TEXT}", json={"value": [104, 105, 0, 255]})
    assert response.status_code == 200, response.text
    assert ioc.puts == [(TEXT, [104, 105, 0, 255], True)]
