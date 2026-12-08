"""
Unit tests for the WADO-RS bulkdata route.

Tests cover:
- bulkdata_json_path / build_bulkdata_query (tag path validation, JSON path)
- DICOMwebDatabricksWrapper.retrieve_bulkdata (base64 decode, 400 / 404)
- dicomweb_wado_bulkdata (single part by default, multipart on request)
"""

# -- sys.path fix ----------------------------------------------------------
import sys
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
_GATEWAY_APP = str(Path(__file__).resolve().parents[2] / "apps" / "dicom-web-gateway")
if _GATEWAY_APP not in sys.path:
    sys.path.insert(0, _GATEWAY_APP)
# --------------------------------------------------------------------------

import base64

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from utils import wrapper
from utils.handlers import _wado
from utils.queries import build_bulkdata_query, bulkdata_json_path

_DATA = bytes(range(256)) * 64


class TestBulkdataQuery:
    def test_top_level_json_path(self):
        assert bulkdata_json_path("60003000") == "$['60003000'].InlineBinary"

    def test_nested_json_path(self):
        assert bulkdata_json_path("54000100/0/54001010") == (
            "$['54000100'].Value[0]['54001010'].InlineBinary"
        )

    def test_tag_path_keeps_stored_key_case(self):
        assert bulkdata_json_path("7fe00010") == "$['7fe00010'].InlineBinary"

    @pytest.mark.parametrize(
        "tag_path",
        [
            "",
            "6000300",
            "60003000/",
            "54000100/0",
            "54000100/x/54001010",
            "60003000'] OR 1=1 --",
            "../60003000",
            "60003000/0/../etc",
        ],
    )
    def test_rejects_invalid_tag_paths(self, tag_path):
        with pytest.raises(ValueError):
            bulkdata_json_path(tag_path)

    def test_all_values_are_bind_parameters(self):
        query, params = build_bulkdata_query(
            "main.pixels.object_catalog", "1.2", "1.2.3", "1.2.3.4", "60003000"
        )
        assert params == {
            "pixels_table": "main.pixels.object_catalog",
            "study_uid": "1.2",
            "series_uid": "1.2.3",
            "sop_uid": "1.2.3.4",
            "json_path": "$['60003000'].InlineBinary",
        }
        assert "60003000" not in query and "1.2.3.4" not in query
        assert "get_json_object(meta::string, %(json_path)s)" in query


class _FakeSqlWrapper:
    """Minimal stand-in exposing what ``retrieve_bulkdata`` uses."""

    retrieve_bulkdata = wrapper.DICOMwebDatabricksWrapper.retrieve_bulkdata

    def __init__(self, rows):
        self._table = "main.pixels.object_catalog"
        self._rows = rows
        self.queries = []

    def _query(self, sql, params=None):
        self.queries.append((sql, params))
        return self._rows


class TestRetrieveBulkdata:
    def test_decodes_inline_binary(self):
        fake = _FakeSqlWrapper([[base64.b64encode(_DATA).decode()]])
        assert fake.retrieve_bulkdata("1.2", "1.2.3", "1.2.3.4", "60003000") == _DATA
        assert fake.queries[0][1]["json_path"] == "$['60003000'].InlineBinary"

    @pytest.mark.parametrize("rows", [[], [[None]]])
    def test_missing_value_is_404(self, rows):
        with pytest.raises(HTTPException) as exc:
            _FakeSqlWrapper(rows).retrieve_bulkdata("1.2", "1.2.3", "1.2.3.4", "60003000")
        assert exc.value.status_code == 404

    def test_invalid_tag_path_is_400_without_query(self):
        fake = _FakeSqlWrapper([])
        with pytest.raises(HTTPException) as exc:
            fake.retrieve_bulkdata("1.2", "1.2.3", "1.2.3.4", "60003000' OR 1=1")
        assert exc.value.status_code == 400
        assert fake.queries == []


def _request(accept: str | None) -> Request:
    headers = [(b"accept", accept.encode())] if accept else []
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers})


class _FakeHandlerWrapper:
    def retrieve_bulkdata(self, study, series, sop, tag_path):
        return _DATA


class TestBulkdataHandler:
    def _response(self, monkeypatch, accept):
        monkeypatch.setattr(_wado, "get_dicomweb_wrapper", lambda request: _FakeHandlerWrapper())
        return _wado.dicomweb_wado_bulkdata(_request(accept), "1.2", "1.2.3", "1.2.3.4", "60003000")

    def test_single_part_by_default(self, monkeypatch):
        response = self._response(monkeypatch, None)
        assert response.media_type == "application/octet-stream"
        assert response.body == _DATA

    def test_single_part_for_octet_stream_accept(self, monkeypatch):
        response = self._response(monkeypatch, "application/octet-stream")
        assert response.body == _DATA

    def test_multipart_when_requested(self, monkeypatch):
        response = self._response(monkeypatch, 'multipart/related; type="application/octet-stream"')
        content_type = response.headers["content-type"]
        assert content_type.startswith("multipart/related; type=application/octet-stream")
        boundary = content_type.split("boundary=")[1]
        assert response.body == (
            f"--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n".encode()
            + _DATA
            + f"\r\n--{boundary}--\r\n".encode()
        )
