"""DEV ONLY: Girder-shaped routes the HistomicsUI client needs, backed by OpenSlide.

A local slide folder stands in for the WSI catalog (wsi_object_catalog + UC Volume in
the real gateway) and a JSON file stands in for the annotation table.

Slides: $PIXELS_DEV_SLIDES (default ./slides), e.g. CMU-1-Small-Region.svs from
https://openslide.cs.cmu.edu/download/openslide-testdata/Aperio/
"""
import os

import hashlib
import io
import math
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import openslide
from fastapi import APIRouter, HTTPException, Response
from PIL import Image

router = APIRouter()

SLIDE_DIR = Path(os.environ.get("PIXELS_DEV_SLIDES", Path(__file__).resolve().parent / "slides"))
TILE = 256
NOW = datetime.now(timezone.utc).isoformat()

USER = {
    "_id": "000000000000000000000001",
    "_modelType": "user",
    "login": "spike",
    "firstName": "Spike",
    "lastName": "User",
    "email": "spike@example.com",
    "admin": False,
    "public": False,
    "status": "enabled",
    "created": NOW,
}
COLLECTION_ID = "000000000000000000000010"
FOLDER_ID = "000000000000000000000020"


def _oid(text: str) -> str:
    """Stable 24-hex Girder-style id (real gateway: hash of the catalog path)."""
    return hashlib.sha1(text.encode()).hexdigest()[:24]


@lru_cache
def _slides() -> dict:
    return {_oid(p.name): p for p in sorted(SLIDE_DIR.glob("*")) if p.suffix.lower() in {".svs", ".ndpi", ".tif", ".tiff", ".mrxs", ".scn", ".bif"}}


@lru_cache(maxsize=16)
def _open(item_id: str) -> openslide.OpenSlide:
    path = _slides().get(item_id)
    if path is None:
        raise HTTPException(400, f"Invalid ObjectId: {item_id}")
    return openslide.OpenSlide(str(path))


def _levels(slide: openslide.OpenSlide) -> int:
    w, h = slide.dimensions
    return max(1, math.ceil(math.log2(max(w / TILE, h / TILE))) + 1)


def _png_or_jpeg(img: Image.Image, encoding: str = "JPEG") -> Response:
    buf = io.BytesIO()
    if encoding.upper() == "PNG":
        img.save(buf, "PNG")
        return Response(buf.getvalue(), media_type="image/png")
    img.convert("RGB").save(buf, "JPEG", quality=90)
    return Response(buf.getvalue(), media_type="image/jpeg")


def _item_doc(item_id: str) -> dict:
    path = _slides().get(item_id)
    if path is None:
        raise HTTPException(400, f"Invalid ObjectId: {item_id}")
    return {
        "_id": item_id,
        "_modelType": "item",
        "name": path.name,
        "description": "",
        "folderId": FOLDER_ID,
        "baseParentType": "collection",
        "baseParentId": COLLECTION_ID,
        "creatorId": USER["_id"],
        "created": NOW,
        "updated": NOW,
        "size": path.stat().st_size,
        "meta": {},
        "largeImage": {"fileId": item_id, "sourceName": "openslide"},
        "_accessLevel": 2,
    }


# ---------------------------------------------------------------- core girder
@router.get("/user/me")
def user_me():
    return USER


@router.get("/histomicsui/settings")
def hui_settings():
    return {
        "histomicsui.brand_name": "Pixels HistomicsUI spike",
        "histomicsui.default_draw_styles": None,
        "histomicsui.login_text": "",
        "histomicsui.panel_layout": None,
        "histomicsui.quarantine_folder": False,
        "histomicsui.webroot_path": "histomics",
    }


@router.get("/item/{item_id}")
def get_item(item_id: str):
    return _item_doc(item_id)


# ---------------------------------------------------------------- large_image
@router.get("/item/{item_id}/tiles")
def tiles_info(item_id: str):
    slide = _open(item_id)
    w, h = slide.dimensions
    props = slide.properties
    mpp_x = props.get(openslide.PROPERTY_NAME_MPP_X)
    mpp_y = props.get(openslide.PROPERTY_NAME_MPP_Y)
    mag = props.get(openslide.PROPERTY_NAME_OBJECTIVE_POWER)
    return {
        "levels": _levels(slide),
        "sizeX": w,
        "sizeY": h,
        "tileWidth": TILE,
        "tileHeight": TILE,
        "magnification": float(mag) if mag else None,
        "mm_x": float(mpp_x) / 1000 if mpp_x else None,
        "mm_y": float(mpp_y) / 1000 if mpp_y else None,
        "dtype": "uint8",
        "bandCount": 4,
    }


