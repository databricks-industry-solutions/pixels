"""
Decide which Delta table backs the NIfTI overlay routes.

This module imports only the standard library and :mod:`utils.identifiers`.
Importing it runs ``utils/__init__.py`` (which imports ``dbx.pixels.logging``) but
not the handlers package, so the decision, including how the environment is read,
can be unit-tested without the gateway's SQL, SDK and web dependencies. The
handlers package connects to Lakebase at import time when Lakebase settings are
present.

Precedence, highest first:

1. ``NIFTI_SEGMENTATION_TABLE`` set to an empty string → routes disabled. This is
   the documented off switch (``nifti_segmentation_table=""``) and wins over
   everything else. A variable that isn't set at all, or is set to ``auto`` (the
   bundle default), is *not* the off switch: it means "derive the table" (rule 4).
2. A ``pixels_table`` cookie naming a table *other than* ``DATABRICKS_PIXELS_TABLE``
   (compared ignoring case and backticks, as Unity Catalog does)
   → ``<catalog>.<schema>.nifti_segmentations`` derived from the cookie. This keeps
   multi-table mode working: users who pick another table in the viewer get that
   table's overlays. When ``DATABRICKS_PIXELS_TABLE`` is unset or invalid, every
   valid cookie counts as "another table" and wins over rule 3.
3. ``NIFTI_SEGMENTATION_TABLE`` naming a table → that table.
4. ``DATABRICKS_PIXELS_TABLE`` → the derived name, as before this change. This
   covers ``NIFTI_SEGMENTATION_TABLE`` set to ``auto`` or not set at all.

Invalid table names are skipped, the next rule applies, and the skipped inputs are
returned so the caller can log them. With nothing usable, the routes are disabled.

The bundle default for ``nifti_segmentation_table`` is ``auto``, so installs that
don't set it resolve the same table as before this change, including installs that
override ``table``.
"""

import logging
from typing import Mapping, MutableSet, NamedTuple, Optional, Tuple

from .identifiers import is_valid_table_name

DEFAULT_NIFTI_TABLE_NAME = "nifti_segmentations"

COOKIE = "pixels_table cookie"
NIFTI_SETTING = "NIFTI_SEGMENTATION_TABLE"
PIXELS_TABLE_SETTING = "DATABRICKS_PIXELS_TABLE"
# NIFTI_SEGMENTATION_TABLE value meaning "derive the table from DATABRICKS_PIXELS_TABLE".
AUTO = "auto"


class NiftiTableResolution(NamedTuple):
    """The resolved table (``None`` when the routes are disabled), why, and any
    ``(source, value)`` inputs that were skipped because they aren't valid names."""

    table: Optional[str]
    reason: str
    skipped: Tuple[Tuple[str, str], ...] = ()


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
) -> NiftiTableResolution:
    """Apply the precedence in the module docstring.

    Args:
        cookie_table: The request's ``pixels_table`` cookie, or ``""``/``None``.
        pixels_table: ``DATABRICKS_PIXELS_TABLE``, or ``""``/``None``.
        nifti_setting: ``NIFTI_SEGMENTATION_TABLE``. ``None`` (not set) and ``auto``
            mean "derive the table"; ``""`` means it's set to empty (the off switch).
    """
    if nifti_setting is not None and nifti_setting.strip() == "":
        # Off: nothing else is consulted (or validated, or logged).
        return NiftiTableResolution(None, f"{NIFTI_SETTING} is set to empty")
    if nifti_setting is not None and nifti_setting.strip().lower() == AUTO:
        nifti_setting = None

    cookie_table = (cookie_table or "").strip()
    pixels_table = (pixels_table or "").strip()
    explicit = (nifti_setting or "").strip()
    skipped = []

    if cookie_table and not same_table(cookie_table, pixels_table):
        if is_valid_table_name(cookie_table):
            return NiftiTableResolution(derive_nifti_table(cookie_table), COOKIE, tuple(skipped))
        skipped.append((COOKIE, cookie_table))
    if explicit:
        if is_valid_table_name(explicit):
            return NiftiTableResolution(explicit, NIFTI_SETTING, tuple(skipped))
        skipped.append((NIFTI_SETTING, explicit))
    if pixels_table:
        if is_valid_table_name(pixels_table):
            return NiftiTableResolution(
                derive_nifti_table(pixels_table), PIXELS_TABLE_SETTING, tuple(skipped)
            )
        skipped.append((PIXELS_TABLE_SETTING, pixels_table))
    return NiftiTableResolution(
        None,
        f"no valid {NIFTI_SETTING}, {PIXELS_TABLE_SETTING}, or {COOKIE}",
        tuple(skipped),
    )


def resolve_from_env(
    environ: Mapping[str, str], cookie_table: Optional[str]
) -> NiftiTableResolution:
    """Read the settings from *environ* (normally ``os.environ``) and resolve the table.

    ``NIFTI_SEGMENTATION_TABLE`` is read with ``.get()`` so that "not set" (``None``,
    fall back to the derived name, like ``auto``) stays distinct from "set to empty"
    (the off switch).
    """
    return resolve_nifti_table(
        cookie_table=cookie_table,
        pixels_table=environ.get(PIXELS_TABLE_SETTING, ""),
        nifti_setting=environ.get(NIFTI_SETTING),
    )


def log_skipped(
    resolution: NiftiTableResolution,
    logger: logging.Logger,
    already_warned: MutableSet[Tuple[str, str]],
) -> None:
    """Log the inputs *resolution* skipped.

    An invalid setting is a deployment problem: it's logged as a warning once per
    distinct value (tracked in *already_warned*), not on every request. An invalid
    cookie is a per-user problem: it's logged at debug level.
    """
    for source, value in resolution.skipped:
        if source == COOKIE:
            logger.debug("NIfTI overlay: ignoring invalid %s '%s'", source, value)
        elif (source, value) not in already_warned:
            already_warned.add((source, value))
            logger.warning(
                "NIfTI overlay: ignoring invalid %s '%s' (logged once per value)", source, value
            )
