"""A write to a channel that is down is refused, and never lands later.

Held until the server is back, a write would reach a machine that has just returned,
seconds after somebody asked for it. Each scenario takes a real soft IOC away from a
real `EpicsConnector`, writes, brings the IOC back, and lets a second client (caproto)
read what the record then holds and how often it processed.

An IOC goes away in two ways. Killed, it closes its connections and the client library
knows at once. Frozen (SIGSTOP), as a hung one, it keeps them: the channel still counts as
connected, and whatever is sent waits in the connection until the IOC goes on.

This host may already serve a control system on the default EPICS ports, so every scenario
runs in a helper process of its own, confined to loopback on ports chosen here. The
scenarios run side by side, since each spends most of its time waiting. The helper is
this file, run as a script with ``--helper``.
"""

import os
import sys
import json
import signal
import socket
import asyncio
import tempfile
import subprocess
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import pytest

from canopy.epics.base import PVWriteFailed
from canopy.epics.config import EpicsConfig
from canopy.epics.gateway import build_connector
from canopy.squirrel.adapters.epics_io import EpicsIO

if __name__ != "__main__":
    from tests.canopy.epics.test_conformance_epics import _isolated_env

    pytest.importorskip("aioca")
    pytest.importorskip("p4p")
    pytest.importorskip("caproto", reason="the record is read back with caproto")
    pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="a hung IOC is one stopped by SIGSTOP (POSIX only)")

_HELPER_TIMEOUT_S = 120
_IOC_START_TIMEOUT_S = 30.0
_RECORD, _COUNT, _OTHER = "PUT:VALUE", "PUT:COUNT", "PUT:OTHER"
_BEFORE, _WRITTEN = 5.0, 7.0
# COUNT goes up each time VALUE processes, so a write that lands is seen even if the value is not.
_DATABASE = f"""
record(ao, "{_RECORD}") {{ field(VAL, "{_BEFORE}") field(FLNK, "{_COUNT}") }}
record(calc, "{_COUNT}") {{ field(CALC, "VAL+1") }}
record(ao, "{_OTHER}") {{}}
"""
_IOC_SOURCE = """
import os
import sys
from epicscorelibs import ioc

ioc.start_ioc(database=sys.argv[1], extra_dbd_load=ioc.pva_dbd_load, extra_dso_load=ioc.pva_dso_load)
# stdin is a pipe from the helper, which reads end-of-file however the helper ends.
sys.stdin.read()
os._exit(0)
"""

# A PV Access server that records each value it is sent, and then is silent, accepts or rejects it.
_PVA_SERVER_SOURCE = """
import os
import sys
from p4p.nt import NTScalar
from p4p.server import Server
from p4p.server.thread import SharedPV

name, reply, log = sys.argv[1:]
pv = SharedPV(nt=NTScalar("d"), initial=0.0)


@pv.put
def on_put(pv, op):
    with open(log, "a") as out:
        print(float(op.value()), file=out)
    if reply == "accept":
        pv.post(op.value())
        op.done()
    elif reply == "reject":
        op.done(error="not now")


with Server(providers=[{name: pv}]):
    print("up", flush=True)
    sys.stdin.read()
os._exit(0)
"""

# The same over Channel Access.
_CA_SERVER_SOURCE = """
import asyncio
import os
import sys
import threading
from caproto.server import PVGroup, pvproperty, run

name, reply, log = sys.argv[1:]


class Group(PVGroup):
    value = pvproperty(value=0.0, name=name)

    @value.putter
    async def value(self, instance, value):
        with open(log, "a") as out:
            print(float(value), file=out)
        if reply == "silent":
            await asyncio.sleep(3600)
        elif reply == "reject":
            raise ValueError("not now")


def exit_with_the_helper():
    sys.stdin.read()
    os._exit(0)


threading.Thread(target=exit_with_the_helper, daemon=True).start()
print("up", flush=True)
run(Group(prefix="").pvdb, interfaces=["127.0.0.1"])
"""

# The connector's connect timeout and the time an IOC has to answer. The request's own
# timeout is far longer, as a client may ask for: it must not hold a write either.
_CONNECT_S, _ANSWER_S, _REQUEST_S = 3.0, 1.0, 60.0
# How long after the end of a refused write, and after the IOC's return, nothing may land.
_WATCH_S = 3.0