@router.get("/item/{item_id}/tiles/zxy/{z}/{x}/{y}")
def tile(item_id: str, z: int, x: int, y: int, encoding: str = "JPEG"):
    slide = _open(item_id)
    levels = _levels(slide)
    if not 0 <= z < levels:
        raise HTTPException(400, "z layer does not exist")
    scale = 2 ** (levels - 1 - z)
    w, h = slide.dimensions
    x0, y0 = x * TILE * scale, y * TILE * scale
    if x0 >= w or y0 >= h or x < 0 or y < 0:
        raise HTTPException(404, "x is outside layer")
    level = slide.get_best_level_for_downsample(scale)
    ds = slide.level_downsamples[level]
    span = TILE * scale
    rw = math.ceil(min(span, w - x0) / ds)
    rh = math.ceil(min(span, h - y0) / ds)
    region = slide.read_region((x0, y0), level, (rw, rh))
    out_w = max(1, round(min(span, w - x0) / scale))
    out_h = max(1, round(min(span, h - y0) / scale))
    img = region.resize((out_w, out_h), Image.LANCZOS)
    bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
    bg.alpha_composite(img)
    return _png_or_jpeg(bg, encoding)


@router.get("/item/{item_id}/tiles/thumbnail")
def thumbnail(item_id: str, width: int = 256, height: int = 256, encoding: str = "JPEG"):
    slide = _open(item_id)
    return _png_or_jpeg(slide.get_thumbnail((width, height)), encoding)


@router.get("/item/{item_id}/tiles/images")
def associated_list(item_id: str):
    return sorted(_open(item_id).associated_images.keys())


@router.get("/item/{item_id}/tiles/images/{image}")
def associated_image(item_id: str, image: str, width: int = 0, height: int = 0, encoding: str = "JPEG"):
    imgs = _open(item_id).associated_images
    if image not in imgs:
        raise HTTPException(404, "No such associated image")
    img = imgs[image]
    if width or height:
        img = img.copy()
        img.thumbnail((width or img.width, height or img.height))
    return _png_or_jpeg(img, encoding)


# ---------------------------------------------------------------- spike helper
@router.get("/spike/slides")
def list_slides():
    return [{"_id": k, "name": v.name} for k, v in _slides().items()]


# ---------------------------------------------------------------- round 2: remaining 404s from first render
from fastapi.responses import PlainTextResponse  # noqa: E402


@router.get("/file/{file_id}")
def get_file(file_id: str):
    item = _item_doc(file_id)
    return {
        "_id": file_id,
        "_modelType": "file",
        "name": item["name"],
        "itemId": file_id,
        "size": item["size"],
        "mimeType": "image/tiff",
        "exts": [item["name"].rsplit(".", 1)[-1]],
        "created": NOW,
        "creatorId": USER["_id"],
    }


@router.get("/item/{item_id}/rootpath")
def item_rootpath(item_id: str):
    _item_doc(item_id)
    return [
        {"type": "collection", "object": {"_id": COLLECTION_ID, "_modelType": "collection", "name": "Pixels WSI", "public": False}},
        {"type": "folder", "object": {"_id": FOLDER_ID, "_modelType": "folder", "name": "wsi_samples", "parentCollection": "collection", "parentId": COLLECTION_ID, "baseParentType": "collection", "baseParentId": COLLECTION_ID}},
    ]


@router.get("/item/{item_id}/next_image")
@router.get("/item/{item_id}/previous_image")
def adjacent_image(item_id: str):
    # Real gateway: neighbour in the same case_id ordered by path.
    ids = list(_slides())
    return _item_doc(ids[0]) if item_id in ids else _item_doc(item_id)


@router.get("/folder/{folder_id}/yaml_config/{name}")
def yaml_config(folder_id: str, name: str):
    return None


@router.get("/annotation/folder/{folder_id}/create")
def can_create_annotation(folder_id: str):
    return True


@router.post("/annotation/item/{item_id}/plot/list")
def plot_list(item_id: str):
    return []  # client sends a form-encoded body; not needed for an empty list


@router.get("/slicer_cli_web/docker_image")
def docker_images():
    return {}  # no analyses in the spike (real: Databricks Jobs / Model Serving)


@router.api_route("/notification/stream", methods=["GET", "HEAD"])
def notification_stream():
    # Girder's SSE stream (job progress). Empty stream; client reconnects slowly.
    return PlainTextResponse("retry: 60000\n\n", media_type="text/event-stream")


