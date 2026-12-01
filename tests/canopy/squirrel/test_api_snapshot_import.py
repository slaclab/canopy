"""API tests for the admin-only ``POST /v1/_admin/snapshots/import`` endpoint."""

import json

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from canopy.core import security
from tests.conftest import ADMIN_HEADERS
from canopy.core.modules import WILDCARD
from canopy.core.security import APIKey
from canopy.squirrel.api.v1 import snapshot_import
from canopy.squirrel.config import SquirrelConfig, SnapshotImportConfig
from canopy.squirrel.data.models import Pv, Snapshot, SnapshotValue
from canopy.core.facilities.models import Facility
from tests.canopy.squirrel.conftest import READ_HEADERS, WRITE_HEADERS

URL = "/v1/_admin/snapshots/import"


def _line(title: str = "imported", **fields) -> str:
    payload = {
        "title": title,
        "created_at": "2026-07-20T06:17:24Z",
        "values": [{"setpoint_address": "IMPORT:PV:SP", "setpoint_value": {"value": 1.5}}],
    }
    payload.update(fields)
    return json.dumps(payload)


def _body(*lines: str) -> str:
    return "\n".join(lines) + "\n"


@pytest.fixture
def import_enabled(monkeypatch):
    def enable(*, max_batch_bytes: int = 1024 * 1024) -> None:
        config = SquirrelConfig(snapshot_import=SnapshotImportConfig(enabled=True, max_batch_bytes=max_batch_bytes))
        monkeypatch.setattr(snapshot_import, "get_squirrel_config", lambda: config)

    enable()
    return enable


@pytest.fixture
async def registered_pv(db_session: AsyncSession) -> Pv:
    pv = Pv(setpoint_address="IMPORT:PV:SP")
    db_session.add(pv)
    await db_session.commit()
    return pv


async def _count(session: AsyncSession, model) -> int:
    return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def test_disabled_endpoint_is_not_found(client: AsyncClient):
    r = await client.post(URL, headers=ADMIN_HEADERS, content=_body(_line()))
    assert r.status_code == 404
    # Even without a key: the opt-in guard runs before the key check.
    assert (await client.post(URL, content=_body(_line()))).status_code == 404


@pytest.mark.usefixtures("import_enabled")
@pytest.mark.parametrize("headers", [READ_HEADERS, WRITE_HEADERS])
async def test_non_admin_keys_are_refused(client: AsyncClient, headers: dict):
    r = await client.post(URL, headers=headers, content=_body(_line()))
    assert r.status_code == 403
    assert r.json()["code"] == "insufficient_admin_access"


@pytest.mark.usefixtures("import_enabled")
async def test_admin_imports_a_batch(client: AsyncClient, db_session: AsyncSession, registered_pv: Pv):
    r = await client.post(
        URL,
        headers=ADMIN_HEADERS,
        content=_body(_line("one"), "", "{oops", _line("two", values=[{"setpoint_address": "NOT:REGISTERED"}])),
    )

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["imported"] == 2
    assert body["invalid"] == 1
    assert body["values"] == 1
    assert body["skippedValues"] == 1
    assert body["dryRun"] is False
    assert [issue["line"] for issue in body["invalidLines"]] == [3]
    snapshot = await db_session.get(Snapshot, body["snapshotIds"][0])
    assert snapshot.title == "one"
    assert snapshot.created_by.startswith("Import (env:")  # env keys are named by their position
    assert snapshot.facility_id is None


@pytest.mark.usefixtures("import_enabled", "registered_pv")
async def test_resending_a_batch_skips_what_it_already_wrote(client: AsyncClient, db_session: AsyncSession):
    body = _body(_line("one"), _line("two"))
    await client.post(URL, headers=ADMIN_HEADERS, content=body)

    r = await client.post(URL, headers=ADMIN_HEADERS, content=body)

    assert (r.json()["imported"], r.json()["skippedExisting"]) == (0, 2)
    assert await _count(db_session, Snapshot) == 2
    assert await _count(db_session, SnapshotValue) == 2


