"""Manages live formula subscriptions over WebSocket connections.

Multiple clients subscribing to the same formula share a single eval loop
(SharedEval). Results are fanned out to all listeners. This deduplicates
computation when many clients watch the same formula.

Each SharedEval remembers its latest outcome (a result, or an error) and replays
it to a listener that joins later. Inputs that never change (a supply's on/off
status, a static setpoint) would otherwise leave a late joiner without any
result, because the loop only re-evaluates when an input changes.

While inputs have no data yet the loop keeps retrying server-side. Once that
wait outlasts ``input_wait_notify_s`` the listeners get one error frame with
``"retryable": true``; the next result supersedes it.

A live ``table`` eval runs its own loop over a per-eval row store
(``table_store.TableStore``): it polls at a server-derived interval, emits only
when the rows changed, encodes each frame once with orjson off the event loop
and hands every listener the newest frame through its own latest-frame slot, so
a slow socket never delays another. An ended table's store lingers for
``table_linger_s`` so a
re-subscribe (a role edit, a return from a long hide) copies its rows instead of
fetching them again.
"""

from __future__ import annotations

import time
import asyncio
import hashlib
import logging
import itertools
from typing import Any
from dataclasses import field, dataclass
from collections.abc import Callable, Awaitable

import orjson

from canopy.core.config import get_settings
from canopy.core.errors import ErrorCode, CanopyError, ModuleUnavailable
from canopy.contracts.formula import FormulaSpec
from canopy.epics.pv_protocol import strip_protocol_prefix
from canopy.formula_engine.errors import (
    TRANSIENT_ERROR_CODES,
    TABLE_UPDATE_UNSUPPORTED_MESSAGE,
    TableLimit,
    FormulaInputOutage,
    FormulaInputUnusable,
    TableUpdateUnsupported,
    SubscriptionLimitExceeded,
    is_retryable,
)
from canopy.formula_engine.services.table_store import (
    TablePort,
    TableView,
    TableStore,
    TableSettings,
    build_view,
    encode_table_data,
)
from canopy.formula_engine.services.formula_service import FormulaService

# Re-evaluation cadence while an input has no data yet (the value is on its way).
_INPUT_RETRY_DELAY_S = 0.25
# Codes retried at `_INPUT_RETRY_DELAY_S`; every other transient code backs off.
_INPUT_WAIT_CODES = frozenset({ErrorCode.FORMULA_INPUT_MISSING, ErrorCode.PV_NOT_BUFFERED})
# Shortest time between two evaluations of a formula with a vector token inside
# its start window, and how often a held first result is looked at again.
_VECTOR_STARTUP_SETTLE_S = 0.05
# Ceiling of the push-mode backoff for the other transient codes (archiver, timeout, unhandled).
_MAX_RETRY_DELAY_S = 5.0


def _retry_delay(code: ErrorCode, attempt: int) -> float:
    """Seconds before push mode re-evaluates after its ``attempt``-th transient failure in a row.

    A missing input retries at a fixed short cadence; an archiver outage, an
    eval timeout or an unhandled exception doubles the wait up to
    `_MAX_RETRY_DELAY_S`, so a down archiver is not hammered.
    """
    if code in _INPUT_WAIT_CODES:
        return _INPUT_RETRY_DELAY_S
    return min(_INPUT_RETRY_DELAY_S * 2 ** max(attempt - 1, 0), _MAX_RETRY_DELAY_S)


logger = logging.getLogger(__name__)

# A frame dict, or a pre-encoded JSON text frame (table evals). Both go out as
# WebSocket text frames.
SendFn = Callable[[Any], Awaitable[None]]
OnChangeFn = Callable[[str, Callable[[str], Awaitable[None]]], Callable[[], None]]
SubscribeFn = Callable[[list[str]], Awaitable[Any]]


@dataclass(frozen=True)
class _EncodedFrame:
    """A table eval's frame, encoded once per broadcast; each listener's id is spliced in.

    ``head`` is the frame minus its ``id`` (minus ``data`` for a result) and is what
    a repeated wait frame is deduplicated on; ``rest`` is the JSON after the id.
    """

    head: dict
    rest: str

    def for_id(self, sub_id: str) -> str:
        return f'{{"type":{orjson.dumps(self.head["type"]).decode()},"id":{orjson.dumps(sub_id).decode()},{self.rest}}}'


def _encode_head(head: dict) -> _EncodedFrame:
    body = orjson.dumps({k: v for k, v in head.items() if k != "type"}).decode()
    return _EncodedFrame(head=head, rest=body[1:-1])


@dataclass(eq=False)
class _Listener:
    """One client subscription attached to a shared evaluation.

    Listeners compare by identity, so a re-subscribe that reuses a client's
    ``sub_id`` creates a listener distinct from the one it replaced.

    Attributes
    ----------
    client_id : str
        WebSocket client that owns the subscription.
    sub_id : str
        Client-chosen subscription id echoed in every message frame.
    send_fn : SendFn
        Coroutine that delivers a message frame to the client.
    lock : asyncio.Lock
        Held for every frame sent to this listener, so the attachment check
        and the send happen as one step and frames never overtake each other.
    pending, wake, sender
        Table evals only: the newest frame not yet sent, the event that wakes
        the listener's sender task, and that task.
    """

    client_id: str
    sub_id: str
    send_fn: SendFn
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # Table evals only: the newest frame not yet sent, drained by ``sender``.
    pending: _EncodedFrame | None = None
    wake: asyncio.Event | None = None
    sender: asyncio.Task | None = None


