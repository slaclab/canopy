# Squirrel configuration

Squirrel is configured through environment variables with the prefix
`CANOPY_SQUIRREL__`. Every setting has a default, so Squirrel runs with none
of them set.

!!! warning "Set these on the worker too"
    Snapshot capture and restore run in the Canopy worker, not the API, so the
    worker is the process whose settings decide what they do. Give the API and
    the worker the same values. To check which restore hooks each one loaded,
    see [Checking the configuration](restore_hooks.md#checking-the-configuration).

## Environment variables

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `CANOPY_SQUIRREL__RESTORE_HOOKS` | string | `""` | Comma-separated [restore hooks](restore_hooks.md) to run during a restore, in order. Empty means none run. |
| `CANOPY_SQUIRREL__EPICS_CONCURRENCY` | int | `64` | Maximum EPICS reads (capture) or writes (restore) in flight at once. |
| `CANOPY_SQUIRREL__EPICS_CHUNK_SIZE` | int | `500` | How many PVs are read or written between progress updates. |
| `CANOPY_SQUIRREL__EPICS_TIMEOUT_S` | float | unset | Timeout for each read or write, in seconds. Unset uses the EPICS connector's own timeout (`CANOPY_EPICS__CA_TIMEOUT_S` or `CANOPY_EPICS__PVA_TIMEOUT_S`, 5 seconds by default). |
| `CANOPY_SQUIRREL__SNAPSHOT_IMPORT__ENABLED` | bool | `false` | Turns on the admin-only snapshot import endpoint. While it is off, the endpoint answers 404. See [Import snapshots from NDJSON](../how_to/import_snapshots.md). Set it on the API; the worker doesn't read it. |
| `CANOPY_SQUIRREL__SNAPSHOT_IMPORT__MAX_BATCH_BYTES` | int | `67108864` (64 MiB) | Largest request body the import endpoint accepts. A larger one is refused with a 413 and nothing from it is written. |
| `CANOPY_SQUIRREL__RESTORE_HOOK` | string | `""` | **Retired.** The old single-hook setting. It is never applied; if it is set, the worker logs a warning at startup and the restore-hooks health check lists it under `warnings`. Use `RESTORE_HOOKS` instead. |

### Related settings

Squirrel also depends on these shared settings, documented in
[Deployment overview](../deployment/index.md):

| Variable | Why Squirrel needs it |
|----------|-----------------------|
| `CANOPY_DATABASE_URL` | Snapshots, PVs, and tags are stored in Postgres. |
| `CANOPY_REDIS_URL` | Capture and restore jobs are queued, and report progress, through Redis. |
| `CANOPY_EPICS__BACKEND` | `simulation` (the default) or `epics`. With `simulation`, capture reads synthetic values, and a restore's writes reach no IOC: the worker holds each written value and returns it for later reads. |
| `CANOPY_EPICS__SIM_PUT_ERROR_RATE`, `CANOPY_EPICS__SIM_PUT_FAIL_PVS`, `CANOPY_EPICS__SIM_SEED` | Make simulated writes fail, to try out partial restore failures without an IOC. See [Testing](testing.md). |

## Example .env

```bash
CANOPY_SQUIRREL__RESTORE_HOOKS=write_to_con,magnet_trim
CANOPY_SQUIRREL__EPICS_CONCURRENCY=128
CANOPY_SQUIRREL__EPICS_TIMEOUT_S=2.0
```

With Docker Compose, put these in the `.env` file next to the compose file.
Both the development and production compose files load it into the API and
the worker.

## Tuning guidance

### Concurrency (`EPICS_CONCURRENCY`)

A capture reads every tracked PV, and a restore writes every PV in its list, so
this setting mostly decides how long they take. Raise it for large PV lists
when IOCs and the network can take the load; lower it if a capture or
restore makes IOCs or gateways struggle. Reads and writes share the
setting.

### Timeout (`EPICS_TIMEOUT_S`)

A PV that doesn't answer holds a slot for the whole timeout. With the
connector's 5-second default, many disconnected PVs can slow a capture down
considerably, since each one costs a slot for five seconds. A shorter timeout
makes captures of a machine with many disconnected PVs finish faster, at the
risk of missing slow IOCs. In a capture, a PV that times out is still part of
the snapshot, but with no saved value; in a restore, it is listed as a failure.

### Progress updates (`EPICS_CHUNK_SIZE`)

A capture reads all its PVs as one pool, `EPICS_CONCURRENCY` at a time, and
reports progress after every `EPICS_CHUNK_SIZE` completed reads and once more
at the end. A restore writes in chunks of `EPICS_CHUNK_SIZE` PVs, finishing
each chunk before starting the next, and reports progress after each chunk.
Smaller values give smoother progress bars at the cost of more Redis writes.

### Time limit

A capture or restore job is stopped after **10 minutes**. This limit is set
on the worker and is not configurable. If large captures hit it, raise
`EPICS_CONCURRENCY` or shorten `EPICS_TIMEOUT_S`.
