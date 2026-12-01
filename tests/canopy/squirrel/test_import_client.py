"""The ``scripts/import_snapshots.py`` client: batch packing, retries, and a run end to end.

The script isn't part of the package, so it is loaded from its path.
"""

import sys
import json
import argparse
import importlib.util
from pathlib import Path

import httpx
import pytest
from pytest_httpx import HTTPXMock

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "import_snapshots.py"
_spec = importlib.util.spec_from_file_location("import_snapshots", _SCRIPT)
client_script = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = client_script  # dataclasses resolve string annotations through sys.modules
_spec.loader.exec_module(client_script)

URL = "http://canopy.test/squirrel" + client_script.ENDPOINT
RESULT = {"imported": 1, "skippedExisting": 0, "invalid": 0, "values": 3, "skippedValues": 0}


def _write(tmp_path: Path, lines: list[bytes]) -> Path:
    path = tmp_path / "snapshots.ndjson"
    path.write_bytes(b"\n".join(lines))
    return path


class TestIterBatches:
    def test_packs_whole_lines_under_the_limit(self, tmp_path: Path):
        path = _write(tmp_path, [b"a" * 4, b"b" * 4, b"c" * 4, b"d" * 4])  # 5 bytes each with newline

        batches = list(client_script.iter_batches(path, max_bytes=10))

        assert [b.body for b in batches] == [b"aaaa\nbbbb\n", b"cccc\ndddd\n"]
        assert [(b.first_line, b.line_count) for b in batches] == [(1, 2), (3, 2)]
        assert [b.end_offset for b in batches] == [10, path.stat().st_size]

    def test_an_oversized_line_goes_alone(self, tmp_path: Path):
        path = _write(tmp_path, [b"a", b"x" * 50, b"b"])
        bodies = [b.body for b in client_script.iter_batches(path, max_bytes=10)]
        assert bodies == [b"a\n", b"x" * 50 + b"\n", b"b\n"]


@pytest.mark.parametrize(("text", "size"), [("512", 512), ("16MiB", 16 * 1024**2), ("2k", 2048), ("1G", 1024**3)])
def test_parse_size(text: str, size: int):
    assert client_script.parse_size(text) == size


def test_parse_size_rejects_garbage():
    with pytest.raises(argparse.ArgumentTypeError):
        client_script.parse_size("lots")


class TestSendBatch:
    batch = client_script.Batch(body=b"{}\n", first_line=1, line_count=1, end_offset=3)

    def _send(self):
        with httpx.Client() as client:
            return client_script.send_batch(client, URL, self.batch, {}, sleep=lambda _: None)

    def test_retries_server_errors_then_succeeds(self, httpx_mock: HTTPXMock):
        httpx_mock.add_response(url=URL, status_code=503)
        httpx_mock.add_exception(httpx.ConnectError("refused"), url=URL)
        httpx_mock.add_response(url=URL, json=RESULT)

        assert self._send() == RESULT
        assert len(httpx_mock.get_requests()) == 3

    def test_gives_up_after_max_attempts(self, httpx_mock: HTTPXMock):
        httpx_mock.add_response(url=URL, status_code=502, is_reusable=True)
        with pytest.raises(client_script.ImportFailed, match="giving up"):
            self._send()
        assert len(httpx_mock.get_requests()) == client_script.MAX_ATTEMPTS

    @pytest.mark.parametrize(
        ("status", "message"),
        [(403, "HTTP 403"), (404, "ENABLED"), (413, "too large")],
    )
    def test_client_errors_stop_without_retrying(self, httpx_mock: HTTPXMock, status: int, message: str):
        httpx_mock.add_response(url=URL, status_code=status, json={"code": "x", "detail": "nope"})
        with pytest.raises(client_script.ImportFailed, match=message):
            self._send()
        assert len(httpx_mock.get_requests()) == 1


def test_main_sends_every_batch_and_maps_issues_to_file_lines(
    tmp_path: Path, httpx_mock: HTTPXMock, monkeypatch, capsys
):
    path = _write(tmp_path, [json.dumps({"title": str(i)}).encode() for i in range(4)])
    monkeypatch.setenv("CANOPY_IMPORT_API_KEY", "admin-token")
    httpx_mock.add_response(url=URL + "?facility=lcls", json=RESULT)
    httpx_mock.add_response(
        url=URL + "?facility=lcls",
        json=RESULT | {"invalid": 1, "invalidLines": [{"line": 2, "reason": "no title"}]},
    )

    code = client_script.main(
        ["--url", "http://canopy.test/squirrel/", "--facility", "lcls", "--batch-bytes", "30", str(path)]
    )

    assert code == 1  # an invalid line makes the run fail, after importing the rest
    requests = httpx_mock.get_requests()
    assert [r.headers["X-API-Key"] for r in requests] == ["admin-token", "admin-token"]
    assert b"".join(r.content for r in requests) == path.read_bytes() + b"\n"
    out, err = capsys.readouterr()
    assert f"{path}:4: invalid: no title" in err
    assert "2 snapshot(s) imported" in out


def test_main_requires_a_key(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CANOPY_IMPORT_API_KEY", raising=False)
    with pytest.raises(SystemExit):
        client_script.main(["--url", "http://canopy.test/squirrel", str(_write(tmp_path, [b"{}"]))])
