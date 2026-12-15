"""
Unit tests for the NIfTI overlay table resolution (``utils/nifti_config.py``).

These tests need no Databricks workspace. ``nifti_config.py`` is loaded by file
path so the gateway's handlers package (which pulls in the gateway's full
dependency set, and connects to Lakebase at import time when Lakebase settings
are present) is never imported. The table-name rule is read from
``utils/sql_client.py`` without importing it, so the tests follow the gateway's
real validation.
"""

import ast
import importlib.util
import pathlib
import re

import pytest

_GATEWAY_UTILS = pathlib.Path(__file__).parents[2] / "apps" / "dicom-web-gateway" / "utils"

_spec = importlib.util.spec_from_file_location("nifti_config", _GATEWAY_UTILS / "nifti_config.py")
nifti_config = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nifti_config)


def _gateway_table_name_pattern() -> "re.Pattern[str]":
    """Return ``_TABLE_NAME_RE`` from ``sql_client.py`` without importing the module."""
    tree = ast.parse((_GATEWAY_UTILS / "sql_client.py").read_text())
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(getattr(t, "id", None) == "_TABLE_NAME_RE" for t in node.targets)
            and isinstance(node.value, ast.Call)
        ):
            return re.compile(ast.literal_eval(node.value.args[0]))
    raise AssertionError("_TABLE_NAME_RE not found in sql_client.py")


_TABLE_NAME_RE = _gateway_table_name_pattern()


def is_valid(name: str) -> bool:
    return bool(_TABLE_NAME_RE.match(name))


DEFAULT_TABLE = "main.pixels.object_catalog"
DERIVED = "main.pixels.nifti_segmentations"
OTHER_TABLE = "other.imaging.object_catalog"
OTHER_DERIVED = "other.imaging.nifti_segmentations"
CUSTOM = "main.pixels.my_masks"


def resolve(cookie, pixels, setting):
    return nifti_config.resolve_nifti_table(cookie, pixels, setting, is_valid).table


@pytest.mark.parametrize(
    "cookie, pixels, setting, expected",
    [
        # Gateways deployed before NIFTI_SEGMENTATION_TABLE existed: unchanged.
        ("", DEFAULT_TABLE, None, DERIVED),
        # The documented off switch works, whatever else is set.
        ("", DEFAULT_TABLE, "", None),
        ("", DEFAULT_TABLE, "   ", None),
        (OTHER_TABLE, DEFAULT_TABLE, "", None),
        (DEFAULT_TABLE, DEFAULT_TABLE, "", None),
        # A custom table name is honored.
        ("", DEFAULT_TABLE, CUSTOM, CUSTOM),
        # A cookie for the default table doesn't override the custom name.
        (DEFAULT_TABLE, DEFAULT_TABLE, CUSTOM, CUSTOM),
        # Same table written differently (case, backticks) still counts as the default.
        ("MAIN.Pixels.Object_Catalog", DEFAULT_TABLE, CUSTOM, CUSTOM),
        ("`main`.`pixels`.`object_catalog`", DEFAULT_TABLE, CUSTOM, CUSTOM),
        # A cookie for another table (multi-table mode) gets that table's overlays.
        (OTHER_TABLE, DEFAULT_TABLE, CUSTOM, OTHER_DERIVED),
        (OTHER_TABLE, DEFAULT_TABLE, None, OTHER_DERIVED),
        # Invalid values are skipped.
        ("not a table", DEFAULT_TABLE, CUSTOM, CUSTOM),
        ("not a table", DEFAULT_TABLE, None, DERIVED),
        ("", DEFAULT_TABLE, "{NIFTI_SEGMENTATION_TABLE}", DERIVED),
        ("", DEFAULT_TABLE, "x.y.z; DROP TABLE t", DERIVED),
        # Nothing usable configured: disabled.
        ("", "", None, None),
        ("not a table", "", None, None),
    ],
)
def test_resolve_nifti_table(cookie, pixels, setting, expected):
    assert resolve(cookie, pixels, setting) == expected


def test_disabled_result_explains_why():
    result = nifti_config.resolve_nifti_table("", DEFAULT_TABLE, "", is_valid)
    assert result.table is None
    assert "empty" in result.reason


def _legacy_resolve(cookie, pixels, setting):
    """The pre-fix ``_resolve_table`` logic, used to prove default installs are unchanged."""
    for candidate in (cookie.strip(), pixels.strip()):
        if candidate and is_valid(candidate):
            return nifti_config.derive_nifti_table(candidate)
    return (setting or "").strip() or None


@pytest.mark.parametrize("cookie", ["", DEFAULT_TABLE, OTHER_TABLE, "not a table"])
def test_default_install_behaves_as_before(cookie):
    # The installer sets NIFTI_SEGMENTATION_TABLE to the bundle default, which is the
    # derived name, so every cookie case must resolve exactly as the old code did.
    assert resolve(cookie, DEFAULT_TABLE, DERIVED) == _legacy_resolve(
        cookie, DEFAULT_TABLE, DERIVED
    )


def test_derive_nifti_table():
    assert nifti_config.derive_nifti_table("a.b.c") == "a.b.nifti_segmentations"
