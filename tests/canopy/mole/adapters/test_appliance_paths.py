"""EpicsArchiverApplianceAdapter — where it sends each request.

A proxy in front of the Appliance may rename the retrieval servlet and serve the
management interface elsewhere; `extras.retrieval_path` and
`extras.management_url` name them.
"""

from pytest_httpx import HTTPXMock

from canopy.mole.config import ArchiverInstanceConfig
from canopy.mole.adapters.appliance import EpicsArchiverApplianceAdapter

BASE = "https://controls-web.example"


def _adapter(**extras: str) -> EpicsArchiverApplianceAdapter:
    cfg = ArchiverInstanceConfig(type="epics_archiver_appliance", url=BASE, extras=extras)
    return EpicsArchiverApplianceAdapter.from_config("test", cfg)


async def test_stock_paths_without_extras(httpx_mock: HTTPXMock):
    httpx_mock.add_response(json=[{"meta": {}, "data": []}])
    httpx_mock.add_response(text="")
    httpx_mock.add_response(json={})
    adapter = _adapter()
    try:
        await adapter.fetch_window("PV:TEST", t0_ns=0, t1_ns=1_000_000_000)
        await adapter.search("PV:.*", limit=10)
        await adapter.health()
    finally:
        await adapter.close()

    requests = httpx_mock.get_requests()
    assert [str(r.url.copy_with(query=None)) for r in requests] == [
        f"{BASE}/retrieval/data/getData.json",
        f"{BASE}/retrieval/bpl/searchForPVsRegex",
        f"{BASE}/mgmt/bpl/getApplianceInfo",
    ]


async def test_configured_retrieval_path_and_management_url(httpx_mock: HTTPXMock):
    httpx_mock.add_response(json=[{"meta": {}, "data": []}])
    httpx_mock.add_response(json=[{"meta": {}, "data": []}])
    httpx_mock.add_response(text="")
    httpx_mock.add_response(json={})
    adapter = _adapter(
        retrieval_path="archml_retrieval/",
        management_url="http://appliance.example:17665/mgmt/bpl/",
    )
    try:
        await adapter.fetch_window("PV:TEST", t0_ns=0, t1_ns=1_000_000_000)
        await adapter.fetch_binned(
            "PV:TEST", t0_ns=0, t1_ns=1_000_000_000, binning="time", target_buckets=None, bin_size_ns=1_000_000_000
        )
        await adapter.search("PV:.*", limit=10)
        health = await adapter.health()
    finally:
        await adapter.close()

    assert health.healthy
    requests = httpx_mock.get_requests()
    assert [str(r.url.copy_with(query=None)) for r in requests] == [
        f"{BASE}/archml_retrieval/data/getData.json",
        f"{BASE}/archml_retrieval/data/getData.json",
        f"{BASE}/archml_retrieval/bpl/searchForPVsRegex",
        "http://appliance.example:17665/mgmt/bpl/getApplianceInfo",
    ]
