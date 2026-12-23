"""
Pathology (whole-slide imaging) handlers — the REST routes the HistomicsUI-based
pathology viewer calls (``apps/pathology-viewer``), shaped like the Girder /
large_image API it was written for, backed by Databricks instead of Girder/MongoDB:

* **Slide metadata** — ``wsi_pyramids`` (tile manifest) joined to ``wsi_object_catalog``
  via the gateway's SQL client (App or OBO mode, see :mod:`utils.sql_client`).
* **Tiles** — each slide is ONE pyramidal tiled TIFF on a UC Volume (written by
  ``dbx.pixels.wsi.WSITiler``). A tile is served with a single Files API **byte-range**
  read at the offset recorded in the manifest; tiles are complete JPEGs, returned as-is.
* **Annotations** — read-only in this version (empty store); writes land in Lakebase
  in a follow-up.

Authentication follows ``DICOMWEB_USE_USER_AUTH`` exactly like the NIfTI routes: in OBO
mode the user's token is used for both the SQL query and every tile range read, so Unity
Catalog ACLs on the tables and the Volume apply per request. Slide manifests are cached
per user (short TTL) and tile bytes are cached globally, but a tile is only served from
cache to a user whose own manifest lookup succeeded.

Feature gate: ``PATHOLOGY_ENABLED=true``. Tables default to ``wsi_pyramids`` /
``wsi_object_catalog`` in the pixels table's catalog.schema, or are set with
``PATHOLOGY_MANIFEST_TABLE`` / ``PATHOLOGY_CATALOG_TABLE``.
"""

import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Sequence, Tuple
from urllib.parse import quote

import requests
from databricks.sdk.core import Config as _DBXConfig
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response

from ..queries_pathology import (
    CASE_COLUMNS,
    LIST_COLUMNS,
    SLIDE_COLUMNS,
    THUMB_COLUMNS,
    build_get_slide,
    build_get_thumbnail,
    build_list_cases,
    build_list_slides,
)
from ..sql_client import USE_USER_AUTH, validate_table_name
from ._common import app_token_provider, get_sql_client, resolve_user_token

logger = logging.getLogger("DICOMweb.Gateway")

_FILES_API_PREFIX = "/api/2.0/fs/files"
_FILES_API_TIMEOUT_S = 60
_MANIFEST_TTL_S = int(os.getenv("PATHOLOGY_MANIFEST_TTL_S", "300"))
_LIST_TTL_S = int(os.getenv("PATHOLOGY_LIST_TTL_S", "60"))
_TILE_CACHE_MAX_BYTES = int(os.getenv("PATHOLOGY_TILE_CACHE_MB", "512")) * 1024 * 1024
COLLECTION_ID = "5f0000000000000000000001"  # single virtual collection: the WSI catalog
NOW = datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def _enabled() -> bool:
    return os.getenv("PATHOLOGY_ENABLED", "false").strip().lower() == "true"


def _require_enabled() -> None:
    if not _enabled():
        raise HTTPException(
            status_code=404,
            detail="Pathology routes are disabled (PATHOLOGY_ENABLED is not true on this gateway)",
        )


def _tables(request: Request) -> Tuple[str, str]:
    """(manifest_table, catalog_table) for this request."""
    _require_enabled()
    manifest = os.getenv("PATHOLOGY_MANIFEST_TABLE", "").strip()
    catalog = os.getenv("PATHOLOGY_CATALOG_TABLE", "").strip()
    if not (manifest and catalog):
        pixels_table = (request.cookies.get("pixels_table", "").strip()
                        or os.getenv("DATABRICKS_PIXELS_TABLE", "").strip())
        if not pixels_table:
            raise HTTPException(status_code=404, detail="Pathology routes need DATABRICKS_PIXELS_TABLE "
                                "or PATHOLOGY_MANIFEST_TABLE + PATHOLOGY_CATALOG_TABLE")
        validate_table_name(pixels_table)
        cat, sch, _ = pixels_table.split(".", 2)
        manifest = manifest or f"{cat}.{sch}.wsi_pyramids"
        catalog = catalog or f"{cat}.{sch}.wsi_object_catalog"
    validate_table_name(manifest)
    validate_table_name(catalog)
    return manifest, catalog


def _user_token(request: Request) -> Optional[str]:
    return resolve_user_token(request) if USE_USER_AUTH else None


def _files_token(user_token: Optional[str]) -> str:
    return user_token if user_token is not None else app_token_provider()