@pytest.mark.usefixtures("import_enabled", "registered_pv")
async def test_dry_run_writes_nothing(client: AsyncClient, db_session: AsyncSession):
    r = await client.post(URL, headers=ADMIN_HEADERS, params={"dryRun": "true"}, content=_body(_line()))
    assert r.status_code == 200
    assert (r.json()["imported"], r.json()["dryRun"]) == (1, True)
    assert await _count(db_session, Snapshot) == 0


@pytest.mark.usefixtures("registered_pv")
async def test_oversized_batch_is_refused_whole(client: AsyncClient, db_session: AsyncSession, import_enabled):
    import_enabled(max_batch_bytes=len(_line()) + 10)
    r = await client.post(URL, headers=ADMIN_HEADERS, content=_body(_line("one"), _line("two")))
    assert r.status_code == 413
    assert r.json()["code"] == "import_batch_too_large"
    assert await _count(db_session, Snapshot) == 0


@pytest.mark.usefixtures("registered_pv")
async def test_body_over_the_cap_without_content_length_is_refused(
    client: AsyncClient, db_session: AsyncSession, import_enabled
):
    import_enabled(max_batch_bytes=len(_line()) + 10)

    async def chunked():
        yield _body(_line("one")).encode()
        yield _body(_line("two")).encode()

    r = await client.post(URL, headers=ADMIN_HEADERS, content=chunked())
    assert r.status_code == 413
    assert await _count(db_session, Snapshot) == 0


@pytest.mark.usefixtures("import_enabled", "registered_pv")
async def test_snapshots_are_filed_under_the_facility(client: AsyncClient, db_session: AsyncSession):
    facility = Facility(slug="lcls", name="LCLS")
    db_session.add(facility)
    await db_session.commit()

    r = await client.post(URL, headers=ADMIN_HEADERS, params={"facility": "lcls"}, content=_body(_line()))

    snapshot = await db_session.get(Snapshot, r.json()["snapshotIds"][0])
    assert snapshot.facility_id == facility.id


@pytest.mark.usefixtures("import_enabled")
async def test_unknown_facility_is_not_found(client: AsyncClient):
    r = await client.post(URL, headers=ADMIN_HEADERS, params={"facility": "nowhere"}, content=_body(_line()))
    assert r.status_code == 404
    assert r.json()["code"] == "facility_not_found"


async def test_endpoint_is_not_in_the_openapi_schema(client: AsyncClient):
    paths = (await client.get("/openapi.json")).json()["paths"]
    assert not [path for path in paths if "_admin" in path]


class _Registry:
    def __init__(self, keys: list[APIKey]) -> None:
        self.by_token = {k.token: k for k in keys}

    async def get(self, token: str) -> APIKey | None:
        return self.by_token.get(token)


@pytest.fixture
def scoped_admin_key():
    """An admin key whose data access is limited to ``lcls``."""
    previous = security._registry
    security.bind_key_registry(
        _Registry(
            [
                APIKey(
                    token="lcls-admin",
                    read=False,
                    write=False,
                    admin=True,
                    name="lcls-admin",
                    modules=frozenset({WILDCARD}),
                    facilities=frozenset({"lcls"}),
                )
            ]
        )
    )
    yield {"X-API-Key": "lcls-admin"}
    security._registry = previous


@pytest.mark.usefixtures("import_enabled", "registered_pv")
async def test_facility_scoped_admin_key_must_name_a_facility_it_holds(
    client: AsyncClient, db_session: AsyncSession, scoped_admin_key: dict
):
    db_session.add_all([Facility(slug="lcls", name="LCLS"), Facility(slug="facet", name="FACET")])
    await db_session.commit()

    unassigned = await client.post(URL, headers=scoped_admin_key, content=_body(_line()))
    elsewhere = await client.post(URL, headers=scoped_admin_key, params={"facility": "facet"}, content=_body(_line()))
    held = await client.post(URL, headers=scoped_admin_key, params={"facility": "lcls"}, content=_body(_line()))

    assert unassigned.status_code == 403
    assert elsewhere.status_code == 403
    assert held.status_code == 200, held.text
    snapshot = await db_session.get(Snapshot, held.json()["snapshotIds"][0])
    assert snapshot.created_by == "Import (lcls-admin)"
