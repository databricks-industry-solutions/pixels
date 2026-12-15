"""
Unit tests for WADO-RS metadata slimming.

Tests cover:
- filter_dicom_json (non-DICOM keys, oversized InlineBinary -> BulkDataURI at any depth)
- _stream_metadata_array (valid JSON array, batched chunks, row stream closed)
- BulkDataURIs relative to the request level (series vs study)
- unsafe SOP / Series UIDs keep values inline (no JSON or URI injection)
- series/study metadata queries (warehouse-side BulkDataURI expression)
"""

# -- sys.path fix ----------------------------------------------------------
# ``tests/dbx/`` shadows the top-level ``dbx`` namespace package.  Insert
# the project root *before* pytest prepends the test directory so that
# ``import dbx.pixels…`` resolves to the real package.
import sys
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
# Add dicom-web-gateway app to path for utils imports
_GATEWAY_APP = str(Path(__file__).resolve().parents[2] / "apps" / "dicom-web-gateway")
if _GATEWAY_APP not in sys.path:
    sys.path.insert(0, _GATEWAY_APP)
# --------------------------------------------------------------------------

import json

import pytest
from utils import wrapper
from utils.dicom_tags import BULKDATA_UID_PATTERN, filter_dicom_json
from utils.queries import (
    METADATA_INLINE_BINARY_MAX,
    build_series_metadata_query,
    build_study_metadata_query,
)

_BIG = "A" * 10_000
_SMALL = "AAAA"


def _meta(**extra):
    obj = {
        "00080018": {"vr": "UI", "Value": ["1.2.3"]},
        "200D3CF4": {"vr": "OB", "InlineBinary": _BIG},
        "00091001": {"vr": "OB", "InlineBinary": _SMALL},
        "00880200": {
            "vr": "SQ",
            "Value": [{"7FE00010": {"vr": "OW", "InlineBinary": _BIG}}],
        },
        "file_size": 123,
    }
    obj.update(extra)
    return json.dumps(obj)


class TestFilterDicomJson:
    def test_drops_non_dicom_keys(self):
        out = json.loads(filter_dicom_json(_meta()))
        assert "file_size" not in out
        assert out["00080018"] == {"vr": "UI", "Value": ["1.2.3"]}

    def test_without_max_keeps_inline_binary(self):
        out = json.loads(filter_dicom_json(_meta()))
        assert out["200D3CF4"]["InlineBinary"] == _BIG

    def test_large_inline_binary_becomes_bulkdata_uri(self):
        out = json.loads(filter_dicom_json(_meta(), inline_binary_max=4096))
        assert out["200D3CF4"] == {
            "vr": "OB",
            "BulkDataURI": "instances/1.2.3/bulkdata/200D3CF4",
        }
        assert out["00091001"]["InlineBinary"] == _SMALL

    def test_standard_rendering_elements_become_bulkdata_uri(self):
        raw = _meta(
            **{
                "60003000": {"vr": "OW", "InlineBinary": _BIG},
                "00420011": {"vr": "OB", "InlineBinary": _BIG},
            }
        )
        out = json.loads(filter_dicom_json(raw, inline_binary_max=4096))
        assert out["60003000"]["BulkDataURI"] == "instances/1.2.3/bulkdata/60003000"
        assert out["00420011"]["BulkDataURI"] == "instances/1.2.3/bulkdata/00420011"
        assert "InlineBinary" not in out["60003000"]

    def test_nested_inline_binary_gets_path_uri(self):
        raw = _meta(
            **{
                "54000100": {
                    "vr": "SQ",
                    "Value": [
                        {"003A0005": {"vr": "US", "Value": [12]}},
                        {"54001010": {"vr": "OW", "InlineBinary": _BIG}},
                    ],
                }
            }
        )
        out = json.loads(filter_dicom_json(raw, inline_binary_max=4096))
        assert out["54000100"]["Value"][0] == {"003A0005": {"vr": "US", "Value": [12]}}
        assert out["54000100"]["Value"][1]["54001010"] == {
            "vr": "OW",
            "BulkDataURI": "instances/1.2.3/bulkdata/54000100/1/54001010",
        }
        assert out["00880200"]["Value"][0]["7FE00010"]["BulkDataURI"] == (
            "instances/1.2.3/bulkdata/00880200/0/7FE00010"
        )

    def test_palette_lut_data_stays_inline(self):
        raw = _meta(**{"00281201": {"vr": "OW", "InlineBinary": _BIG}})
        out = json.loads(filter_dicom_json(raw, inline_binary_max=4096))
        assert out["00281201"] == {"vr": "OW", "InlineBinary": _BIG}

    def test_without_sop_uid_keeps_inline_binary(self):
        obj = json.loads(_meta())
        del obj["00080018"]
        out = json.loads(filter_dicom_json(json.dumps(obj), inline_binary_max=4096))
        assert out["200D3CF4"]["InlineBinary"] == _BIG

    @pytest.mark.parametrize(
        "sop",
        [
            '1.2"}, "X": {"BulkDataURI": "https://evil.example/x',
            "1.2/../../x",
            "1.2?x=1",
            "1.2#x",
            "",
            "9" * 65,
        ],
    )
    def test_unsafe_sop_uid_keeps_inline_binary(self, sop):
        raw = _meta(**{"00080018": {"vr": "UI", "Value": [sop]}})
        out = json.loads(filter_dicom_json(raw, inline_binary_max=4096))
        assert out["200D3CF4"]["InlineBinary"] == _BIG
        assert not [k for k, v in out.items() if "BulkDataURI" in v]
        assert out["00080018"]["Value"] == [sop]
        assert "X" not in out

    def test_study_level_uri_is_relative_to_study(self):
        raw = _meta(**{"0020000E": {"vr": "UI", "Value": ["1.2.9"]}})
        out = json.loads(filter_dicom_json(raw, inline_binary_max=4096, relative_to="study"))
        assert out["200D3CF4"]["BulkDataURI"] == ("series/1.2.9/instances/1.2.3/bulkdata/200D3CF4")
        assert out["00880200"]["Value"][0]["7FE00010"]["BulkDataURI"] == (
            "series/1.2.9/instances/1.2.3/bulkdata/00880200/0/7FE00010"
        )

    @pytest.mark.parametrize("series", [None, "1.2/x", '1.2"'])
    def test_study_level_without_safe_series_uid_keeps_inline_binary(self, series):
        extra = {} if series is None else {"0020000E": {"vr": "UI", "Value": [series]}}
        raw = _meta(**extra)
        out = json.loads(filter_dicom_json(raw, inline_binary_max=4096, relative_to="study"))
        assert out["200D3CF4"]["InlineBinary"] == _BIG


