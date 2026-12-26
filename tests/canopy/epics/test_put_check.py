"""What a soft IOC cannot be timed to show about the check before a write.

``test_put_on_lost_channel.py`` walks the check against a real IOC. Here the library
calls are fakes, so that a server can be lost at one exact point of a write.
"""

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("aioca")
pytest.importorskip("p4p")

from aioca import CANothing
from pydantic import ValidationError
from p4p.client.asyncio import Cancelled, RemoteError, Disconnected

from canopy.epics.base import PVWriteFailed
from canopy.epics.config import EpicsConfig
from canopy.epics.backends import epics_backend
from canopy.epics.backends.epics_backend import EpicsConnector, _PvaFill

PV = "TEST:PUT"
ECA_TIMEOUT, ECA_PUTFAIL, ECA_DISCONN, ECA_NORDACCESS = 80, 160, 192, 368


def _connector(**kwargs) -> EpicsConnector:
    return EpicsConnector.from_config(EpicsConfig(backend="epics", **kwargs))


class FakeCA:
    """A channel that is connected until `states` says otherwise, one entry per look at it."""

    def __init__(self, monkeypatch) -> None:
        self.states: list[int] = []
        self.connects = True
        self.connect_s = 0.0
        self.connect_limits: list = []
        self.answer = 1.5
        self.result = CANothing(PV)
        self.gets: list = []
        self.puts: list = []
        for name in ("cainfo", "caget", "caput"):
            monkeypatch.setattr(epics_backend, name, getattr(self, name))
        monkeypatch.setattr(epics_backend, "_ca_channels", lambda: None)

    async def cainfo(self, name, wait=True, timeout=None, **_kwargs):
        if wait:  # for the connection, not just a look at the state
            self.connect_limits.append(timeout)
            await asyncio.sleep(self.connect_s)
            return SimpleNamespace(ok=self.connects)
        return SimpleNamespace(ok=True, state=self.states.pop(0) if self.states else 2, datatype=6, count=1)

    async def caget(self, name, **kwargs):
        self.gets.append(kwargs)
        return self.answer

    async def caput(self, name, value, **kwargs):
        self.puts.append((value, kwargs))
        return self.result


@pytest.fixture
def ca(monkeypatch) -> FakeCA:
    return FakeCA(monkeypatch)


@pytest.mark.parametrize("wait", [True, False])
async def test_ca_reads_one_element_and_then_writes(ca, wait):
    await _connector(put_answer_timeout_s=0.5).put(PV, 2.0, wait=wait)
    assert ca.gets == [{"count": 1, "timeout": 0.5, "throw": False}]
    ((value, kwargs),) = ca.puts
    assert value == 2.0 and kwargs["wait"] is wait


async def test_ca_channel_lost_after_the_answer_is_refused_before_the_write(ca):
    ca.states = [2, 1]
    with pytest.raises(PVWriteFailed, match="the channel is not connected; nothing was written$"):
        await _connector().put(PV, 2.0)
    assert len(ca.gets) == 1 and ca.puts == []


def _lost(ca, monkeypatch, *, searched: bool, **kwargs) -> EpicsConnector:
    """A connector that saw the channel connected before; `searched` if the write restarts its search."""
    connector = _connector(**kwargs)
    connector._ca_seen.add(PV)
    monkeypatch.setattr(connector, "_ca_search_afresh", lambda *_args, **_kwargs: searched)
    ca.states = [1]
    return connector


async def test_ca_lost_channel_gets_the_answer_time_to_connect_whatever_the_request_says(ca, monkeypatch):
    ca.connects = False
    with pytest.raises(PVWriteFailed, match="the channel is not connected after 0.5 s; nothing was written$"):
        await _lost(ca, monkeypatch, searched=True, put_answer_timeout_s=0.5).put(PV, 2.0, timeout=60.0)
    assert ca.connect_limits == [0.5]
    assert ca.gets == [] and ca.puts == []


async def test_ca_lost_channel_connects_and_answers_within_one_answer_time(ca, monkeypatch):
    ca.connect_s = 0.2
    await _lost(ca, monkeypatch, searched=True, put_answer_timeout_s=0.5).put(PV, 2.0, timeout=60.0)
    assert 0.0 <= ca.gets[0]["timeout"] <= 0.31
    assert len(ca.puts) == 1


async def test_ca_lost_channel_with_a_monitor_is_refused_at_once(ca, monkeypatch):
    connector = _lost(ca, monkeypatch, searched=True)
    connector._ca_monitors[PV] = {object()}
    with pytest.raises(PVWriteFailed, match="the channel is not connected; nothing was written$"):
        await connector.put(PV, 2.0)
    assert ca.connect_limits == [] and ca.puts == []


async def test_ca_lost_channel_already_searched_for_is_refused_at_once(ca, monkeypatch):
    with pytest.raises(PVWriteFailed, match="the channel is not connected; nothing was written$"):
        await _lost(ca, monkeypatch, searched=False).put(PV, 2.0)
    assert ca.connect_limits == [] and ca.puts == []


async def test_ca_read_that_the_ioc_refuses_refuses_the_write(ca):
    ca.answer = CANothing(PV, ECA_NORDACCESS)
    with pytest.raises(PVWriteFailed, match="the read before it failed"):
        await _connector().put(PV, 2.0)
    assert ca.puts == []


@pytest.mark.parametrize("code", [ECA_TIMEOUT, ECA_DISCONN])
async def test_ca_write_sent_without_a_reply_may_still_take_effect(ca, code):
    ca.result = CANothing(PV, code)
    with pytest.raises(PVWriteFailed, match="sent but not confirmed, and may still take effect"):
        await _connector().put(PV, 2.0)


