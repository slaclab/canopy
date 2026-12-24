"""PVBroker — the in-process live-PV broker.

Owns the connector, the subscription registry, a latest-value cache, and three
background loops (consume / flush / heartbeat). Monitors are started and stopped
on demand: the first subscriber to a PV starts an EPICS monitor; once the last
one leaves, the monitor and its cached value stay warm for
``monitor_grace_seconds`` and are then released. Updates are buffered and
flushed as diffs every ``ws_batch_interval_ms`` to the clients subscribed to
each PV. A newly subscribed PV is seeded by its monitor's first update and a
background describe, so a subscribe never waits on the connector; PVs that
become ready are queued and sent in the same flush, as ``initial`` frames ahead
of the diff.
"""

import copy
import json
import time
import asyncio
import logging
from typing import Any, Literal, Protocol, NamedTuple, runtime_checkable
from collections import defaultdict
from collections.abc import Mapping, Callable, Iterable, Awaitable

from canopy.epics.base import PVConnector, Subscription, ConnectorStatement
from canopy.core.errors import ErrorCode
from canopy.hare.config import HareConfig
from canopy.contracts.pv import PVMeta, PVValue, PVWriteValue, CharArrayValue
from canopy.contracts.sample import AlarmSeverity
from canopy.epics.pv_protocol import InvalidPVName, validate_pv_name
from canopy.hare.services.subscriptions import SubscriptionRegistry

LifecycleHook = Callable[[list[str]], Awaitable[None]]

logger = logging.getLogger(__name__)

# The fields of a describe that learned nothing: what a connector returns for a
# channel it could not describe in time (only the name is set).
_EMPTY_META_FIELDS = PVMeta(pv="").model_dump(exclude={"pv"})


@runtime_checkable
class ClientChannel(Protocol):
    """What the broker needs from a connected client (FastAPI WebSocket fits).

    A channel may also set ``wants_flush_marker = True`` to receive a
    ``{"type": "flush", "timestamp": T}`` frame after every flush, empty ones
    included, sent after the diff it covers. An in-process client (Vole's
    ingest) takes its watermark from it; a channel without the attribute, such
    as a browser socket, never receives it.
    """

    async def send_json(self, data) -> None: ...
    async def close(self) -> None: ...


class _ReadyPV(NamedTuple):
    """A ready PV as one flush snapshots it: its seed lock, its value, and the dumped value and metadata."""

    lock: asyncio.Lock
    value: PVValue | None
    value_payload: dict | None
    meta_payload: dict | None


