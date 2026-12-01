"""Historical snapshot import from NDJSON.

``POST /snapshots`` captures *live* EPICS values, so it cannot load a snapshot taken
elsewhere. This service writes the ``snapshot`` + ``snapshot_value`` rows directly from
NDJSON — one JSON snapshot per line — reusing ``bulk_insert`` so the rows land exactly
as a live capture's would (COPY, pre-serialized JSONB).

PVs are matched to the existing registry by ``setpoint_address``; nothing here creates
PVs or tags. Values whose address is absent or unregistered are skipped and counted,
which keeps a partially-registered archive importable instead of failing.

Every snapshot gets a stable id — the line's own ``id`` if it carries one, otherwise a
UUIDv5 of the line's SHA-256 — and a snapshot whose id already exists is skipped. That
makes an import idempotent: a client that lost its connection mid-run re-sends the same
files and only the missing snapshots are written.

The caller owns the transaction (the ``get_session`` request dep, or ``session_scope``
in the offline script).
"""

from __future__ import annotations

import json
import uuid
import asyncio
import hashlib
from typing import Any
from datetime import UTC, date, datetime
from dataclasses import field, dataclass
from collections.abc import AsyncIterable, AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from canopy.squirrel.data.repositories import PvRepository, SnapshotRepository
from canopy.squirrel.services.bulk_insert import bulk_insert_snapshot_values

# Fixed namespace for ids derived from line content. Changing it would give every
# previously imported snapshot a new id, so a re-run would import duplicates.
IMPORT_NAMESPACE = uuid.UUID("5f0c6a3e-8a4b-4c1e-9a57-3b0f2d8e6c41")

# Imported snapshots are attributed to this author (plus the importing key's name) so
# they are distinguishable from live captures.
CREATED_BY_PREFIX = "Import"

# Caps the per-line issues echoed back in one result; the counts stay exact.
MAX_REPORTED_ISSUES = 100

_TITLE_MAX_LENGTH = 255  # squirrel.snapshot.title is String(255)


class InvalidImportLine(ValueError):
    """An NDJSON line that cannot become a snapshot; the message is the reason."""


@dataclass(frozen=True)
class ParsedSnapshot:
    """One NDJSON line, validated and matched against the PV registry."""

    id: str
    title: str
    description: str | None
    created_at: datetime
    rows: list[dict]
    skipped_values: int
    warning: str | None = None


@dataclass(frozen=True)
class LineIssue:
    line: int
    reason: str


@dataclass
class ImportStats:
    """Totals for one import call. ``line`` numbers are 1-based within its input."""

    imported: int = 0
    skipped_existing: int = 0
    invalid: int = 0
    values: int = 0
    skipped_values: int = 0
    invalid_lines: list[LineIssue] = field(default_factory=list)
    warnings: list[LineIssue] = field(default_factory=list)
    snapshot_ids: list[str] = field(default_factory=list)


def _report(issues: list[LineIssue], line: int, reason: str) -> None:
    if len(issues) < MAX_REPORTED_ISSUES:
        issues.append(LineIssue(line, reason))


def created_by_for(key_name: str) -> str:
    """The ``created_by`` recorded on snapshots imported with the named API key."""
    return f"{CREATED_BY_PREFIX} ({key_name})"[:255]


def normalize_datetime(value: Any) -> datetime | None:
    """Coerce a timestamp to an aware UTC datetime, or None if it isn't one.

    Naive timestamps are the common case in the react-squirrel archive
    (``2026-07-20T06:17:24``); they are read as UTC rather than local so an import
    is reproducible on any host.
    """
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, str):
        try:
            return normalize_datetime(datetime.fromisoformat(value))
        except ValueError:
            return None
    return None


def _int_or_none(value: Any) -> int | None:
    # status/severity are Integer columns; a string alarm name would fail the whole COPY.
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def build_value_row(snapshot_id: str, entry: Any, pv_ids: dict[str, str], captured_at: datetime) -> dict | None:
    """Map one ``values`` entry to a ``bulk_insert`` row dict, or None to skip it.

    ``status``/``severity``/``timestamp`` are read out of the setpoint blob when the
    source recorded them, falling back to the snapshot's own capture time.
    """
    if not isinstance(entry, dict):
        return None
    address = entry.get("setpoint_address")
    pv_id = pv_ids.get(address) if isinstance(address, str) else None
    if not pv_id:
        return None

    setpoint = entry.get("setpoint_value")
    readback = entry.get("readback_value")
    timestamp = captured_at
    status = severity = None
    if isinstance(setpoint, dict):
        status = _int_or_none(setpoint.get("status"))
        severity = _int_or_none(setpoint.get("severity"))
        timestamp = normalize_datetime(setpoint.get("timestamp")) or captured_at

    return {
        "snapshot_id": snapshot_id,
        "pv_id": pv_id,
        "pv_name": address,
        "setpoint_value": setpoint if isinstance(setpoint, dict) else None,
        "readback_value": readback if isinstance(readback, dict) else None,
        "status": status,
        "severity": severity,
        "timestamp": timestamp,
    }