# ---------------------------------------------------------------- round 3: annotations
# Stand-in for a Delta/Lakebase annotation table. Shape per annotation:
#   {_id, itemId, annotation:{name, description, attributes, display, elements:[...]},
#    _version, _active, created, updated, creatorId, updatedId, history:[{_version, annotation, updated}]}
import json as _json  # noqa: E402
import threading  # noqa: E402
import uuid  # noqa: E402

from fastapi import Request  # noqa: E402

STORE = Path(__file__).resolve().parent / ".data" / "annotations.json"
_lock = threading.Lock()


_cache = {"mtime": None, "db": {}}


def _load() -> dict:
    """Load the JSON store, cached by mtime (large model-output annotations are ~100 MB)."""
    if not STORE.exists():
        return {}
    mtime = STORE.stat().st_mtime_ns
    if _cache["mtime"] != mtime:
        _cache["db"], _cache["mtime"] = _json.loads(STORE.read_text()), mtime
    return _cache["db"]


def _save(db: dict) -> None:
    STORE.write_text(_json.dumps(db, separators=(",", ":")))
    _cache["db"], _cache["mtime"] = db, STORE.stat().st_mtime_ns


# Region-indexed elements per annotation version (stand-in for the bbox-indexed element table)
from element_index import ElementIndex, bounding_box, encode_centroid_response  # noqa: E402

_indexes: dict = {}


def _index(a: dict) -> ElementIndex:
    key = (a["_id"], a["_version"])
    if key not in _indexes:
        for k in [k for k in _indexes if k[0] == a["_id"]]:
            del _indexes[k]
        _indexes[key] = ElementIndex.build(a["annotation"].get("elements", []))
    return _indexes[key]


def _new_id() -> str:
    return uuid.uuid4().hex[:24]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_ids(elements: list) -> list:
    for el in elements:
        el.setdefault("id", _new_id())
    return elements


def _points(el: dict) -> int:
    """'details' of one element, as large_image counts them (points, 4 for shapes, 1 for points)."""
    return bounding_box(el)[4]


def _public_doc(a: dict, with_elements: bool) -> dict:
    ann = {k: v for k, v in a["annotation"].items() if with_elements or k != "elements"}
    els = a["annotation"].get("elements", [])
    doc = {
        "_id": a["_id"],
        "_modelType": "annotation",
        "itemId": a["itemId"],
        "annotation": ann,
        "_version": a["_version"],
        "_active": a.get("_active", True),
        "_elementCount": len(els),
        "_detailsCount": int(_index(a).details.sum()) if els else 0,
        "_accessLevel": 2,
        "access": {"users": [{"id": USER["_id"], "level": 2, "flags": []}], "groups": []},
        "public": False,
        "groups": sorted({e.get("group") for e in els if e.get("group")} | ({None} if any(not e.get("group") for e in els) else set()), key=lambda g: (g is None, g or "")),
        "created": a["created"],
        "updated": a["updated"],
        "creatorId": a["creatorId"],
        "updatedId": a.get("updatedId", a["creatorId"]),
    }
    if with_elements:
        doc["_elementQuery"] = {"count": len(els), "returned": len(els), "details": doc["_detailsCount"]}
    return doc


def _bump(a: dict, new_annotation: dict) -> None:
    a.setdefault("history", []).append({"_version": a["_version"], "annotation": a["annotation"], "updated": a["updated"]})
    a["annotation"] = new_annotation
    a["_version"] += 1
    a["updated"] = _now()
    a["updatedId"] = USER["_id"]


def _get(db: dict, annot_id: str) -> dict:
    a = db.get(annot_id)
    if a is None or not a.get("_active", True):
        raise HTTPException(400, f"Invalid annotation id ({annot_id}).")
    return a


@router.get("/annotation")
def list_annotations_db(itemId: str = "", limit: int = 50, offset: int = 0, name: str = ""):
    db = _load()
    rows = [a for a in db.values() if a.get("_active", True) and (not itemId or a["itemId"] == itemId) and (not name or a["annotation"].get("name") == name)]
    rows.sort(key=lambda a: a["created"], reverse=True)
    rows = rows[offset:] if not limit else rows[offset: offset + limit]
    return [_public_doc(a, False) for a in rows]


@router.post("/annotation")
async def create_annotation(request: Request, itemId: str):
    _item_doc(itemId)
    body = await request.json()
    body["elements"] = _ensure_ids(body.get("elements") or [])
    with _lock:
        db = _load()
        aid = _new_id()
        now = _now()
        db[aid] = {"_id": aid, "itemId": itemId, "annotation": body, "_version": 0, "_active": True, "created": now, "updated": now, "creatorId": USER["_id"]}
        _save(db)
    return _public_doc(db[aid], False)


