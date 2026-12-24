import time
import uuid
import logging

from fastapi import Security, APIRouter, WebSocket, WebSocketDisconnect

from canopy.core.errors import ErrorCode
from canopy.core.security import ws_require_read_access
from canopy.hare.schemas.ws import PingMessage, WSMessageError, parse_ws_message
from canopy.hare.dependencies import PVBrokerDep

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ws", tags=["Hare / WebSocket"])


async def _send_error(websocket: WebSocket, message: str) -> None:
    await websocket.send_json({"type": "error", "code": ErrorCode.INVALID_MESSAGE.value, "message": message})


@router.websocket("/pvs", dependencies=[Security(ws_require_read_access)])
async def ws_pvs(websocket: WebSocket, broker: PVBrokerDep) -> None:
    """Live PV stream with diff-based updates.

    Auth: ``X-API-Key`` header or ``?api_key=`` query param (read access).

    Client -> server:
    - ``{"type": "subscribe", "pvNames": ["PV1", "PV2"]}``, optionally with
      ``"charArrays": "numbers"`` to hold the named PVs in the numbers form (a
      later ``subscribe`` without it sets them back to the default form)
    - ``{"type": "unsubscribe", "pvNames": ["PV1"]}``
    - ``{"type": "ping"}``

    Server -> client:
    - ``{"type": "initial", "data": {"PV1": {...PVValue}}, "meta": {"PV1": {...PVMeta}}, "count": N}``
      — sent on subscribe with whatever is already cached. PVs seeded in the
      background (monitor connected and metadata fetched, or reported
      ``connected: false`` after the seed timeout) follow in the next diff flush,
      grouped into ``initial`` frames of at most ``initial_frame_max_pvs`` PVs
      sent just before that flush's ``diff``, which then leaves those PVs out,
      so a channel that never connects delays only itself; merge ``initial``
      frames by PV name and take values from them as well as from diffs. ``data`` is the dynamic value; ``meta`` is the static per-channel
      metadata (``valueKind``, units, precision, ``enumChoices``,
      display/control/alarm limits) a client reads once to configure a display.
    - ``{"type": "diff", "data": {"PV1": {...PVValue}}, "count": N, "timestamp": T}``
      — only the dynamic ``PVValue`` (value/severity/``alarmStatus``/ts/``valueKind``);
      metadata is not re-sent. ``value`` is a scalar, a string, an enum index, a 1-D
      waveform list, or a ``{labels, columns}`` table per ``valueKind``.
    - In both frames the payload of a Channel Access CHAR array has ``"charArray": true``,
      which tells its text from the value of a string PV. No other payload has the key.
    - Both frames also carry ``"numbers": {"PV1": {...PVValue}}`` when the client holds
      ``PV1`` in the numbers form and its value is a Channel Access CHAR array: the same
      payload with ``value`` the list of bytes (0-255, not cut at a NUL) and ``valueKind``
      ``waveform``. A list longer than ``max_array_elements`` is
      cut to that length and ``error`` says so. ``data`` is what every other client gets,
      and a frame with no such value has no ``numbers`` key.
    - ``{"type": "heartbeat", "timestamp": T, "backend": "simulation", "label": L, "notice": N,
      "binding": B, "reachable": R, "writes": W}`` -- the first frame of every socket, then
      every ``heartbeat_interval_s``, and at once when the connector's statement changes.
      ``label``, ``notice`` and ``binding`` are the connector's identity, ``reachable`` and
      ``writes`` its statement (see `ConnectorStatement`); each is ``null`` when the
      connector makes no claim.
    - ``{"type": "pong", "timestamp": T}`` -- the messages of one socket are handled in
      order, so it follows what the server sends at once for every message before its ping.
    - ``{"type": "flush", "timestamp": T}`` -- never sent on this socket. The broker
      sends it after every flush only to an in-process channel that sets
      ``wants_flush_marker`` (see `ClientChannel`), so that channel knows every
      update up to then has been delivered.
    - ``{"type": "error", "code": "bad_request", "message": "..."}`` (``code`` is an
      `ErrorCode`, matching the REST error envelope's ``code`` field). On a
      ``subscribe`` with malformed names the error carries ``code`` ``invalid_pv_name``
      and a ``pvNames`` list of the rejected names; the batch's valid PVs still
      subscribe. This lets a client tell "rejected at subscribe time" apart from
      "valid PV that hasn't produced a value yet."
    """
    await websocket.accept()
    client_id = uuid.uuid4().hex
    broker.add_client(client_id, websocket)
    try:
        # The heartbeat opens every socket, so a client learns the backend and
        # its identity before any data frame.
        await websocket.send_json(broker.heartbeat_frame())
        while True:
            # A malformed frame (non-JSON, non-object, wrong field types) sends an
            # error frame and keeps the connection open -- one bad message must
            # not disconnect a client and drop all its subscriptions.
            try:
                raw = await websocket.receive_json()
            except WebSocketDisconnect:
                raise
            except Exception:
                await _send_error(websocket, "message must be valid JSON")
                continue

            try:
                message = parse_ws_message(raw)
            except WSMessageError as exc:
                await _send_error(websocket, str(exc))
                continue

            if isinstance(message, PingMessage):
                await websocket.send_json({"type": "pong", "timestamp": time.time()})
            elif message.type == "subscribe":
                await broker.subscribe(client_id, message.pv_names, char_arrays=message.char_arrays)
            else:  # unsubscribe
                await broker.unsubscribe(client_id, message.pv_names)
    except WebSocketDisconnect:
        await broker.remove_client(client_id)
    except Exception as exc:
        logger.warning("WebSocket error for client %s: %s", client_id, exc)
        await broker.remove_client(client_id)
