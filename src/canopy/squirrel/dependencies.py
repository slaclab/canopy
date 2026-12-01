"""Typed ``Annotated[..., Depends(...)]`` aliases for Squirrel's API layer.

Each service is built per request from the shared ``canopy.core.db.SessionDep``.
``SnapshotService`` is constructed without an ``EpicsIO``: the read endpoints never touch
EPICS (snapshot create/restore run in the worker, which injects the connector).

The PV and snapshot factories also take the calling key's facility grant, resolved to an
id set by ``get_facility_scope`` below — the single chokepoint, so no route can forget it.
``None`` means unrestricted, which is what a service built anywhere else (the Arq worker)
gets by default: the worker acts on a request the route already authorized.
"""

from typing import Annotated

from fastapi import Depends

from canopy.core.db import SessionDep
from canopy.core.errors import FacilityNotFound, InsufficientFacilityAccess
from canopy.core.security import APIKey, APIKeyDep
from canopy.core.facilities import gateway as facilities_gateway
from canopy.squirrel.services.pv_service import PvService
from canopy.squirrel.services.tag_service import TagService
from canopy.squirrel.services.snapshot_service import SnapshotService


async def get_facility_scope(key: APIKeyDep) -> set[str] | None:
    return await facilities_gateway.resolve_key_facility_scope(key.facilities)


async def resolve_new_snapshot_facility(slug: str | None, key: APIKey) -> str | None:
    """The facility id a key may file a *new* snapshot under, for live capture and import.

    Parameters
    ----------
    slug : str | None
        The requested facility slug; None for an unassigned snapshot.
    key : APIKey
        The calling key.

    Returns
    -------
    str | None
        The facility's id, or None for an unassigned snapshot.

    Raises
    ------
    FacilityNotFound
        When ``slug`` names no facility.
    InsufficientFacilityAccess
        When a facility-restricted key names no facility, or one outside its grant.
    """
    facility_id = None
    if slug is not None:
        facility_id = await facilities_gateway.id_by_slug(slug)
        if facility_id is None:
            raise FacilityNotFound(f"Facility '{slug}' not found")

    key_scope = await facilities_gateway.resolve_key_facility_scope(key.facilities)
    if key_scope is not None:
        # A facility-restricted key must name a facility it holds. Unlike mutating an
        # existing unassigned row, minting a *new* unscoped snapshot is refused — it
        # would create data the key could not otherwise have reached.
        if facility_id is None:
            raise InsufficientFacilityAccess("API key is scoped to specific facilities; 'facility' is required")
        if facility_id not in key_scope:
            raise InsufficientFacilityAccess(f"API key is not scoped to facility: {slug}")
    return facility_id


# FastAPI caches a dependency's result per request by default, so a route pulling in
# both PvServiceDep and SnapshotServiceDep still resolves the grant once, not twice.
FacilityScopeDep = Annotated[set[str] | None, Depends(get_facility_scope)]


async def get_snapshot_service(session: SessionDep, scope: FacilityScopeDep) -> SnapshotService:
    return SnapshotService(session, facility_scope=scope)


async def get_pv_service(session: SessionDep, scope: FacilityScopeDep) -> PvService:
    return PvService(session, facility_scope=scope)


def get_tag_service(session: SessionDep) -> TagService:
    # Tags carry no facility linkage in the schema, so there is nothing to scope.
    return TagService(session)


SnapshotServiceDep = Annotated[SnapshotService, Depends(get_snapshot_service)]
PvServiceDep = Annotated[PvService, Depends(get_pv_service)]
TagServiceDep = Annotated[TagService, Depends(get_tag_service)]
