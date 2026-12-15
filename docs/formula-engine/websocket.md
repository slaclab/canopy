# Formula Engine WebSocket subscriptions

The Formula Engine WebSocket endpoint provides live formula evaluation streams. Clients subscribe to formulas and receive results in real-time as underlying PV data changes.

## Connecting

**Endpoint:**

```
ws://<host>/formula-engine/v1/ws/formulas
```

Use `wss://` in production (TLS).

### Authentication

The API key (with `read` scope) can be provided in two ways:

1. **Header** (preferred) — set `X-API-Key` during the handshake
2. **Query parameter** — append `?api_key=<token>` to the URL

If authentication fails, the server closes the connection immediately with WebSocket status code `1008` (Policy Violation) and a reason string indicating the error.

#### Example — query parameter fallback

Some WebSocket clients (e.g., browser `WebSocket` API) don't support custom headers. Use the query parameter instead:

```
ws://localhost:8000/formula-engine/v1/ws/formulas?api_key=your-api-key
```

### Example — JavaScript

```javascript
const ws = new WebSocket("ws://localhost:8000/formula-engine/v1/ws/formulas", {
  headers: {
    "X-API-Key": "your-api-key"
  }
});

ws.onopen = () => {
  // Connection established — send subscribe messages here
};

ws.onmessage = (event) => {
  const msg = JSON.parse(event.data);
  console.log(msg.type, msg);
};

ws.onclose = (event) => {
  // event.code 1008 indicates an auth failure
  console.log("Closed:", event.code, event.reason);
};
```

### Example — Python (websockets)

```python
import asyncio
import json
import websockets

async def main():
    uri = "ws://localhost:8000/formula-engine/v1/ws/formulas"
    headers = {"X-API-Key": "your-api-key"}

    async with websockets.connect(uri, additional_headers=headers) as ws:
        # Send a subscribe message
        await ws.send(json.dumps({
            "type": "subscribe",
            "spec": {
                "kind": "scalar",
                "expression": "{temp} * 1.8 + 32",
                "bindings": {
                    "temp": "ROOM:TEMP:READING"
                }
            }
        }))

        # Receive messages
        async for raw in ws:
            msg = json.loads(raw)
            print(msg["type"], msg)

asyncio.run(main())
```

### Message format

After connecting, the server accepts JSON messages and responds with JSON messages. Each message has a `type` field that identifies its purpose.

## Client --> server messages

### subscribe

Open a new formula subscription.

