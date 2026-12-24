# Hare WebSocket stream

The Hare WebSocket endpoint streams live PV updates. Clients subscribe to sets
of PVs and receive an initial snapshot (values + display metadata) followed by
batched diffs as values change.

## Connecting

**Endpoint:**

```
ws://<host>/hare/v1/ws/pvs
```

Use `wss://` in production (TLS).

### Authentication

The API key (with `read` scope) can be provided in two ways:

1. **Header** (preferred) — set `X-API-Key` during the handshake
2. **Query parameter** — append `?api_key=<token>` to the URL, for clients
   (e.g. the browser `WebSocket` API) that cannot set custom headers

If authentication fails, the server closes the connection with WebSocket
status code `1008` (Policy Violation).

### Example — JavaScript

```javascript
const ws = new WebSocket("ws://localhost:8000/hare/v1/ws/pvs?api_key=your-api-key");

ws.onopen = () => {
  ws.send(JSON.stringify({
    type: "subscribe",
    pvNames: ["TEST:SINE", "pva://TEST:COUNTER"]
  }));
};

ws.onmessage = (event) => {
  const msg = JSON.parse(event.data);
  if (msg.type === "diff") {
    for (const [pv, value] of Object.entries(msg.data)) {
      console.log(pv, value.value, value.severity);
    }
  }
};
```

### Example — Python (websockets)

```python
import asyncio
import json
import websockets

async def main():
    uri = "ws://localhost:8000/hare/v1/ws/pvs"
    headers = {"X-API-Key": "your-api-key"}

    async with websockets.connect(uri, additional_headers=headers) as ws:
        await ws.send(json.dumps({
            "type": "subscribe",
            "pvNames": ["TEST:SINE", "TEST:WAVEFORM"],
        }))
        async for raw in ws:
            msg = json.loads(raw)
            print(msg["type"], msg)

asyncio.run(main())
```

## Client --> server messages

### subscribe

```json
{
  "type": "subscribe",
  "pvNames": ["TEST:SINE", "pva://TEST:COUNTER"]
}
```

