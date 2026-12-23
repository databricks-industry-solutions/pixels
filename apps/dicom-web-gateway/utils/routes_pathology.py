"""
Route table for the pathology (whole-slide imaging) viewer API.

Mounted at ``/api/pathology/v1`` (the viewer's Girder ``apiRoot``). Paths and response
shapes follow the Girder / large_image REST API that the HistomicsUI front end calls;
handlers live in :mod:`utils.handlers._pathology`. Every route 404s unless
``PATHOLOGY_ENABLED=true``.
"""

from fastapi import APIRouter, Query, Request

from .handlers import _pathology as h

router = APIRouter(prefix="/api/pathology/v1", tags=["Pathology"])


# ── identity / settings ──────────────────────────────────────────────────
@router.get("/user/me")
def user_me(request: Request):
    return h.user_me(request)


@router.get("/histomicsui/settings")
def hui_settings(request: Request):
    return h.hui_settings(request)


# ── browsing: collection -> case folders -> slide items ─────────────────
@router.get("/collection")
def collections(request: Request):
    return h.list_collections(request)


@router.get("/user")
def users(request: Request):
    return h.list_users(request)


@router.get("/collection/{collection_id}")
def collection(request: Request, collection_id: str):
    return h.get_collection(request, collection_id)


@router.get("/collection/{collection_id}/details")
def collection_details(request: Request, collection_id: str):
    return h.collection_details(request, collection_id)


@router.get("/folder/{folder_id}")
def folder(request: Request, folder_id: str):
    return h.get_folder(request, folder_id)


@router.get("/folder/{folder_id}/details")
def folder_details(request: Request, folder_id: str):
    return h.folder_details(request, folder_id)


@router.get("/folder/{folder_id}/rootpath")
def folder_rootpath(request: Request, folder_id: str):
    return h.folder_rootpath(request, folder_id)


@router.get("/folder")
def folders(request: Request, parentType: str = Query("collection"), parentId: str = Query("")):
    return h.list_folders(request, parentType, parentId)


@router.get("/item")
def items(request: Request, folderId: str = Query(""), limit: int = Query(0)):
    return h.list_items(request, folderId, limit)


@router.get("/large_image/settings")
def large_image_settings(request: Request):
    return h.large_image_settings(request)


@router.get("/folder/{folder_id}/yaml_config/{name}")
def yaml_config(request: Request, folder_id: str, name: str):
    return h.yaml_config(request, folder_id, name)


# ── slides ───────────────────────────────────────────────────────────────
@router.get("/item/{item_id}")
def item(request: Request, item_id: str):
    return h.get_item(request, item_id)


@router.get("/file/{file_id}")
def file(request: Request, file_id: str):
    return h.get_file(request, file_id)


@router.get("/item/{item_id}/rootpath")
def rootpath(request: Request, item_id: str):
    return h.item_rootpath(request, item_id)


@router.get("/item/{item_id}/next_image")
def next_image(request: Request, item_id: str):
    return h.adjacent_item(request, item_id, +1)


@router.get("/item/{item_id}/previous_image")
def previous_image(request: Request, item_id: str):
    return h.adjacent_item(request, item_id, -1)


@router.get("/item/{item_id}/tiles")
def tiles_info(request: Request, item_id: str):
    return h.tiles_info(request, item_id)


@router.get("/item/{item_id}/tiles/zxy/{z}/{x}/{y}")
def tile(request: Request, item_id: str, z: int, x: int, y: int):
    return h.get_tile(request, item_id, z, x, y)


@router.get("/item/{item_id}/tiles/thumbnail")
def thumbnail(request: Request, item_id: str, width: int = 256, height: int = 256):
    return h.get_thumbnail(request, item_id, width, height)


@router.get("/item/{item_id}/tiles/images")
def associated_images(request: Request, item_id: str):
    return h.associated_images(request, item_id)


# ── annotations (read-only for now) + client stubs ──────────────────────
@router.get("/annotation")
def annotations(request: Request):
    return h.list_annotations(request)


@router.get("/annotation/images")
def annotated_images(request: Request):
    return h.empty_list(request)


@router.get("/annotation/counts")
def annotation_counts(request: Request, items: str = Query("")):
    return h.annotation_counts(request, items)


@router.get("/annotation/folder/{folder_id}")
def folder_annotations(request: Request, folder_id: str):
    return h.empty_list(request)


@router.get("/annotation/folder/{folder_id}/present")
def folder_has_annotations(request: Request, folder_id: str):
    return h.folder_has_annotations(request, folder_id)


@router.get("/annotation/folder/{folder_id}/create")
def can_create(request: Request, folder_id: str):
    return h.can_create_annotations(request)


@router.post("/annotation/item/{item_id}/plot/list")
def plot_list(request: Request, item_id: str):
    return h.empty_list(request)


@router.get("/slicer_cli_web/docker_image")
def docker_images(request: Request):
    return h.empty_object(request)


@router.api_route("/notification/stream", methods=["GET", "HEAD"])
def notification_stream(request: Request):
    return h.notification_stream(request)