@router.get("/annotation/images")
def annotated_images(limit: int = 50, offset: int = 0, creatorId: str = "", imageName: str = ""):
    db = _load()
    item_ids = []
    for a in sorted(db.values(), key=lambda a: a["updated"], reverse=True):
        if a.get("_active", True) and a["itemId"] not in item_ids and a["itemId"] in _slides():
            item_ids.append(a["itemId"])
    docs = [_item_doc(i) for i in item_ids]
    if imageName:
        docs = [d for d in docs if imageName.lower() in d["name"].lower()]
    return docs[offset: offset + limit] if limit else docs[offset:]


@router.get("/annotation/counts")
def annotation_counts(items: str = ""):
    db = _load()
    out = {}
    for iid in [i for i in items.split(",") if i]:
        out[iid] = sum(1 for a in db.values() if a.get("_active", True) and a["itemId"] == iid)
    return out


@router.get("/annotation/{annot_id}")
def get_annotation(annot_id: str, request: Request):
    """large_image semantics: region (left/right/top/bottom), sort by size, maxDetails budget,
    minElements floor; centroids=true returns the compact binary form."""
    a = _get(_load(), annot_id)
    params = dict(request.query_params)
    ix = _index(a)
    centroids = params.get("centroids", "").lower() == "true"
    idx, info = ix.query(params, centroids=centroids)
    doc = _public_doc(a, False)
    if centroids:
        payload = encode_centroid_response(doc, ix.centroid_records(idx), info)
        return Response(payload, media_type="application/octet-stream")
    doc["annotation"]["elements"] = [ix.elements[i] for i in idx]
    doc["_elementQuery"] = info
    # Serialize directly: FastAPI's jsonable_encoder walks every element dict and is
    # the bottleneck for ~60k-element responses.
    return Response(_json.dumps(doc, separators=(",", ":")), media_type="application/json")


@router.put("/annotation/{annot_id}")
async def put_annotation(annot_id: str, request: Request):
    body = await request.json()
    with _lock:
        db = _load()
        a = _get(db, annot_id)
        if "elements" in body:
            body["elements"] = _ensure_ids(body["elements"])
        else:
            body["elements"] = a["annotation"].get("elements", [])
        _bump(a, body)
        _save(db)
    return _public_doc(a, False)


@router.patch("/annotation/{annot_id}", status_code=204)
async def patch_annotation(annot_id: str, request: Request):
    patches = await request.json()
    with _lock:
        db = _load()
        a = _get(db, annot_id)
        ann = _json.loads(_json.dumps(a["annotation"]))
        els = {str(e["id"]): e for e in ann.get("elements", [])}
        for p in patches:
            op, path, value = p.get("op"), p.get("path", "").strip("/"), p.get("value")
            if op not in {"add", "replace", "remove"}:
                raise HTTPException(400, "patch has invalid op")
            if path.startswith("elements/id:"):
                eid = path.split(":", 1)[1].split("/", 1)[0].lower()
                if op == "remove":
                    els.pop(eid, None)
                else:
                    if op == "add" and eid in els:
                        raise HTTPException(400, f"Cannot add element {eid} as it already exists")
                    value["id"] = eid
                    els[eid] = value
            elif "/" not in path and path != "elements":
                if op == "remove":
                    ann.pop(path, None)
                else:
                    ann[path] = value
            else:
                raise HTTPException(400, f"patch path {path} is not handled")
        ann["elements"] = list(els.values())
        _bump(a, ann)
        _save(db)
    return Response(status_code=204)


@router.delete("/annotation/{annot_id}")
def delete_annotation(annot_id: str):
    with _lock:
        db = _load()
        a = _get(db, annot_id)
        a["_active"] = False
        a["updated"] = _now()
        _save(db)
    return {"message": f"Deleted annotation {annot_id}."}


@router.get("/annotation/{annot_id}/access")
def annotation_access(annot_id: str):
    _get(_load(), annot_id)
    return {"users": [{"id": USER["_id"], "level": 2, "login": USER["login"], "name": "Spike User", "flags": []}], "groups": [], "public": False}


@router.get("/annotation/{annot_id}/history")
def annotation_history(annot_id: str, limit: int = 0, offset: int = 0):
    a = _get(_load(), annot_id)
    versions = [{"_version": h["_version"], "updated": h["updated"], "_id": annot_id, "annotation": {k: v for k, v in h["annotation"].items() if k != "elements"}, "_elementCount": len(h["annotation"].get("elements", []))} for h in reversed(a.get("history", []))]
    return versions[offset: offset + limit] if limit else versions[offset:]
