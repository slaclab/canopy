"""EPICS connector backend.

Channel Access via ``aioca``, PV Access via ``p4p``, routed by ``ca://`` /
``pva://`` prefix (unprefixed -> CA, with optional PVA fallback). Monitor callbacks
from the EPICS libraries are marshaled onto the asyncio loop via ``call_soon_threadsafe``
before reaching the broker, so a high update rate never spawns per-update tasks.

Each value is classified into a `ValueKind` by its declared EPICS type — the PV
Access Normative-Type id (``value.getID()``) or the Channel Access DBR type — so a
client can distinguish scalar / string / enum / waveform without inspecting the
payload.
"""

import math
import time
import asyncio
import logging
import threading
from typing import Any
from collections.abc import Mapping

from aioca import (
    FORMAT_CTRL,
    FORMAT_TIME,
    CANothing,
    caget,
    caput,
    cainfo,
    _catools,
    camonitor,
)
from p4p.client.asyncio import Context as P4PContext
from p4p.client.asyncio import RemoteError

from canopy.epics.base import (
    ALARM_STATUS_CODES,
    Subscription,
    EventCallback,
    PVWriteFailed,
    normalize_severity,
    alarm_status_from_name,
)
from canopy.contracts.pv import PVMeta, PVValue, ValueKind, TableValue, PVWriteValue
from canopy.contracts.sample import AlarmSeverity
from canopy.epics.pv_protocol import is_unprefixed, parse_pv_name, validate_pv_name

logger = logging.getLogger(__name__)

# EPICS DBF/DBR field-type codes (aioca exposes them via the augmented value's
# datatype): STRING=0, ENUM=3, CHAR=4.
_DBR_STRING = 0
_DBR_ENUM = 3
_DBR_CHAR = 4

# CA library codes: the channel state of a connected channel, and the results of a
# request that got no reply (ECA_TIMEOUT, ECA_DISCONN).
_CA_CONNECTED = 2
_CA_NO_REPLY = {80, 192}

# PV Access Normative-Type short names
_PVA_KINDS = {
    "NTScalar": ValueKind.SCALAR,
    "NTScalarArray": ValueKind.WAVEFORM,
    "NTEnum": ValueKind.ENUM,
    "NTTable": ValueKind.TABLE,
}


def _ca_channels() -> dict | None:
    """Return aioca's table of Channel Access channels for the running loop.

    aioca keeps every channel it opens for the life of the process and has no public
    way to close a single one, so this reads its private channel cache. Should a later
    aioca change that layout, `EpicsConnector._ca_search_afresh` logs the failure once
    and stops dropping lost channels.

    Returns
    -------
    dict | None
        The channels keyed by bare PV name, or ``None`` when aioca has not opened a
        channel on this loop yet.
    """
    cache = _catools._Context._channel_caches.get(asyncio.get_running_loop())
    if cache is None:
        return None
    return cache._ChannelCache__channels


def _sanitize(value):
    """Make a value JSON-safe: NaN/Inf -> None, recurse into lists."""
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
    if isinstance(value, list):
        return [_sanitize(v) for v in value]
    return value


def _to_py(value):
    """Convert numpy scalars/arrays to plain Python."""
    if hasattr(value, "tolist"):
        return value.tolist()
    return value


def _finite(value) -> float | None:
    """A finite float, else None (drops NaN/Inf limits)."""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _decode_char_array(values) -> str:
    """Decode a CA DBR_CHAR waveform as the EPICS long-string idiom: the bytes up
    to the first NUL."""
    if isinstance(values, bytes | bytearray):
        raw = bytes(values)
    elif isinstance(values, list):
        raw = bytes(int(v) & 0xFF for v in values if v is not None)
    else:
        return str(values)
    return raw.split(b"\x00", 1)[0].decode("latin-1", errors="replace")


def _alarm_status(raw) -> int | None:
    """Coerce a backend-supplied integer alarm field into an ``int``.

    Parameters
    ----------
    raw : object
        An integer alarm field, such as an aioca augmented value's ``status`` or a
        p4p ``alarm.severity``, or ``None`` when the channel carries none.

    Returns
    -------
    int | None
        The integer, or ``None`` when ``raw`` is ``None`` or cannot be read as one.
    """
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _unconfirmed(protocol: str, pv: str, reason: object) -> str:
    """The error of a write that was sent and got no reply."""
    return (
        f"{protocol} write to {pv} was sent but not confirmed, and may still take effect: {str(reason) or 'no reply'}"
    )


def _pva_get(value, field):
    """``value.get(field)`` that returns None for a missing/odd field."""
    try:
        return value.get(field)
    except Exception:
        return None