def _user_key(request: Request, user_token: Optional[str]) -> str:
    """Cache partition per caller = hash of the caller's OWN token.

    Never key on ``X-Forwarded-Email``: on the viewer -> gateway hop the Apps proxy can
    forward the *viewer app's* identity, so every user would share one entry and skip
    their own permission check. A token only maps to the user it was issued to (a token
    refresh just costs one extra manifest query).
    """
    return hashlib.sha256((user_token or "app-service-principal").encode()).hexdigest()


def _host() -> str:
    return _DBXConfig().host or os.getenv("DATABRICKS_HOST", "")


def _oid(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:24]


def _strip_dbfs(path: str) -> str:
    return path[len("dbfs:"):] if path and path.startswith("dbfs:") else path


# ---------------------------------------------------------------------------
# Caches
# ---------------------------------------------------------------------------


class _TileCache:
    """Byte-bounded LRU of tile bytes keyed by (slide_id, level, col, row)."""

    def __init__(self, max_bytes: int):
        self._d: "OrderedDict[tuple, bytes]" = OrderedDict()
        self._size = 0
        self._max = max_bytes
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            v = self._d.get(key)
            if v is not None:
                self._d.move_to_end(key)
            return v

    def put(self, key, value: bytes):
        with self._lock:
            if key in self._d:
                return
            self._d[key] = value
            self._size += len(value)
            while self._size > self._max and self._d:
                _, old = self._d.popitem(last=False)
                self._size -= len(old)


_tile_cache = _TileCache(_TILE_CACHE_MAX_BYTES)
_manifest_cache: Dict[Tuple[str, str], Tuple[float, dict]] = {}
_manifest_lock = threading.Lock()
_small_cache: Dict[tuple, Tuple[float, Any]] = {}  # per-user list rows + thumbnail lookups


def _cached(request: Request, kind: str, key: str, ttl: int, load):
    """Per-user (own-token) cache for small lookups the slide browser repeats."""
    ck = (_user_key(request, _user_token(request)), kind, key)
    now = time.time()
    with _manifest_lock:
        hit = _small_cache.get(ck)
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = load()
    with _manifest_lock:
        _small_cache[ck] = (now, value)
    return value