def derive_snapshot_id(line: bytes) -> str:
    """The id of a line that carries none: a UUIDv5 of its content's SHA-256.

    Content rather than ``title`` + ``created_at``, so two distinct snapshots that
    share both can never collide and have one silently skipped.
    """
    return str(uuid.uuid5(IMPORT_NAMESPACE, hashlib.sha256(line.strip()).hexdigest()))


def parse_line(line: bytes, pv_ids: dict[str, str]) -> ParsedSnapshot:
    """Validate one NDJSON line and build its value rows.

    CPU-bound (JSON decode + hashing + row building) and free of I/O, so callers run
    it off the event loop.

    Raises
    ------
    InvalidImportLine
        When the line isn't a JSON object, or its ``title``, ``description``, ``id``
        or ``values`` are unusable.
    """
    try:
        payload = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidImportLine(f"invalid JSON ({exc})") from None
    if not isinstance(payload, dict):
        raise InvalidImportLine("not a JSON object")

    title = payload.get("title")
    if not isinstance(title, str) or not title:
        raise InvalidImportLine("no title")
    if len(title) > _TITLE_MAX_LENGTH:
        raise InvalidImportLine(f"title longer than {_TITLE_MAX_LENGTH} characters")
    description = payload.get("description")
    if description is not None and not isinstance(description, str):
        raise InvalidImportLine("description is not a string")
    values = payload.get("values") or []
    if not isinstance(values, list):
        raise InvalidImportLine("values is not a list")

    raw_id = payload.get("id")
    if raw_id is None:
        snapshot_id = derive_snapshot_id(line)
    else:
        try:
            snapshot_id = str(uuid.UUID(str(raw_id)))
        except ValueError:
            raise InvalidImportLine(f"id {raw_id!r} is not a UUID") from None

    warning = None
    created_at = normalize_datetime(payload.get("created_at"))
    if created_at is None:
        warning = "no usable created_at; recorded with the import time"
        created_at = datetime.now(UTC)

    rows = [row for entry in values if (row := build_value_row(snapshot_id, entry, pv_ids, created_at)) is not None]
    return ParsedSnapshot(
        id=snapshot_id,
        title=title,
        description=description,
        created_at=created_at,
        rows=rows,
        skipped_values=len(values) - len(rows),
        warning=warning,
    )


async def split_ndjson_lines(chunks: AsyncIterable[bytes]) -> AsyncIterator[bytes]:
    """Re-chunk a byte stream into lines, without the trailing newline.

    Yields every line, blank ones included, so the consumer's line numbers match the
    input's.
    """
    # Only the new chunk is searched for newlines, so a multi-megabyte line arriving in
    # small chunks stays linear rather than re-scanning everything buffered so far.
    pending = bytearray()
    async for chunk in chunks:
        start = 0
        while (end := chunk.find(b"\n", start)) != -1:
            pending += chunk[start:end]
            yield bytes(pending)
            pending.clear()
            start = end + 1
        pending += chunk[start:]
    if pending:
        yield bytes(pending)


class SnapshotImporter:
    """Writes NDJSON snapshots into the request's (or script's) transaction."""

    def __init__(self, session: AsyncSession):
        self.snapshot_repo = SnapshotRepository(session)
        self.pv_repo = PvRepository(session)
        self.session = session

    async def import_lines(
        self,
        lines: AsyncIterable[bytes],
        *,
        facility_id: str | None,
        created_by: str,
        dry_run: bool = False,
    ) -> ImportStats:
        """Import each non-blank line as one snapshot.

        Parameters
        ----------
        lines : AsyncIterable[bytes]
            NDJSON lines, blank ones included (they are skipped but numbered).
        facility_id : str | None
            The facility every imported snapshot is filed under; the caller has
            already checked the key may write it.
        created_by : str
            Recorded as each snapshot's author.
        dry_run : bool
            Parse, match and check for existing ids, but write nothing.

        Returns
        -------
        ImportStats
            Counts, plus the per-line problems (capped at ``MAX_REPORTED_ISSUES``).
        """
        stats = ImportStats()
        pv_ids = await self.pv_repo.get_setpoint_id_map()
        seen: set[str] = set()  # dry-run only: ids this call would already have written

        line_number = 0
        async for line in lines:
            line_number += 1
            if not line.strip():
                continue
            try:
                parsed = await asyncio.to_thread(parse_line, line, pv_ids)
            except InvalidImportLine as exc:
                stats.invalid += 1
                _report(stats.invalid_lines, line_number, str(exc))
                continue
            if parsed.warning:
                _report(stats.warnings, line_number, parsed.warning)

            if dry_run:
                is_new = parsed.id not in seen and not await self.snapshot_repo.existing_ids([parsed.id])
                seen.add(parsed.id)
            else:
                is_new = await self.snapshot_repo.create_if_absent(
                    snapshot_id=parsed.id,
                    title=parsed.title,
                    description=parsed.description,
                    created_by=created_by,
                    created_at=parsed.created_at,
                    facility_id=facility_id,
                )
            if not is_new:
                stats.skipped_existing += 1
                continue

            if not dry_run:
                await bulk_insert_snapshot_values(self.session, parsed.rows)
            stats.imported += 1
            stats.values += len(parsed.rows)
            stats.skipped_values += parsed.skipped_values
            stats.snapshot_ids.append(parsed.id)
        return stats
