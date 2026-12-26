from typing import Annotated

from fastapi import Path, Security, APIRouter

from canopy.contracts.pv import PVMeta, PVValue, CharArrayValue
from canopy.core.security import require_read_access, require_write_access
from canopy.hare.schemas.pv import PVWriteDTO, PVWriteResultDTO
from canopy.hare.dependencies import PVBrokerDep

router = APIRouter(prefix="/pvs", tags=["Hare / PVs"])


@router.get("/{pv:path}/describe", dependencies=[Security(require_read_access)])
async def describe_pv(
    pv: Annotated[str, Path(description="PV name; may carry a ca:// or pva:// prefix")],
    broker: PVBrokerDep,
) -> PVMeta:
    """Static metadata for a PV — value kind, units, precision, enum choices,
    display/control limits, and write access.

    These rarely change, so a client reads them once on connect to configure a
    display, the live value stream carries only the dynamic fields. Served from
    the broker's cache when the PV is actively monitored, else fetched on demand.
    """
    return await broker.get_describe(pv)


@router.get("/{pv:path}", dependencies=[Security(require_read_access)])
async def get_pv(
    pv: Annotated[str, Path(description="PV name; may carry a ca:// or pva:// prefix")],
    broker: PVBrokerDep,
) -> CharArrayValue | PVValue:
    """Current value of a PV.

    Returns the cached value if the PV is actively monitored, otherwise issues a
    one-shot read through the connector. The body is the payload the WebSocket
    carries in ``data``, so that of a Channel Access CHAR array has ``charArray: true``.
    """
    return await broker.get_value(pv)


@router.put("/{pv:path}", dependencies=[Security(require_write_access)])
async def put_pv(
    pv: Annotated[str, Path(description="PV name; may carry a ca:// or pva:// prefix")],
    body: PVWriteDTO,
    broker: PVBrokerDep,
) -> PVWriteResultDTO:
    """Write a value to a PV.

    With ``wait`` true (the default) the call
    blocks until the IOC processes the write, so a 200 means it landed; a failure
    or timeout raises `PVWriteFailed` (-> 502). ``binding``, ``origin`` and
    ``confirmed`` are passed on to the connector, which may use or ignore them.
    """
    origin = body.origin.model_dump() if body.origin is not None else None
    await broker.put(
        pv,
        body.value,
        wait=body.wait,
        timeout=body.timeout,
        binding=body.binding,
        origin=origin,
        confirmed=body.confirmed,
    )
    return PVWriteResultDTO(pv=pv)