def _sql(sql: str, params: dict, user_token: Optional[str], columns: Sequence[str]) -> list:
    try:
        rows = get_sql_client().execute(sql, parameters=params, user_token=user_token)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("pathology: SQL execution failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return [dict(zip(columns, r)) for r in rows]


def _slide(request: Request, slide_id: str) -> dict:
    """Manifest + catalog row for one slide, as the caller (cached per user, short TTL)."""
    if not slide_id or len(slide_id) != 24 or any(ch not in "0123456789abcdef" for ch in slide_id):
        raise HTTPException(status_code=400, detail=f"Invalid ObjectId: {slide_id}")
    manifest_t, catalog_t = _tables(request)
    user_token = _user_token(request)
    key = (_user_key(request, user_token), slide_id)
    now = time.time()
    with _manifest_lock:
        hit = _manifest_cache.get(key)
    if hit and now - hit[0] < _MANIFEST_TTL_S:
        return hit[1]
    sql, params = build_get_slide(manifest_t, catalog_t, slide_id)
    rows = _sql(sql, params, user_token, SLIDE_COLUMNS)
    if not rows:
        raise HTTPException(status_code=400, detail=f"Invalid ObjectId: {slide_id}")
    row = rows[0]
    row["levels"] = json.loads(row.pop("levels_json") or "[]")
    row["pyramid_path"] = _strip_dbfs(row["pyramid_path"])
    with _manifest_lock:
        _manifest_cache[key] = (now, row)
    return row


# ---------------------------------------------------------------------------
# Girder-shaped documents
# ---------------------------------------------------------------------------


def _folder_id(case_id: Optional[str]) -> str:
    return _oid(f"case:{case_id or 'unassigned'}")


def _item_doc(row: dict) -> dict:
    name = os.path.basename(_strip_dbfs(row["source_path"]))
    return {
        "_id": row["slide_id"],
        "_modelType": "item",
        "name": name,
        "description": "",
        "folderId": _folder_id(row.get("case_id")),
        "baseParentType": "collection",
        "baseParentId": COLLECTION_ID,
        "created": row.get("modified") or NOW,
        "updated": row.get("modified") or NOW,
        "size": int(row.get("file_size") or 0),
        "meta": {"case_id": row.get("case_id"), "vendor": row.get("vendor")},
        "largeImage": {"fileId": row["slide_id"], "sourceName": "pixels-pyramid"},
        "_accessLevel": 0,
    }


def user_me(request: Request) -> dict:
    """Display identity only (header shown in the viewer) — never used for authorization."""
    _require_enabled()
    email = (request.headers.get("x-pixels-user-email", "").strip()
             or request.headers.get("X-Forwarded-Email", "").strip() or "user@local")
    name = request.headers.get("X-Forwarded-Preferred-Username", "").strip() or email.split("@")[0]
    return {
        "_id": _oid(f"user:{email.lower()}"), "_modelType": "user", "login": name, "email": email,
        "firstName": name, "lastName": "", "admin": False, "public": False, "status": "enabled", "created": NOW,
    }


def hui_settings(request: Request) -> dict:
    _require_enabled()
    return {
        "histomicsui.brand_name": "Pixels | Pathology",
        "histomicsui.default_draw_styles": None,
        "histomicsui.login_text": "",
        "histomicsui.panel_layout": None,
        "histomicsui.quarantine_folder": False,
        "histomicsui.webroot_path": "histomics",
    }


def get_item(request: Request, item_id: str) -> dict:
    return _item_doc(_slide(request, item_id))


def get_file(request: Request, file_id: str) -> dict:
    row = _slide(request, file_id)
    doc = _item_doc(row)
    return {"_id": file_id, "_modelType": "file", "name": doc["name"], "itemId": file_id,
            "size": doc["size"], "mimeType": "image/tiff", "exts": [doc["name"].rsplit(".", 1)[-1]],
            "created": doc["created"], "creatorId": None}


def item_rootpath(request: Request, item_id: str) -> list:
    row = _slide(request, item_id)
    case = row.get("case_id") or "unassigned"
    return [
        {"type": "collection", "object": {"_id": COLLECTION_ID, "_modelType": "collection",
                                          "name": "Pixels WSI", "public": False}},
        {"type": "folder", "object": {"_id": _folder_id(case), "_modelType": "folder", "name": case,
                                      "parentCollection": "collection", "parentId": COLLECTION_ID,
                                      "baseParentType": "collection", "baseParentId": COLLECTION_ID}},
    ]


def adjacent_item(request: Request, item_id: str, step: int) -> dict:
    """Next/previous slide within the same case (wraps), ordered by path."""
    row = _slide(request, item_id)
    manifest_t, catalog_t = _tables(request)
    sql, params = build_list_slides(manifest_t, catalog_t, case_id=row.get("case_id"))
    rows = _sql(sql, params, _user_token(request), LIST_COLUMNS)
    ids = [r["slide_id"] for r in rows]
    if item_id not in ids or len(ids) < 2:
        return _item_doc(row)
    nxt = rows[(ids.index(item_id) + step) % len(ids)]
    return _item_doc({**nxt, "modified": None, "vendor": None})


def tiles_info(request: Request, item_id: str) -> dict:
    row = _slide(request, item_id)
    mpp_x, mpp_y = row.get("mpp_x"), row.get("mpp_y")
    return {
        "levels": len(row["levels"]),
        "sizeX": int(row["width"]),
        "sizeY": int(row["height"]),
        "tileWidth": int(row["tile_size"]),
        "tileHeight": int(row["tile_size"]),
        "magnification": row.get("magnification"),
        "mm_x": mpp_x / 1000 if mpp_x else None,
        "mm_y": mpp_y / 1000 if mpp_y else None,
        "dtype": "uint8",
        "bandCount": 3,
    }


def _range_read(path: str, offset: int, length: int, token: str) -> bytes:
    url = f"{_host().rstrip('/')}{_FILES_API_PREFIX}{quote(path, safe='/')}"
    resp = requests.get(url, headers={"Authorization": f"Bearer {token}",
                                      "Range": f"bytes={offset}-{offset + length - 1}"},
                        timeout=_FILES_API_TIMEOUT_S)
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail="Slide pyramid not found on the Volume")
    if resp.status_code in (401, 403):
        raise HTTPException(status_code=resp.status_code, detail="No access to the slide pyramid")
    if resp.status_code not in (200, 206):
        raise HTTPException(status_code=502, detail=f"Files API error {resp.status_code}")
    data = resp.content
    if resp.status_code == 200:  # server ignored Range: slice locally (shouldn't happen)
        data = data[offset:offset + length]
    if len(data) != length:
        raise HTTPException(status_code=502, detail="Short read from Files API")
    return data


