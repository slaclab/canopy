# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx>=0.27"]
# ///
"""Import historical snapshots from NDJSON files into Squirrel.

Canopy's ``POST /squirrel/v1/snapshots`` captures *live* EPICS values, so it cannot
load snapshots taken elsewhere. This client sends NDJSON (one JSON snapshot per line)
to the admin-only ``POST /squirrel/v1/_admin/snapshots/import`` endpoint. It packs each
file's lines into batches under ``--batch-bytes`` and sends them one at a time.

Each snapshot has a stable id, so a snapshot the server already holds is skipped. If a
run is interrupted, run the same command again. Connection errors and 5xx responses
are retried; any other error stops the run.

The endpoint must be enabled (``CANOPY_SQUIRREL__SNAPSHOT_IMPORT__ENABLED=true``) and
needs an ``admin`` key, read from ``CANOPY_IMPORT_API_KEY`` or ``--key-file``.

Run from any machine that can reach the API. ``uv run`` installs httpx from the inline
metadata above, so the file runs on its own, without a clone::

    export CANOPY_IMPORT_API_KEY=<admin token>
    uv run import_snapshots.py --url https://canopy.example.org/squirrel --facility lcls --dry-run exports/*.ndjson
    uv run import_snapshots.py --url https://canopy.example.org/squirrel --facility lcls exports/*.ndjson

``--direct`` skips HTTP and writes through ``CANOPY_DATABASE_URL`` instead. It is a
fallback for when the API is unavailable, and needs the canopy package (a clone, or the
api container)::

    docker compose run --rm -v /data:/data:ro api python scripts/import_snapshots.py --direct /data/*.ndjson
"""

from __future__ import annotations

import os
import re
import sys
import time
import asyncio
import getpass
import argparse
from typing import Any
from pathlib import Path
from dataclasses import field, dataclass
from collections.abc import Callable, Iterator

import httpx

ENDPOINT = "/v1/_admin/snapshots/import"
DEFAULT_BATCH_BYTES = 16 * 1024 * 1024
MAX_ATTEMPTS = 6
# Generous: a full batch is COPY-ed inside the request, at roughly 18k values/s.
TIMEOUT = httpx.Timeout(600.0, connect=10.0)

_SIZE = re.compile(r"^\s*(\d+)\s*([kmg]i?b?)?\s*$", re.IGNORECASE)
_SIZE_UNITS = {"k": 1024, "m": 1024**2, "g": 1024**3}

_COUNTS = ("imported", "skippedExisting", "invalid", "values", "skippedValues")


class ImportFailed(Exception):
    """A batch the server refused, or that kept failing after every retry."""


@dataclass(frozen=True)
class Batch:
    """Whole NDJSON lines from one file. ``first_line`` is the file line number of the
    batch's line 1; ``end_offset`` is the file offset just past its last line."""

    body: bytes
    first_line: int
    line_count: int
    end_offset: int


@dataclass
class Totals:
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(_COUNTS, 0))
    failed_files: list[str] = field(default_factory=list)

    def add(self, result: dict[str, Any]) -> None:
        for name in _COUNTS:
            self.counts[name] += result.get(name, 0)


def parse_size(text: str) -> int:
    """``16777216``, ``16MiB``, ``16M`` or ``512k`` as a byte count."""
    match = _SIZE.match(text)
    if not match:
        raise argparse.ArgumentTypeError(f"not a size: {text!r}")
    number, unit = match.groups()
    size = int(number) * (_SIZE_UNITS[unit[0].lower()] if unit else 1)
    if size < 1:
        raise argparse.ArgumentTypeError("size must be positive")
    return size


def iter_batches(path: Path, max_bytes: int) -> Iterator[Batch]:
    """Pack a file's lines, whole, into batches of at most ``max_bytes``.

    A single line longer than ``max_bytes`` goes out as a batch of its own; the server
    decides whether it fits its own limit.
    """
    lines: list[bytes] = []
    size = offset = 0
    first_line = 1
    with path.open("rb") as handle:
        for line_number, line in enumerate(handle, start=1):
            line_start = offset
            offset += len(line)
            if not line.endswith(b"\n"):
                line += b"\n"
            if lines and size + len(line) > max_bytes:
                yield Batch(b"".join(lines), first_line, len(lines), line_start)
                lines, size, first_line = [], 0, line_number
            lines.append(line)
            size += len(line)
    if lines:
        yield Batch(b"".join(lines), first_line, len(lines), offset)