class PVBroker:
    """Fan live PV updates from one connector out to subscribed WebSocket clients.

    Parameters
    ----------
    connector : PVConnector
        Backend used for monitors, one-shot reads, describes and writes.
    config : HareConfig
        Batching, heartbeat, resource-cap and seeding settings.
    """

    def __init__(self, connector: PVConnector, config: HareConfig) -> None:
        self._connector = connector
        self._config = config
        self._registry = SubscriptionRegistry()
        self._channels: dict[str, ClientChannel] = {}
        self._monitors: dict[str, Subscription] = {}
        self._latest: dict[str, PVValue] = {}
        self._meta: dict[str, PVMeta] = {}
        self._seed_retry_after: dict[str, float] = {}
        # One lock per subscribed PV, replaced on each release and re-subscribe.
        # Besides serializing seeds it marks the subscription: seeds and monitor
        # updates carry the lock they started under and are cached only while
        # it is still the PV's, so replacing a live PV's lock drops its updates.
        self._seed_locks: dict[str, asyncio.Lock] = {}
        # Seeding runs in background tasks, one per PV and shared by every
        # subscriber, so a subscribe never waits on the connector. A connect
        # timer reports a channel that delivers no value within seed_timeout_s;
        # a describe, bounded broker-wide, fetches metadata once the channel is
        # connected. Both are cancelled when the PV is released.
        self._seed_sem = asyncio.Semaphore(config.seed_concurrency)
        self._connect_timers: dict[str, asyncio.Task] = {}
        self._describe_tasks: dict[str, asyncio.Task] = {}
        # PVs whose running describe task must run again after its current
        # attempt, because the channel reconnected while that attempt was pending.
        self._describe_again: set[str] = set()
        # PVs with no subscriber left, kept warm until their release task fires.
        self._grace: dict[str, asyncio.Task] = {}
        self._buffer: dict[str, PVValue] = {}
        self._buffer_lock = asyncio.Lock()
        # PVs whose describe or connect timer has finished since the last flush.
        # They are sent with the next flush rather than one frame per PV, so a
        # large subscribe does not turn into one WebSocket frame per PV as its
        # channels connect. A PV is queued only under its current seed lock and
        # leaves the queue when it is released, so every queued PV still has the
        # lock it was queued under.
        self._pending_initial: set[str] = set()
        # Bounded so a fast producer can't grow the queue without limit; the
        # QueueFull path in _on_event then applies backpressure by dropping.
        self._queue: asyncio.Queue[tuple[PVValue, asyncio.Lock]] = asyncio.Queue(maxsize=config.event_queue_maxsize)
        self._running = False
        # Set by stop(), which cancels the grace tasks: a PV released after it is
        # released at once instead of starting a grace task nothing would cancel.
        self._stopped = False
        self._tasks: list[asyncio.Task] = []
        self._activation_hooks: list[tuple[LifecycleHook, set[str]]] = []
        self._deactivation_hooks: list[tuple[LifecycleHook, set[str]]] = []
        # The connector's statement seam, when it implements one.
        self._statement_source = connector if isinstance(connector, ConnectorStatement) else None
        # The statement of the last heartbeat the flush loop pushed; unset until
        # start() records the connector's first statement as given.
        self._last_statement: tuple | None = None
        # Statement fields that held a value JSON cannot encode, logged once until they encode again.
        self._unencodable: set[str] = set()
        # The background loops' clock; tests replace it to step the loops.
        self._sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    @property
    def registry(self) -> SubscriptionRegistry:
        return self._registry

    # --- lifecycle ------------------------------------------------------- #

    async def start(self) -> None:
        if self._running:
            return
        await self._connector.start()
        self._last_statement = self._statement(self.heartbeat_frame())
        self._running = True
        self._stopped = False
        self._tasks = [self._spawn_loop(name) for name in ("consume", "flush", "heartbeat")]
        logger.info(
            "PVBroker started (backend=%s, batch=%dms)",
            getattr(self._connector, "backend_name", "?"),
            self._config.ws_batch_interval_ms,
        )

    _LOOP_FACTORIES: dict[str, str] = {
        "consume": "_consume_loop",
        "flush": "_flush_loop",
        "heartbeat": "_heartbeat_loop",
    }

    def _spawn_loop(self, name: str) -> asyncio.Task:
        """Create a supervised background-loop task."""
        coro = getattr(self, self._LOOP_FACTORIES[name])()
        task = asyncio.create_task(coro, name=name)
        task.add_done_callback(self._supervise_loop)
        return task

    def _supervise_loop(self, task: asyncio.Task) -> None:
        """Done-callback: a background loop should only finish on shutdown.

        The loop bodies already swallow per-iteration errors, so a task
        reaching here while the broker is still running means an unexpected
        failure in the loop scaffolding itself. Log it loudly (never silent)
        and restart the loop so diffs/heartbeats keep flowing to every client.
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        name = task.get_name()
        logger.error("broker loop %r exited unexpectedly; restarting", name, exc_info=exc)
        if self._running:
            self._tasks = [self._spawn_loop(name) if t is task else t for t in self._tasks]

    async def stop(self) -> None:
        self._running = False
        self._stopped = True
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._tasks = []
        grace = list(self._grace.values())
        self._grace.clear()
        for task in grace:
            task.cancel()
        await asyncio.gather(*grace, return_exceptions=True)
        for task in (*self._connect_timers.values(), *self._describe_tasks.values()):
            task.cancel()
        await self.drain_seeds()
        self._describe_again.clear()
        self._pending_initial.clear()
        for pv, sub in list(self._monitors.items()):
            try:
                await sub.close()
            except Exception:
                logger.exception("error closing monitor for %s", pv)
        self._monitors.clear()
        for client_id in list(self._channels):
            channel = self._channels.pop(client_id, None)
            if channel is not None:
                try:
                    await channel.close()
                except Exception:
                    pass
        await self._connector.close()
        logger.info("PVBroker stopped")

    # --- client lifecycle ------------------------------------------------ #

    def add_client(self, client_id: str, channel: ClientChannel) -> None:
        self._channels[client_id] = channel
        self._registry.add_client(client_id)

    async def remove_client(self, client_id: str) -> None:
        affected_pvs = list(self._registry.client_pvs(client_id))
        deactivated = self._registry.remove_client(client_id)
        await self._release_monitors(deactivated)
        if affected_pvs:
            await self._fire_deactivation_hooks(affected_pvs, client_id)
        self._channels.pop(client_id, None)

    @staticmethod
    def _accept_names(pvs: list[str]) -> tuple[list[str], list[str]]:
        """Split a subscribe batch into ``(accepted, rejected)`` names, logging each drop.

        A single bad name (empty, over-long, whitespace- or protocol-prefixed
        garbage) must not abort the whole batch or reach the EPICS connector, so
        it is skipped here rather than raised - the rest of the client's PVs
        still subscribe. Rejected names are returned so the caller can tell the
        client which ones were dropped instead of leaving them to look like PVs
        that simply never produced a value.
        """
        accepted: list[str] = []
        rejected: list[str] = []
        for pv in pvs:
            try:
                accepted.append(validate_pv_name(pv))
            except InvalidPVName as exc:
                logger.warning("ignoring invalid PV name in subscribe: %s", exc)
                rejected.append(pv)
        return accepted, rejected

    def _apply_caps(self, client_id: str, pvs: list[str]) -> list[str]:
        """Enforce the per-message and per-client subscription caps.

        Returns the accepted names: already-subscribed PVs pass through
        (idempotent, no budget cost), new PVs are admitted up to the client's
        remaining budget. Excess is dropped with a warning so one client can't
        exhaust the shared broker's memory / EPICS connections.
        """
        if len(pvs) > self._config.max_pvs_per_message:
            logger.warning(
                "subscribe batch of %d exceeds per-message cap %d; truncating",
                len(pvs),
                self._config.max_pvs_per_message,
            )
            pvs = pvs[: self._config.max_pvs_per_message]

        existing = self._registry.client_pvs(client_id)
        budget = max(0, self._config.max_subscriptions_per_client - len(existing))
        accepted: list[str] = []
        seen: set[str] = set()
        new_admitted = 0
        dropped = 0
        for pv in pvs:
            if pv in seen:
                continue
            seen.add(pv)
            if pv in existing:
                accepted.append(pv)
            elif new_admitted < budget:
                accepted.append(pv)
                new_admitted += 1
            else:
                dropped += 1
        if dropped:
            logger.warning(
                "client %s hit subscription cap %d; dropped %d PV(s)",
                client_id,
                self._config.max_subscriptions_per_client,
                dropped,
            )
        return accepted

    async def subscribe(
        self, client_id: str, pvs: list[str], *, char_arrays: Literal["numbers"] | None = None
    ) -> list[str]:
        """Subscribe a client to PVs and send it their cached values and metadata.

        Invalid names and names past the caps are dropped rather than raised, so
        callers must use the return value rather than assume the whole request
        was honoured. Invalid names are reported to the client in an
        ``invalid_pv_name`` error frame.

        The client is sent one ``initial`` frame at once with whatever value and
        static metadata the broker already holds for the batch. Every accepted
        PV still missing either half is then seeded in the background (see
        `_schedule_seed`): its value arrives through its monitor's first update,
        its metadata through a describe started once the channel is connected.
        A channel that delivers no value within ``seed_timeout_s`` is reported
        ``connected: false``. Each PV seeded this way is queued and sent in the
        next flush's ``initial`` frames, together with every other PV that
        became ready meanwhile (see `_flush`). No connector call is made on the subscribe path,
        so a channel that never connects delays neither the other PVs in the
        batch nor the client's later frames.

        Parameters
        ----------
        client_id : str
            Identifier of a client registered with `add_client`.
        pvs : list[str]
            Requested PV names; may contain duplicates and invalid names.
        char_arrays : Literal["numbers"] | None, optional
            ``"numbers"`` holds the accepted PVs in the numbers form: the
            client's ``initial`` and ``diff`` frames then also carry
            ``numbers[pv]``, the bytes of a CA CHAR array value. ``None`` (the
            default) sets them back to the default form, whose frames have no
            such key. The ``initial`` frame sent at once is in the form asked,
            also for a PV the client already holds.

        Returns
        -------
        list[str]
            The PV names subscribed after validation, de-duplication and cap
            enforcement.
        """
        pvs, rejected = self._accept_names(pvs)
        if rejected:
            await self._send(
                client_id,
                {
                    "type": "error",
                    "code": ErrorCode.INVALID_PV_NAME.value,
                    "message": f"rejected {len(rejected)} invalid PV name(s)",
                    "pvNames": rejected,
                },
            )
        if not pvs:
            return []
        pvs = self._apply_caps(client_id, pvs)
        if not pvs:
            return []
        previously_subscribed = self._registry.client_pvs(client_id)
        newly = self._registry.subscribe(client_id, pvs, numbers=char_arrays == "numbers")
        for pv in pvs:
            self._seed_locks.setdefault(pv, asyncio.Lock())
        self._cancel_release(newly)
        await self._start_monitors(newly)
        new_for_client = [pv for pv in pvs if pv not in previously_subscribed]
        if new_for_client:
            await self._fire_activation_hooks(new_for_client, client_id)
        await self._send_initial(client_id, pvs)
        for pv in pvs:
            self._schedule_seed(pv)
        return pvs

    async def _send_initial(self, client_id: str, pvs: Iterable[str]) -> None:
        """Send a client an ``initial`` frame with the cached value and metadata of the given PVs.

        Nothing is sent when none of the PVs has either half cached.

        Parameters
        ----------
        client_id : str
            Identifier of a client registered with `add_client`.
        pvs : Iterable[str]
            Validated PV names to report.
        """
        pvs = list(pvs)
        await self._send_initial_frame(
            client_id,
            {pv: self._latest[pv].model_dump(by_alias=True) for pv in pvs if pv in self._latest},
            {pv: self._meta[pv].model_dump(by_alias=True) for pv in pvs if pv in self._meta},
            self._numbers_for(client_id, {pv: self._latest[pv] for pv in pvs if pv in self._latest}),
        )

    async def _send_initial_frame(
        self, client_id: str, data: dict[str, dict], meta: dict[str, dict], numbers: dict[str, dict]
    ) -> None:
        """Send a client one ``initial`` frame with these value and metadata payloads.

        The one place an ``initial`` frame is built, for the reply to a
        ``subscribe`` and for a flush alike. Nothing is sent when both are empty.

        Parameters
        ----------
        client_id : str
            Identifier of a client registered with `add_client`.
        data : dict[str, dict]
            Dumped ``PVValue`` payloads, by PV.
        meta : dict[str, dict]
            Dumped ``PVMeta`` payloads, by PV.
        numbers : dict[str, dict]
            Numbers-form payloads, by PV (see `_numbers_for`); the frame has no
            ``numbers`` key when there are none.
        """
        if not data and not meta:
            return
        frame = {"type": "initial", "data": data, "meta": meta, "count": len(data)}
        if numbers:
            frame["numbers"] = numbers
        await self._send(client_id, frame)

    def _numbers_for(self, client_id: str, values: Mapping[str, PVValue]) -> dict[str, dict]:
        """The numbers-form payload of each value carrying CHAR bytes whose PV the client holds in that form.

        Read when a frame is built, so a client that changed a PV's form while a
        flush was sending gets the form it asked for last. Each payload is built
        for the first client that takes it and shared with the others (see
        `CharArrayValue.numbers_payload`); a value nobody takes in that form is never
        converted.

        Parameters
        ----------
        client_id : str
            Identifier of a client registered with `add_client`.
        values : Mapping[str, PVValue]
            The values the frame carries, by PV.

        Returns
        -------
        dict[str, dict]
            The frame's ``numbers`` entry; empty when no value qualifies.
        """
        return {
            pv: value.numbers_payload()
            for pv, value in values.items()
            if isinstance(value, CharArrayValue) and self._registry.wants_numbers(client_id, pv)
        }

    def _schedule_seed(self, pv: str) -> None:
        """Start whatever a just-subscribed PV still needs: a connect timer or a describe.

        A PV with no cached value gets a connect timer. Its monitor delivers the
        current value as soon as the channel connects, so no one-shot read is
        made; the timer only reports the channel ``connected: false`` if nothing
        has arrived within ``seed_timeout_s``. A PV whose cached value shows the
        channel connected but whose metadata is missing gets a describe, unless
        a failed describe's retry deadline is still pending.

        Parameters
        ----------
        pv : str
            Validated name of a subscribed PV.
        """
        if pv not in self._latest:
            self._ensure_connect_timer(pv)
        elif self._needs_describe(pv):
            self._ensure_describe_task(pv)

    def _needs_describe(self, pv: str) -> bool:
        """Report whether a PV's channel is connected, its metadata missing and its retry deadline past.

        Parameters
        ----------
        pv : str
            Validated name of a subscribed PV.

        Returns
        -------
        bool
            ``True`` when a describe should be started, otherwise ``False``.
        """
        cached = self._latest.get(pv)
        if cached is None or not cached.connected or not self._meta_is_missing(pv):
            return False
        now = time.monotonic()
        return now >= self._seed_retry_after.get(pv, now)

    def _meta_is_missing(self, pv: str) -> bool:
        """Report whether a PV has no metadata worth keeping: none cached, or only a bare one.

        A describe that timed out comes back as a `PVMeta` naming only the PV.
        It is cached and sent like any other, but counts as missing, so the PV
        is described again after ``seed_retry_backoff_s`` or on its next
        connect, instead of keeping the empty metadata for as long as it is
        subscribed.

        Parameters
        ----------
        pv : str
            Validated name of a subscribed PV.

        Returns
        -------
        bool
            ``True`` when the PV still needs a describe, otherwise ``False``.
        """
        meta = self._meta.get(pv)
        return meta is None or meta.model_dump(exclude={"pv"}) == _EMPTY_META_FIELDS

    def _ensure_connect_timer(self, pv: str) -> None:
        """Start a PV's connect timer unless one is already running.

        One timer serves every subscriber of the PV; `_ingest` cancels it when
        the first value arrives and `_stop_monitors` when the PV is released. A
        PV with no seed lock has already been released and is skipped.

        Parameters
        ----------
        pv : str
            Validated name of a subscribed PV.
        """
        running = self._connect_timers.get(pv)
        if running is not None and not running.done():
            return
        lock = self._seed_locks.get(pv)
        if lock is None:
            return
        task = asyncio.create_task(self._run_connect_timer(pv, lock), name=f"connect-timer:{pv}")
        self._connect_timers[pv] = task
        task.add_done_callback(lambda done, pv=pv: self._forget_task(self._connect_timers, pv, done))

    async def _run_connect_timer(self, pv: str, lock: asyncio.Lock) -> None:
        """Report a PV ``connected: false`` to its subscribers if no value arrives within ``seed_timeout_s``.

        The placeholder is cached so later subscribers see the state at once;
        the monitor's first real update replaces it and, through `_ingest`,
        starts the describe.

        Parameters
        ----------
        pv : str
            Validated name of a subscribed PV.
        lock : asyncio.Lock
            The PV's seed lock when the timer was started.
        """
        try:
            await asyncio.sleep(self._config.seed_timeout_s)
            if self._seed_locks.get(pv) is not lock or pv in self._latest:
                return
            self._latest[pv] = PVValue(
                pv=pv,
                value=None,
                severity=AlarmSeverity.INVALID,
                ts_ns=time.time_ns(),
                connected=False,
                error=f"no value within {self._config.seed_timeout_s:g}s of subscribing",
            )
            self._queue_initial(pv, lock)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("connect timer for %s failed", pv)

    def _ensure_describe_task(self, pv: str, *, again_if_running: bool = False) -> None:
        """Start a PV's background describe unless one is already running.

        The task takes a broker-wide ``seed_concurrency`` slot and the PV's seed
        lock, runs `_describe_pv`, and then queues the PV for the next flush's
        ``initial`` frames to its subscribers (see `_queue_initial`). One task
        serves every subscriber; `_stop_monitors` cancels it when the PV is
        released. A PV with no seed lock has already been released and is
        skipped.

        Parameters
        ----------
        pv : str
            Validated name of a subscribed PV.
        again_if_running : bool, optional
            When a task is already running, ask it to describe once more after
            the current attempt instead of doing nothing. Used for a channel
            that reconnects while its describe is still pending.
        """
        running = self._describe_tasks.get(pv)
        if running is not None and not running.done():
            if again_if_running:
                self._describe_again.add(pv)
            return
        lock = self._seed_locks.get(pv)
        if lock is None:
            return
        task = asyncio.create_task(self._run_describe(pv, lock), name=f"describe:{pv}")
        self._describe_tasks[pv] = task
        task.add_done_callback(lambda done, pv=pv: self._forget_task(self._describe_tasks, pv, done))

    @staticmethod
    def _forget_task(tasks: dict[str, asyncio.Task], pv: str, task: asyncio.Task) -> None:
        """Done-callback: drop a finished task from ``tasks`` unless a newer one has replaced it."""
        if tasks.get(pv) is task:
            del tasks[pv]

    async def _run_describe(self, pv: str, lock: asyncio.Lock) -> None:
        """Describe one connected PV under the concurrency bound, then queue the result for its subscribers.

        The describe is skipped when the cached value no longer shows the
        channel connected, since describing a channel that is not answering
        would only time out. A connect edge that `_ingest` sees once an attempt
        has started is recorded in ``_describe_again`` and the task runs once
        more afterwards rather than dropping it.

        Parameters
        ----------
        pv : str
            Validated name of a subscribed PV.
        lock : asyncio.Lock
            The PV's seed lock when the task was created.
        """
        try:
            while True:
                self._describe_again.discard(pv)
                async with self._seed_sem, lock:
                    cached = self._latest.get(pv)
                    if self._seed_locks.get(pv) is not lock or not self._meta_is_missing(pv):
                        return
                    if cached is None or not cached.connected:
                        return
                    await self._describe_pv(pv, lock)
                self._queue_initial(pv, lock)
                if self._seed_locks.get(pv) is not lock or pv not in self._describe_again:
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("background describe of %s failed", pv)

    async def _describe_pv(self, pv: str, lock: asyncio.Lock) -> None:
        """Fetch a connected PV's static metadata and set or clear its retry deadline.

        A failure is logged and sets the deadline ``seed_retry_backoff_s``
        ahead, so a later subscribe does not retry at once; success clears it.
        A bare result (see `_meta_is_missing`) is cached but sets the deadline
        like a failure.
        `_stop_monitors` discards the PV's seed lock on release and a later
        subscribe creates a new one, so the result is cached only while ``lock``
        is still the PV's: an attempt that outlives its PV's release leaves
        nothing behind and never overwrites what a newer attempt fetched.

        Parameters
        ----------
        pv : str
            Validated name of a subscribed PV.
        lock : asyncio.Lock
            The PV's seed lock, held by the caller.
        """
        try:
            meta = await self._connector.describe(pv)
        except Exception as exc:
            logger.debug("describe failed for %s: %s", pv, exc)
            meta = None
        if self._seed_locks.get(pv) is not lock:
            return
        if meta is not None:
            self._meta[pv] = meta
        if self._meta_is_missing(pv):
            self._seed_retry_after[pv] = time.monotonic() + self._config.seed_retry_backoff_s
        else:
            self._seed_retry_after.pop(pv, None)

    def _queue_initial(self, pv: str, lock: asyncio.Lock) -> None:
        """Queue a PV for the next flush's ``initial`` frames to its subscribers.

        Nothing is sent here: the flush reads the subscribers, value and
        metadata current at flush time, so a client that unsubscribes or a PV
        released before then is skipped. A PV whose seed lock has already been
        replaced is not queued.

        Parameters
        ----------
        pv : str
            Validated name of a subscribed PV.
        lock : asyncio.Lock
            The PV's seed lock when the queuing task started.
        """
        if self._seed_locks.get(pv) is lock:
            self._pending_initial.add(pv)

    @staticmethod
    def _cancel_task(tasks: dict[str, asyncio.Task], pv: str) -> None:
        """Forget a PV's task in ``tasks`` and cancel it, unless it is the task running now.

        A task that released its own PV and cancelled itself would abort the
        release half-way, so the running task is left to finish; its stale lock
        stops it caching or queuing anything.

        Parameters
        ----------
        tasks : dict[str, asyncio.Task]
            ``_connect_timers`` or ``_describe_tasks``.
        pv : str
            Validated name of the PV.
        """
        task = tasks.pop(pv, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def drain_seeds(self) -> None:
        """Wait for every connect timer and describe in flight to finish. Drives `stop`; also called directly by tests."""
        while True:
            pending = [
                task
                for tasks in (self._connect_timers, self._describe_tasks)
                for task in tasks.values()
                if not task.done()
            ]
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)

    async def unsubscribe(self, client_id: str, pvs: list[str]) -> None:
        if not pvs:
            return
        # Only PVs the client actually held were released here. Firing on the raw
        # request list would let any client deactivate a PV it never subscribed
        # to -- e.g. a REST-warmed one held only by `vole-internal`.
        held = self._registry.client_pvs(client_id)
        released = [pv for pv in pvs if pv in held]
        deactivated = self._registry.unsubscribe(client_id, pvs)
        await self._release_monitors(deactivated)
        if released:
            await self._fire_deactivation_hooks(released, client_id)

    # --- monitor lifecycle ----------------------------------------------- #

    async def _start_monitors(self, pvs: Iterable[str]) -> None:
        """Start a monitor for each given PV that does not already have one.

        Each monitor's callback is bound to the PV's seed lock at the time it
        starts, so `_ingest` can tell its updates from those of a monitor
        released earlier. A PV released while an earlier PV's monitor was
        starting has no lock left and gets no monitor. A monitor that fails to
        start is logged and does not stop the rest of the batch.

        Parameters
        ----------
        pvs : Iterable[str]
            PVs that just gained their first subscriber.
        """
        for pv in pvs:
            lock = self._seed_locks.get(pv)
            if pv in self._monitors or lock is None:
                continue
            try:
                self._monitors[pv] = await self._connector.subscribe(
                    pv, lambda value, lock=lock: self._on_event(value, lock)
                )
            except Exception as exc:
                logger.error("failed to start monitor for %s: %s", pv, exc)

    async def _release_monitors(self, pvs: Iterable[str]) -> None:
        """Release PVs that lost their last subscriber, once ``monitor_grace_seconds`` has passed.

        Until then the monitor keeps running and its updates keep the cache
        current, so a client that subscribes again within the grace period is
        answered from cache. With a grace of 0, or once the broker has stopped,
        the PVs are released at once.

        Parameters
        ----------
        pvs : Iterable[str]
            PVs that have no subscribers left.
        """
        grace = self._config.monitor_grace_seconds
        if grace <= 0 or self._stopped:
            await self._stop_monitors(pvs)
            return
        for pv in pvs:
            if pv not in self._grace:
                self._grace[pv] = asyncio.create_task(self._release_after_grace(pv, grace), name=f"grace:{pv}")

    async def _release_after_grace(self, pv: str, grace: float) -> None:
        """Wait out a PV's grace period, then release it unless it was subscribed again."""
        await asyncio.sleep(grace)
        if self._grace.get(pv) is asyncio.current_task():
            del self._grace[pv]
        if self._registry.subscribers(pv):
            return
        try:
            await self._stop_monitors([pv])
        except Exception:
            # Nothing awaits this task, so an unlogged error would be invisible.
            logger.exception("releasing %s after its grace period failed", pv)

    def _cancel_release(self, pvs: Iterable[str]) -> None:
        """Keep PVs in their grace period warm: they have a subscriber again."""
        for pv in pvs:
            task = self._grace.pop(pv, None)
            if task is not None:
                task.cancel()

    async def _stop_monitors(self, pvs: Iterable[str]) -> None:
        """Close the monitors of released PVs and discard their cached state.

        A monitor that fails to close is logged and does not stop the rest of
        the batch. The cached value, static metadata, describe retry deadline,
        seed lock, connect timer, pending describe and queued ``initial`` of
        every given PV are dropped whether or not it had a monitor, so a later
        subscribe seeds the PV afresh.

        Parameters
        ----------
        pvs : Iterable[str]
            PVs that have no subscribers left.
        """
        for pv in pvs:
            sub = self._monitors.pop(pv, None)
            if sub is not None:
                try:
                    await sub.close()
                except Exception:
                    logger.exception("error closing monitor for %s", pv)
            self._latest.pop(pv, None)
            self._meta.pop(pv, None)
            self._seed_retry_after.pop(pv, None)
            self._seed_locks.pop(pv, None)
            self._describe_again.discard(pv)
            self._pending_initial.discard(pv)
            self._cancel_task(self._connect_timers, pv)
            self._cancel_task(self._describe_tasks, pv)

    # --- event ingestion ------------------------------------------------- #

    def _on_event(self, value: PVValue, lock: asyncio.Lock) -> None:
        """Connector callback, with the seed lock its monitor started under. Non-blocking; must run on the event loop thread."""
        try:
            self._queue.put_nowait((value, lock))
        except asyncio.QueueFull:
            logger.warning("broker queue full; dropping update for %s", value.pv)

    async def _consume_loop(self) -> None:
        while self._running:
            try:
                value, lock = await self._queue.get()
                await self._ingest(value, lock)
                await self._drain_nowait()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("broker consume loop iteration failed")

    async def _drain_nowait(self) -> None:
        """Process all currently-queued events without blocking. Drives `_consume_loop`; also called directly by tests."""
        while True:
            try:
                value, lock = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            await self._ingest(value, lock)

    async def _ingest(self, value: PVValue, lock: asyncio.Lock) -> None:
        """Cache a monitor update and buffer it for the next diff flush.

        `_stop_monitors` discards a PV's seed lock on release and a later
        subscribe creates a new one, so the update is kept only while ``lock``
        is still the PV's. An update from a released monitor, whether still
        queued at release or delivered after a re-subscribe, is neither cached
        nor buffered.

        The first update of a PV cancels its connect timer. A connected update
        for a PV whose metadata is missing (see `_meta_is_missing`), whose
        previous value was missing or disconnected, starts a background describe through
        `_ensure_describe_task` regardless of any retry deadline: the channel
        has just connected, so its metadata is available now. If the PV's
        describe task is still running, it describes again afterwards instead. Later connected updates do not repeat a describe
        that failed.

        Parameters
        ----------
        value : PVValue
            Update delivered by the PV's monitor.
        lock : asyncio.Lock
            The PV's seed lock when that monitor started.
        """
        if self._seed_locks.get(value.pv) is not lock:
            return
        previous = self._latest.get(value.pv)
        self._latest[value.pv] = value
        if previous is None:
            self._cancel_task(self._connect_timers, value.pv)
        # The connect edge first: `_meta_is_missing` dumps the metadata, too dear for every update.
        if value.connected and (previous is None or not previous.connected) and self._meta_is_missing(value.pv):
            self._ensure_describe_task(value.pv, again_if_running=True)
        async with self._buffer_lock:
            self._buffer[value.pv] = value

    async def _flush_loop(self) -> None:
        interval = self._config.ws_batch_interval_ms / 1000.0
        while self._running:
            await self._sleep(interval)
            try:
                await self._flush()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("broker flush loop iteration failed")
            try:
                await self._push_statement()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("broker statement push failed")

    @staticmethod
    def _statement(frame: dict) -> tuple:
        """The part of a heartbeat frame whose change is pushed at once.

        A copy, so a connector that updates its ``reachable`` or ``writes``
        mapping in place still differs from the recorded statement.
        """
        return copy.deepcopy((frame["label"], frame["notice"], frame["binding"], frame["reachable"], frame["writes"]))

    async def _push_statement(self) -> None:
        """Send the heartbeat at once when the connector's statement changed.

        Runs on every flush tick whether or not any client is connected. When
        (label, notice, binding, reachable, writes) differs from the last
        pushed statement, the frame goes to every client, then the connector's
        `ConnectorStatement.statement_sent` is called once. The keep-alive loop
        neither records a statement nor calls it.
        """
        frame = self.heartbeat_frame()
        statement = self._statement(frame)
        if self._last_statement is None:
            self._last_statement = statement
            return
        if statement == self._last_statement:
            return
        self._last_statement = statement
        for client_id in list(self._channels):
            await self._send(client_id, frame)
        if self._statement_source is not None:
            self._statement_source.statement_sent()

    def _encodable(self, field: str, value: Any) -> Any:
        """A statement field as the frame can carry it: a value JSON cannot encode reads ``None``.

        A mapping is copied to a plain dict and only its unencodable entries are
        nulled, so a ``writes`` state such as ``locked`` survives a bad ``reason``;
        an unencodable ``state`` itself reads ``unknown``.
        Never raises; a field that needed this is logged once, until it encodes again.
        """

        def encodes(item: Any) -> bool:
            try:
                json.dumps(item, allow_nan=False)
            except Exception:
                return False
            return True

        try:
            if isinstance(value, Mapping):
                value = {str(key): item for key, item in value.items()}
                bad = [key for key, item in value.items() if not encodes(item)]
                value.update(dict.fromkeys(bad))
                if "state" in bad:
                    # Not null, which a viewer may read as no claim: `unknown` is never writable.
                    value["state"] = "unknown"
                clean = not bad
            else:
                clean = encodes(value)
                value = value if clean else None
        except Exception:
            value, clean = None, False
        if clean:
            self._unencodable.discard(field)
        elif field not in self._unencodable:
            self._unencodable.add(field)
            logger.warning("connector %s holds a value JSON cannot encode; the heartbeat sends it as null", field)
        return value

    def heartbeat_frame(self) -> dict:
        """The heartbeat frame: the backend, plus the connector's identity and statement.

        ``label``, ``notice``, ``binding``, ``reachable`` and ``writes`` are read
        from the connector on every call when it implements `ConnectorStatement`,
        so a change shows on the next frame; they are ``None`` (no claim) for a
        connector that does not. One builder for the keep-alive loop, the first
        frame of every ``ws_pvs`` socket, the push on a statement change and
        ``GET /hare/v1/health/summary``. A value JSON cannot encode is sent as
        ``None`` (see `_encodable`), so one bad value cannot fail every send.
        """
        source = self._statement_source
        fields = ("label", "notice", "binding", "reachable", "writes")
        statement = {f: self._encodable(f, getattr(source, f)) if source is not None else None for f in fields}
        return {
            "type": "heartbeat",
            "timestamp": time.time(),
            "backend": getattr(self._connector, "backend_name", None),
            **statement,
        }

    async def _flush(self) -> None:
        """Send each client the PVs that became ready and the updates buffered since the last flush.

        A client gets its queued PVs first, in ``initial`` frames of at most
        ``initial_frame_max_pvs`` PVs carrying the value and metadata of each,
        then one ``diff`` frame. Both are built from one snapshot taken before
        any send. A PV whose value goes to a client in one of those ``initial``
        frames is left out of that client's diff, since it would carry the same
        value again; clients take values from ``initial`` frames as well as
        diffs, as the protocol already requires.

        A channel that asks for one then gets a ``flush`` marker (see
        `ClientChannel`). The marker goes out on every flush, empty ones
        included, after the frames it covers.

        Each client's frames go out in order, and the clients are sent to
        concurrently, so a client whose socket is backed up delays only its own
        frames in this flush. The next flush still waits for every client's
        sends to finish. A failed delivery is logged and doesn't stop the
        others.

        A client's sends can await while it unsubscribes, re-subscribes or a PV
        is released, so before each ``initial`` frame its PVs are re-checked
        against their seed lock and the client's subscriptions. The snapshot
        itself isn't re-read: a client that subscribes again to a PV while this
        flush is still sending to it gets that subscribe's ``initial`` first and
        this flush's older value after it, until the next flush brings the newer
        one.
        """
        async with self._buffer_lock:
            updates = self._buffer
            self._buffer = {}
            pending = self._pending_initial
            self._pending_initial = set()
            # Snapshot under the lock, with no await, so the initial and diff
            # payloads come from the same instant and each PV is dumped once
            # however many clients receive it.
            diff_payloads = {pv: value.model_dump(by_alias=True) for pv, value in updates.items()}
            ready: dict[str, _ReadyPV] = {}
            # Ready PVs whose initial value is the very update buffered for the diff.
            in_both: set[str] = set()
            for pv in pending:
                # Present: a release drops the PV from the queue (see `_stop_monitors`).
                lock = self._seed_locks[pv]
                value = self._latest.get(pv)
                meta = self._meta.get(pv)
                if value is None and meta is None:
                    continue
                if value is not None and updates.get(pv) is value:
                    in_both.add(pv)
                    value_payload = diff_payloads[pv]
                else:
                    value_payload = None if value is None else value.model_dump(by_alias=True)
                meta_payload = None if meta is None else meta.model_dump(by_alias=True)
                ready[pv] = _ReadyPV(lock, value, value_payload, meta_payload)
            per_client_initial: dict[str, list[str]] = defaultdict(list)
            for pv in ready:
                for client_id in self._registry.subscribers(pv):
                    per_client_initial[client_id].append(pv)
            per_client_diff: dict[str, dict[str, dict]] = defaultdict(dict)
            for pv, payload in diff_payloads.items():
                for client_id in self._registry.subscribers(pv):
                    per_client_diff[client_id][pv] = payload
            # A client gets such a PV's value in its initial frame, so not again in its diff.
            for client_id, pvs in per_client_initial.items():
                diff = per_client_diff.get(client_id)
                if diff:
                    for pv in pvs:
                        if pv in in_both:
                            diff.pop(pv, None)
        marked = {
            client_id for client_id, channel in self._channels.items() if getattr(channel, "wants_flush_marker", False)
        }
        clients = list(dict.fromkeys([*per_client_initial, *per_client_diff, *marked]))
        results = await asyncio.gather(
            *(
                self._deliver_flush(
                    client_id,
                    per_client_initial.get(client_id, []),
                    per_client_diff.get(client_id),
                    updates,
                    ready,
                    marker=client_id in marked,
                )
                for client_id in clients
            ),
            return_exceptions=True,
        )
        for client_id, result in zip(clients, results):
            # A delivery cancelled on its own comes back as a result, and
            # CancelledError is a BaseException, not an Exception.
            if isinstance(result, asyncio.CancelledError):
                logger.warning("flush delivery to client %s was cancelled", client_id)
            elif isinstance(result, BaseException):
                logger.error("flush delivery to client %s failed", client_id, exc_info=result)

    async def _deliver_flush(
        self,
        client_id: str,
        initial_pvs: list[str],
        diff: dict[str, dict] | None,
        updates: Mapping[str, PVValue],
        ready: dict[str, _ReadyPV],
        *,
        marker: bool = False,
    ) -> None:
        """Send one client its part of a flush: its ``initial`` frames, its ``diff``, then its ``flush`` marker.

        Parameters
        ----------
        client_id : str
            Identifier of a client registered with `add_client`.
        initial_pvs : list[str]
            Ready PVs the client was subscribed to at snapshot time.
        diff : dict[str, dict] | None
            The client's diff payloads, by PV, or ``None`` when it has none.
        updates : Mapping[str, PVValue]
            The values the flush's diff payloads were dumped from, by PV.
        ready : dict[str, _ReadyPV]
            The flush's snapshot of ready PVs, as `_send_ready` takes it.
        marker : bool, optional
            Whether the client's channel asks for a ``flush`` marker (see
            `ClientChannel`), which is then sent after its other frames, even
            when it has none.
        """
        cap = self._config.initial_frame_max_pvs
        for offset in range(0, len(initial_pvs), cap):
            await self._send_ready(client_id, initial_pvs[offset : offset + cap], ready)
        if diff:
            frame = {"type": "diff", "data": diff, "count": len(diff), "timestamp": time.time()}
            numbers = self._numbers_for(client_id, {pv: updates[pv] for pv in diff})
            if numbers:
                frame["numbers"] = numbers
            await self._send(client_id, frame)
        if marker:
            await self._send(client_id, {"type": "flush", "timestamp": time.time()})

    async def _send_ready(self, client_id: str, pvs: list[str], ready: dict[str, _ReadyPV]) -> None:
        """Send a client one ``initial`` frame with the snapshot of the given ready PVs it still holds.

        PVs released, or no longer subscribed by the client, since the snapshot
        are left out; nothing is sent when none remain.

        Parameters
        ----------
        client_id : str
            Identifier of a client registered with `add_client`.
        pvs : list[str]
            Ready PVs queued for this client, at most ``initial_frame_max_pvs``.
        ready : dict[str, _ReadyPV]
            Per PV, the seed lock it was queued under and its value and
            metadata at snapshot time.
        """
        data: dict[str, dict] = {}
        meta: dict[str, dict] = {}
        values: dict[str, PVValue] = {}
        for pv in pvs:
            lock, value, value_payload, meta_payload = ready[pv]
            if self._seed_locks.get(pv) is not lock or not self._registry.is_subscribed(client_id, pv):
                continue
            if value is not None and value_payload is not None:
                data[pv] = value_payload
                values[pv] = value
            if meta_payload is not None:
                meta[pv] = meta_payload
        await self._send_initial_frame(client_id, data, meta, self._numbers_for(client_id, values))

    async def _heartbeat_loop(self) -> None:
        while self._running:
            await self._sleep(self._config.heartbeat_interval_s)
            try:
                message = self.heartbeat_frame()
                for client_id in list(self._channels):
                    await self._send(client_id, message)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("broker heartbeat loop iteration failed")

    async def _send(self, client_id: str, message: dict) -> None:
        channel = self._channels.get(client_id)
        if channel is None:
            return
        try:
            await channel.send_json(message)
        except Exception as exc:
            logger.debug("send to %s failed: %s; dropping client", client_id, exc)
            self._channels.pop(client_id, None)
            affected_pvs = list(self._registry.client_pvs(client_id))
            deactivated = self._registry.remove_client(client_id)
            await self._release_monitors(deactivated)
            if affected_pvs:
                await self._fire_deactivation_hooks(affected_pvs, client_id)

    # --- reads ----------------------------------------------------------- #

    async def get_value(self, pv: str) -> PVValue:
        """Current value: cached if actively monitored, else a one-shot read."""
        validate_pv_name(pv)
        cached = self._latest.get(pv)
        if cached is not None:
            return cached
        return await self._connector.get(pv)

    async def get_describe(self, pv: str) -> PVMeta:
        """Static metadata: cached if actively monitored, else a one-shot describe."""
        validate_pv_name(pv)
        cached = self._meta.get(pv)
        if cached is not None:
            return cached
        return await self._connector.describe(pv)

    # --- writes ---------------------------------------------------------- #

    async def put(
        self,
        pv: str,
        value: PVWriteValue,
        *,
        wait: bool = True,
        timeout: float | None = None,
        binding: str | None = None,
        origin: Mapping[str, Any] | None = None,
        confirmed: bool = False,
    ) -> None:
        """Write a value to a PV (one-shot, independent of any subscription).

        Delegates to the connector, which routes by protocol prefix and raises
        `PVWriteFailed` on failure or timeout. On success the cached latest value
        is dropped so an immediate `get_value` reflects the write instead of the
        pre-write cache. The monitor path repopulates the cache on its next tick.
        ``binding``, ``origin`` and ``confirmed`` are passed on as
        `PVConnector.put` describes them, ``origin`` as a plain dict.
        """
        validate_pv_name(pv)
        await self._connector.put(
            pv,
            value,
            wait=wait,
            timeout=timeout,
            binding=binding,
            origin=dict(origin) if origin is not None else None,
            confirmed=confirmed,
        )
        self._latest.pop(pv, None)

    # --- introspection --------------------------------------------------- #

    def status(self) -> dict:
        return {
            "running": self._running,
            "backend": getattr(self._connector, "backend_name", None),
            "active_monitors": len(self._monitors),
            "warm_monitors": len(self._grace),
            "connected": self._connected_count(),
            **self._registry.stats(),
            # After the spread so it wins over the registry's own ``clients``
            # bookkeeping key; the two are kept in step, but this is the count
            # of connected channels the health summary describes.
            "clients": len(self._channels),
        }

    def _connected_count(self) -> int:
        """Of the active monitors, how many whose latest value is connected.

        A monitor with no value yet counts as not connected: nothing has said
        the channel is there. ``active_monitors`` is the total it is read
        against.
        """
        return sum(1 for pv in self._monitors if (latest := self._latest.get(pv)) is not None and latest.connected)

    # --- lifecycle hooks ------------------------------------------------- #

    def add_activation_hook(self, hook: LifecycleHook, *, exclude_clients: set[str] | None = None) -> None:
        self._activation_hooks.append((hook, exclude_clients or set()))

    def remove_activation_hook(self, hook: LifecycleHook) -> None:
        self._activation_hooks = [(h, ex) for h, ex in self._activation_hooks if h is not hook]

    def add_deactivation_hook(self, hook: LifecycleHook, *, exclude_clients: set[str] | None = None) -> None:
        self._deactivation_hooks.append((hook, exclude_clients or set()))

    def remove_deactivation_hook(self, hook: LifecycleHook) -> None:
        self._deactivation_hooks = [(h, ex) for h, ex in self._deactivation_hooks if h is not hook]

    async def _fire_activation_hooks(self, pvs: list[str], client_id: str) -> None:
        for hook, exclude in self._activation_hooks:
            if client_id in exclude:
                continue
            relevant = self._filter_newly_active_for_hook(pvs, exclude)
            if relevant:
                try:
                    await hook(relevant)
                except Exception:
                    logger.exception("activation hook %r failed", hook)

    async def _fire_deactivation_hooks(self, pvs: list[str], client_id: str) -> None:
        for hook, exclude in self._deactivation_hooks:
            if client_id in exclude:
                continue
            relevant = self._filter_deactivated_for_hook(pvs, exclude)
            if relevant:
                try:
                    await hook(relevant)
                except Exception:
                    logger.exception("deactivation hook %r failed", hook)

    def _filter_newly_active_for_hook(self, pvs: list[str], exclude: set[str]) -> list[str]:
        """Return PVs that just became active from the hook's perspective.

        A PV is "newly active" for a hook if it now has exactly one
        subscriber that is NOT in the hook's exclude set (meaning the
        subscribe that just happened was the first external one).
        """
        result = []
        for pv in pvs:
            subs = self._registry.subscribers(pv)
            external = subs - exclude
            if len(external) == 1:
                result.append(pv)
        return result

    def _filter_deactivated_for_hook(self, pvs: list[str], exclude: set[str]) -> list[str]:
        """Return PVs that are deactivated from the hook's perspective.

        A PV is "deactivated" for a hook when it has zero subscribers
        outside the hook's exclude set.
        """
        result = []
        for pv in pvs:
            subs = self._registry.subscribers(pv)
            external = subs - exclude
            if not external:
                result.append(pv)
        return result