def get_tile(request: Request, item_id: str, z: int, x: int, y: int) -> Response:
    """large_image ``tiles/zxy``: z=0 is the lowest resolution; manifest level 0 is full res."""
    row = _slide(request, item_id)
    levels = row["levels"]
    if not 0 <= z < len(levels):
        raise HTTPException(status_code=400, detail="z layer does not exist")
    lv = levels[len(levels) - 1 - z]
    if not (0 <= x < lv["tiles_x"] and 0 <= y < lv["tiles_y"]):
        raise HTTPException(status_code=404, detail="x or y is outside layer")
    key = (item_id, lv["level"], x, y)
    data = _tile_cache.get(key)
    if data is None:
        i = y * lv["tiles_x"] + x
        data = _range_read(row["pyramid_path"], int(lv["offsets"][i]), int(lv["bytecounts"][i]),
                           _files_token(_user_token(request)))
        _tile_cache.put(key, data)
    return Response(data, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400",
                             "ETag": f'"{item_id}-{lv["level"]}-{x}-{y}"'})


def _read_file(path: str, token: str) -> bytes:
    url = f"{_host().rstrip('/')}{_FILES_API_PREFIX}{quote(path, safe='/')}"
    resp = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=_FILES_API_TIMEOUT_S)
    if resp.status_code in (401, 403):
        raise HTTPException(status_code=resp.status_code, detail="No access to the slide thumbnail")
    if resp.status_code != 200:
        raise HTTPException(status_code=404 if resp.status_code == 404 else 502,
                            detail=f"Thumbnail read failed ({resp.status_code})")
    return resp.content


def get_thumbnail(request: Request, item_id: str, width: int = 256, height: int = 256) -> Response:
    """Slide-list thumbnail: ONE small file read — never the slide's tile manifest.

    Serves the tiler's ``<slide_id>.thumb.jpg``; for slides tiled before thumbnails existed,
    falls back to the pyramid's smallest level (a single tile, one range read). The browser
    scales it to the requested size.
    """
    if not item_id or len(item_id) != 24 or any(ch not in "0123456789abcdef" for ch in item_id):
        raise HTTPException(status_code=400, detail=f"Invalid ObjectId: {item_id}")
    manifest_t, _ = _tables(request)
    user_token = _user_token(request)

    def _load():
        sql, params = build_get_thumbnail(manifest_t, item_id)
        rows = _sql(sql, params, user_token, THUMB_COLUMNS)
        return rows[0] if rows else None

    info = _cached(request, "thumb", item_id, _MANIFEST_TTL_S, _load)
    if not info:
        raise HTTPException(status_code=400, detail=f"Invalid ObjectId: {item_id}")
    key = (item_id, "thumbnail")
    data = _tile_cache.get(key)
    if data is None:
        token = _files_token(user_token)
        if info.get("thumbnail_path"):
            data = _read_file(_strip_dbfs(info["thumbnail_path"]), token)
        else:
            lv = json.loads(info["smallest_level_json"] or "{}")
            if not lv.get("offsets"):
                raise HTTPException(status_code=404, detail="No thumbnail for this slide")
            data = _range_read(_strip_dbfs(info["pyramid_path"]), int(lv["offsets"][0]),
                               int(lv["bytecounts"][0]), token)
        _tile_cache.put(key, data)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


def associated_images(request: Request, item_id: str) -> list:
    """Label / macro images are NOT exposed: they routinely carry PHI (patient names, barcodes)."""
    _slide(request, item_id)
    return []


# ---------------------------------------------------------------------------
# Browsing (Open image… dialog): one collection -> folders per case -> slide items
# ---------------------------------------------------------------------------


def list_collections(request: Request) -> list:
    _require_enabled()
    return list_collections_static()


def list_folders(request: Request, parent_type: str, parent_id: str) -> list:
    manifest_t, catalog_t = _tables(request)
    if parent_type != "collection" or parent_id != COLLECTION_ID:
        return []
    sql, params = build_list_cases(manifest_t, catalog_t)
    cases = _cached(request, "cases", "", _LIST_TTL_S,
                    lambda: _sql(sql, params, _user_token(request), CASE_COLUMNS))
    return [{"_id": _folder_id(c["case_id"]), "_modelType": "folder", "name": c["case_id"],
             "description": f"{c['slides']} slide(s)", "parentCollection": "collection",
             "parentId": COLLECTION_ID, "baseParentType": "collection", "baseParentId": COLLECTION_ID,
             "public": False, "created": NOW, "updated": NOW, "size": 0, "_accessLevel": 0} for c in cases]


def _collection_doc() -> dict:
    return list_collections_static()[0]


def list_collections_static() -> list:
    return [{"_id": COLLECTION_ID, "_modelType": "collection", "name": "Pixels WSI",
             "description": "Whole-slide images catalogued in Unity Catalog", "public": False,
             "created": NOW, "updated": NOW, "size": 0, "_accessLevel": 0}]


def list_users(request: Request) -> list:
    """Browse roots of type 'user': none (slides live under the Pixels WSI collection)."""
    _require_enabled()
    return []