def _error_detail(response: httpx.Response) -> str:
    try:
        return response.json().get("detail") or response.text
    except ValueError:
        return response.text[:200] or response.reason_phrase


def send_batch(
    client: httpx.Client,
    url: str,
    batch: Batch,
    params: dict[str, str],
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """POST one batch, retrying what a re-send can fix.

    Re-sending is safe because snapshots the server already holds are skipped, so a
    batch that was committed before its response was lost does not import twice.
    """
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = client.post(url, params=params, content=batch.body)
        except httpx.TransportError as exc:
            problem = f"{type(exc).__name__}: {exc}"
        else:
            if response.status_code < 400:
                return response.json()
            if response.status_code == 404:
                raise ImportFailed(
                    "the import endpoint answered 404; is CANOPY_SQUIRREL__SNAPSHOT_IMPORT__ENABLED set, "
                    f"and does --url include the /squirrel prefix? ({_error_detail(response)})"
                )
            if response.status_code == 413:
                raise ImportFailed(
                    f"lines {batch.first_line}-{batch.first_line + batch.line_count - 1} ({len(batch.body):,} bytes) "
                    "were refused as too large; lower --batch-bytes, or raise the proxy's body limit or "
                    f"CANOPY_SQUIRREL__SNAPSHOT_IMPORT__MAX_BATCH_BYTES ({_error_detail(response)})"
                )
            if response.status_code < 500 and response.status_code != 429:
                raise ImportFailed(f"HTTP {response.status_code}: {_error_detail(response)}")
            problem = f"HTTP {response.status_code}: {_error_detail(response)}"
        if attempt == MAX_ATTEMPTS:
            raise ImportFailed(f"giving up after {MAX_ATTEMPTS} attempts; last error: {problem}")
        delay = min(2**attempt, 60)
        print(f"  attempt {attempt} failed ({problem}); retrying in {delay}s", file=sys.stderr)
        sleep(delay)
    raise AssertionError("unreachable")


def _report_batch(path: Path, batch: Batch, result: dict[str, Any], file_size: int) -> None:
    percent = 100 * batch.end_offset / file_size if file_size else 100
    print(
        f"{path.name} {percent:5.1f}%  lines {batch.first_line}-{batch.first_line + batch.line_count - 1}: "
        f"{result['imported']} imported, {result['skippedExisting']} already present, "
        f"{result['invalid']} invalid, {result['values']:,} values ({result['skippedValues']:,} unmatched)",
        flush=True,  # an import run under tmux is often tee'd to a log; keep progress live
    )
    for kind in ("invalidLines", "warnings"):
        for issue in result.get(kind) or []:
            label = "invalid" if kind == "invalidLines" else "warning"
            print(f"  {path}:{batch.first_line + issue['line'] - 1}: {label}: {issue['reason']}", file=sys.stderr)
    shown = len(result.get("invalidLines") or [])
    if result["invalid"] > shown:
        print(f"  ... and {result['invalid'] - shown} more invalid line(s) in this batch", file=sys.stderr)


def run_http(args: argparse.Namespace, api_key: str) -> Totals:
    totals = Totals()
    url = args.url.rstrip("/") + ENDPOINT
    params = {"dryRun": "true"} if args.dry_run else {}
    if args.facility:
        params["facility"] = args.facility
    headers = {"X-API-Key": api_key, "Content-Type": "application/x-ndjson"}
    with httpx.Client(headers=headers, timeout=TIMEOUT) as client:
        for path in args.files:
            file_size = path.stat().st_size
            try:
                for batch in iter_batches(path, args.batch_bytes):
                    result = send_batch(client, url, batch, params)
                    totals.add(result)
                    _report_batch(path, batch, result, file_size)
            except ImportFailed as exc:
                print(f"{path}: {exc}", file=sys.stderr)
                totals.failed_files.append(str(path))
                if not args.keep_going:
                    break
    return totals


async def _run_direct_async(args: argparse.Namespace) -> Totals:
    # Imported lazily: HTTP mode needs nothing but httpx.
    from canopy.core.db import session_scope, dispose_engine
    from canopy.core.facilities import gateway as facilities_gateway
    from canopy.squirrel.services.snapshot_import import (
        SnapshotImporter,
        created_by_for,
    )

    async def lines_of(body: bytes):
        for line in body.split(b"\n")[:-1]:
            yield line

    totals = Totals()
    try:
        facility_id = None
        if args.facility:
            facility_id = await facilities_gateway.id_by_slug(args.facility)
            if facility_id is None:
                raise SystemExit(f"Facility '{args.facility}' not found")
        created_by = created_by_for(f"direct:{getpass.getuser()}")
        for path in args.files:
            file_size = path.stat().st_size
            for batch in iter_batches(path, args.batch_bytes):
                # One transaction per batch, as over HTTP, so a failure loses at most one.
                async with session_scope() as session:
                    stats = await SnapshotImporter(session).import_lines(
                        lines_of(batch.body), facility_id=facility_id, created_by=created_by, dry_run=args.dry_run
                    )
                    if not args.dry_run:
                        await session.commit()
                result = {
                    "imported": stats.imported,
                    "skippedExisting": stats.skipped_existing,
                    "invalid": stats.invalid,
                    "values": stats.values,
                    "skippedValues": stats.skipped_values,
                    "invalidLines": [{"line": i.line, "reason": i.reason} for i in stats.invalid_lines],
                    "warnings": [{"line": i.line, "reason": i.reason} for i in stats.warnings],
                }
                totals.add(result)
                _report_batch(path, batch, result, file_size)
    finally:
        await dispose_engine()
    return totals


def _read_api_key(args: argparse.Namespace) -> str | None:
    if args.key_file:
        return args.key_file.read_text().strip() or None
    return os.environ.get("CANOPY_IMPORT_API_KEY") or None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="+", type=Path, help="NDJSON file(s) to import")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--url", help="Squirrel's base URL, including its mount prefix: https://<host>/squirrel")
    target.add_argument(
        "--direct",
        action="store_true",
        help="Write through CANOPY_DATABASE_URL instead of the API (needs the canopy package)",
    )
    parser.add_argument("--facility", help="Facility slug to file every imported snapshot under")
    parser.add_argument("--dry-run", action="store_true", help="Parse and match against the PV registry; write nothing")
    parser.add_argument(
        "--batch-bytes",
        type=parse_size,
        default=DEFAULT_BATCH_BYTES,
        help="Largest request body to send, e.g. 16MiB (default). Must fit the proxy's and server's limits.",
    )
    parser.add_argument("--key-file", type=Path, help="Read the admin API key from this file instead of the env")
    parser.add_argument("--keep-going", action="store_true", help="Carry on with the next file after one fails")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    missing = [str(p) for p in args.files if not p.is_file()]
    if missing:
        parser.error("no such file(s): " + ", ".join(missing))

    api_key = None if args.direct else _read_api_key(args)
    if not args.direct and not api_key:
        parser.error("set CANOPY_IMPORT_API_KEY or pass --key-file")
    try:
        totals = asyncio.run(_run_direct_async(args)) if args.direct else run_http(args, api_key)
    except KeyboardInterrupt:
        # Batches already answered are committed; the one in flight is either committed
        # or rolled back whole, so a re-run picks up from wherever this stopped.
        print("\nInterrupted. Run the same command again to resume.", file=sys.stderr)
        return 130

    c = totals.counts
    label = "DRY RUN (nothing written)" if args.dry_run else "DONE"
    print(
        f"{label}: {c['imported']} snapshot(s) imported, {c['skippedExisting']} already present, "
        f"{c['invalid']} invalid line(s); {c['values']:,} value(s), {c['skippedValues']:,} unmatched"
    )
    if totals.failed_files:
        print("Failed: " + ", ".join(totals.failed_files) + " (re-run to resume)", file=sys.stderr)
    return 1 if totals.failed_files or c["invalid"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