def _pva_alarm_status(value, severity) -> int | None:
    """Read a p4p Value's alarm as the ``menuAlarmStat`` code Channel Access reports.

    A PV Access ``alarm.status`` is the Normative Types category (NO_STATUS, DEVICE,
    DRIVER, RECORD, ...), not the Channel Access code, so a HIHI record reads as
    DEVICE there. QSRV carries the ``menuAlarmStat`` name in ``alarm.message``
    instead, and that is what the code is taken from.

    The message is trusted only when it agrees with ``severity``. A record takes an
    alarm status only together with a raised severity, so NO_ALARM beside a nonzero
    severity, or an alarm status beside severity zero, is free text that happens to
    spell a status name.

    Parameters
    ----------
    value : object
        A p4p ``Value`` with an ``alarm`` sub-structure.
    severity : object
        The value's ``alarm.severity`` as the caller already read it, or ``None``
        when it carries none.

    Returns
    -------
    int | None
        The code named by ``alarm.message`` when it agrees with ``severity``;
        ``NO_ALARM`` when severity and category are both zero; otherwise ``None``,
        since a free-text message says nothing about which status applies.
    """
    sevr = _alarm_status(severity)
    code = alarm_status_from_name(_pva_get(value, "alarm.message"))
    if code is not None and (sevr is None or (code == 0) == (sevr == 0)):
        return code
    if sevr == 0 and _alarm_status(_pva_get(value, "alarm.status")) == 0:
        return ALARM_STATUS_CODES["NO_ALARM"]
    return None


def _pva_kind_and_id(value) -> tuple[ValueKind, str]:
    """Classify a p4p Value by its Normative-Type id. Unknown-but-recognized NT
    types (NTNDArray/NTMatrix/...) -> UNSUPPORTED; an id-less plain structure is
    treated as a scalar and refined later by its Python value type."""
    try:
        type_id = value.getID() or ""
    except Exception:
        type_id = ""
    short = type_id.split("/")[-1].split(":")[0] if type_id else ""
    if short in _PVA_KINDS:
        return _PVA_KINDS[short], type_id
    if short == "":
        return ValueKind.SCALAR, type_id
    return ValueKind.UNSUPPORTED, type_id