def get_collection(request: Request, collection_id: str) -> dict:
    _require_enabled()
    if collection_id != COLLECTION_ID:
        raise HTTPException(status_code=400, detail=f"Invalid ObjectId: {collection_id}")
    return _collection_doc()


def collection_details(request: Request, collection_id: str) -> dict:
    get_collection(request, collection_id)
    return {"nFolders": len(list_folders(request, "collection", COLLECTION_ID))}


def _case_for_folder(request: Request, folder_id: str) -> dict:
    for f in list_folders(request, "collection", COLLECTION_ID):
        if f["_id"] == folder_id:
            return f
    raise HTTPException(status_code=400, detail=f"Invalid ObjectId: {folder_id}")


def get_folder(request: Request, folder_id: str) -> dict:
    return _case_for_folder(request, folder_id)


def folder_details(request: Request, folder_id: str) -> dict:
    _case_for_folder(request, folder_id)
    return {"nItems": len(list_items(request, folder_id)), "nFolders": 0}


def folder_rootpath(request: Request, folder_id: str) -> list:
    _case_for_folder(request, folder_id)
    return [{"type": "collection", "object": _collection_doc()}]


def list_items(request: Request, folder_id: str, limit: int = 0) -> list:
    """Slides in a case folder; with no ``folder_id``, all tiled slides (default landing)."""
    manifest_t, catalog_t = _tables(request)
    sql, params = build_list_slides(manifest_t, catalog_t)
    rows = _cached(request, "slides", "", _LIST_TTL_S,
                   lambda: _sql(sql, params, _user_token(request), LIST_COLUMNS))
    docs = [_item_doc({**r, "modified": None, "vendor": None}) for r in rows
            if not folder_id or _folder_id(r.get("case_id")) == folder_id]
    return docs[:limit] if limit and limit > 0 else docs


def large_image_settings(request: Request) -> dict:
    """large_image's public settings with its defaults (item list thumbnails, viewer)."""
    _require_enabled()
    return {
        "large_image.show_thumbnails": True,
        "large_image.show_viewer": True,
        "large_image.default_viewer": "geojs",
        "large_image.auto_set": False,
        "large_image.max_thumbnail_files": 10,
        "large_image.max_small_image_size": 4096,
        "large_image.show_extra_public": "{}",
        "large_image.show_extra": "{}",
        "large_image.show_extra_admin": "{}",
        "large_image.show_item_extra_public": "{}",
        "large_image.show_item_extra": "{}",
        "large_image.show_item_extra_admin": "{}",
        "large_image.icc_correction": True,
        "large_image.merge_dicom": False,
        "large_image.notification_stream_fallback": True,
    }


def annotation_counts(request: Request, items: str) -> dict:
    """Per-item annotation counts for the slide list (all zero in the read-only store)."""
    _require_enabled()
    return {i: 0 for i in items.split(",") if i}


def folder_has_annotations(request: Request, folder_id: str) -> bool:
    _require_enabled()
    return False  # read-only store is empty until Lakebase annotations land


# ---------------------------------------------------------------------------
# Annotations (read-only in this version) and stubs the client expects
# ---------------------------------------------------------------------------


def list_annotations(request: Request) -> list:
    _require_enabled()
    return []


def can_create_annotations(request: Request) -> bool:
    _require_enabled()
    return False  # read-only until the Lakebase annotation store lands


def empty_list(request: Request) -> list:
    _require_enabled()
    return []


def empty_object(request: Request) -> dict:
    _require_enabled()
    return {}


def yaml_config(request: Request, folder_id: str, name: str):
    """Folder config files. A real Girder server always returns large_image's default item-list
    columns for ``.large_image_config.yaml`` (girder_large_image.addSettingsToConfig); the slide
    browser crashes without them. Other config files: none (null)."""
    _require_enabled()
    if name != ".large_image_config.yaml":
        return JSONResponse(None)
    columns = [
        {"type": "image", "value": "thumbnail", "title": "Thumbnail"},
        {"type": "record", "value": "name", "title": "Name"},
        {"type": "record", "value": "updated", "title": "Updated"},
        {"type": "record", "value": "size", "title": "Size"},
        {"type": "record", "value": "controls", "title": "Controls"},
    ]
    return {"itemList": {"columns": columns}, "itemListDialog": {"columns": columns[:-1]}}


def null_value(request: Request):
    _require_enabled()
    return JSONResponse(None)


def notification_stream(request: Request) -> Response:
    _require_enabled()
    return Response("retry: 60000\n\n", media_type="text/event-stream")