@dataclass
class _SharedEval:
    """One evaluation loop shared by every subscription with identical parameters.

    Attributes
    ----------
    key : str
        Deduplication key derived from ``spec``, ``t0_ns`` and ``interval_ms``.
    spec : FormulaSpec
        Formula to evaluate.
    t0_ns : int
        Window start passed to the formula service; ``0`` selects the latest
        value and a negative value is relative to the evaluation time.
    interval_ms : int
        Poll interval in milliseconds; ``0`` selects push mode, driven by PV
        change notifications.
    dirty : asyncio.Event
        Set when an input PV changes; wakes the push-mode eval loop.
    task : asyncio.Task or None
        The running eval or poll loop.
    unsub_fns : list of Callable[[], None]
        Unsubscribe callbacks for the PV change notifications.
    listeners : list of _Listener
        Subscriptions that receive every fanned-out frame.
    last_frame : dict, _EncodedFrame or None
        Latest outcome fanned out (result, error or wait notice) minus its
        per-listener ``id``, replayed to late joiners: a dict for push and poll
        evals, an `_EncodedFrame` for table evals. `_fan_out` and `_post`
        record it before sending, so a joiner either is in that send's
        snapshot or is replayed the frame. ``None`` until the first frame.
    waiting_since : float or None
        Monotonic time the current run of retryable failures began.
    holder : str or None
        Vole pin holder of a scalar/timeseries eval.
    view, store, sent_version, ingest_ready
        Table evals only: the resolved spec, the row store, the store
        version last sent and the gate opened once live ingest is set up.
    """

    key: str
    spec: FormulaSpec
    t0_ns: int
    interval_ms: int
    dirty: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    unsub_fns: list[Callable[[], None]] = field(default_factory=list)
    listeners: list[_Listener] = field(default_factory=list)
    # Latest outcome fanned out, replayed to late joiners: the frame minus its
    # per-listener ``id`` (encoded once for a table eval). None until the first frame.
    last_frame: dict | _EncodedFrame | None = None
    # Monotonic time the current run of retryable failures began, or None.
    waiting_since: float | None = None
    # Vole pin holder of a scalar/timeseries eval.
    holder: str | None = None
    # Push mode: shortest time between two evaluations; 0 for none. Set for a
    # formula with a vector token, whose many members would otherwise each
    # start an evaluation.
    settle_s: float = 0.0
    # A formula with a vector token or a status function: its first result
    # waits for its inputs (`SubscriptionManager._holds_first_result`).
    # ``started_at`` is the manager's monotonic time when its loop began.
    waits_for_inputs: bool = False
    first_result_sent: bool = False
    started_at: float = 0.0
    # Table evals: the resolved spec, the row store and the store version last sent.
    view: TableView | None = None
    store: TableStore | None = None
    sent_version: int = -1
    ingest_ready: asyncio.Event | None = None


def _compute_key(spec: FormulaSpec, t0_ns: int, interval_ms: int) -> str:
    """The key equal subscriptions share one evaluation under.

    A scalar formula finds a binding by its key, never by its position, so its
    bindings are ordered by key first: the same bindings written in another
    order are the same formula. Other kinds keep the order as written (the
    order of a table's bindings is the order of its inputs).
    """
    if spec.kind == "scalar":
        spec = spec.model_copy(update={"bindings": dict(sorted(spec.bindings.items()))})
    raw = f"{spec.model_dump_json()}|{t0_ns}|{interval_ms}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


