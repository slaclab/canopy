"""Admin-only historical snapshot import.

Not part of the public API: left out of the OpenAPI schema, gated on an ``admin`` key,
and answering 404 unless ``CANOPY_SQUIRREL__SNAPSHOT_IMPORT__ENABLED`` is set. The
``_admin`` prefix follows the ``_debug`` convention for internal routes.

The body is NDJSON, one snapshot per line, read as a stream rather than buffered.
``scripts/import_snapshots.py`` splits large files into batches under
``max_batch_bytes`` and sends them one request at a time. Each request is one
transaction, and an already-imported snapshot is skipped, so a failed batch can
simply be re-sent.
"""

from typing import Annotated
from collections.abc import AsyncIterator

from fastapi import Query, Depends, Request, APIRouter

from canopy.core.db import SessionDep
from canopy.core.errors import NotFound
from canopy.core.security import AdminKeyDep
from canopy.squirrel.config import get_squirrel_config
from canopy.squirrel.errors import ImportBatchTooLarge
from canopy.squirrel.dependencies import resolve_new_snapshot_facility
from canopy.squirrel.schemas.snapshot import ImportLineIssueDTO, SnapshotImportResultDTO
from canopy.squirrel.services.snapshot_import import (
    SnapshotImporter,
    created_by_for,
    split_ndjson_lines,
)


def _require_import_enabled() -> None:
    # Runs ahead of the key check (router dependencies resolve first), so a deployment
    # that hasn't opted in answers 404 whatever the caller holds.
    if not get_squirrel_config().snapshot_import.enabled:
        raise NotFound("Not Found")


router = APIRouter(
    prefix="/_admin/snapshots",
    tags=["Squirrel / Admin"],
    include_in_schema=False,
    dependencies=[Depends(_require_import_enabled)],
)


async def _capped_body(request: Request, max_bytes: int) -> AsyncIterator[bytes]:
    # Content-Length is checked first so a declared-oversized body is refused before any
    # of it is read; the running count is the backstop for a chunked or understated body.
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > max_bytes:
        raise ImportBatchTooLarge(f"Batch is {declared} bytes; limit is {max_bytes} bytes")
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > max_bytes:
            raise ImportBatchTooLarge(f"Batch exceeds the {max_bytes}-byte limit")
        yield chunk


@router.post("/import")
async def import_snapshots(
    request: Request,
    key: AdminKeyDep,
    session: SessionDep,
    facility: Annotated[
        str | None,
        Query(description="Facility slug every snapshot in the batch is filed under; 404 if unknown"),
    ] = None,
    dry_run: Annotated[
        bool,
        Query(alias="dryRun", description="Parse, match and check for existing snapshots, but write nothing"),
    ] = False,
) -> SnapshotImportResultDTO:
    """Import an NDJSON batch of historical snapshots.

    Raises
    ------
    NotFound
        When the endpoint is not enabled.
    FacilityNotFound
        When ``facility`` names a slug that doesn't exist.
    InsufficientFacilityAccess
        When a facility-restricted key names no facility, or one outside its grant.
    ImportBatchTooLarge
        When the body exceeds ``max_batch_bytes``; nothing from the batch is written.
    """
    facility_id = await resolve_new_snapshot_facility(facility, key)
    max_bytes = get_squirrel_config().snapshot_import.max_batch_bytes
    stats = await SnapshotImporter(session).import_lines(
        split_ndjson_lines(_capped_body(request, max_bytes)),
        facility_id=facility_id,
        created_by=created_by_for(key.name),
        dry_run=dry_run,
    )
    return SnapshotImportResultDTO(
        imported=stats.imported,
        skipped_existing=stats.skipped_existing,
        invalid=stats.invalid,
        values=stats.values,
        skipped_values=stats.skipped_values,
        dry_run=dry_run,
        invalid_lines=[ImportLineIssueDTO(line=i.line, reason=i.reason) for i in stats.invalid_lines],
        warnings=[ImportLineIssueDTO(line=i.line, reason=i.reason) for i in stats.warnings],
        snapshot_ids=stats.snapshot_ids,
    )