# How the IOC goes away, what the connector knew of the channel before (a monitor, one
# read), how long after the loss the write comes, and what the refusal has to say.
_DOWN = "is not connected"
_SILENT = "did not answer"
_LOST = {
    "killed-monitored-at-once": {"how": "kill", "known": "monitor", "after_s": 0.0},
    "killed-monitored": {"how": "kill", "known": "monitor", "after_s": 0.5, "says": _DOWN, "within_s": 0.3},
    "killed-read-before": {"how": "kill", "known": "read", "after_s": 0.5},
    "killed-monitored-no-wait": {"how": "kill", "known": "monitor", "after_s": 0.5, "wait": False, "says": _DOWN},
    "killed-read-before-no-wait": {"how": "kill", "known": "read", "after_s": 0.5, "wait": False},
    "hung-monitored": {"how": "freeze", "known": "monitor", "after_s": 0.3, "says": _SILENT},
    "hung-read-before": {"how": "freeze", "known": "read", "after_s": 0.3, "says": _SILENT},
    "hung-monitored-no-wait": {"how": "freeze", "known": "monitor", "after_s": 0.3, "wait": False, "says": _SILENT},
    "hung-then-restarted": {"how": "freeze-kill", "known": "monitor", "after_s": 0.3, "says": _SILENT},
}
_FORMS = {"ca": "", "pva": "pva://"}
SCENARIOS = {f"{form}-{name}": {"form": form, **spec} for form in _FORMS for name, spec in _LOST.items()}
OTHERS = {f"{form}-{name}": {"form": form, "run": name} for form in _FORMS for name in ("first", "absent", "restart")}
OTHERS |= {f"{form}-reboot": {"form": form, "run": "reboot"} for form in _FORMS}
OTHERS["ca-down"] = {"form": "ca", "run": "down"}
OTHERS["restore"] = {"form": "ca", "run": "restore"}
OTHERS["ca-replay"] = {"form": "ca", "run": "replay", "wait": True}
OTHERS["pva-replay"] = {"form": "pva", "run": "replay", "wait": True}
OTHERS["pva-replay-no-wait"] = {"form": "pva", "run": "replay", "wait": False}
OTHERS |= {f"{form}-reject": {"form": form, "run": "reject"} for form in _FORMS}


# --------------------------------------------------------------------------- #
# Helper process: isolated environment, soft IOC, one scenario.
# --------------------------------------------------------------------------- #


