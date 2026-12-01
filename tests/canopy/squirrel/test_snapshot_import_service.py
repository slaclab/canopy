"""Snapshot import: NDJSON line parsing, and ``SnapshotImporter`` against the test database."""

import json
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from canopy.squirrel.data.models import Pv, Snapshot, SnapshotValue
from canopy.core.facilities.models import Facility
from canopy.squirrel.services.snapshot_import import (
    SnapshotImporter,
    InvalidImportLine,
    parse_line,
    created_by_for,
    derive_snapshot_id,
    split_ndjson_lines,
)

PV_IDS = {"QUAD:IN20:831:EDES": "00000000-0000-0000-0000-000000000001"}


def _line(**fields) -> bytes:
    payload = {
        "title": "NC last SCORE",
        "created_at": "2026-07-20T06:17:24",
        "values": [
            {
                "setpoint_address": "QUAD:IN20:831:EDES",
                "setpoint_value": {"value": 6e-3, "status": 0, "severity": 0},
                "readback_value": {"value": 5.9e-3},
            }
        ],
    }
    payload.update(fields)
    return json.dumps(payload).encode()


async def _aiter(items):
    for item in items:
        yield item


class TestParseLine:
    def test_builds_rows_for_registered_setpoints(self):
        parsed = parse_line(_line(), PV_IDS)
        assert parsed.title == "NC last SCORE"
        assert parsed.created_at == datetime(2026, 7, 20, 6, 17, 24, tzinfo=UTC)  # naive read as UTC
        assert parsed.skipped_values == 0
        [row] = parsed.rows
        assert row["pv_id"] == PV_IDS["QUAD:IN20:831:EDES"]
        assert row["snapshot_id"] == parsed.id
        assert row["status"] == 0
        assert row["readback_value"] == {"value": 5.9e-3}
        assert row["timestamp"] == parsed.created_at  # the blob has no timestamp of its own

    def test_skips_unregistered_missing_and_malformed_values(self):
        values = [
            {"setpoint_address": "NOT:REGISTERED"},
            {"readback_address": "ONLY:A:READBACK"},
            "not an object",
            {"setpoint_address": "QUAD:IN20:831:EDES"},
        ]
        parsed = parse_line(_line(values=values), PV_IDS)
        assert len(parsed.rows) == 1
        assert parsed.skipped_values == 3

    def test_string_alarm_fields_are_dropped_rather_than_breaking_the_copy(self):
        values = [{"setpoint_address": "QUAD:IN20:831:EDES", "setpoint_value": {"status": "NO_ALARM", "severity": 0}}]
        [row] = parse_line(_line(values=values), PV_IDS).rows
        assert row["status"] is None
        assert row["severity"] == 0

    def test_value_timestamp_overrides_capture_time(self):
        values = [{"setpoint_address": "QUAD:IN20:831:EDES", "setpoint_value": {"timestamp": "2026-07-20T06:00:00Z"}}]
        [row] = parse_line(_line(values=values), PV_IDS).rows
        assert row["timestamp"] == datetime(2026, 7, 20, 6, 0, tzinfo=UTC)

    def test_explicit_id_is_kept(self):
        snapshot_id = str(uuid.uuid4())
        assert parse_line(_line(id=snapshot_id), PV_IDS).id == snapshot_id

    def test_derived_id_is_stable_and_content_specific(self):
        assert parse_line(_line(), PV_IDS).id == parse_line(_line(), PV_IDS).id == derive_snapshot_id(_line())
        assert parse_line(_line(description="other"), PV_IDS).id != parse_line(_line(), PV_IDS).id
        # Surrounding whitespace (e.g. a CRLF line ending) doesn't change the id.
        assert derive_snapshot_id(_line() + b"\r") == derive_snapshot_id(_line())

    def test_missing_created_at_warns_and_uses_now(self):
        parsed = parse_line(_line(created_at=None), PV_IDS)
        assert parsed.warning
        assert (datetime.now(UTC) - parsed.created_at).total_seconds() < 60

    @pytest.mark.parametrize(
        ("line", "reason"),
        [
            (b"{not json", "invalid JSON"),
            (b"[1, 2]", "not a JSON object"),
            (_line(title=""), "no title"),
            (_line(title="x" * 256), "title longer"),
            (_line(description=5), "description"),
            (_line(values={"a": 1}), "values"),
            (_line(id="nope"), "not a UUID"),
        ],
    )
    def test_rejects_unusable_lines(self, line, reason):
        with pytest.raises(InvalidImportLine, match=reason):
            parse_line(line, PV_IDS)