async def test_ca_write_the_ioc_refused_is_a_plain_failure(ca):
    ca.result = CANothing(PV, ECA_PUTFAIL)
    with pytest.raises(PVWriteFailed) as failed:
        await _connector().put(PV, 2.0)
    assert "may still" not in str(failed.value)


class FakePva:
    """A p4p context whose put answers the read after `answer_s` and then ends as `end` says."""

    def __init__(self, *, answer_s: float = 0.0, end=None) -> None:
        self.answer_s = answer_s
        self.end = end
        self.sent: list = []
        self.monitors: list = []

    async def put(self, name, fill, wait=None):
        await asyncio.sleep(self.answer_s)
        structure = SimpleNamespace(value=None)
        fill(structure)
        self.sent.append(structure.value)
        if self.end == "hang":
            await asyncio.Event().wait()
        if self.end is not None:
            raise self.end

    def monitor(self, name, callback, notify_disconnect):
        self.monitors.append(callback)
        return SimpleNamespace(close=lambda: None)


def _over_pva(monkeypatch, fake: FakePva, **kwargs) -> EpicsConnector:
    connector = _connector(**kwargs)
    monkeypatch.setattr(connector, "_get_pva_context", lambda: fake)
    monkeypatch.setattr(connector, "_pva_to_pvvalue", lambda pv, value: SimpleNamespace(connected=True))
    return connector


@pytest.mark.parametrize(
    "end,reason",
    [
        ("hang", "no reply"),
        (Disconnected("gone"), "gone"),
        (Cancelled("closed"), "closed"),
        (RuntimeError("other"), "other"),
    ],
)
async def test_pva_write_sent_without_a_reply_may_still_take_effect(monkeypatch, end, reason):
    fake = FakePva(end=end)
    with pytest.raises(PVWriteFailed, match=f"sent but not confirmed, and may still take effect: {reason}"):
        await _over_pva(monkeypatch, fake).put(f"pva://{PV}", 2.0, timeout=0.1)
    assert fake.sent == [2.0]


async def test_pva_write_started_again_after_the_answer_time_names_the_lost_connection(monkeypatch):
    async def put(name, fill, wait=None):
        fill(SimpleNamespace())
        await asyncio.sleep(1.5)  # longer than the time a server has to answer a read
        fill(SimpleNamespace())

    fake = FakePva()
    connector = _over_pva(monkeypatch, fake)
    await connector.put(f"pva://{PV}", 1.0)
    fake.put = put
    with pytest.raises(PVWriteFailed, match="may still take effect: the connection was lost before the reply"):
        await connector.put(f"pva://{PV}", 2.0)


async def test_pva_write_the_server_rejected_is_a_plain_failure(monkeypatch):
    with pytest.raises(PVWriteFailed, match="failed: no access"):
        await _over_pva(monkeypatch, FakePva(end=RemoteError("no access"))).put(f"pva://{PV}", 2.0)


async def test_pva_value_that_does_not_fit_the_channel_is_a_plain_failure(monkeypatch):
    class Refusing:
        def __setattr__(self, name, value):
            raise ValueError("not a number")

    async def put(name, fill, wait=None):
        fill(Refusing())

    fake = FakePva()
    fake.put = put
    with pytest.raises(PVWriteFailed, match="failed: not a number"):
        await _over_pva(monkeypatch, fake).put(f"pva://{PV}", "abc")


async def test_pva_answer_that_comes_too_late_sends_nothing(monkeypatch):
    fake = FakePva(answer_s=0.2)
    connector = _over_pva(monkeypatch, fake, put_answer_timeout_s=0.05)
    connector._pva_seen.add(PV)
    with pytest.raises(PVWriteFailed, match="did not answer a read"):
        await connector.put(f"pva://{PV}", 2.0)
    await asyncio.sleep(0.3)
    assert fake.sent == []


async def test_pva_request_cancelled_before_the_answer_sends_nothing(monkeypatch):
    fake = FakePva(answer_s=0.1)
    put = asyncio.create_task(_over_pva(monkeypatch, fake).put(f"pva://{PV}", 2.0))
    await asyncio.sleep(0.02)
    put.cancel()
    await asyncio.wait({put})
    await asyncio.sleep(0.2)
    assert fake.sent == []


def test_a_value_is_sent_or_given_up_never_both():
    structure = SimpleNamespace(value=None)
    sent = _PvaFill(2.0)
    sent(structure)
    assert structure.value == 2.0
    assert sent.give_up() is False
    with pytest.raises(RuntimeError):
        sent(structure)  # p4p starting the put again on a new connection

    given_up = _PvaFill(3.0)
    assert given_up.give_up() is True
    with pytest.raises(RuntimeError):
        given_up(structure)
    assert structure.value == 2.0


async def test_pva_monitor_closed_while_lost_does_not_block_later_writes(monkeypatch):
    fake = FakePva()
    connector = _over_pva(monkeypatch, fake)
    subscriptions = [await connector.subscribe(f"pva://{PV}", lambda value: None) for _ in range(2)]
    for update in ("a value", Disconnected()):
        for callback in fake.monitors:
            await callback(update)
    for subscription in subscriptions:
        with pytest.raises(PVWriteFailed, match="the channel is not connected; nothing was written$"):
            await connector.put(f"pva://{PV}", 2.0)
        await subscription.close()
    await fake.monitors[0](Disconnected())  # still under way when the monitor closed

    await connector.put(f"pva://{PV}", 2.0)
    assert fake.sent == [2.0]


@pytest.mark.parametrize("value", [0, -1])
def test_the_answer_timeout_must_be_above_zero(value):
    with pytest.raises(ValidationError):
        EpicsConfig(put_answer_timeout_s=value)