class _RowStream:
    """Iterator standing in for the SQL client's row generator."""

    def __init__(self, rows):
        self._rows = iter(rows)
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._rows)

    def close(self):
        self.closed = True


class TestStreamMetadataArray:
    def _rows(self, n):
        return [[json.dumps({"00080018": {"vr": "UI", "Value": [str(i)]}})] for i in range(n)]

    def test_valid_json_array_in_batched_chunks(self):
        rows = self._rows(150)
        stream = _RowStream(rows[1:])
        chunks = list(wrapper._stream_metadata_array(rows[0], stream, "metadata"))

        body = json.loads("".join(chunks))
        assert [o["00080018"]["Value"][0] for o in body] == [str(i) for i in range(150)]
        # 150 instances at 64 per chunk -> 2 full chunks + remainder
        assert len(chunks) == 3
        assert stream.closed

    def test_study_level_passes_relative_to(self):
        meta = {
            "00080018": {"vr": "UI", "Value": ["1.2.3"]},
            "0020000E": {"vr": "UI", "Value": ["1.2.9"]},
            "00420011": {"vr": "OB", "InlineBinary": "A" * (METADATA_INLINE_BINARY_MAX + 1)},
        }
        stream = _RowStream([])
        body = json.loads(
            "".join(
                wrapper._stream_metadata_array(
                    [json.dumps(meta)], stream, "study metadata", "study"
                )
            )
        )
        assert body[0]["00420011"]["BulkDataURI"] == (
            "series/1.2.9/instances/1.2.3/bulkdata/00420011"
        )

    def test_closes_row_stream_when_aborted(self):
        rows = self._rows(200)
        stream = _RowStream(rows[1:])
        gen = wrapper._stream_metadata_array(rows[0], stream, "metadata")
        next(gen)
        gen.close()
        assert stream.closed


class TestMetadataQueries:
    def test_series_query_slims_on_warehouse(self):
        query, params = build_series_metadata_query("main.pixels.object_catalog", "1.2", "1.2.3")
        assert "from_json(meta::string, 'map<string,string>')" in query
        assert f"length(e.value) > {METADATA_INLINE_BINARY_MAX}" in query
        assert "'1.2'" not in query and "'1.2.3'" not in query
        assert params == {
            "pixels_table": "main.pixels.object_catalog",
            "study_uid": "1.2",
            "series_uid": "1.2.3",
        }

    def test_query_emits_bulkdata_uri_and_falls_back_to_raw_meta(self):
        query, _ = build_series_metadata_query("main.pixels.object_catalog", "1.2", "1.2.3")
        assert "'BulkDataURI', concat('instances/', meta:['00080018']" in query
        assert "'/bulkdata/'" in query
        assert "'00281201'" in query  # palette LUT data stays inline
        assert "coalesce(concat(" in query
        assert "meta::string) AS meta" in query

    def test_study_query_slims_on_warehouse(self):
        query, _ = build_study_metadata_query("main.pixels.object_catalog", "1.2")
        assert "from_json(meta::string, 'map<string,string>')" in query

    def test_replacement_is_escaped_and_uids_validated(self):
        # The UIDs and VR come from the DICOM file: build the element with
        # to_json (escapes them) and only when the UIDs are plain DICOM UIDs.
        query, _ = build_series_metadata_query("main.pixels.object_catalog", "1.2", "1.2.3")
        assert "to_json(named_struct(" in query
        assert f"meta:['00080018'].Value[0]::string RLIKE '{BULKDATA_UID_PATTERN}'" in query
        assert '"BulkDataURI":"' not in query

    def test_study_query_uris_are_relative_to_study(self):
        query, _ = build_study_metadata_query("main.pixels.object_catalog", "1.2")
        assert "concat('series/', meta:['0020000E'].Value[0]::string, '/instances/'" in query
        assert f"meta:['0020000E'].Value[0]::string RLIKE '{BULKDATA_UID_PATTERN}'" in query

    @pytest.mark.parametrize(
        "query, params",
        [
            build_series_metadata_query("main.pixels.object_catalog", "1.2", "1.2.3"),
            build_study_metadata_query("main.pixels.object_catalog", "1.2"),
        ],
    )
    def test_query_has_no_stray_percent(self, query, params):
        # pyformat parameters: a bare '%' would break bind-parameter substitution.
        assert (query % {k: "x" for k in params}).count("%") == 0
