"""
Unit tests for the NIfTI overlay table resolution (``utils/nifti_config.py``).

These tests need no Databricks workspace. They put the gateway app on ``sys.path``
and import ``utils.nifti_config`` and ``utils.identifiers`` (the same way the
gateway's other tests import ``utils.dicom_io``). That runs ``utils/__init__.py``,
which imports ``dbx.pixels.logging`` from the dev install, but never the handlers
package, which pulls in the gateway's SQL, SDK and web dependencies and connects
to Lakebase at import time when Lakebase settings are present.
"""

import logging
import pathlib
import sys

import pytest

_GATEWAY_APP = str(pathlib.Path(__file__).parents[2] / "apps" / "dicom-web-gateway")
if _GATEWAY_APP not in sys.path:
    sys.path.insert(0, _GATEWAY_APP)

from utils import identifiers, nifti_config  # noqa: E402

DEFAULT_TABLE = "main.pixels.object_catalog"
DERIVED = "main.pixels.nifti_segmentations"
OTHER_TABLE = "other.imaging.object_catalog"
OTHER_DERIVED = "other.imaging.nifti_segmentations"
CUSTOM = "main.pixels.my_masks"
CUSTOM_TABLE = "x.y.object_catalog"  # an install that overrides `table` only
AUTO = nifti_config.AUTO
NIFTI = nifti_config.NIFTI_SETTING
PIXELS = nifti_config.PIXELS_TABLE_SETTING
COOKIE = nifti_config.COOKIE


def resolve(cookie, pixels, setting):
    return nifti_config.resolve_nifti_table(cookie, pixels, setting).table


# ---------------------------------------------------------------------------
# Precedence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cookie, pixels, setting, expected",
    [
        # Gateways deployed before NIFTI_SEGMENTATION_TABLE existed: unchanged.
        ("", DEFAULT_TABLE, None, DERIVED),
        # "auto" (the bundle default) means the same as not set.
        ("", DEFAULT_TABLE, AUTO, DERIVED),
        ("", DEFAULT_TABLE, " AUTO ", DERIVED),
        (OTHER_TABLE, DEFAULT_TABLE, AUTO, OTHER_DERIVED),
        ("", CUSTOM_TABLE, AUTO, "x.y.nifti_segmentations"),
        ("", "", AUTO, None),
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


@pytest.mark.parametrize("pixels", ["", "{PIXELS_TABLE}"])
def test_without_a_default_table_any_valid_cookie_wins(pixels):
    # Edge case, by design: with DATABRICKS_PIXELS_TABLE unset or invalid (for example
    # the unreplaced placeholder when the app is deployed without the installer), no
    # cookie can be recognized as "the default table", so a valid cookie wins over a
    # custom NIFTI_SEGMENTATION_TABLE.
    assert resolve(DEFAULT_TABLE, pixels, CUSTOM) == DERIVED
    assert resolve("", pixels, CUSTOM) == CUSTOM


def test_disabled_result_explains_why():
    result = nifti_config.resolve_nifti_table("", DEFAULT_TABLE, "")
    assert result.table is None
    assert result.reason == "NIFTI_SEGMENTATION_TABLE is set to empty"


# ---------------------------------------------------------------------------
# Reading the environment (the "unset" vs "set to empty" distinction)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "environ, cookie, expected",
    [
        ({PIXELS: DEFAULT_TABLE}, "", DERIVED),  # NIFTI_SEGMENTATION_TABLE not set
        ({PIXELS: DEFAULT_TABLE, NIFTI: ""}, "", None),  # set to empty: off
        ({PIXELS: DEFAULT_TABLE, NIFTI: "  "}, "", None),
        ({PIXELS: DEFAULT_TABLE, NIFTI: ""}, OTHER_TABLE, None),
        ({PIXELS: DEFAULT_TABLE, NIFTI: AUTO}, "", DERIVED),  # what the installer writes
        ({PIXELS: DEFAULT_TABLE, NIFTI: DERIVED}, "", DERIVED),
        ({PIXELS: DEFAULT_TABLE, NIFTI: CUSTOM}, "", CUSTOM),
        ({PIXELS: DEFAULT_TABLE, NIFTI: "{NIFTI_SEGMENTATION_TABLE}"}, "", DERIVED),
        ({}, "", None),
        ({}, None, None),
    ],
)
def test_resolve_from_env(environ, cookie, expected):
    assert nifti_config.resolve_from_env(environ, cookie).table == expected


# ---------------------------------------------------------------------------
# Skipped inputs and logging
# ---------------------------------------------------------------------------


