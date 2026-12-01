# Import snapshots from NDJSON

`POST /squirrel/v1/snapshots` enqueues a *live* capture: the worker reads every registered PV from EPICS and saves what it finds. That is the right behaviour for taking a snapshot, but it gives the REST API nowhere to put historical values. Migrating an archive out of react-squirrel-backend (which exposed `POST /v1/import/snapshots` for this) needs a different route.

That route is an admin-only endpoint, `POST /squirrel/v1/_admin/snapshots/import`, and the client `scripts/import_snapshots.py`. The endpoint writes the `snapshot` and `snapshot_value` rows directly through the same PostgreSQL `COPY` path a live capture uses. The client runs on any machine that can reach the API. It reads local NDJSON files and sends them in batches, so the files never have to be copied onto the server or into a container.

The endpoint is not part of the public API. It is left out of the OpenAPI docs, needs an `admin` key, and answers 404 until a deployment turns it on.

!!! note "PVs and tags are not created"
    Values are matched against the **existing** PV registry by setpoint address. The import never inserts PVs, tags, or tag groups. Register those first (`POST /squirrel/v1/pvs/import` and `POST /squirrel/v1/tags/bulk`), or the values will be skipped for want of a PV.

## 1. Enable the endpoint

Set the variable on the **API** (the worker plays no part in an import), and restart it:

```bash
CANOPY_SQUIRREL__SNAPSHOT_IMPORT__ENABLED=true
```

Unset it again once the import is done if you'd rather not leave it on.

On a Compose deployment, add the line to `.env` and run `docker compose up -d`. On Kubernetes, add it to the API Deployment's environment.

### Let the batches through the proxy

The client sends request bodies of up to `--batch-bytes` (16 MiB by default). Canopy refuses anything over `CANOPY_SQUIRREL__SNAPSHOT_IMPORT__MAX_BATCH_BYTES` (64 MiB by default), but the reverse proxy in front of it has its own limit, which is usually 1 MB. Raise it for the import path:

With nginx in front of a Compose deployment:

```nginx
location /squirrel/v1/_admin/ {
    client_max_body_size 64m;
    proxy_read_timeout   600s;
    proxy_pass           http://canopy;
}
```

With an ingress-nginx Ingress on Kubernetes:

```yaml
metadata:
  annotations:
    nginx.ingress.kubernetes.io/proxy-body-size: "64m"
    nginx.ingress.kubernetes.io/proxy-read-timeout: "600"
```

The annotations apply to every path on that Ingress. To raise the limit for the import alone, give `/squirrel/v1/_admin/` an Ingress of its own.

A proxy that refuses a batch answers 413 before Canopy sees it. The client reports this the same way as Canopy's own limit: lower `--batch-bytes`, or raise the limit. See also the note on body limits in [E-log](../elog/index.md).

## 2. Get an admin key