`pvNames` must be a list of strings. A name the client already holds is accepted
again: Hare keeps its one monitor on the PV and sends the value and metadata it
holds in a new `initial` frame. Invalid names in the batch are rejected
individually (see [error frames](#error) below); the valid names still subscribe.

By default Hare serves a Channel Access CHAR array as text, cut at the first
NUL. Its payload carries `"charArray": true`, which tells the text from the value
of a string PV. To get the bytes as well, for a table or an image, add
`"charArrays": "numbers"`:

```json
{
  "type": "subscribe",
  "pvNames": ["TEST:IMAGE"],
  "charArrays": "numbers"
}
```

The bytes come in the [`numbers`](#numbers-the-bytes-of-a-char-array) key of the
`initial` and `diff` frames. The setting holds for this client and the PVs named;
other clients see no difference. A later `subscribe` to the same PV without
`charArrays`, or an `unsubscribe`, turns it off. `"numbers"` is the only accepted
value. Text sent for an earlier `subscribe` can still arrive after this one:
`charArray` together with `valueKind` `string` is the text of a CHAR array. With
`CANOPY_EPICS__CHAR_ARRAY_AS_STRING=false` Hare serves the array as numbers to
every client; that payload has `charArray` too, with `valueKind` `waveform`.

### unsubscribe

```json
{
  "type": "unsubscribe",
  "pvNames": ["TEST:SINE"]
}
```

### ping

```json
{
  "type": "ping"
}
```

The server responds with `pong`. It handles the messages of one connection in
order, so the `pong` comes after the frames it sends at once for every message
before the `ping`: the first `initial` frame of a `subscribe`, when Hare already
holds a value or metadata for the batch, and any error frame. Values that Hare
does not hold yet can come later.

## Server --> client messages

### initial

Sent after a `subscribe`, in one or more frames. The first carries whatever
Hare already holds for the batch (PVs another client is watching) and is sent
at once. Each remaining PV's value comes from its monitor's first update; Hare
then fetches the PV's metadata in the background. PVs that finish this way are
collected and sent with the next diff flush (every
`CANOPY_HARE__WS_BATCH_INTERVAL_MS`, default 100 ms): every PV that became
ready for the client since the previous flush goes into the same `initial`
frame, split into several frames of at most `CANOPY_HARE__INITIAL_FRAME_MAX_PVS`
PVs (default 1000) when there are more. A newly ready PV therefore waits up to
one flush interval for its frame. A channel that never connects delays only
itself — never the other PVs in the batch, nor later `subscribe`,
`unsubscribe` or `ping` frames on the socket, nor other clients.

Merge `initial` frames by PV name: a PV may appear in a later frame with the
metadata an earlier one lacked, and a frame may carry any mix of PVs from
earlier `subscribe` messages. Within one flush a client's `initial` frames
come before its `diff`, and a PV whose value is in one of them is left out of
that `diff`. So take values from `initial` frames as well as from diffs.

`data` maps PV name to its current value; `meta` maps PV name to its static
display metadata (units, precision, `enumChoices`, limits) — read `meta` once,
then rely on diffs for the values.

```json
{
  "type": "initial",
  "data": {
    "TEST:SINE": {
      "pv": "TEST:SINE",
      "value": 3.27,
      "valueKind": "scalar",
      "severity": "NO_ALARM",
      "alarmStatus": 0,
      "tsNs": 1700000000123456789,
      "connected": true,
      "error": null
    }
  },
  "meta": {
    "TEST:SINE": {
      "pv": "TEST:SINE",
      "valueKind": "scalar",
      "units": "degC",
      "precision": 2,
      "displayLow": -10.0,
      "displayHigh": 10.0,
      "writable": true
    }
  },
  "count": 1
}
```

A channel that has delivered no value within `CANOPY_HARE__SEED_TIMEOUT_S`
(default 2 s) arrives with `connected: false` and no `meta`, in the next
flush's `initial` frames. When it later connects, a `diff` carries its value
and a further `initial` carries the metadata Hare fetches at that point. When
both land in the same flush, that `initial` carries the value too and the
`diff` leaves it out. If nothing in a batch yields a value or metadata,
no `initial` is sent, so do not treat it as a subscribe acknowledgement.

### diff

The workhorse frame. Updates are buffered and flushed on a fixed cadence
(`CANOPY_HARE__WS_BATCH_INTERVAL_MS`, default 100 ms); each flush carries only
the PVs whose values changed since the last one, and only the dynamic
`PVValue` payload — metadata is never re-sent.

```json
{
  "type": "diff",
  "data": {
    "TEST:SINE": {
      "pv": "TEST:SINE",
      "value": 3.31,
      "valueKind": "scalar",
      "severity": "NO_ALARM",
      "alarmStatus": 0,
      "tsNs": 1700000000223456789,
      "connected": true,
      "error": null
    }
  },
  "count": 1,
  "timestamp": 1700000000.25
}
```

`value` is a number, a string, an enum index, a 1-D array, or a
`{labels, columns}` table, per `valueKind` — see
[values and metadata](index.md#values-and-metadata). `alarmStatus` is the EPICS
`menuAlarmStat` code behind `severity`. `charArray` is present, and `true`, only
when the value is a Channel Access CHAR array. See the
[value fields](rest_api.md#get-harev1pvspv).

### numbers: the bytes of a CHAR array

When a PV subscribed with `"charArrays": "numbers"` has a CHAR array as its value,
the `initial` or `diff` frame that carries the value has a further key, `numbers`,
beside `data`. It maps the PV name to the same payload as in `data`, except that
`value` is the list of bytes (0 to 255) and `valueKind` is `waveform`:

```json
{
  "numbers": {
    "TEST:IMAGE": {
      "pv": "TEST:IMAGE",
      "value": [104, 105, 0, 0],
      "valueKind": "waveform",
      "severity": "NO_ALARM",
      "alarmStatus": 0,
      "tsNs": 1700000000223456789,
      "connected": true,
      "error": null,
      "charArray": true
    }
  }
}
```

`data` is the same as for any other client: the text, or the numbers with
`CANOPY_EPICS__CHAR_ARRAY_AS_STRING=false`. A list longer than
`CANOPY_EPICS__MAX_ARRAY_ELEMENTS` (default 100000) is cut to that length, and its
`error` says so. A frame with no such value has no `numbers` key.

### heartbeat

The first frame of every socket, then sent every
`CANOPY_HARE__HEARTBEAT_INTERVAL_S` seconds (default 5) so clients know the
broker is alive even when no values are changing.

```json
{
  "type": "heartbeat",
  "timestamp": 1700000005.0,
  "backend": "simulation",
  "label": null,
  "notice": null,
  "binding": null,
  "reachable": null,
  "writes": null
}
```

`backend` names the active EPICS backend — a frontend can surface a warning
when it is unexpectedly `simulation`.

The other fields are the connector's own statement, `null` when it makes no
claim; the built-in backends make none. `label` and `notice` name what the
connector is connected to and a remark to show next to it; `binding` identifies
that connection and is sent back with a write (see the `PUT` body's `binding`).
`reachable` says whether the control system answers
(`{"state": "yes" | "no" | "unknown", "since", "reason"}`) and `writes` whether
screens may write (`{"state": "on" | "asked" | "off" | "locked" | "applying" |
"held", "reason", "cause"}`): `asked` asks a person before each write, which the
`PUT` then sends with `confirmed: true`; `held` is a watchdog's hold on the
session. Treat a `state` you do not know as `unknown` and as not writable.
The statement is one per connector, not per user: every client with read access
receives the same frame, so a connector keeps host names, user names and other
private detail out of it. A value JSON cannot encode is sent as `null`; inside
`reachable` or `writes` only that entry is, and a `state` that cannot be
encoded reads `unknown`.
When any of these change, a heartbeat is sent at once, within one batching
window, without waiting for the next keep-alive.

### pong

```json
{
  "type": "pong",
  "timestamp": 1700000000.5
}
```

### error

Errors arrive as frames on the open connection — **a bad message never drops
the socket** (only an authentication failure closes it).

A malformed frame (invalid JSON, unknown `type`, `pvNames` not a list of
strings) produces:

```json
{
  "type": "error",
  "code": "invalid_message",
  "message": "pvNames: Input should be a valid list"
}
```

A `subscribe` containing malformed PV names produces an error frame listing
exactly which names were rejected — the rest of the batch subscribes
normally:

```json
{
  "type": "error",
  "code": "invalid_pv_name",
  "message": "rejected 2 invalid PV name(s)",
  "pvNames": ["", "BAD NAME"]
}
```

This lets a client distinguish "rejected at subscribe time" from "valid PV
that has not produced a value yet."

## Lifecycle

```mermaid
sequenceDiagram
    participant Client
    participant Hare

    Hare->>Client: heartbeat {backend, label, ...}
    Client->>Hare: subscribe {pvNames: [A, B, C]}
    Hare->>Client: initial {data: {A}, meta: {A}}
    Note right of Hare: A was already cached;<br/>B and C are seeded in the background
    Hare->>Client: initial {data: {B, C}, meta: {B, C}}
    Hare->>Client: diff {data: {A, B, C}}
    Note right of Hare: one flush: PVs ready since the last<br/>flush, then the changed values
    Hare->>Client: diff {data: {A, B}}
    Note right of Hare: batched every 100 ms,<br/>changed PVs only
    Hare->>Client: heartbeat {backend}
    Client->>Hare: unsubscribe {pvNames: [B]}
    Hare->>Client: diff {data: {A}}
```

On disconnect, all of the client's subscriptions are cleaned up
automatically; monitors for PVs no other client watches are released after
`CANOPY_HARE__MONITOR_GRACE_SECONDS` (default 60 s), so a reconnect or screen
switch within that window is served from the cache.

## Limits

The broker enforces per-client caps (configurable — see
[configuration](index.md#configuration)):

| Cap | Default | Behavior at the limit |
|-----|---------|-----------------------|
| PVs per subscribe message | 5000 | Excess names in the frame are dropped |
| Subscriptions per client | 20000 | New PVs beyond the budget are dropped; existing ones unaffected |

Dropped names are logged server-side but do **not** produce an error frame —
stay under the caps by batching subscriptions sensibly. Re-subscribing to
already-held PVs never counts against the budget.