class SoftIoc:
    """The soft IOC of a scenario, serving its records over both protocols."""

    def __init__(self, database: str) -> None:
        self._database = database
        self._process: subprocess.Popen | None = None

    async def start(self) -> None:
        self._process = subprocess.Popen(
            [sys.executable, "-c", _IOC_SOURCE, self._database],
            stdin=subprocess.PIPE,  # closed when the helper ends, which ends the IOC too
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _IOC_START_TIMEOUT_S
        while True:
            assert self._process.poll() is None, "the soft IOC exited"
            try:
                await self.held()
                return
            except Exception:
                assert loop.time() < deadline, "the soft IOC does not serve its records"

    def kill(self) -> None:
        if self._process is not None:
            self._process.kill()  # ends a frozen process as well
            self._process.wait()
            self._process.stdin.close()
            self._process = None

    async def go_away(self, how: str) -> None:
        if how == "kill":
            self.kill()
        else:
            self._process.send_signal(signal.SIGSTOP)

    async def come_back(self, how: str) -> None:
        if how == "freeze":
            self._process.send_signal(signal.SIGCONT)
        else:
            self.kill()
            await self.start()

    async def held(self) -> list:
        """The record's value and how often it processed, read by the second client."""
        from caproto.sync.client import read

        def one(name: str) -> float:
            return read(name, timeout=1.0, repeater=False).data[0].item()

        return [await asyncio.to_thread(one, name) for name in (_RECORD, _COUNT)]


async def _put(connector, pv: str, **kwargs) -> dict:
    """Write once, and say what the client was told and when."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    error = None
    try:
        await connector.put(pv, _WRITTEN, timeout=_REQUEST_S, **kwargs)
    except PVWriteFailed as exc:
        error = str(exc)
    return {"error": error, "seconds": round(loop.time() - started, 3)}


async def _run_lost(connector, ioc: SoftIoc, pv: str, spec: dict) -> dict:
    await ioc.start()
    events: list = []
    if spec["known"] == "monitor":
        await connector.subscribe(pv, events.append)
        for _ in range(500):
            if events and events[-1].connected:
                break
            await asyncio.sleep(0.01)
        assert events and events[-1].connected, "the monitor did not connect"
        # A read notes the channel as connected, so that a write after the loss searches anew.
        assert (await connector.get(pv)).connected
    else:
        assert (await connector.get(pv)).connected
    await ioc.go_away(spec["how"])
    await asyncio.sleep(spec["after_s"])
    put = asyncio.create_task(_put(connector, pv, wait=spec.get("wait", True)))
    # Back in time for a write that is still held, and after one refused as it should be.
    await asyncio.sleep(_ANSWER_S + 1.0)
    await ioc.come_back(spec["how"])
    outcome = await put
    await asyncio.sleep(_WATCH_S)
    return {**outcome, "held": await ioc.held()}


async def _run_first(connector, ioc: SoftIoc, pv: str) -> dict:
    """The first use of a channel is a write, and nobody monitors it."""
    await ioc.start()
    outcome = await _put(connector, pv)
    return {**outcome, "held": await ioc.held()}


async def _run_absent(connector, ioc: SoftIoc, pv: str) -> dict:
    """The first use of a channel is a write, and its IOC comes up after the connect timeout."""
    outcome = await _put(connector, pv)
    await ioc.start()
    await asyncio.sleep(_WATCH_S)
    return {**outcome, "held": await ioc.held()}


async def _run_restart(connector, ioc: SoftIoc, pv: str) -> dict:
    """Writes right after a restart: none waits, and one of the first few lands, once."""
    await ioc.start()
    assert (await _put(connector, pv))["error"] is None
    ioc.kill()
    refused = await _put(connector, pv)
    await ioc.start()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 15.0
    longest = 0.0
    while True:
        outcome = await _put(connector, pv)
        longest = max(longest, outcome["seconds"])
        if outcome["error"] is None or loop.time() > deadline:
            break
        await asyncio.sleep(0.1)
    return {**outcome, "down_error": refused["error"], "longest": longest, "held": await ioc.held()}


async def _run_reboot(connector, ioc: SoftIoc, pv: str) -> dict:
    """The first write to a channel nobody monitors, after a reboot libca has not noticed yet."""
    await ioc.start()
    assert (await connector.get(pv)).connected
    ioc.kill()
    # libca searches for a lost channel ever more rarely: here about 14 and then 20 s after the loss.
    await asyncio.sleep(15.0)
    await ioc.start()
    outcome = await _put(connector, pv)
    return {**outcome, "held": await ioc.held()}


async def _run_down(connector, ioc: SoftIoc, pv: str) -> dict:
    """The IOC stays away: the first write searches for it anew, the second does not."""
    await ioc.start()
    for _ in range(2):  # the second read notes the channel as connected
        assert (await connector.get(pv)).connected
    ioc.kill()
    await asyncio.sleep(0.5)
    outcomes = [await _put(connector, pv) for _ in range(2)]
    await ioc.start()
    await asyncio.sleep(_WATCH_S)
    return {"puts": outcomes, "held": await ioc.held()}


async def _run_restore(connector, ioc: SoftIoc) -> dict:
    """A Squirrel restore of two lost PVs and one that a second server still serves."""
    from p4p.nt import NTScalar
    from p4p.server import Server
    from p4p.server.thread import SharedPV

    await ioc.start()
    io = EpicsIO(connector, timeout=_REQUEST_S)
    alive = SharedPV(nt=NTScalar("d"), initial=0.0)

    @alive.put
    def on_put(pv, op):
        pv.post(op.value())
        op.done()

    with Server(providers=[{"PUT:ALIVE": alive}]):
        values = {_RECORD: _WRITTEN, _OTHER: _WRITTEN, "pva://PUT:ALIVE": _WRITTEN}
        before = await io.put_many(dict.fromkeys(values, 1.0))
        ioc.kill()
        await asyncio.sleep(0.5)  # until the client library has noticed
        loop = asyncio.get_running_loop()
        started = loop.time()
        after = await io.put_many(values)
        seconds = loop.time() - started
    await ioc.start()
    await asyncio.sleep(_WATCH_S)
    return {"before": before, "after": after, "seconds": seconds, "held": await ioc.held()}


def _start_server(pv: str, reply: str, log: Path) -> subprocess.Popen:
    source = _PVA_SERVER_SOURCE if pv.startswith("pva://") else _CA_SERVER_SOURCE
    server = subprocess.Popen(
        [sys.executable, "-c", source, _RECORD, reply, str(log)],
        stdin=subprocess.PIPE,  # closed when the helper ends, which ends the server too
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert server.stdout.readline().strip() == "up", "the server did not start"
    return server


def _stop_server(server: subprocess.Popen) -> None:
    server.kill()
    server.wait()
    server.stdin.close()
    server.stdout.close()


async def _until_served(connector, pv: str) -> None:
    for _ in range(10):
        if (await connector.get(pv)).connected:
            return
    raise AssertionError(f"{pv} is not served")


async def _run_replay(connector, pv: str, log: Path, *, wait: bool) -> dict:
    """The server takes the value and is gone before its reply, and the library finds it again."""
    log.touch()
    server = _start_server(pv, "silent", log)
    try:
        await _until_served(connector, pv)
        put = asyncio.create_task(_put(connector, pv, wait=wait))
        for _ in range(500):
            if log.read_text():
                break
            await asyncio.sleep(0.01)
    finally:
        _stop_server(server)
    server = _start_server(pv, "accept", log)
    try:
        outcome = await put
        await asyncio.sleep(_WATCH_S)
    finally:
        _stop_server(server)
    return {**outcome, "received": log.read_text().split()}


async def _run_reject(connector, pv: str, log: Path) -> dict:
    server = _start_server(pv, "reject", log)
    try:
        await _until_served(connector, pv)
        return {**await _put(connector, pv), "received": log.read_text().split()}
    finally:
        _stop_server(server)


async def _run_helper(spec: dict, database: str) -> dict:
    assert os.environ["EPICS_CA_AUTO_ADDR_LIST"] == "NO", "CA address list is not confined"
    assert os.environ["EPICS_CA_ADDR_LIST"] == "127.0.0.1", "CA address list is not loopback"
    config = EpicsConfig(
        backend="epics", ca_timeout_s=_CONNECT_S, pva_timeout_s=_CONNECT_S, put_answer_timeout_s=_ANSWER_S
    )
    connector = build_connector(config)
    ioc = SoftIoc(database)
    pv = _FORMS[spec["form"]] + _RECORD
    # A Channel Access client starts a detached `caRepeater` when nothing holds the
    # repeater port, and that process outlives the run.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as repeater_port:
        repeater_port.bind(("", int(os.environ["EPICS_CA_REPEATER_PORT"])))
        await connector.start()
        try:
            match spec.get("run"):
                case "first":
                    return await _run_first(connector, ioc, pv)
                case "absent":
                    return await _run_absent(connector, ioc, pv)
                case "restart":
                    return await _run_restart(connector, ioc, pv)
                case "reboot":
                    return await _run_reboot(connector, ioc, pv)
                case "down":
                    return await _run_down(connector, ioc, pv)
                case "restore":
                    return await _run_restore(connector, ioc)
                case "replay":
                    return await _run_replay(connector, pv, Path(database + ".log"), wait=spec["wait"])
                case "reject":
                    return await _run_reject(connector, pv, Path(database + ".log"))
                case _:
                    return await _run_lost(connector, ioc, pv, spec)
        finally:
            await connector.close()
            ioc.kill()


# --------------------------------------------------------------------------- #
# pytest side
# --------------------------------------------------------------------------- #


def _run_scenario(env: dict, spec: dict) -> dict:
    with tempfile.TemporaryDirectory() as folder:
        database, result = Path(folder) / "put.db", Path(folder) / "outcome.json"
        database.write_text(_DATABASE)
        proc = subprocess.run(
            [sys.executable, __file__, "--helper", json.dumps(spec), str(database), str(result)],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_HELPER_TIMEOUT_S,
        )
        if proc.returncode or not result.exists():
            return {"helper": f"the helper exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}"}
        return json.loads(result.read_text())


@pytest.fixture(scope="module")
def outcomes() -> dict:
    """Run every scenario once, side by side, each in its own isolated helper process."""
    specs = {**SCENARIOS, **OTHERS}
    environments = {}
    taken: set[str] = set()
    for name in specs:
        while True:
            env = _isolated_env()
            ports = {env[key] for key in env if key.startswith("EPICS_") and key.endswith("_PORT")}
            if not ports & taken:
                break
        taken |= ports
        environments[name] = env
    with ThreadPoolExecutor(max_workers=8) as pool:
        runs = {name: pool.submit(_run_scenario, environments[name], spec) for name, spec in specs.items()}
        return {name: run.result() for name, run in runs.items()}


def _outcome(outcomes: dict, name: str) -> dict:
    outcome = outcomes[name]
    assert "helper" not in outcome, outcome["helper"]
    return outcome


@pytest.mark.parametrize("name", SCENARIOS)
def test_a_write_to_a_lost_channel_is_refused_and_never_lands(name, outcomes):
    outcome, spec = _outcome(outcomes, name), SCENARIOS[name]
    assert outcome["held"] == [_BEFORE, 0.0], f"the write landed; the client was told {outcome['error'] or 'success'}"
    assert outcome["error"], "the client was told success"
    assert spec.get("says", "") in outcome["error"]
    assert outcome["seconds"] < spec.get("within_s", _ANSWER_S + 0.8)


@pytest.mark.parametrize("form", _FORMS)
def test_the_first_write_to_a_channel_nobody_monitors_connects_and_lands(form, outcomes):
    outcome = _outcome(outcomes, f"{form}-first")
    assert outcome["error"] is None
    assert outcome["held"] == [_WRITTEN, 1.0]


@pytest.mark.parametrize("form", _FORMS)
def test_a_first_write_waits_for_the_connect_timeout_not_the_requests(form, outcomes):
    outcome = _outcome(outcomes, f"{form}-absent")
    assert _DOWN in outcome["error"]
    assert _CONNECT_S - 0.5 < outcome["seconds"] < _CONNECT_S + 1.0
    assert outcome["held"] == [_BEFORE, 0.0]


@pytest.mark.parametrize("form", _FORMS)
def test_writes_work_again_soon_after_a_restart(form, outcomes):
    outcome = _outcome(outcomes, f"{form}-restart")
    assert outcome["down_error"]
    assert outcome["error"] is None
    assert outcome["longest"] < _ANSWER_S + 0.8
    assert outcome["held"] == [_WRITTEN, 1.0]


@pytest.mark.parametrize("form", _FORMS)
def test_the_first_write_after_a_reboot_finds_the_ioc_again_and_lands(form, outcomes):
    outcome = _outcome(outcomes, f"{form}-reboot")
    assert outcome["error"] is None
    assert outcome["held"] == [_WRITTEN, 1.0]


def test_a_ca_channel_that_stays_down_is_refused_after_the_answer_time_and_then_at_once(outcomes):
    outcome = _outcome(outcomes, "ca-down")
    first, second = outcome["puts"]
    assert _DOWN in first["error"] and _DOWN in second["error"]
    assert _ANSWER_S - 0.1 < first["seconds"] < _ANSWER_S + 0.8
    assert second["seconds"] < 0.3
    assert outcome["held"] == [_BEFORE, 0.0]


@pytest.mark.parametrize("name", ["ca-replay", "pva-replay", "pva-replay-no-wait"])
def test_a_value_sent_to_a_server_that_died_before_its_reply_may_have_taken_effect(name, outcomes):
    outcome = _outcome(outcomes, name)
    assert outcome["received"] == [str(_WRITTEN)], "the value was not sent exactly once"
    assert "sent but not confirmed, and may still take effect" in outcome["error"]


@pytest.mark.parametrize("form", _FORMS)
def test_a_value_the_server_rejected_is_a_plain_failure(form, outcomes):
    outcome = _outcome(outcomes, f"{form}-reject")
    assert outcome["received"] == [str(_WRITTEN)]
    assert " failed: " in outcome["error"]
    assert "may still" not in outcome["error"]


def test_a_squirrel_restore_lists_a_lost_pv_as_failed(outcomes):
    outcome = _outcome(outcomes, "restore")
    assert all(ok for ok, _ in outcome["before"].values())
    for name in (_RECORD, _OTHER):
        ok, error = outcome["after"][name]
        assert not ok and _DOWN in error
    assert outcome["after"]["pva://PUT:ALIVE"] == [True, None]
    assert outcome["seconds"] < _ANSWER_S + 0.8
    assert outcome["held"] == [_BEFORE, 0.0]


if __name__ == "__main__":
    assert sys.argv[1] == "--helper", "this file is a pytest module; --helper is for its own use"
    Path(sys.argv[4]).write_text(json.dumps(asyncio.run(_run_helper(json.loads(sys.argv[2]), sys.argv[3]))))
