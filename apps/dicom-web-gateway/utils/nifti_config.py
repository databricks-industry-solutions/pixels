"""
Decide which Delta table backs the NIfTI overlay routes.

Kept free of gateway dependencies (standard library only) so the decision can be
unit-tested without importing the handlers package. That package pulls in the
gateway's full dependency set, and connects to Lakebase at import time when
Lakebase settings are present.

Precedence, highest first:

1. ``NIFTI_SEGMENTATION_TABLE`` set to an empty string → routes disabled. This is
   the documented off switch (``nifti_segmentation_table=""``) and wins over
   everything else.
2. A ``pixels_table`` cookie naming a table *other than* ``DATABRICKS_PIXELS_TABLE``
   (compared ignoring case and backticks, as Unity Catalog does)
   → ``<catalog>.<schema>.nifti_segmentations`` derived from the cookie. This keeps
   multi-table mode working: users who pick another table in the viewer get that
   table's overlays.
3. ``NIFTI_SEGMENTATION_TABLE`` naming a table → that table.
4. ``DATABRICKS_PIXELS_TABLE`` → the derived name, as before this change. This also
   covers gateways where ``NIFTI_SEGMENTATION_TABLE`` isn't set at all.

Invalid table names are skipped, and the next rule applies. With nothing usable,
the routes are disabled.

The bundle default for ``nifti_segmentation_table`` equals the derived name, so
default installs resolve to the same table as before.
"""

from typing import Callable, NamedTuple, Optional

DEFAULT_NIFTI_TABLE_NAME = "nifti_segmentations"


class NiftiTableResolution(NamedTuple):
    """The resolved table (``None`` when the routes are disabled) and why."""

    table: Optional[str]
    reason: str


def same_table(a: str, b: str) -> bool:
    """``True`` when two names refer to the same table (case and backticks ignored)."""
    return a.replace("`", "").lower() == b.replace("`", "").lower()


def derive_nifti_table(pixels_table: str) -> str:
    """Convert ``catalog.schema.table`` into ``catalog.schema.nifti_segmentations``."""
    catalog, schema, _ = pixels_table.split(".", 2)
    return f"{catalog}.{schema}.{DEFAULT_NIFTI_TABLE_NAME}"


def resolve_nifti_table(
    cookie_table: Optional[str],
    pixels_table: Optional[str],
    nifti_setting: Optional[str],
    is_valid: Callable[[str], bool],
) -> NiftiTableResolution:
    """Apply the precedence in the module docstring.

    Args:
        cookie_table: The request's ``pixels_table`` cookie, or ``""``/``None``.
        pixels_table: ``DATABRICKS_PIXELS_TABLE``, or ``""``/``None``.
        nifti_setting: ``NIFTI_SEGMENTATION_TABLE``. ``None`` means the variable
            isn't set; ``""`` means it's set to empty (the off switch).
        is_valid: Returns ``True`` for a well-formed ``catalog.schema.table``.
    """
    if nifti_setting is not None and nifti_setting.strip() == "":
        return NiftiTableResolution(None, "NIFTI_SEGMENTATION_TABLE is set to empty")

    cookie_table = (cookie_table or "").strip()
    pixels_table = (pixels_table or "").strip()
    explicit = (nifti_setting or "").strip()

    if cookie_table and not same_table(cookie_table, pixels_table) and is_valid(cookie_table):
        return NiftiTableResolution(derive_nifti_table(cookie_table), "pixels_table cookie")
    if explicit and is_valid(explicit):
        return NiftiTableResolution(explicit, "NIFTI_SEGMENTATION_TABLE")
    if pixels_table and is_valid(pixels_table):
        return NiftiTableResolution(derive_nifti_table(pixels_table), "DATABRICKS_PIXELS_TABLE")
    return NiftiTableResolution(
        None,
        "no valid NIFTI_SEGMENTATION_TABLE, DATABRICKS_PIXELS_TABLE, or pixels_table cookie",
    )