async def test_split_ndjson_lines_rejoins_lines_across_chunks():
    chunks = [b'{"a"', b": 1}\n\n", b'{"b": 2}\n{"c"', b": 3}"]
    assert [line async for line in split_ndjson_lines(_aiter(chunks))] == [b'{"a": 1}', b"", b'{"b": 2}', b'{"c": 3}']


# --- SnapshotImporter against the database --- #


@pytest.fixture
async def registered_pv(db_session: AsyncSession) -> Pv:
    pv = Pv(setpoint_address="QUAD:IN20:831:EDES", readback_address="QUAD:IN20:831:EACT")
    db_session.add(pv)
    await db_session.commit()
    return pv


async def _import(session: AsyncSession, lines: list[bytes], **kwargs):
    kwargs.setdefault("facility_id", None)
    kwargs.setdefault("created_by", created_by_for("test"))
    stats = await SnapshotImporter(session).import_lines(_aiter(lines), **kwargs)
    await session.commit()
    return stats


async def _count(session: AsyncSession, model) -> int:
    return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def test_import_writes_snapshot_and_values(db_session: AsyncSession, registered_pv: Pv):
    facility = Facility(slug="lcls", name="LCLS")
    db_session.add(facility)
    await db_session.commit()

    stats = await _import(db_session, [_line()], facility_id=facility.id)

    assert (stats.imported, stats.values, stats.skipped_existing) == (1, 1, 0)
    snapshot = await db_session.get(Snapshot, stats.snapshot_ids[0])
    assert snapshot.created_at == datetime(2026, 7, 20, 6, 17, 24, tzinfo=UTC)
    assert snapshot.facility_id == facility.id
    assert snapshot.created_by == "Import (test)"
    [value] = (await db_session.execute(select(SnapshotValue))).scalars().all()
    assert value.pv_id == registered_pv.id
    assert value.setpoint_value == {"value": 6e-3, "status": 0, "severity": 0}


async def test_reimport_skips_existing_snapshots(db_session: AsyncSession, registered_pv: Pv):
    lines = [_line(), _line(title="second")]
    await _import(db_session, lines)

    stats = await _import(db_session, lines)

    assert (stats.imported, stats.skipped_existing) == (0, 2)
    assert await _count(db_session, Snapshot) == 2
    assert await _count(db_session, SnapshotValue) == 2


async def test_duplicate_line_within_one_call_is_imported_once(db_session: AsyncSession, registered_pv: Pv):
    stats = await _import(db_session, [_line(), _line()])
    assert (stats.imported, stats.skipped_existing) == (1, 1)
    assert await _count(db_session, SnapshotValue) == 1


async def test_dry_run_writes_nothing_but_reports_existing(db_session: AsyncSession, registered_pv: Pv):
    await _import(db_session, [_line()])

    stats = await _import(db_session, [_line(), _line(title="new"), _line(title="new")], dry_run=True)

    assert (stats.imported, stats.skipped_existing, stats.values) == (1, 2, 1)
    assert await _count(db_session, Snapshot) == 1


async def test_invalid_lines_are_reported_and_the_rest_imported(db_session: AsyncSession, registered_pv: Pv):
    stats = await _import(db_session, [_line(), b"", b"{bad", _line(created_at=None)])

    assert (stats.imported, stats.invalid) == (2, 1)
    assert [(i.line, i.reason.split(" ")[0]) for i in stats.invalid_lines] == [(3, "invalid")]
    assert [i.line for i in stats.warnings] == [4]