```json
{
  "type": "subscribe",
  "spec": {
    "kind": "timeseries",
    "expression": "{a} + {b}",
    "bindings": {
      "a": "PV:SENSOR:A",
      "b": "PV:SENSOR:B"
    },
    "align": "last",
    "index": "union"
  },
  "t0Ns": -60000000000,
  "t1Ns": 0,
  "intervalMs": 0
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `spec` | FormulaSpec | yes | Formula specification (same as REST API) |
| `t0Ns` | int | no | Window start — negative values are relative to now (default: `0`) |
| `t1Ns` | int | no | Window end — `0` means "now" / live (default: `0`) |
| `intervalMs` | int | no | Poll interval in milliseconds (default: `0` = push mode) |

### unsubscribe

Cancel a subscription by its server-assigned ID.

```json
{
  "type": "unsubscribe",
  "id": "a1b2c3d4e5f6"
}
```

### update

Modify a subscription's parameters without unsubscribing and resubscribing. Any fields not provided retain their current values.

```json
{
  "type": "update",
  "id": "a1b2c3d4e5f6",
  "spec": {
    "kind": "timeseries",
    "expression": "{a} - {b}",
    "bindings": {
      "a": "PV:A",
      "b": "PV:B"
    }
  },
  "t0Ns": -120000000000,
  "intervalMs": 5000
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `id` | string | yes | Subscription ID to update |
| `spec` | FormulaSpec | no | New formula spec |
| `t0Ns` | int | no | New window start |
| `intervalMs` | int | no | New poll interval |

### ping

Keep-alive message. The server responds with `pong`.

```json
{
  "type": "ping"
}
```

## Server --> client messages

### subscribed

Confirms a subscription was created and provides the assigned ID.

```json
{
  "type": "subscribed",
  "id": "a1b2c3d4e5f6"
}
```

Each `subscribe` gets exactly one reply, and replies come in the order the subscribes were sent: `subscribed`, or an `error` without an `id` if the subscribe is rejected (see [Error handling](#error-handling)). A client that sends several subscribes before the replies arrive matches each reply to its oldest subscribe still waiting for one. A rejected subscribe is never assigned an ID and gets no further messages.

### result

A new evaluation result for a subscription. The `data` field contains the same result shape as the REST evaluate endpoint (discriminated by `kind`).

```json
{
  "type": "result",
  "id": "a1b2c3d4e5f6",
  "data": {
    "kind": "timeseries",
    "tsNs": [
      1700000000000000000,
      1700000001000000000
    ],
    "values": [
      3.5,
      4.2
    ],
    "severity": [
      "NO_ALARM",
      "NO_ALARM"
    ],
    "inputs": {
      "a": "PV:SENSOR:A",
      "b": "PV:SENSOR:B"
    },
    "decimated": false
  }
}
```

### updated

Confirms a subscription was updated successfully.

```json
{
  "type": "updated",
  "id": "a1b2c3d4e5f6"
}
```

### completed

Sent after a one-shot evaluation finishes, following its `result` or `error`. The subscription is automatically removed — no `unsubscribe` needed. A one-shot whose subscribe is rejected gets only the `error` without an `id`: no `subscribed`, `result` or `completed`.

```json
{
  "type": "completed",
  "id": "a1b2c3d4e5f6"
}
```

### error

An error occurred for a specific subscription or for the connection.

```json
{
  "type": "error",
  "id": "a1b2c3d4e5f6",
  "code": "formula_input_missing",
  "message": "PV:SENSOR:A has no buffered data"
}
```

The `id` field is present when the error is specific to a subscription. An error without an `id` is the reply to a rejected `subscribe`, or reports a message the server couldn't use (e.g., unknown message type).

An error with an `id` does not end the subscription: the server keeps evaluating and a later `result` supersedes it.

Every error frame of a live subscription carries `retryable`. It is `true` exactly when the server retries on its own: an input with no data yet (`formula_input_missing`, `pv_not_buffered`), an input whose connection is down, an archiver that is down or slow (`archiver_unavailable`, `archiver_timeout`), an evaluation timeout (`formula_eval_timeout`) or an unexpected server error (`unhandled_exception`). A missing input is retried every 250 ms; the other codes back off, doubling up to 5 s. A poll-mode subscription retries on every tick. Any other code (a parse, type or dimension error, a circular reference) is final for the spec as given, and `retryable` is `false`. The subscription stays alive after such an error: it is evaluated again when an input changes (or on the next tick), and a result follows as soon as an evaluation succeeds. An error that repeats unchanged is sent once, not once per sample.

A wait for input data stays silent for `CANOPY_FORMULA_ENGINE__INPUT_WAIT_NOTIFY_S` (default 1 s); after that the subscription gets one error frame with `"retryable": true`. An input whose connection is down is reported at once. The frame is sent once per distinct reason, not on every retry, and the first `result` after the inputs arrive replaces it.

```json
{
  "type": "error",
  "id": "a1b2c3d4e5f6",
  "code": "formula_input_missing",
  "message": "PV:SENSOR:A has no buffered data",
  "retryable": true
}
```

Subscriptions with identical parameters share one evaluation. A subscriber that joins an evaluation that already produced an outcome receives that latest `result` (or error) immediately after `subscribed`, without waiting for an input to change. The joiner is replayed the frame the other subscribers last received; the join never runs an evaluation of its own.

### pong

Response to a `ping` message with the server timestamp.

```json
{
  "type": "pong",
  "timestamp": 1700003600.123
}
```

## Subscription modes

The combination of `t0Ns`, `t1Ns`, and `intervalMs` determines how the subscription behaves:

### Push mode (default)

```json
{
  "t0Ns": -60000000000,
  "t1Ns": 0,
  "intervalMs": 0
}
```

The formula re-evaluates immediately whenever any of its input PVs receive new data from Vole. This provides the lowest-latency updates. The time window slides forward with each evaluation — `t0Ns` as a negative value means "N nanoseconds before now."

### Poll mode

```json
{
  "t0Ns": -60000000000,
  "t1Ns": 0,
  "intervalMs": 5000
}
```

The formula re-evaluates on a fixed timer (every `intervalMs` milliseconds) regardless of whether input data has changed. Use this when you want a predictable update cadence rather than per-sample updates.

### Formulas with a vector token

A formula with a vector token (`{*}`, `{g.*}`) has many inputs, so it is paced
by the server setting `CANOPY_FORMULA_ENGINE__VECTOR_INTERVAL_MS` (default 500):

- In push mode it is evaluated when a member changes, connects or disconnects,
  but at most once per interval. Changes inside the interval are evaluated
  together. Inside the start window
  (`CANOPY_FORMULA_ENGINE__VECTOR_START_WINDOW_MS`, default 1000) it follows
  its members more closely (every 50 ms at most).
- Its first result is sent when every member has a first sample or a known
  connection failure, or when the start window has passed. Until then the
  subscription has its `subscribed` frame and no result.
- In poll mode `intervalMs` is raised to the interval when it is smaller.

A subscribe whose vector tokens name more channels than
`CANOPY_FORMULA_ENGINE__MAX_VECTOR_INPUTS` is answered with an `invalid_spec`
error frame, and no channel is subscribed. See
[Formulas over many channels](index.md#formulas-over-many-channels).

### One-shot mode

```json
{
  "t0Ns": 1700000000000000000,
  "t1Ns": 1700003600000000000
}
```

When `t1Ns` is non-zero (a fixed historical endpoint), the formula evaluates once over the specified window, sends the result, and then sends a `completed` message. The subscription is automatically cleaned up — no `unsubscribe` needed. A one-shot whose spec can't be evaluated is rejected like any other subscribe (see [Error handling](#error-handling)).

This is equivalent to the REST `/evaluate` endpoint but over the WebSocket connection, useful for batch queries without opening separate HTTP requests.

## Subscription lifecycle

```mermaid
sequenceDiagram
    participant Client
    participant Server

    Client->>Server: subscribe {spec, t0Ns, t1Ns}
    Server->>Client: subscribed {id: "abc"}
    Server->>Client: result {id: "abc", data: ...}
    Note right of Server: push: on PV change<br/>poll: on timer
    Server->>Client: result {id: "abc", data: ...}
    Client->>Server: update {id: "abc", t0Ns: ...}
    Server->>Client: updated {id: "abc"}
    Server->>Client: result {id: "abc", data: ...}
    Client->>Server: unsubscribe {id: "abc"}
```

## Shared evaluation

Multiple clients subscribing to the same formula with identical parameters (`spec`, `t0Ns`, `intervalMs`) share a single evaluation loop. Two specs that differ only in the order of their `bindings` are identical. Results are fanned out to all listeners. This deduplicates computation when many clients watch the same formula.

When a subscription is updated, the listener is moved to a new shared eval (or an existing one with matching parameters). Other listeners on the old shared eval are unaffected.

## Error handling

- **Rejected subscribes** get an error without an `id` in place of `subscribed`, before anything subscribes. A subscribe is rejected when its `spec` is missing or malformed, a field has the wrong type, or the spec can't be evaluated: a binding names a formula (`formula:` or the retired `fox:` prefix) or isn't a valid PV name, or the expression doesn't parse, uses a construct that isn't allowed, or doesn't match the bindings. One-shots are checked the same way.
- **Per-subscription errors** include the subscription `id` and describe issues with that specific formula while it runs (missing PVs, timeouts, evaluation errors). A subscribe can also fail after `subscribed`, for example when the client already holds the maximum number of live subscriptions or a PV subscription fails to start. That error carries the new `id`, and the subscription is not kept.
- **Update errors** carry the update's `id`. An update whose spec can't be evaluated leaves the subscription as it was, and an update of an unknown `id` gets `not_found`.
- **Connection-level errors** omit the `id` field and indicate protocol issues (invalid JSON, unknown message type).
- **Retriable errors** (missing inputs, PV not yet buffered) are automatically retried with a short delay. The client does not need to resubscribe.
- **On disconnect**, all client subscriptions are automatically cleaned up.