class SubscriptionManager:
    """Orchestrates live formula subscriptions for WebSocket clients.

    Deduplicates evaluation: subscriptions with identical parameters share
    one eval loop and fan out results to all listeners.
    """

    def __init__(
        self,
        formula_service: FormulaService,
        on_change_fn: OnChangeFn,
        subscribe_live_fn: SubscribeFn,
        subscribe_latest_fn: SubscribeFn | None = None,
        *,
        min_interval_ms: int = 50,
        max_subscriptions_per_client: int = 1_000,
        input_wait_notify_s: float = 1.0,
        table_port: TablePort | None = None,
        table_settings: TableSettings | None = None,
        vector_interval_ms: int | None = None,
        vector_start_window_ms: int | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Wire the manager to the Formula Engine's formula service and Vole's change notifications.

        ``table_port`` carries the Vole and Mole callables of live evals (ring
        reads, archive fetches, pins) and their clock; without it a live table
        is refused at subscribe and no eval pins its inputs. ``table_settings``
        defaults to the formula service's ``FormulaEngineConfig``.
        """
        self._formula_service = formula_service
        self._on_change = on_change_fn
        self._subscribe_live = subscribe_live_fn
        self._subscribe_latest = subscribe_latest_fn or subscribe_live_fn
        self._table_port = table_port
        self._pin = table_port.pin if table_port is not None else None
        self._unpin = table_port.unpin if table_port is not None else None
        self._ensure_capacity = table_port.ensure_capacity if table_port is not None else None
        self._min_interval_ms = min_interval_ms
        self._max_subscriptions_per_client = max_subscriptions_per_client
        self._input_wait_notify_s = input_wait_notify_s
        self._vector_interval_ms = (
            vector_interval_ms if vector_interval_ms is not None else formula_service.config.vector_interval_ms
        )
        window_ms = (
            vector_start_window_ms
            if vector_start_window_ms is not None
            else formula_service.config.vector_start_window_ms
        )
        self._vector_start_window_s = window_ms / 1000.0
        # The clock the start window is read from; a test passes its own.
        self._monotonic = monotonic
        self._shared_evals: dict[str, _SharedEval] = {}
        self._client_subs: dict[str, dict[str, str]] = {}
        self._clock_ns = table_port.now_ns if table_port is not None else time.time_ns
        self._table = table_settings or TableSettings.from_config(formula_service.config)
        # Row stores of ended tables, oldest first: store id -> (store, since_ns).
        self._lingering: dict[int, tuple[TableStore, int]] = {}
        self._holder_ids = itertools.count(1)
        self._background: set[asyncio.Task] = set()
        self._closing = False

    async def add_subscription(
        self,
        client_id: str,
        sub_id: str,
        spec: FormulaSpec,
        t0_ns: int,
        t1_ns: int,
        send_fn: SendFn,
        *,
        interval_ms: int = 0,
    ) -> None:
        """Register a formula subscription.

        If ``t1_ns`` is non-zero (fixed historical window), evaluates once and
        sends the result without opening a live subscription. If
        ``interval_ms > 0``, uses poll mode (timer-based) instead of push mode.

        Multiple clients with identical parameters share one eval loop. A
        subscription that joins an already-running loop (push, poll or table)
        is replayed its latest outcome by `_replay_last`.

        A live table is validated (lookback, caps, bindings, every column)
        before anything is subscribed, so a rejected table never pins a PV or
        reaches Hare. A table with a fixed t1 goes the one-shot way and is
        answered ``table_live_only``.

        Any other live spec goes through `FormulaService.check_spec` before
        anything else, so a bad binding or expression subscribes to no PV.
        Re-using a live ``sub_id`` attaches the replacement before detaching
        the listener it replaces, so a failure at any step leaves the old
        subscription running. A one-shot is not checked here:
        `FormulaService.evaluate` runs the same check, so a bad spec is sent
        as an error frame and then ``completed``, like any other evaluation
        error. The WebSocket endpoint checks every spec but a one-shot table
        before calling this method.

        Parameters
        ----------
        client_id : str
            WebSocket client that owns the subscription.
        sub_id : str
            Client-chosen subscription id; re-using a live id replaces it.
        spec : FormulaSpec
            Formula to evaluate.
        t0_ns : int
            Window start; ``0`` selects the latest value and a negative value
            is relative to the evaluation time.
        t1_ns : int
            Window end; non-zero requests a single historical evaluation.
        send_fn : SendFn
            Coroutine that delivers message frames to the client.
        interval_ms : int, optional
            Poll interval in milliseconds, floored to ``min_interval_ms``;
            ``0`` (default) selects push mode.

        Raises
        ------
        CanopyError
            If a live subscription's ``spec`` fails `FormulaService.check_spec`
            (a bad binding or expression); nothing is subscribed.
        SubscriptionLimitExceeded
            If the client already holds ``max_subscriptions_per_client`` live
            subscriptions and ``sub_id`` is new.
        TableLimit
            If a live table would exceed the client's ``table_max_per_client``,
            or start one table eval more than the server's ``table_max_total``.
        Exception
            Any error raised while starting a new shared eval, after the
            partially started eval is torn down.
        """
        if t1_ns != 0:
            await self._one_shot(sub_id, spec, t0_ns, t1_ns, send_fn)
            return

        # A live table is checked whole (lookback, caps, bindings, every
        # column), any other live spec by check_spec, before anything subscribes.
        if spec.kind == "table":
            self.validate_table(spec, t0_ns)
        else:
            self._formula_service.check_spec(spec)

        # A table polls at a server-derived interval, whatever the client sent.
        interval_ms = self._effective_interval(spec, interval_ms)
        # Floor the poll interval so a client can't request a CPU-pinning loop.
        if 0 < interval_ms < self._min_interval_ms:
            interval_ms = self._min_interval_ms
        # Refuses a formula over the vector input cap before anything is touched.
        interval_ms, settle_s, waits = self._vector_pacing(spec, interval_ms)

        existing = self._client_subs.get(client_id, {})
        if sub_id not in existing and len(existing) >= self._max_subscriptions_per_client:
            raise SubscriptionLimitExceeded(
                f"client has reached the maximum of {self._max_subscriptions_per_client} live subscriptions"
            )
        if spec.kind == "table":
            tables = sum(
                1
                for sid, k in existing.items()
                if sid != sub_id and (sh := self._shared_evals.get(k)) is not None and sh.spec.kind == "table"
            )
            if tables >= self._table.max_per_client:
                raise TableLimit(f"a client holds at most {self._table.max_per_client} live table subscriptions")
            self._check_table_total(client_id, sub_id, _compute_key(spec, t0_ns, interval_ms))

        # Find the listener a re-subscribe replaces before anything awaits, and
        # drop it by identity only once the replacement is attached: with
        # identical parameters both share one eval and carry the same ids.
        replaced = self._find_listener(client_id, sub_id)
        shared, listener, joined = await self._attach(
            client_id, sub_id, send_fn, spec, t0_ns, interval_ms, settle_s=settle_s, waits_for_inputs=waits
        )
        if replaced is not None:
            self._drop_listener(*replaced)

        # Written after the drop, which clears the mapping when it still
        # points at the replaced listener's eval.
        self._client_subs.setdefault(client_id, {})[sub_id] = shared.key
        logger.debug("Client %s subscribed %s → shared eval %s", client_id, sub_id, shared.key[:8])
        if joined:
            await self._replay_last(shared, listener)

    def _check_table_total(self, client_id: str, sub_id: str, key: str) -> None:
        """Refuse a table subscribe that would start one live table eval past ``max_total``.

        Joining a running table eval costs nothing and always passes. A
        re-subscribe whose old table eval has no other listener frees that eval
        once the new one is attached, so it does not count against the cap.

        Raises
        ------
        TableLimit
            If the server already runs ``max_total`` live table evals.
        """
        if key in self._shared_evals:
            return
        running = sum(1 for sh in self._shared_evals.values() if sh.spec.kind == "table")
        replaced = self._find_listener(client_id, sub_id)
        if replaced is not None:
            old, listener = replaced
            if old.spec.kind == "table" and old.listeners == [listener]:
                running -= 1
        if running >= self._table.max_total:
            raise TableLimit(f"the server runs at most {self._table.max_total} live tables; try again later")

    def _find_listener(self, client_id: str, sub_id: str) -> tuple[_SharedEval, _Listener] | None:
        """Return the shared evaluation and listener serving a live subscription.

        Parameters
        ----------
        client_id : str
            WebSocket client that owns the subscription.
        sub_id : str
            Subscription id to look up.

        Returns
        -------
        tuple of (_SharedEval, _Listener) or None
            ``None`` if the client holds no live subscription ``sub_id``.
        """
        key = self._client_subs.get(client_id, {}).get(sub_id)
        shared = self._shared_evals.get(key) if key is not None else None
        if shared is None:
            return None
        for listener in shared.listeners:
            if listener.client_id == client_id and listener.sub_id == sub_id:
                return shared, listener
        return None

    async def _attach(
        self,
        client_id: str,
        sub_id: str,
        send_fn: SendFn,
        spec: FormulaSpec,
        t0_ns: int,
        interval_ms: int,
        *,
        settle_s: float = 0.0,
        waits_for_inputs: bool = False,
    ) -> tuple[_SharedEval, _Listener, bool]:
        """Attach a new listener to the shared evaluation for these parameters, starting one if none is running.

        Parameters
        ----------
        client_id : str
            WebSocket client that owns the subscription.
        sub_id : str
            Subscription id the new listener carries.
        send_fn : SendFn
            Coroutine that delivers message frames to the client.
        spec : FormulaSpec
            Formula to evaluate.
        t0_ns : int
            Window start passed to the formula service.
        interval_ms : int
            Poll interval in milliseconds, already floored (a table's is
            server-derived); ``0`` selects push mode.
        settle_s : float
            Shortest time between two evaluations in push mode, from
            `_vector_pacing`; used only when a new eval is started.
        waits_for_inputs : bool
            Whether a new eval holds its first result while inputs are
            pending, from `_vector_pacing`.

        Returns
        -------
        tuple of (_SharedEval, _Listener, bool)
            The shared evaluation, the new listener (built by `_new_listener`,
            so a table listener has its sender task) and whether it joined an
            eval that was already running. Joining awaits nothing; the caller
            maps the subscription and then replays the joined eval's latest
            outcome with `_replay_last`.

        Raises
        ------
        Exception
            Any error raised while starting a new shared eval, after the
            partially started eval is torn down.
        """
        key = _compute_key(spec, t0_ns, interval_ms)
        joined = self._shared_evals.get(key)
        if joined is not None:
            listener = self._new_listener(joined, client_id, sub_id, send_fn)
            self._join_shared(joined, listener)
            return joined, listener, True

        shared = _SharedEval(
            key=key,
            spec=spec,
            t0_ns=t0_ns,
            interval_ms=interval_ms,
            settle_s=settle_s,
            waits_for_inputs=waits_for_inputs,
        )
        listener = self._new_listener(shared, client_id, sub_id, send_fn)
        shared.listeners.append(listener)
        try:
            await self._start_shared_eval(shared)
        except Exception:
            self._teardown_shared(shared)
            raise
        self._shared_evals[key] = shared
        return shared, listener, False

    def validate_table(self, spec: FormulaSpec, t0_ns: int) -> None:
        """Synchronous pre-subscribe check of a live table; raises a ``CanopyError``.

        The WS endpoint calls this before it acknowledges ``subscribed``.
        A manager wired without a ``table_port`` has no rows to serve and
        refuses every table with ``ModuleUnavailable``.
        """
        if self._table_port is None:
            raise ModuleUnavailable("live tables need Vole's ring store, which this server does not run")
        self._formula_service.check_table_window(t0_ns)
        self._formula_service.check_table(spec)

    def _effective_interval(self, spec: FormulaSpec, interval_ms: int) -> int:
        """A table's poll period: 500 ms (Trigger PV) or max(Δt, 500 ms) (Timer) -- never the client's."""
        if spec.kind != "table":
            return interval_ms
        poll = self._table.poll_ms
        if spec.index == "grid" and spec.grid_dt_ns:
            return max(spec.grid_dt_ns // 1_000_000, poll)
        return poll

    def _vector_pacing(self, spec: FormulaSpec, interval_ms: int) -> tuple[int, float, bool]:
        """The poll interval and push-mode settle time of a live formula, and whether its first result waits for inputs.

        A formula with a vector token is evaluated at most once per
        ``vector_interval_ms``: a poll interval is raised to it, and push mode
        waits that long between evaluations. Every other formula keeps
        ``interval_ms`` and no settle time. Raises ``InvalidSpec`` for a formula
        over the vector input cap, before anything is pinned or subscribed.
        """
        if not self._formula_service.vector_input_count(spec):
            return interval_ms, 0.0, self._formula_service.reads_status(spec)
        if interval_ms > 0:
            return max(interval_ms, self._vector_interval_ms), 0.0, True
        return interval_ms, self._vector_interval_ms / 1000.0, True

    def _holds_first_result(self, shared: _SharedEval, result: Any) -> bool:
        """Whether a result must not go out yet: it is the first, and inputs are still pending.

        An input with neither a sample nor a known connection failure reads as
        disconnected, though its first value is only on its way. The first
        result of a formula with a vector token or a status function therefore
        waits until no input is pending, or until the start window has passed. From the first result
        on nothing is held.
        """
        if not shared.waits_for_inputs or shared.first_result_sent:
            return False
        pending = result.scalar.pending if result.scalar is not None else 0
        if pending and self._monotonic() - shared.started_at < self._vector_start_window_s:
            return True
        shared.first_result_sent = True
        return False

    def _join_shared(self, shared: _SharedEval, listener: _Listener) -> None:
        """Attach a listener to an already-running shared evaluation.

        Once a loop has fanned out, its output has gone to the earlier
        listeners and a static input may never fire another change, so the
        caller replays the eval's latest outcome to the joiner alone
        (`_replay_last`) once the subscription is mapped; listeners that
        already hold it receive no duplicate. A loop with no output yet needs
        no replay: its first fan-out reaches every listener.

        Parameters
        ----------
        shared : _SharedEval
            Running shared evaluation to join.
        listener : _Listener
            Listener to attach.
        """
        shared.listeners.append(listener)

    async def _start_shared_eval(self, shared: _SharedEval) -> None:
        pvs = list(shared.spec.bindings.values())

        if shared.spec.kind == "table":
            self._start_table(shared)
            return

        # Keep every input's ring and live ingest alive for the whole eval.
        if self._pin is not None:
            shared.holder = f"formula-engine-eval-{next(self._holder_ids)}"
            self._pin(list(dict.fromkeys(strip_protocol_prefix(pv) for pv in pvs)), shared.holder)

        if shared.interval_ms > 0:
            shared.task = asyncio.create_task(self._poll_loop(shared))
        else:
            canonical_pvs = [strip_protocol_prefix(pv) for pv in pvs]
            for pv in canonical_pvs:
                unsub_fn = self._on_change(pv, self._make_notify_callback(shared))
                shared.unsub_fns.append(unsub_fn)

            # The WS read loop awaits this inline; a subscribe returns without waiting
            # on the connector (the broker seeds in the background), so a dead input
            # cannot hold the client's socket. The eval loop reports a missing input.
            subscribe = self._subscribe_latest if shared.t0_ns == 0 else self._subscribe_live
            await subscribe(pvs)
            shared.dirty.set()
            shared.task = asyncio.create_task(self._eval_loop(shared))

    async def _one_shot(self, sub_id: str, spec: FormulaSpec, t0_ns: int, t1_ns: int, send_fn: SendFn) -> None:
        try:
            result = await self._formula_service.evaluate(spec, t0_ns=t0_ns, t1_ns=t1_ns)
            await send_fn({"type": "result", "id": sub_id, "data": result.model_dump(by_alias=True)})
        except CanopyError as exc:
            await send_fn(
                {"type": "error", "id": sub_id, "code": exc.error_code.value, "message": exc.detail, "retryable": False}
            )
        except Exception as exc:
            # A one-shot is over once answered (``completed`` follows): nothing retries it.
            await send_fn(
                {
                    "type": "error",
                    "id": sub_id,
                    "code": ErrorCode.UNHANDLED_EXCEPTION.value,
                    "message": str(exc),
                    "retryable": False,
                }
            )
        await send_fn({"type": "completed", "id": sub_id})

    async def update_subscription(
        self,
        client_id: str,
        sub_id: str,
        send_fn: SendFn,
        *,
        spec: FormulaSpec | None = None,
        t0_ns: int | None = None,
        interval_ms: int | None = None,
    ) -> bool:
        """Update a subscription's parameters.

        Detaches the listener from its current SharedEval and moves it to the
        one matching the updated params, starting it if none is running or
        joining it through `_join_shared` otherwise. Other listeners on the old
        SharedEval are unaffected. An update that resolves to the current
        SharedEval leaves the subscription as it is.

        A table is never updated in place, in either direction: the client
        subscribes the new table and unsubscribes the old one. That reject
        comes before any window or lookback handling.

        The new listener is attached before the old one is detached, which
        `_drop_listener` does by identity once the attach has finished. So the
        update stays consistent if the old listener is dropped (a failed send)
        while the new eval is starting: the old eval is retired only if it is
        still tracked, and the subscription is mapped to the new one.

        Parameters
        ----------
        client_id : str
            WebSocket client that owns the subscription.
        sub_id : str
            Subscription id to update.
        send_fn : SendFn
            Coroutine that delivers message frames to the client.
        spec : FormulaSpec, optional
            Replacement formula; ``None`` keeps the current one.
        t0_ns : int, optional
            Replacement window start; ``None`` keeps the current one.
        interval_ms : int, optional
            Replacement poll interval, floored to ``min_interval_ms``; ``None``
            keeps the current one.

        Returns
        -------
        bool
            ``False`` if the subscription does not exist, otherwise ``True``.

        Raises
        ------
        CanopyError
            If ``spec`` fails `FormulaService.check_spec` (a bad binding or
            expression); nothing is subscribed and the subscription is
            unchanged. The check runs once the subscription is found, so an
            unknown ``sub_id`` still returns ``False``.
        Exception
            Any error raised while starting a new shared eval; the old eval
            and the subscription's mapping are left intact.
        """
        if spec is not None and spec.kind == "table":
            raise TableUpdateUnsupported(TABLE_UPDATE_UNSUPPORTED_MESSAGE)

        found = self._find_listener(client_id, sub_id)
        if found is None:
            return False
        shared, old_listener = found

        if shared.spec.kind == "table":
            raise TableUpdateUnsupported(TABLE_UPDATE_UNSUPPORTED_MESSAGE)

        if spec is not None:
            self._formula_service.check_spec(spec)

        new_spec = spec if spec is not None else shared.spec
        new_t0 = t0_ns if t0_ns is not None else shared.t0_ns
        new_interval = interval_ms if interval_ms is not None else shared.interval_ms

        if 0 < new_interval < self._min_interval_ms:
            new_interval = self._min_interval_ms

        new_interval, settle_s, waits = self._vector_pacing(new_spec, new_interval)
        new_key = _compute_key(new_spec, new_t0, new_interval)
        if new_key == shared.key:
            return True

        new_shared, listener, joined = await self._attach(
            client_id, sub_id, send_fn, new_spec, new_t0, new_interval, settle_s=settle_s, waits_for_inputs=waits
        )
        self._drop_listener(shared, old_listener)

        # Written after the drop, which clears the mapping when it still
        # points at the old eval.
        self._client_subs.setdefault(client_id, {})[sub_id] = new_shared.key
        if joined:
            await self._replay_last(new_shared, listener)
        return True

    async def remove_subscription(self, client_id: str, sub_id: str) -> None:
        subs = self._client_subs.get(client_id)
        if not subs:
            return
        key = subs.pop(sub_id, None)
        if key is None:
            return
        if not subs:
            del self._client_subs[client_id]

        shared = self._shared_evals.get(key)
        if shared is None:
            return
        self._detach(shared, client_id, sub_id)

    async def remove_client(self, client_id: str) -> None:
        subs = self._client_subs.pop(client_id, None)
        if not subs:
            return
        for sub_id, key in subs.items():
            shared = self._shared_evals.get(key)
            if shared is None:
                continue
            self._detach(shared, client_id, sub_id)
        logger.debug("Removed all subscriptions for client %s", client_id)

    async def shutdown(self) -> None:
        self._closing = True
        for shared in list(self._shared_evals.values()):
            self._teardown_shared(shared)
        self._shared_evals.clear()
        self._client_subs.clear()
        for store, _ in list(self._lingering.values()):
            self._drop_store(store)
        self._lingering.clear()
        pending = [t for t in self._background if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=1.0)

    def _teardown_shared(self, shared: _SharedEval) -> None:
        """Stop a shared evaluation's tasks and release its PV change notifications.

        Cancels the eval, poll or table loop, calls each unsubscribe callback,
        stops table senders, parks a table's row store and releases the Vole
        pin. Removing ``shared`` from the deduplication map is left to the
        caller.

        Parameters
        ----------
        shared : _SharedEval
            Shared evaluation to stop.
        """
        if shared.task is not None:
            shared.task.cancel()
        for unsub_fn in shared.unsub_fns:
            unsub_fn()
        shared.unsub_fns.clear()
        for listener in shared.listeners:
            self._stop_listener(listener)
        if shared.ingest_ready is not None:
            shared.ingest_ready.set()
        if shared.store is not None:
            store, shared.store = shared.store, None
            if self._closing:
                self._drop_store(store)
            else:
                self._linger(store)
        if shared.holder is not None:
            self._spawn_unpin(shared.holder)
            shared.holder = None

    # --- listeners --------------------------------------------------------- #

    def _new_listener(self, shared: _SharedEval, client_id: str, sub_id: str, send_fn: SendFn) -> _Listener:
        listener = _Listener(client_id=client_id, sub_id=sub_id, send_fn=send_fn)
        if shared.spec.kind == "table":
            listener.wake = asyncio.Event()
            listener.sender = asyncio.create_task(self._drain(shared, listener))
        return listener

    def _detach(self, shared: _SharedEval, client_id: str, sub_id: str) -> None:
        """Remove the listener; the eval's last listener tears it down and unregisters it."""
        kept: list[_Listener] = []
        for ls in shared.listeners:
            if ls.client_id == client_id and ls.sub_id == sub_id:
                self._stop_listener(ls)
            else:
                kept.append(ls)
        shared.listeners = kept
        if not kept:
            self._teardown_shared(shared)
            del self._shared_evals[shared.key]

    @staticmethod
    def _stop_listener(listener: _Listener) -> None:
        if listener.sender is not None:
            listener.sender.cancel()
            listener.sender = None

    async def _drain(self, shared: _SharedEval, listener: _Listener) -> None:
        """Send a table listener its newest frame; intermediate frames of a slow socket are dropped."""
        try:
            while True:
                await listener.wake.wait()
                listener.wake.clear()
                frame, listener.pending = listener.pending, None
                if frame is None:
                    continue
                try:
                    await listener.send_fn(frame.for_id(listener.sub_id))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.debug("table send to %s/%s failed", listener.client_id, listener.sub_id, exc_info=True)
                    listener.sender = None  # this task: ending, not to be cancelled by the drop
                    self._drop_listener(shared, listener)
                    return
        except asyncio.CancelledError:
            pass

    def _post(self, shared: _SharedEval, frame: _EncodedFrame) -> None:
        """Record ``frame`` as the latest outcome and place it in every listener's slot."""
        shared.last_frame = frame
        for listener in shared.listeners:
            listener.pending = frame
            if listener.wake is not None:
                listener.wake.set()

    # --- tables -------------------------------------------------------------- #

    def _start_table(self, shared: _SharedEval) -> None:
        """Synchronous part of a table start: claim or create its store, pin, start the loop."""
        spec = shared.spec
        view = build_view(spec, self._formula_service.parse_table_columns(spec), -shared.t0_ns)
        shared.view = view
        shared.ingest_ready = asyncio.Event()
        shared.store = self._claim_store(view, shared.ingest_ready)
        if self._pin is not None:
            holder = f"formula-engine-table-{next(self._holder_ids)}"
            self._pin(list(view.pvs), holder)
            previous, shared.store.holder = shared.store.holder, holder
            if previous is not None:
                self._spawn_unpin(previous)
        shared.task = asyncio.create_task(self._table_loop(shared))

    def _claim_store(self, view: TableView, gate: asyncio.Event) -> TableStore:
        """Move a lingering store of the same index, copy a live one, or start empty."""
        self._sweep_lingering()
        wanted = set(view.pvs)
        candidates: list[tuple[TableStore, bool]] = [
            (sh.store, False)
            for sh in self._shared_evals.values()
            if sh.store is not None and sh.store.index_key == view.index_key
        ]
        candidates += [(st, True) for st, _ in self._lingering.values() if st.index_key == view.index_key]
        if not candidates:
            store = TableStore(view, self._table, self._table_port)
            store.adopt(view, gate=gate)
            return store
        best, lingering = max(candidates, key=lambda c: (len(wanted & set(c[0].view.pvs)), c[0].rows.count))
        if lingering:
            del self._lingering[best.id]
            best.adopt(view, gate=gate)
            return best
        store = TableStore(view, self._table, self._table_port)
        store.adopt(view, source=best, gate=gate)
        return store

    def _linger(self, store: TableStore) -> None:
        self._lingering[store.id] = (store, self._clock_ns())
        self._sweep_lingering()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.call_later(self._table.linger_ns / 1e9 + 0.05, self._sweep_lingering)

    def _sweep_lingering(self) -> None:
        now = self._clock_ns()
        for sid, (store, since) in list(self._lingering.items()):
            if now - since >= self._table.linger_ns:
                del self._lingering[sid]
                self._drop_store(store)
        while len(self._lingering) > self._table.max_lingering:
            sid = next(iter(self._lingering))
            store, _ = self._lingering.pop(sid)
            self._drop_store(store)

    def _drop_store(self, store: TableStore) -> None:
        store.cancel()
        if store.holder is not None:
            self._spawn_unpin(store.holder)
            store.holder = None

    def _spawn_unpin(self, holder: str) -> None:
        if self._unpin is None:
            return
        try:
            task = asyncio.ensure_future(self._unpin(holder))
        except RuntimeError:
            return
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _table_loop(self, shared: _SharedEval) -> None:
        store, view = shared.store, shared.view
        interval_s = shared.interval_ms / 1000.0
        try:
            # Live ingest for every input, from this task -- never from the WS read loop.
            try:
                if self._ensure_capacity is not None:
                    for pv in view.pvs:
                        self._ensure_capacity(pv)
                await self._subscribe_table_inputs(list(view.subscribe_names or view.pvs))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("table %s: live subscribe failed", shared.key[:8], exc_info=True)
            finally:
                shared.ingest_ready.set()
            if store.busy:
                await self._post_wait(shared, f"loading history for {len(view.pvs)} input(s)")
            await store.wait_ready()
            store.tick()
            await self._emit_table(shared)  # always one result once the seed (or copy) is done
            while True:
                await asyncio.sleep(interval_s)
                try:
                    now = self._clock_ns()
                    if not store.busy:
                        due = store.due_retries(now)
                        if due:
                            store.start_retry(due)
                    store.tick(now)
                    if store.version != shared.sent_version:
                        await self._emit_table(shared)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("table %s tick failed: %s", shared.key[:8], exc, exc_info=True)
                    # The detail only in debug mode, like the WS endpoint's unhandled errors.
                    detail = f"table evaluation failed: {exc}" if get_settings().debug else "table evaluation failed"
                    await self._post_wait(shared, detail, ErrorCode.UNHANDLED_EXCEPTION)
        except asyncio.CancelledError:
            pass

    async def _subscribe_table_inputs(self, pvs: list[str]) -> None:
        """Vole live ingest for a table's inputs; the broker seeds them in the background."""
        await self._subscribe_live(pvs)

    async def _post_wait(
        self, shared: _SharedEval, message: str, code: ErrorCode = ErrorCode.FORMULA_INPUT_MISSING
    ) -> None:
        head = {"type": "error", "code": code.value, "message": message, "retryable": True}
        last = shared.last_frame
        if isinstance(last, _EncodedFrame) and last.head == head:
            return
        self._post(shared, _encode_head(head))

    async def _emit_table(self, shared: _SharedEval) -> None:
        store = shared.store
        if store is None:
            return
        shared.sent_version = store.version
        frame = store.frame()  # copies, taken on the loop
        data = await asyncio.to_thread(encode_table_data, frame)
        shared.waiting_since = None
        self._post(shared, _EncodedFrame(head={"type": "result"}, rest=f'"data":{data}'))

    def _make_notify_callback(self, shared: _SharedEval) -> Callable[[str], Awaitable[None]]:
        async def _on_pv_change(pv: str) -> None:
            shared.dirty.set()

        return _on_pv_change

    async def _replay_last(self, shared: _SharedEval, listener: _Listener) -> None:
        """Send a joining listener the eval's latest outcome, if there is one.

        Called right after the listener was attached and its subscription
        mapped, with no await in between, so the replay takes the listener's
        lock first: a fan-out that runs while it is in flight queues behind it
        and the joiner never sees an older frame last. A fan-out already under
        way when the listener joined has recorded its frame as ``last_frame``,
        so the joiner is replayed that frame rather than an older one. A failed
        send drops the joiner like any other delivery.
        """
        if shared.last_frame is None:
            return
        if listener.wake is not None:  # table: into the slot, unless a newer frame is already there
            if listener.pending is None:
                listener.pending = shared.last_frame
                listener.wake.set()
            return
        await self._deliver(shared, listener, shared.last_frame)

    async def _fan_out(self, shared: _SharedEval, frame: dict, *, waiting: bool = False) -> None:
        """Record a frame as the eval's latest outcome and send it to every attached listener.

        An error frame without a ``retryable`` flag gets one per code: a
        transient failure keeps the client "waiting" while the loop carries on,
        a deterministic one (parse, type, ...) is final. Any frame but a wait
        notice (``waiting``) ends the current wait.

        Parameters
        ----------
        shared : _SharedEval
            Shared evaluation whose listeners receive the frame.
        frame : dict
            Result or error frame without an ``id``; `_deliver` adds each
            listener's ``sub_id``.
        waiting : bool, optional
            The frame is `_note_input_wait`'s retryable notice.
        """
        if frame["type"] == "error" and "retryable" not in frame:
            frame = {**frame, "retryable": is_retryable(frame["code"])}
        if not waiting:
            shared.waiting_since = None
        shared.last_frame = frame
        for listener in list(shared.listeners):
            await self._deliver(shared, listener, frame)

    async def _deliver(self, shared: _SharedEval, listener: _Listener, frame: dict) -> None:
        """Send a frame to one listener while it is attached, dropping it if the send fails.

        The attachment check and the send run under ``listener.lock``, so a
        listener detached while an earlier frame to it was in flight receives
        nothing from this call, and frames to one listener never overtake each
        other.

        Parameters
        ----------
        shared : _SharedEval
            Shared evaluation the listener belongs to.
        listener : _Listener
            Recipient of the frame.
        frame : dict
            Result or error frame without an ``id``; the listener's ``sub_id``
            is added.
        """
        async with listener.lock:
            if listener not in shared.listeners:
                return
            try:
                await listener.send_fn({**frame, "id": listener.sub_id})
            except Exception:
                logger.debug("send to %s/%s failed; dropping it", listener.client_id, listener.sub_id, exc_info=True)
                self._drop_listener(shared, listener)

    def _drop_listener(self, shared: _SharedEval, listener: _Listener) -> None:
        """Remove a single listener and retire the shared eval if it was the last one left.

        The client's subscription mapping is cleared only while it still points
        at ``shared``, so a subscription already moved elsewhere is kept.

        Parameters
        ----------
        shared : _SharedEval
            Shared evaluation the listener belongs to.
        listener : _Listener
            Listener to remove, matched by identity.
        """
        self._stop_listener(listener)
        shared.listeners = [ls for ls in shared.listeners if ls is not listener]
        subs = self._client_subs.get(listener.client_id)
        if subs and subs.get(listener.sub_id) == shared.key:
            subs.pop(listener.sub_id, None)
            if not subs:
                self._client_subs.pop(listener.client_id, None)
        if not shared.listeners and self._shared_evals.get(shared.key) is shared:
            self._teardown_shared(shared)
            del self._shared_evals[shared.key]

    async def _note_input_wait(self, shared: _SharedEval, exc: CanopyError) -> None:
        """Handle a retryable failure: the caller retries, the client hears once.

        The first ``input_wait_notify_s`` of a wait stay silent -- on a fresh
        subscribe the inputs normally land within milliseconds. After that the
        listeners get one error frame flagged ``retryable``; it is re-sent only
        if the reason changes, never on every retry. A ``FormulaInputOutage``
        skips the silence.
        """
        now = time.monotonic()
        if shared.waiting_since is None:
            shared.waiting_since = now
        # An open outage is not a value on its way: the input's connection is down
        # now, so the client hears at once (still once per reason).
        known = isinstance(exc, FormulaInputOutage | FormulaInputUnusable)
        if not known and now - shared.waiting_since < self._input_wait_notify_s:
            return
        frame = {"type": "error", "code": exc.error_code.value, "message": exc.detail, "retryable": True}
        if shared.last_frame == frame:
            return
        await self._fan_out(shared, frame, waiting=True)

    async def _eval_loop(self, shared: _SharedEval) -> None:
        """Evaluate whenever an input PV changes and fan out the outcome (push mode).

        Each wake-up consumes ``shared.dirty``; bursts of changes that arrive
        during an evaluation coalesce into one further evaluation. A failure
        whose code is in ``TRANSIENT_ERROR_CODES`` -- the same set that flags
        the frame ``retryable`` -- is retried: a transient ``CanopyError`` is
        reported through `_note_input_wait`, an unhandled exception is fanned
        out at once, and ``dirty`` is re-set after `_retry_delay`. A
        deterministic error is fanned out as final and waits for the next
        input change. Cancellation ends the loop quietly.

        With ``shared.settle_s`` set (a formula with a vector token) two
        evaluations are at least that far apart; the first is immediate. Its
        first result is held while members are pending
        (`_holds_first_result`), and inside the start window the distance is
        `_VECTOR_STARTUP_SETTLE_S` at most, so first values that arrive late
        are followed quickly.

        Parameters
        ----------
        shared : _SharedEval
            Shared evaluation to drive.
        """
        attempt = 0
        loop = asyncio.get_running_loop()
        next_eval_at = loop.time()
        shared.started_at = self._monotonic()
        try:
            while True:
                await shared.dirty.wait()
                if shared.settle_s:
                    # Changes that arrive before the settle time is over stay in
                    # ``dirty`` and are evaluated together.
                    delay = next_eval_at - loop.time()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    # Right after the subscribe the members' first values are
                    # still arriving, and a member without one reads as
                    # disconnected: follow them closely until they have landed.
                    starting = self._monotonic() - shared.started_at < self._vector_start_window_s
                    settle_s = min(shared.settle_s, _VECTOR_STARTUP_SETTLE_S) if starting else shared.settle_s
                    next_eval_at = loop.time() + settle_s
                shared.dirty.clear()
                try:
                    result = await self._formula_service.evaluate(shared.spec, t0_ns=shared.t0_ns, t1_ns=0)
                    attempt = 0
                    if self._holds_first_result(shared, result):
                        # Look again soon: a member's failure to connect may
                        # come without a change, and the window ends by itself.
                        await asyncio.sleep(_VECTOR_STARTUP_SETTLE_S)
                        shared.dirty.set()
                        continue
                    await self._fan_out(shared, {"type": "result", "data": result.model_dump(by_alias=True)})
                    continue
                except CanopyError as exc:
                    code = exc.error_code
                    if code not in TRANSIENT_ERROR_CODES:
                        attempt = 0
                        frame = {"type": "error", "code": code.value, "message": exc.detail, "retryable": False}
                        if shared.last_frame != frame:  # once per state, not once per sample
                            await self._fan_out(shared, frame)
                        continue
                    await self._note_input_wait(shared, exc)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Eval loop error for shared %s: %s", shared.key[:8], exc, exc_info=True)
                    code = ErrorCode.UNHANDLED_EXCEPTION
                    frame = {"type": "error", "code": code.value, "message": str(exc), "retryable": True}
                    if shared.last_frame != frame:  # a retry that fails the same way sends nothing new
                        await self._fan_out(shared, frame)
                attempt += 1
                await asyncio.sleep(_retry_delay(code, attempt))
                shared.dirty.set()
        except asyncio.CancelledError:
            pass

    async def _poll_loop(self, shared: _SharedEval) -> None:
        """Evaluate every ``interval_ms`` and fan out the outcome (poll mode).

        Every tick is a retry. A transient ``CanopyError`` (``TRANSIENT_ERROR_CODES``)
        is reported through `_note_input_wait`, other errors are fanned out as
        error frames, and cancellation ends the loop quietly.

        Parameters
        ----------
        shared : _SharedEval
            Shared evaluation to drive.
        """
        interval_s = shared.interval_ms / 1000.0
        shared.started_at = self._monotonic()

        try:
            while True:
                try:
                    result = await self._formula_service.evaluate(shared.spec, t0_ns=shared.t0_ns, t1_ns=0)
                    if self._holds_first_result(shared, result):
                        await asyncio.sleep(_VECTOR_STARTUP_SETTLE_S)
                        continue
                    await self._fan_out(shared, {"type": "result", "data": result.model_dump(by_alias=True)})
                except CanopyError as exc:
                    if exc.error_code in TRANSIENT_ERROR_CODES:
                        await self._note_input_wait(shared, exc)
                    else:
                        code = exc.error_code.value
                        frame = {"type": "error", "code": code, "message": exc.detail, "retryable": False}
                        if shared.last_frame != frame:  # once per state, not once per interval
                            await self._fan_out(shared, frame)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Poll loop error for shared %s: %s", shared.key[:8], exc, exc_info=True)
                    await self._fan_out(
                        shared, {"type": "error", "code": ErrorCode.UNHANDLED_EXCEPTION.value, "message": str(exc)}
                    )
                await asyncio.sleep(interval_s)
        except asyncio.CancelledError:
            pass