def test_off_switch_does_not_validate_the_cookie():
    result = nifti_config.resolve_nifti_table("not a table", DEFAULT_TABLE, "")
    assert result.table is None
    assert result.skipped == ()


def test_skipped_inputs_are_reported_once_each():
    result = nifti_config.resolve_nifti_table(
        "not a table", "{PIXELS_TABLE}", "{NIFTI_SEGMENTATION_TABLE}"
    )
    assert result.table is None
    assert result.skipped == (
        (COOKIE, "not a table"),
        (NIFTI, "{NIFTI_SEGMENTATION_TABLE}"),
        (PIXELS, "{PIXELS_TABLE}"),
    )


def test_inputs_after_the_winning_rule_are_not_reported():
    result = nifti_config.resolve_nifti_table("", DEFAULT_TABLE, CUSTOM)
    assert result.table == CUSTOM
    assert result.skipped == ()


def test_log_skipped_warns_once_per_bad_setting(caplog):
    logger = logging.getLogger("test.nifti_gate")
    warned = set()
    result = nifti_config.resolve_from_env(
        {PIXELS: DEFAULT_TABLE, NIFTI: "{NIFTI_SEGMENTATION_TABLE}"}, ""
    )
    with caplog.at_level(logging.DEBUG, logger="test.nifti_gate"):
        for _ in range(3):  # three requests
            nifti_config.log_skipped(result, logger, warned)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "{NIFTI_SEGMENTATION_TABLE}" in warnings[0].getMessage()


def test_log_skipped_reports_bad_cookies_at_debug_only(caplog):
    logger = logging.getLogger("test.nifti_gate")
    result = nifti_config.resolve_from_env({PIXELS: DEFAULT_TABLE}, "not a table")
    with caplog.at_level(logging.DEBUG, logger="test.nifti_gate"):
        nifti_config.log_skipped(result, logger, set())
    assert [r.levelno for r in caplog.records] == [logging.DEBUG]


# ---------------------------------------------------------------------------
# Default installs behave as before
# ---------------------------------------------------------------------------


def _legacy_resolve(cookie, pixels, setting):
    """The pre-fix ``_resolve_table`` logic, used to prove default installs are unchanged."""
    for candidate in (cookie.strip(), pixels.strip()):
        if candidate and identifiers.is_valid_table_name(candidate):
            return nifti_config.derive_nifti_table(candidate)
    return (setting or "").strip() or None


@pytest.mark.parametrize("pixels", [DEFAULT_TABLE, CUSTOM_TABLE])
@pytest.mark.parametrize("cookie", ["", DEFAULT_TABLE, CUSTOM_TABLE, OTHER_TABLE, "not a table"])
def test_installs_that_dont_set_the_variable_behave_as_before(cookie, pixels):
    # The installer writes the bundle default, "auto". Every case, including installs
    # that override `table` only, must resolve exactly as the old code did.
    assert resolve(cookie, pixels, AUTO) == _legacy_resolve(cookie, pixels, AUTO)


def test_custom_table_override_uses_the_table_schema():
    # Review finding: with `--var table=x.y.object_catalog` and catalog/schema left at
    # their defaults, init-schema creates x.y.nifti_segmentations. "auto" must find it.
    assert resolve("", CUSTOM_TABLE, AUTO) == "x.y.nifti_segmentations"
    # An explicit name still wins, even if it's in another schema.
    assert resolve("", CUSTOM_TABLE, DERIVED) == DERIVED


def test_derive_nifti_table():
    assert nifti_config.derive_nifti_table("a.b.c") == "a.b.nifti_segmentations"


# ---------------------------------------------------------------------------
# Table-name validation (utils/identifiers.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["a.b.c", "my-cat.my_schema.t1", "`a`.`b`.`c`"])
def test_valid_table_names(name):
    assert identifiers.validate_table_name(name) == name


@pytest.mark.parametrize("name", ["", "a.b", "a.b.c.d", "a.b.c; DROP TABLE t", "{PIXELS_TABLE}"])
def test_invalid_table_names(name):
    assert not identifiers.is_valid_table_name(name)
    with pytest.raises(ValueError):
        identifiers.validate_table_name(name)


def test_sql_client_reexports_the_same_validation():
    pytest.importorskip("databricks.sql")  # the gateway's SQL connector, not a dev dependency
    from utils import sql_client

    assert sql_client.validate_table_name is identifiers.validate_table_name
    assert sql_client._TABLE_NAME_RE is identifiers.TABLE_NAME_RE