class EpicsConnector:
    backend_name = "epics"

    def __init__(
        self,
        ca_timeout_s: float = 5.0,
        pva_timeout_s: float = 5.0,
        unprefixed_pva_fallback: bool = False,
        char_array_as_string: bool = True,
        max_array_elements: int = 100_000,
        ca_reconnect_s: float = 15.0,
        put_answer_timeout_s: float = 1.0,
    ) -> None:
        self._ca_timeout = ca_timeout_s
        self._pva_timeout = pva_timeout_s
        self._fallback = unprefixed_pva_fallback
        self._char_array_as_string = char_array_as_string
        self._max_array_elements = max_array_elements
        self._ca_reconnect = ca_reconnect_s
        self._put_answer = put_answer_timeout_s
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pva_context = None
        # Channel Access reconnection (see `_ca_search_afresh`), all keyed by bare PV
        # name: this connector's monitors, the names it has seen connected, when it
        # last opened or dropped a channel, and the timer of each lost monitored PV.
        # Once the connector is closed, no timer is armed.
        self._ca_monitors: dict[str, set[_CaSubscription]] = {}
        self._ca_seen: set[str] = set()
        self._ca_searched: dict[str, float] = {}
        self._ca_watchers: dict[str, asyncio.TimerHandle] = {}
        self._ca_closed = False
        # PV Access names seen connected, and the open monitors of each that report it lost.
        self._pva_seen: set[str] = set()
        self._pva_lost: dict[str, set[_PvaSubscription]] = {}

    @classmethod
    def from_config(cls, cfg) -> "EpicsConnector":
        return cls(
            ca_timeout_s=cfg.ca_timeout_s,
            pva_timeout_s=cfg.pva_timeout_s,
            unprefixed_pva_fallback=cfg.unprefixed_pva_fallback,
            char_array_as_string=cfg.char_array_as_string,
            max_array_elements=cfg.max_array_elements,
            ca_reconnect_s=cfg.ca_reconnect_s,
            put_answer_timeout_s=cfg.put_answer_timeout_s,
        )

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._ca_closed = False

    async def close(self) -> None:
        # A monitor its caller leaves open past this point arms no new timer.
        self._ca_closed = True
        for timer in self._ca_watchers.values():
            timer.cancel()
        self._ca_watchers.clear()
        if self._pva_context is not None:
            try:
                self._pva_context.close()
            except Exception:
                pass
            self._pva_context = None

    def _get_pva_context(self):
        if self._pva_context is None:
            self._pva_context = P4PContext("pva", nt=False)
        return self._pva_context

    # --- Channel Access reconnection -------------------------------------- #

    def _ca_search_afresh(self, name: str, *, min_age_s: float) -> bool:
        """Drop the channel for `name` if it was lost, so that its next use searches anew.

        libca keeps searching for a channel whose server went away, but ever more
        slowly. Against a soft IOC on loopback it searched 10.0, 10.05, 10.2, 10.6,
        11.3, 12.3, 14.3, 20.5, 32.7, 49.1 and 98.3 s after losing the server, and the
        gap keeps doubling up to ``EPICS_CA_MAX_SEARCH_PERIOD`` (300 s by default).
        Only a beacon anomaly resets that backoff, and a client may never see one: a
        container that reaches its servers through ``EPICS_CA_ADDR_LIST`` alone, or a
        client behind a CA gateway, whose own beacons do not change while it
        reconnects upstream (not measured). Until the next search every read times
        out although the server is back. A new channel is searched for at once, which
        is why restarting the process helps.

        So a lost channel is closed and removed from aioca's cache, and the caller's
        next use of the name opens a new one. This connector's monitors on it are
        closed first and reopened on the new channel. The channel is left alone when

        - this connector has never seen it connected, so a PV that does not exist
          keeps libca's normal backoff;
        - it was opened or dropped here less than `min_age_s` ago;
        - it carries an open subscription that this connector did not open.

        Any failure, such as a change in aioca's private layout, is logged once and
        turns the reconnection off for the life of the connector. A monitor that
        cannot be reopened is logged on its own and does not keep the others closed;
        the PV's watch (see `_ca_watch`) tries it again at each tick until it reopens.

        Parameters
        ----------
        name : str
            Bare PV name, without its ``ca://`` prefix.
        min_age_s : float
            Least time since this connector last opened or dropped the channel.

        Returns
        -------
        bool
            Whether the channel was dropped.

        Notes
        -----
        aioca counts a subscription on its channel only once that subscription has
        connected. A subscription opened elsewhere in the process that is still
        waiting for its first connection is therefore not seen here, and the drop
        leaves it waiting on the closed channel.

        Likewise, a read or write still waiting on the dropped channel is not woken:
        it runs out its own timeout, even if the server comes back meanwhile. This
        happens when a caller passes a timeout longer than ``ca_timeout_s`` and
        another use of the name, or the watch, drops the channel during it.
        """
        if self._ca_reconnect <= 0:
            return False
        now = time.monotonic()
        try:
            channels = _ca_channels()
            channel = channels.get(name) if channels is not None else None
            if channel is None:
                # The caller is about to open it: its search starts now.
                self._ca_searched[name] = now
                return False
            if channel.connected():
                self._ca_seen.add(name)
                self._ca_searched.pop(name, None)
                return False
            if name not in self._ca_seen:
                return False
            if now - self._ca_searched.get(name, -math.inf) < min_age_s:
                return False
            monitors = list(self._ca_monitors.get(name, ()))
            if channel.count_subscriptions() != sum(1 for m in monitors if m.attached()):
                return False
            for monitor in monitors:
                monitor.detach()
            try:
                del channels[name]
                channel._purge()
                self._ca_searched[name] = now
            finally:
                stranded = self._ca_reattach(name)
            if stranded:
                self._ca_watch(name)
            return True
        except Exception:
            logger.exception(
                "Dropping the lost CA channel %s failed; lost channels are left to libca from here on", name
            )
            self._ca_reconnect = 0
            return False

    def _ca_reattach(self, name: str) -> bool:
        """Reopen this connector's monitors on `name` that have no aioca subscription.

        One monitor that cannot reopen must not strand the others, so each failure is
        handled on its own. A monitor's first failed reopen is logged as an error, and
        the failures that follow it at debug level, until it reopens.

        Parameters
        ----------
        name : str
            Bare PV name.

        Returns
        -------
        bool
            Whether a monitor is still left without a subscription.
        """
        stranded = False
        for monitor in list(self._ca_monitors.get(name, ())):
            if monitor.sub is not None:
                continue
            try:
                monitor.attach()
            except Exception:
                if monitor.failing:
                    logger.debug("Reopening a CA monitor on %s failed again", name, exc_info=True)
                else:
                    logger.exception("Reopening a CA monitor on %s failed", name)
                    monitor.failing = True
                stranded = True
            else:
                monitor.failing = False
        return stranded

    def _ca_watch(self, name: str) -> None:
        """Arm the timer that drops a lost monitored channel until it reconnects.

        A read drops a lost channel itself, but a monitored PV may never be read: its
        monitor is all that brings it back. The timer also stays armed while one of
        this connector's monitors on the PV failed to reopen, which it tries again.

        Parameters
        ----------
        name : str
            Bare PV name of a channel whose monitor just reported a disconnect, or
            that has a monitor left to reopen.
        """
        if (
            self._ca_reconnect <= 0
            or self._ca_closed
            or name in self._ca_watchers
            or name not in self._ca_seen
            or not self._ca_monitors.get(name)
        ):
            return
        loop = asyncio.get_running_loop()
        self._ca_watchers[name] = loop.call_later(self._ca_reconnect, self._ca_watch_tick, name)

    def _ca_watch_tick(self, name: str) -> None:
        """Drop the lost channel for `name` and re-arm the timer while it stays lost.

        Monitors on `name` that failed to reopen are tried again, and keep the timer
        armed until they reopen.
        """
        self._ca_watchers.pop(name, None)
        if not self._ca_monitors.get(name):
            return
        # Half the period: a read may have dropped the channel a moment ago.
        dropped = self._ca_search_afresh(name, min_age_s=self._ca_reconnect / 2)
        if self._ca_reconnect <= 0:
            # Turned off, here or earlier; the failure was logged where it happened.
            return
        # A drop has just tried every monitor; otherwise retry those still closed.
        stranded = not dropped and self._ca_reattach(name)
        try:
            channels = _ca_channels()
            lost = channels is not None and name in channels and not channels[name].connected()
        except Exception:
            logger.exception("Checking the CA channel %s failed", name)
            lost = False
        if lost or stranded:
            # A reconnect ends the watch; the next disconnect event restarts it.
            self._ca_watch(name)

    # --- one-shot reads -------------------------------------------------- #

    async def get(self, pv: str, *, timeout: float | None = None) -> PVValue:
        validate_pv_name(pv)
        protocol, stripped = parse_pv_name(pv)
        if protocol == "pva":
            return await self._get_pva(pv, stripped, timeout)
        result = await self._get_ca(pv, stripped, timeout)
        if not result.connected and self._fallback and is_unprefixed(pv):
            pva = await self._get_pva(pv, stripped, timeout)
            if pva.connected:
                return pva
        return result

    async def _get_ca(self, pv: str, stripped: str, timeout: float | None) -> PVValue:
        t = timeout if timeout is not None else self._ca_timeout
        self._ca_search_afresh(stripped, min_age_s=self._ca_timeout)
        try:
            aug = await caget(stripped, format=FORMAT_TIME, timeout=t, throw=False)
        except Exception as exc:
            return self._disconnected(pv, str(exc))
        result = self._ca_to_pvvalue(pv, aug)
        if result.connected:
            self._ca_seen.add(stripped)
        return result

    async def _get_pva(self, pv: str, stripped: str, timeout: float | None) -> PVValue:
        t = timeout if timeout is not None else self._pva_timeout
        try:
            ctx = self._get_pva_context()
            value = await asyncio.wait_for(ctx.get(stripped), timeout=t)
        except Exception as exc:
            return self._disconnected(pv, str(exc))
        self._pva_seen.add(stripped)
        return self._pva_to_pvvalue(pv, value)

    # --- writes ---------------------------------------------------------- #

    async def put(
        self,
        pv: str,
        value: PVWriteValue,
        *,
        timeout: float | None = None,
        wait: bool = True,
        binding: str | None = None,
        origin: Mapping[str, Any] | None = None,
        confirmed: bool = False,
    ) -> None:
        """Write `value` to `pv`, routed by protocol prefix. `binding`, `origin` and `confirmed` are accepted and ignored.

        A write is sent now or not at all: held until a lost server is back, it would
        reach a machine that has just returned. So a channel seen connected before and
        lost now is refused at once if it is monitored. Without a monitor the server may
        be back unnoticed, so the channel gets ``put_answer_timeout_s`` to connect and
        answer if the write starts a new search for it. One never seen connected gets
        the connector's connect timeout and not a longer `timeout`. The server has to
        answer a read within ``put_answer_timeout_s`` just before the write goes out.
        A hung server is not found otherwise: its connection stays open, and what is
        sent waits there until the server goes on.

        What stays open is a server that hangs between that answer and the write. The
        value is then on its way and cannot be recalled, and the error says that it
        may still take effect.
        """
        validate_pv_name(pv)
        protocol, stripped = parse_pv_name(pv)
        if protocol == "pva":
            await self._put_pva(pv, stripped, value, timeout, wait)
        else:
            timeout = await self._ca_await_answer(pv, stripped, timeout)
            await self._put_ca(pv, stripped, value, timeout, wait)

    async def _ca_await_answer(self, pv: str, name: str, timeout: float | None) -> float:
        """Refuse a write unless the channel is connected and its IOC answers a read now.

        Returns
        -------
        float
            What is left of `timeout` for the write itself.

        Raises
        ------
        PVWriteFailed
            The channel is not connected, or the IOC did not answer in time.
        """
        started = time.monotonic()
        t = timeout if timeout is not None else self._ca_timeout
        searched = self._ca_search_afresh(name, min_age_s=self._ca_timeout)
        try:
            limit = self._put_answer
            # Opens the channel if there is none, so a refused write starts the search for it too.
            if not await self._ca_is_connected(name):
                seen = name in self._ca_seen
                # A monitor tells that the channel is down now, and brings it back itself.
                if seen and (not searched or self._ca_monitors.get(name)):
                    raise PVWriteFailed(f"CA write to {pv} refused: the channel is not connected; nothing was written")
                # The IOC may be back long since, and only libca's rare searches missed it: a
                # search started just now finds it in no time.
                connect = min(t, self._put_answer if seen else self._ca_timeout)
                if not (await cainfo(name, timeout=connect, throw=False)).ok:
                    raise PVWriteFailed(
                        f"CA write to {pv} refused: the channel is not connected after {connect:g} s; nothing was written"
                    )
                if seen:
                    # Connecting and answering share the time, as they do over PV Access.
                    limit = max(limit - (time.monotonic() - started), 0.0)
            self._ca_seen.add(name)
            limit = min(limit, max(t - (time.monotonic() - started), 0.0))
            answer = await caget(name, count=1, timeout=limit, throw=False)
            if not getattr(answer, "ok", True):
                if answer.errorcode in _CA_NO_REPLY:
                    raise PVWriteFailed(f"CA write to {pv} refused: the IOC did not answer a read within {limit:.3g} s")
                raise PVWriteFailed(f"CA write to {pv} refused: the read before it failed: {answer}")
            # aioca would hold the write for a channel lost since. Nothing between here
            # and its call of libca gives way to the loop.
            if not await self._ca_is_connected(name):
                raise PVWriteFailed(f"CA write to {pv} refused: the channel is not connected; nothing was written")
        except PVWriteFailed:
            raise
        except Exception as exc:
            raise PVWriteFailed(f"CA write to {pv} refused: {exc}") from exc
        return max(t - (time.monotonic() - started), 0.0)

    @staticmethod
    async def _ca_is_connected(name: str) -> bool:
        """The CA library's own state of the channel, which is opened if there is none."""
        return (await cainfo(name, wait=False, timeout=None)).state == _CA_CONNECTED

    async def _put_ca(self, pv: str, stripped: str, value: PVWriteValue, timeout: float | None, wait: bool) -> None:
        t = timeout if timeout is not None else self._ca_timeout
        self._ca_search_afresh(stripped, min_age_s=self._ca_timeout)
        try:
            result = await caput(stripped, value, wait=wait, timeout=t, throw=False)
        except Exception as exc:
            raise PVWriteFailed(f"CA write to {pv} failed: {exc}") from exc
        if not getattr(result, "ok", True):
            if getattr(result, "errorcode", None) in _CA_NO_REPLY:
                raise PVWriteFailed(_unconfirmed("CA", pv, result))
            raise PVWriteFailed(f"CA write to {pv} failed: {result}")
        self._ca_seen.add(stripped)

    async def _put_pva(self, pv: str, stripped: str, value: PVWriteValue, timeout: float | None, wait: bool) -> None:
        t = timeout if timeout is not None else self._pva_timeout
        if self._pva_lost.get(stripped):
            raise PVWriteFailed(f"PVA write to {pv} refused: the channel is not connected; nothing was written")
        # p4p connects, reads the value, has `fill` put the new one in, and sends it. It
        # tells no channel state, so a lost channel without a monitor is found by the
        # missing answer too.
        seen = stripped in self._pva_seen
        limit = min(t, self._put_answer if seen else self._pva_timeout)
        started = time.monotonic()
        fill = _PvaFill(value)
        put = None
        try:
            put = asyncio.ensure_future(self._get_pva_context().put(stripped, fill, wait=wait))
            await asyncio.wait({put}, timeout=limit)
            if not put.done() and fill.give_up():
                raise PVWriteFailed(
                    f"PVA write to {pv} refused: the server did not answer a read within {limit:g} s"
                    if seen
                    else f"PVA write to {pv} refused: the channel is not connected after {limit:g} s; nothing was written"
                )
            await asyncio.wait_for(put, timeout=max(t - (time.monotonic() - started), 0.0))
        except PVWriteFailed:
            raise
        except Exception as exc:
            # Once the value is out, only the server's own answer says that it had no effect.
            if fill.give_up() or isinstance(exc, RemoteError):
                raise PVWriteFailed(f"PVA write to {pv} failed: {str(exc) or 'no reply'}") from exc
            raise PVWriteFailed(_unconfirmed("PVA", pv, exc)) from exc
        finally:
            # Whatever ends this early, a cancelled request included: what was not sent stays unsent.
            fill.give_up()
            if put is not None:
                put.cancel()
        self._pva_seen.add(stripped)

    # --- metadata (describe) --------------------------------------------- #

    async def describe(self, pv: str) -> PVMeta:
        validate_pv_name(pv)
        protocol, stripped = parse_pv_name(pv)
        if protocol == "pva":
            return await self._describe_pva(pv, stripped)
        return await self._describe_ca(pv, stripped)

    async def _describe_ca(self, pv: str, stripped: str) -> PVMeta:
        self._ca_search_afresh(stripped, min_age_s=self._ca_timeout)
        try:
            aug = await caget(stripped, format=FORMAT_CTRL, timeout=self._ca_timeout, throw=False)
        except Exception:
            return PVMeta(pv=pv)
        if not getattr(aug, "ok", True):
            return PVMeta(pv=pv)
        self._ca_seen.add(stripped)
        precision = getattr(aug, "precision", None)
        meta = PVMeta(
            pv=pv,
            value_kind=self._ca_kind(aug),
            units=(getattr(aug, "units", None) or None),
            precision=int(precision) if precision is not None else None,
            display_low=_finite(getattr(aug, "lower_disp_limit", None)),
            display_high=_finite(getattr(aug, "upper_disp_limit", None)),
            control_low=_finite(getattr(aug, "lower_ctrl_limit", None)),
            control_high=_finite(getattr(aug, "upper_ctrl_limit", None)),
            warning_low=_finite(getattr(aug, "lower_warning_limit", None)),
            warning_high=_finite(getattr(aug, "upper_warning_limit", None)),
            alarm_low=_finite(getattr(aug, "lower_alarm_limit", None)),
            alarm_high=_finite(getattr(aug, "upper_alarm_limit", None)),
        )
        enums = getattr(aug, "enums", None)
        if enums is not None and len(enums) > 0:
            meta.enum_choices = [str(e) for e in enums]
        try:
            info = await cainfo(stripped, timeout=self._ca_timeout)
            meta.writable = bool(getattr(info, "write", None))
        except Exception:
            pass
        return meta

    async def _describe_pva(self, pv: str, stripped: str) -> PVMeta:
        try:
            ctx = self._get_pva_context()
            value = await asyncio.wait_for(ctx.get(stripped), timeout=self._pva_timeout)
        except Exception:
            return PVMeta(pv=pv)
        kind, _ = _pva_kind_and_id(value)
        precision = _pva_get(value, "display.precision")
        meta = PVMeta(
            pv=pv,
            value_kind=kind,
            units=(_pva_get(value, "display.units") or None),
            precision=int(precision) if precision is not None else None,
            description=(_pva_get(value, "display.description") or None),
            display_low=_finite(_pva_get(value, "display.limitLow")),
            display_high=_finite(_pva_get(value, "display.limitHigh")),
            control_low=_finite(_pva_get(value, "control.limitLow")),
            control_high=_finite(_pva_get(value, "control.limitHigh")),
            warning_low=_finite(_pva_get(value, "valueAlarm.lowWarningLimit")),
            warning_high=_finite(_pva_get(value, "valueAlarm.highWarningLimit")),
            alarm_low=_finite(_pva_get(value, "valueAlarm.lowAlarmLimit")),
            alarm_high=_finite(_pva_get(value, "valueAlarm.highAlarmLimit")),
            form=self._pva_form(value),
        )
        if kind is ValueKind.ENUM:
            choices = _pva_get(value, "value.choices")
            if choices:
                meta.enum_choices = [str(c) for c in choices]
        elif kind is ValueKind.SCALAR and isinstance(_to_py(_pva_get(value, "value")), str):
            meta.value_kind = ValueKind.STRING
        return meta

    @staticmethod
    def _pva_form(value) -> str | None:
        choices = _pva_get(value, "display.form.choices")
        idx = _pva_get(value, "display.form.index")
        try:
            if choices and idx is not None:
                return str(choices[int(idx)])
        except (IndexError, TypeError, ValueError):
            pass
        return None

    # --- monitors -------------------------------------------------------- #

    async def subscribe(self, pv: str, on_event: EventCallback) -> Subscription:
        validate_pv_name(pv)
        protocol, stripped = parse_pv_name(pv)
        if protocol == "pva":
            return self._subscribe_pva(pv, stripped, on_event)
        return self._subscribe_ca(pv, stripped, on_event)

    def _subscribe_ca(self, pv: str, stripped: str, on_event: EventCallback) -> Subscription:
        loop = self._loop or asyncio.get_event_loop()

        def deliver(pvvalue: PVValue) -> None:
            # On the loop thread. A lost channel is searched for from here on.
            if pvvalue.connected:
                self._ca_seen.add(stripped)
            else:
                self._ca_watch(stripped)
            on_event(pvvalue)

        def callback(value, *_args):
            # Runs on aioca's C worker thread. An exception here would propagate
            # into libca's callback dispatch with no Python frame above it to
            # catch it, which can abort the process -- so nothing may escape.
            try:
                if isinstance(value, CANothing):
                    pvvalue = self._disconnected(pv, "disconnected from IOC")
                else:
                    pvvalue = self._ca_to_pvvalue(pv, value)
                loop.call_soon_threadsafe(deliver, pvvalue)
            except Exception:
                logger.exception("CA monitor callback for %s failed", pv)

        def open_monitor():
            return camonitor(stripped, callback, notify_disconnect=True, format=FORMAT_TIME)

        subscription = _CaSubscription(open_monitor, self._ca_monitors, stripped)
        subscription.attach()
        return subscription

    def _subscribe_pva(self, pv: str, stripped: str, on_event: EventCallback) -> Subscription:
        ctx = self._get_pva_context()

        # p4p's asyncio Context requires a coroutine callback and invokes it on the
        # loop thread, so on_event can be called directly without marshaling.
        connected_once = False
        subscription = _PvaSubscription(self._pva_lost, stripped)

        async def callback(value):
            nonlocal connected_once
            # p4p invokes this as a task on the loop; an unhandled exception
            # would become an unretrieved-task error and silently wedge this
            # PV's monitor. Guard the whole body.
            try:
                if isinstance(value, Exception):
                    # p4p reports the initial not-yet-connected state before the first
                    # value. Suppress that so a live PV doesn't flicker disconnected on
                    # subscribe. Only report drops once we've actually connected.
                    if not connected_once:
                        return
                    subscription.mark(lost=True)
                    pvvalue = self._disconnected(pv, str(value))
                else:
                    connected_once = True
                    self._pva_seen.add(stripped)
                    subscription.mark(lost=False)
                    pvvalue = self._pva_to_pvvalue(pv, value)
                on_event(pvvalue)
            except Exception:
                logger.exception("PVA monitor callback for %s failed", pv)

        subscription.sub = ctx.monitor(stripped, callback, notify_disconnect=True)
        return subscription

    # --- conversions ----------------------------------------------------- #

    def _ca_kind(self, aug) -> ValueKind:
        dt = getattr(aug, "datatype", None)
        count = getattr(aug, "element_count", None) or 1
        enums = getattr(aug, "enums", None)
        if dt == _DBR_ENUM or (enums is not None and len(enums) > 0):
            return ValueKind.ENUM
        if dt == _DBR_STRING:
            return ValueKind.WAVEFORM if count > 1 else ValueKind.STRING
        if dt == _DBR_CHAR and count > 1:
            return ValueKind.STRING if self._char_array_as_string else ValueKind.WAVEFORM
        if count > 1:
            return ValueKind.WAVEFORM
        return ValueKind.SCALAR

    def _truncate(self, values: list) -> tuple[list, str | None]:
        if len(values) > self._max_array_elements:
            n = len(values)
            return (
                values[: self._max_array_elements],
                f"array truncated to {self._max_array_elements} of {n} elements",
            )
        return values, None

    def _ca_to_pvvalue(self, pv: str, aug) -> PVValue:
        """Convert an aioca augmented value into a `PVValue`.

        Parameters
        ----------
        pv : str
            PV name as the caller asked for it, prefix included.
        aug : object
            An aioca ``FORMAT_TIME`` augmented value, carrying the value itself
            plus the ``severity``, ``status``, ``timestamp`` and ``datatype``
            attributes.

        Returns
        -------
        PVValue
            The classified value, alarm severity and status, and timestamp; a
            disconnected value when the CA read did not succeed.
        """
        if not getattr(aug, "ok", True):
            return self._disconnected(pv, f"CA read failed: {getattr(aug, 'errorcode', 'unknown')}")
        raw_ts = getattr(aug, "timestamp", None)
        ts_ns = int(float(raw_ts) * 1_000_000_000) if raw_ts else time.time_ns()
        kind = self._ca_kind(aug)
        py = _to_py(aug)
        error = None
        if kind is ValueKind.ENUM:
            try:
                value = int(py)
            except (TypeError, ValueError):
                value = py
        elif kind is ValueKind.STRING:
            value = _decode_char_array(py) if isinstance(py, list) else py
        elif kind is ValueKind.WAVEFORM and isinstance(py, list):
            py, error = self._truncate(py)
            value = _sanitize(py)
        else:
            value = _sanitize(py)
        return PVValue(
            pv=pv,
            value=value,
            value_kind=kind,
            severity=normalize_severity(getattr(aug, "severity", None)),
            alarm_status=_alarm_status(getattr(aug, "status", None)),
            ts_ns=ts_ns,
            connected=True,
            error=error,
        )

    def _pva_to_pvvalue(self, pv: str, value) -> PVValue:
        """Convert a p4p Value into a `PVValue`.

        Parameters
        ----------
        pv : str
            PV name as the caller asked for it, prefix included.
        value : object
            A p4p ``Value`` whose Normative-Type id selects the classification
            and whose ``alarm`` / ``timeStamp`` sub-structures carry the alarm
            and timestamp.

        Returns
        -------
        PVValue
            The classified value, alarm severity, the alarm status as its
            ``menuAlarmStat`` code (see ``_pva_alarm_status``), and timestamp.
        """
        ts_ns = time.time_ns()
        severity = _pva_get(value, "alarm.severity")
        secs = _pva_get(value, "timeStamp.secondsPastEpoch")
        nanos = _pva_get(value, "timeStamp.nanoseconds") or 0
        if secs:
            ts_ns = int(secs) * 1_000_000_000 + int(nanos)

        kind, type_id = _pva_kind_and_id(value)
        error = None
        if kind is ValueKind.UNSUPPORTED:
            raw = None
            error = f"unsupported PV type: {type_id or 'unknown'}"
        elif kind is ValueKind.ENUM:
            idx = _pva_get(value, "value.index")
            raw = int(idx) if idx is not None else None
        elif kind is ValueKind.TABLE:
            raw, error = self._pva_table(value)
        else:
            raw = _to_py(_pva_get(value, "value"))
            if isinstance(raw, list):
                raw, error = self._truncate(raw)
                kind = ValueKind.WAVEFORM
            elif isinstance(raw, str):
                kind = ValueKind.STRING
            raw = _sanitize(raw)

        return PVValue(
            pv=pv,
            value=raw,
            value_kind=kind,
            severity=normalize_severity(severity),
            alarm_status=_pva_alarm_status(value, severity),
            ts_ns=ts_ns,
            connected=True,
            error=error,
        )

    def _pva_table(self, value) -> tuple[TableValue, str | None]:
        """Extract an NTTable into a column-major TableValue. Columns are read
        from the value sub-structure in declared order. The headers parallel them,
        falling back to the column field names when absent."""
        labels = [str(x) for x in (_pva_get(value, "labels") or [])]
        try:
            col_map = value.todict("value") or {}
        except Exception:
            col_map = {}
        if not labels:
            labels = list(col_map.keys())
        error = None
        columns: list[list] = []
        for col in col_map.values():
            col = _to_py(col)
            if isinstance(col, list):
                col, err = self._truncate(col)
                error = error or err
                col = _sanitize(col)
            else:
                col = [col]
            columns.append(col)
        return TableValue(labels=labels, columns=columns), error

    def _disconnected(self, pv: str, error: str) -> PVValue:
        return PVValue(
            pv=pv,
            value=None,
            severity=AlarmSeverity.INVALID,
            ts_ns=time.time_ns(),
            connected=False,
            error=error,
        )