An env key with `admin` (for example `<token>:admin@*` in `CANOPY_API_KEYS`) works. So does a database key minted with `scripts/create_key.py "<name>" -a`. A key that is restricted to some facilities can only import into those facilities (see [Facilities](#facilities)).

Imported snapshots record the key's name in `createdBy`, as `Import (<key name>)`.

## 3. Run the client

The script carries its own dependency list (just httpx), so `uv run` works on the single file. You don't need a clone or a Canopy install:

```bash
export CANOPY_IMPORT_API_KEY=<admin token>

uv run import_snapshots.py --url https://<host>/squirrel --facility lcls --dry-run exports/*.ndjson
uv run import_snapshots.py --url https://<host>/squirrel --facility lcls exports/*.ndjson
```

`--url` is Squirrel's base URL, including the `/squirrel` mount prefix. The key can also come from a file with `--key-file`, which keeps it out of the environment.

The client prints a line per batch, a summary at the end, and every invalid line as `file:line`:

```text
  archive.ndjson:22: invalid: invalid JSON (Expecting property name enclosed in double quotes: line 1 column 2 (char 1))
archive.ndjson   2.5%  lines 1-2: 2 imported, 0 already present, 0 invalid, 20,000 values (4,000 unmatched)
archive.ndjson   5.0%  lines 3-4: 2 imported, 0 already present, 0 invalid, 20,000 values (4,000 unmatched)
...
archive.ndjson 100.0%  lines 80-81: 2 imported, 0 already present, 0 invalid, 20,000 values (4,000 unmatched)
DONE: 80 snapshot(s) imported, 0 already present, 1 invalid line(s); 800,000 value(s), 160,000 unmatched
```

It exits non-zero if a file failed or any line was invalid.

### Check before you write

`--dry-run` parses every line, matches its values against the PV registry, and checks which snapshots are already present. It reports the same counts as a real run but writes nothing. Use it to confirm the archive's addresses match the registry before writing millions of rows.

### Resuming after a failure

Every snapshot has a stable id, and a snapshot that is already present is skipped. If a run stops partway (a dropped connection, a restarted API), run the same command again: the snapshots already written are counted under "already present" and the rest are imported. Connection errors, 429s and 5xx responses are retried with backoff before the client gives up on a file. With several files, `--keep-going` moves on to the next file after one fails.

Each batch is one transaction, so a batch is either written in full or not at all.

### How long it takes

A value in a react-squirrel export is about 300 bytes, so 50 GB of NDJSON is about 170 million values. On a laptop with a local Postgres, a 274 MB archive (960,000 values) imported in 12 seconds, about 23 MB/s. At that rate 50 GB takes about 40 minutes. Expect longer against a production database, and over a slower network between the client and the API. Run large imports from a host with a stable connection, inside `tmux` or `screen`. Batches are sent one at a time, so an import adds about one request's worth of load to the API.

## Input format

One JSON object per line. Blank lines are ignored. A line that can't be imported is reported and skipped; the rest of its batch still imports.

```json
{
  "title": "NC last SCORE before downtime 1.4mJ MFX",
  "description": "energy HXR: 9.77 GeV, peak current HXR: 3200.0 A, ...",
  "created_at": "2026-07-20T06:17:24",
  "values": [
    {
      "setpoint_address": "QUAD:IN20:831:EDES",
      "readback_address": "QUAD:IN20:831:EACT",
      "setpoint_value": { "value": "6.0000000E-3" },
      "readback_value": { "value": "6.0000000E-3" },
      "device": null,
      "tags": { "Region": "Gun to TD11" }
    }
  ]
}
```

| Field                       | Required | Notes |
| --------------------------- | -------- | ----- |
| `title`                     | yes      | 1–255 characters. A line without one is invalid. |
| `description`               | no       | Stored verbatim. |
| `created_at`                | no       | ISO 8601. Naive timestamps are read as UTC. If it is missing or doesn't parse, the snapshot is recorded with the import time and the line is reported as a warning. |
| `id`                        | no       | A UUID to give the snapshot. Without one, the id is derived from the line's content (see below). |
| `values[].setpoint_address` | yes      | The match key against `squirrel.pv.setpoint_address`. Entries without one are skipped. |
| `values[].setpoint_value`   | no       | JSONB blob. Integer `status` and `severity`, and a `timestamp`, are lifted out of it when the source recorded them. |
| `values[].readback_value`   | no       | JSONB blob. |

`device` and `tags` are read by the PV-registration endpoints, not by the import, which ignores them.

The imported snapshot's `created_at` is set explicitly, so it keeps its original capture time rather than the date it was imported.

### Snapshot ids

A line without an `id` gets a UUIDv5 of the SHA-256 of its content (with surrounding whitespace stripped). Re-sending the same line always gives the same id, which is what lets a re-run skip what is already there. Two lines that differ in any byte get different ids. A re-export that formats the JSON differently therefore imports as new snapshots. To keep ids stable across re-exports, give each line an explicit `id`.

## Facilities

`--facility <slug>` files every snapshot in the run under that facility, as the `facility` field does for a live capture. Without it, the snapshots are unassigned. An unassigned snapshot is visible only to keys with unrestricted facility access, so give one whenever the deployment uses facilities.

A key restricted to some facilities must name one of them, and cannot import unassigned snapshots. An unknown slug is a 404.

## Skipped values

A value is skipped when it has no `setpoint_address`, or when that address is not in the PV registry. Both count as "unmatched". A sizeable count is normal for real archives, since readback-only entries have no setpoint address at all. If it approaches the total, though, the PV registry is probably not populated for that archive. Compare against the registry directly:

```sql
SELECT count(*) FROM squirrel.pv WHERE setpoint_address IS NOT NULL;
```

## Verify

```bash
curl -s -H "X-API-Key: $CANOPY_API_KEY" \
  "https://<host>/squirrel/v1/snapshots?facility=lcls"
```

Each imported snapshot reports a `pvCount` matching its value count, `createdBy: "Import (<key name>)"`, and its original `createdDate`.

## Without the API: `--direct`

If the API is unavailable, the same client can write straight to the database with `--direct`. It uses `CANOPY_DATABASE_URL` and needs the Canopy package, so run it from a clone or in the API image. The files have to be readable from wherever it runs:

```bash
docker compose run --rm -v /data:/data:ro api \
  python scripts/import_snapshots.py --direct --facility lcls /data/*.ndjson
```

Batching, skipping and resuming work as over HTTP. Snapshots are recorded as `Import (direct:<user>)`. No key is involved, so there is no facility restriction.
