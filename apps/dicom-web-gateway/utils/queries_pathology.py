"""
Pathology (whole-slide imaging) — **parameterized** SQL query builders.

Same conventions as :mod:`utils.queries_nifti`: every builder returns
``(query, params)``; user values only ever travel as ``%(name)s`` bind parameters and
table names go through ``IDENTIFIER()`` after :func:`validate_table_name`.

Tables (same catalog.schema as the pixels table unless overridden):

* ``wsi_object_catalog`` — written by ``dbx.pixels.wsi.WSICatalog`` (path, case_id, meta)
* ``wsi_pyramids`` — written by ``dbx.pixels.wsi.WSITiler``: one row per slide with the
  pyramidal TIFF location and per-level tile byte offsets (``MANIFEST_SCHEMA``)

The viewer's item id is ``wsi_pyramids.slide_id`` (sha1 of the catalog path, 24 hex).
"""

from typing import Any, Dict, Tuple

from .sql_client import validate_table_name

SLIDE_COLUMNS: Tuple[str, ...] = (
    "slide_id",
    "source_path",
    "pyramid_path",
    "tile_size",
    "tile_format",
    "width",
    "height",
    "mpp_x",
    "mpp_y",
    "magnification",
    "file_size",
    "levels_json",
    "case_id",
    "vendor",
    "modified",
)

LIST_COLUMNS: Tuple[str, ...] = ("slide_id", "source_path", "case_id", "width", "height", "file_size")
THUMB_COLUMNS: Tuple[str, ...] = ("thumbnail_path", "pyramid_path", "smallest_level_json")
CASE_COLUMNS: Tuple[str, ...] = ("case_id", "slides")


def build_get_slide(manifest_table: str, catalog_table: str, slide_id: str) -> Tuple[str, Dict[str, Any]]:
    """One tiled slide by id, with its tile offsets and catalog context."""
    validate_table_name(manifest_table)
    validate_table_name(catalog_table)
    sql = """
        SELECT m.slide_id,
               m.source_path,
               m.pyramid_path,
               m.tile_size,
               m.tile_format,
               m.width,
               m.height,
               m.mpp_x,
               m.mpp_y,
               m.magnification,
               m.file_size,
               to_json(m.levels)                    AS levels_json,
               c.case_id,
               c.meta:_wsi_vendor::STRING           AS vendor,
               CAST(m.created_at AS STRING)         AS modified
        FROM IDENTIFIER(%(manifest)s) m
        LEFT JOIN IDENTIFIER(%(catalog)s) c ON c.path = m.source_path
        WHERE m.slide_id = %(slide_id)s
          AND m.status = 'OK'
        LIMIT 1
    """
    return sql, {"manifest": manifest_table, "catalog": catalog_table, "slide_id": slide_id}


def build_list_slides(
    manifest_table: str, catalog_table: str, case_id: str = None, limit: int = 500
) -> Tuple[str, Dict[str, Any]]:
    """Tiled slides (optionally one case), ordered by path — drives the browser and next/previous."""
    validate_table_name(manifest_table)
    validate_table_name(catalog_table)
    where = "AND c.case_id = %(case_id)s" if case_id is not None else ""
    sql = f"""
        SELECT m.slide_id, m.source_path, c.case_id, m.width, m.height, m.file_size
        FROM IDENTIFIER(%(manifest)s) m
        LEFT JOIN IDENTIFIER(%(catalog)s) c ON c.path = m.source_path
        WHERE m.status = 'OK' {where}
        ORDER BY m.source_path
        LIMIT {int(limit)}
    """
    params: Dict[str, Any] = {"manifest": manifest_table, "catalog": catalog_table}
    if case_id is not None:
        params["case_id"] = case_id
    return sql, params


def build_list_cases(manifest_table: str, catalog_table: str, limit: int = 1000) -> Tuple[str, Dict[str, Any]]:
    """Cases (``case_id``) that have at least one tiled slide."""
    validate_table_name(manifest_table)
    validate_table_name(catalog_table)
    sql = f"""
        SELECT coalesce(c.case_id, 'unassigned') AS case_id, count(*) AS slides
        FROM IDENTIFIER(%(manifest)s) m
        LEFT JOIN IDENTIFIER(%(catalog)s) c ON c.path = m.source_path
        WHERE m.status = 'OK'
        GROUP BY 1
        ORDER BY 1
        LIMIT {int(limit)}
    """
    return sql, {"manifest": manifest_table, "catalog": catalog_table}


def build_get_thumbnail(manifest_table: str, slide_id: str) -> Tuple[str, Dict[str, Any]]:
    """Just what a slide list needs to draw one thumbnail — never the full tile offsets.

    ``thumbnail_path`` is a small JPEG written by WSITiler; ``smallest_level`` (one tile) is the
    fallback for slides tiled before thumbnails existed.
    """
    validate_table_name(manifest_table)
    sql = """
        SELECT thumbnail_path,
               pyramid_path,
               to_json(element_at(levels, -1)) AS smallest_level_json
        FROM IDENTIFIER(%(manifest)s)
        WHERE slide_id = %(slide_id)s AND status = 'OK'
        LIMIT 1
    """
    return sql, {"manifest": manifest_table, "slide_id": slide_id}