class _PvaFill:
    """Puts the value into a p4p put just before p4p sends it, unless the put was given up.

    p4p calls this on a thread of its own, once the channel is connected and the server
    has answered the read that precedes the write. The lock makes "sent" and "given up"
    exclude each other, so no value goes out after the client was told that it did not.
    """

    def __init__(self, value: PVWriteValue) -> None:
        self._value = value
        self._lock = threading.Lock()
        self._given_up = False
        self._sent = False

    def __call__(self, structure) -> None:
        with self._lock:
            # p4p starts a put again on a new connection, but the first server may have taken it.
            if self._sent:
                raise RuntimeError("the connection was lost before the reply")
            if self._given_up:
                raise RuntimeError("the write was given up")
            structure.value = self._value
            self._sent = True

    def give_up(self) -> bool:
        """Keep the value from being sent. False when it already was."""
        with self._lock:
            self._given_up = True
            return not self._sent


class _CaSubscription:
    """One Channel Access monitor whose aioca subscription can be replaced.

    The monitor stays open while its aioca subscription is closed and opened again,
    which is how it moves to a new channel after the old one was lost (see
    `EpicsConnector._ca_search_afresh`). It is listed in its connector's monitors
    under its PV name until it is closed.

    Parameters
    ----------
    open_monitor : callable
        Opens a new aioca subscription for the PV and returns it.
    registry : dict
        The connector's monitors, keyed by bare PV name.
    name : str
        Bare PV name of the monitor.
    """

    def __init__(self, open_monitor, registry: dict[str, set["_CaSubscription"]], name: str) -> None:
        self._open_monitor = open_monitor
        self._registry = registry
        self._name = name
        self._closed = False
        self.sub = None
        # Whether the last reopen failed; only the first failure is logged as an error.
        self.failing = False

    def attached(self) -> bool:
        """Whether the aioca subscription is open, and so counted on its channel."""
        return self.sub is not None and self.sub.state == self.sub.OPEN

    def attach(self) -> None:
        """Open a new aioca subscription, unless the monitor was closed."""
        if self._closed:
            return
        self.sub = self._open_monitor()
        self._registry.setdefault(self._name, set()).add(self)

    def detach(self) -> None:
        """Close the aioca subscription and keep the monitor open."""
        sub, self.sub = self.sub, None
        if sub is not None:
            try:
                sub.close()
            except Exception:
                pass

    async def close(self) -> None:
        self._closed = True
        monitors = self._registry.get(self._name)
        if monitors is not None:
            monitors.discard(self)
            if not monitors:
                del self._registry[self._name]
        self.detach()


class _PvaSubscription:
    """One PV Access monitor, listed among its PV's lost ones while it reports a disconnect.

    Parameters
    ----------
    lost : dict
        The connector's monitors that report their channel lost, keyed by bare PV name.
    name : str
        Bare PV name of the monitor.
    """

    def __init__(self, lost: dict[str, set["_PvaSubscription"]], name: str) -> None:
        self._lost = lost
        self._name = name
        self._closed = False
        self.sub = None

    def mark(self, *, lost: bool) -> None:
        """Say whether the channel is lost. A closed monitor no longer knows, and says nothing."""
        if lost and not self._closed:
            self._lost.setdefault(self._name, set()).add(self)
        elif self._name in self._lost:
            self._lost[self._name].discard(self)
            if not self._lost[self._name]:
                del self._lost[self._name]

    async def close(self) -> None:
        self._closed = True
        self.mark(lost=False)
        try:
            self.sub.close()
        except Exception:
            pass
