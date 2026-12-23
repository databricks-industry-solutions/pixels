"""Route tests for the pathology viewer API (utils/routes_pathology.py).

Mounts only the pathology router on a bare FastAPI app and replaces the two external
dependencies — the SQL client and the Files API range read — with fakes over a tiny
in-memory "pyramid" (three single-tile levels, each a real JPEG).

Run from apps/dicom-web-gateway:
    PYTHONPATH=.:../../src python -m pytest tests/test_pathology_routes.py -q
"""

import io
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from utils.handlers import _pathology as h
from utils.routes_pathology import router

SLIDE = "0123456789abcdef01234567"
OTHER = "fedcba9876543210fedcba98"


def _jpeg(color, size=(256, 256)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


# Three levels, full resolution first (manifest convention); one tile each for brevity,
# except level 0 which is 2x1 tiles.
TILES = {(0, 0, 0): _jpeg((255, 0, 0)), (0, 1, 0): _jpeg((200, 0, 0)),
         (1, 0, 0): _jpeg((0, 255, 0)), (2, 0, 0): _jpeg((0, 0, 255))}
BLOB = b"".join(TILES.values())
THUMB_JPEG = _jpeg((9, 12, 42), (128, 96))
OFFS = {}
pos = 0
for k, v in TILES.items():
    OFFS[k] = (pos, len(v))
    pos += len(v)


def _levels():
    return [
        {"level": 0, "width": 400, "height": 200, "tiles_x": 2, "tiles_y": 1, "downsample": 1.0,
         "offsets": [OFFS[(0, 0, 0)][0], OFFS[(0, 1, 0)][0]], "bytecounts": [OFFS[(0, 0, 0)][1], OFFS[(0, 1, 0)][1]]},
        {"level": 1, "width": 200, "height": 100, "tiles_x": 1, "tiles_y": 1, "downsample": 2.0,
         "offsets": [OFFS[(1, 0, 0)][0]], "bytecounts": [OFFS[(1, 0, 0)][1]]},
        {"level": 2, "width": 100, "height": 50, "tiles_x": 1, "tiles_y": 1, "downsample": 4.0,
         "offsets": [OFFS[(2, 0, 0)][0]], "bytecounts": [OFFS[(2, 0, 0)][1]]},
    ]


class FakeSQL:
    def __init__(self):
        self.calls = []

    thumbnail_path = "dbfs:/Volumes/c/s/v/wsi_pyramids/x.thumb.jpg"

    def execute(self, sql, parameters=None, user_token=None):
        self.calls.append((sql, parameters, user_token))
        if "element_at(levels, -1)" in sql:  # thumbnail lookup: never the full manifest
            if parameters["slide_id"] != SLIDE:
                return []
            return [[self.thumbnail_path, "dbfs:/Volumes/c/s/v/wsi_pyramids/x.tiff", json.dumps(_levels()[-1])]]
        if "WHERE m.slide_id" in sql:
            if parameters["slide_id"] != SLIDE:
                return []
            return [[SLIDE, "dbfs:/Volumes/c/s/v/wsi/case1/slide.svs", "dbfs:/Volumes/c/s/v/wsi_pyramids/x.tiff",
                     256, "jpeg", 400, 200, 0.5, 0.5, 20.0, len(BLOB), json.dumps(_levels()), "case1", "aperio",
                     "2026-12-23 12:00:00"]]
        if "GROUP BY" in sql:
            return [["case1", 2]]
        return [[SLIDE, "dbfs:/Volumes/c/s/v/wsi/case1/slide.svs", "case1", 400, 200, len(BLOB)],
                [OTHER, "dbfs:/Volumes/c/s/v/wsi/case1/slide2.svs", "case1", 400, 200, 10]]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("PATHOLOGY_ENABLED", "true")
    monkeypatch.setenv("PATHOLOGY_MANIFEST_TABLE", "c.s.wsi_pyramids")
    monkeypatch.setenv("PATHOLOGY_CATALOG_TABLE", "c.s.wsi_object_catalog")
    monkeypatch.setattr(h, "USE_USER_AUTH", True)
    monkeypatch.setattr(h, "resolve_user_token", lambda req: req.headers.get("X-Forwarded-Access-Token", "tok"))
    sql = FakeSQL()
    monkeypatch.setattr(h, "get_sql_client", lambda: sql)
    reads = []

    def fake_range(path, offset, length, token):
        reads.append((path, offset, length, token))
        return BLOB[offset:offset + length]

    monkeypatch.setattr(h, "_range_read", fake_range)
    files = []

    def fake_read_file(path, token):
        files.append((path, token))
        return THUMB_JPEG

    monkeypatch.setattr(h, "_read_file", fake_read_file)
    h._manifest_cache.clear()
    h._small_cache.clear()
    h._tile_cache._d.clear()
    h._tile_cache._size = 0
    app = FastAPI()
    app.include_router(router)
    c = TestClient(app)
    c.sql, c.reads, c.files = sql, reads, files
    return c


def test_disabled_by_default(monkeypatch, client):
    monkeypatch.setenv("PATHOLOGY_ENABLED", "false")
    r = client.get(f"/api/pathology/v1/item/{SLIDE}/tiles")
    assert r.status_code == 404 and "disabled" in r.json()["detail"]


def test_tiles_info_and_item_doc(client):
    info = client.get(f"/api/pathology/v1/item/{SLIDE}/tiles").json()
    assert info == {"levels": 3, "sizeX": 400, "sizeY": 200, "tileWidth": 256, "tileHeight": 256,
                    "magnification": 20.0, "mm_x": 0.0005, "mm_y": 0.0005, "dtype": "uint8", "bandCount": 3}
    item = client.get(f"/api/pathology/v1/item/{SLIDE}").json()
    assert item["_id"] == SLIDE and item["name"] == "slide.svs" and item["meta"]["case_id"] == "case1"


def test_tile_z_maps_lowest_resolution_first_and_uses_user_token(client):
    hdr = {"X-Forwarded-Access-Token": "user-token-1", "X-Forwarded-Email": "a@x.com"}
    low = client.get(f"/api/pathology/v1/item/{SLIDE}/tiles/zxy/0/0/0", headers=hdr)
    full = client.get(f"/api/pathology/v1/item/{SLIDE}/tiles/zxy/2/1/0", headers=hdr)
    assert low.status_code == full.status_code == 200 and low.headers["content-type"] == "image/jpeg"
    assert low.content == TILES[(2, 0, 0)]       # z=0 -> manifest level 2 (smallest)
    assert full.content == TILES[(0, 1, 0)]      # z=2 -> manifest level 0 (full res), tile (1,0)
    assert {r[3] for r in client.reads} == {"user-token-1"}
    assert {r[0] for r in client.reads} == {"/Volumes/c/s/v/wsi_pyramids/x.tiff"}  # dbfs: stripped
    assert all(call[2] == "user-token-1" for call in client.sql.calls)


def test_tile_bounds_and_bad_ids(client):
    assert client.get(f"/api/pathology/v1/item/{SLIDE}/tiles/zxy/3/0/0").status_code == 400
    assert client.get(f"/api/pathology/v1/item/{SLIDE}/tiles/zxy/2/2/0").status_code == 404
    assert client.get("/api/pathology/v1/item/not-an-id/tiles").status_code == 400
    assert client.get(f"/api/pathology/v1/item/{'a' * 24}/tiles").status_code == 400  # unknown slide


def test_manifest_cached_per_user_and_tiles_cached(client):
    a = {"X-Forwarded-Access-Token": "ta", "X-Forwarded-Email": "a@x.com"}
    b = {"X-Forwarded-Access-Token": "tb", "X-Forwarded-Email": "b@x.com"}
    for _ in range(3):
        client.get(f"/api/pathology/v1/item/{SLIDE}/tiles/zxy/1/0/0", headers=a)
    slide_queries = [c for c in client.sql.calls if "WHERE m.slide_id" in c[0]]
    assert len(slide_queries) == 1 and len(client.reads) == 1
    client.get(f"/api/pathology/v1/item/{SLIDE}/tiles/zxy/1/0/0", headers=b)
    slide_queries = [c for c in client.sql.calls if "WHERE m.slide_id" in c[0]]
    assert len(slide_queries) == 2 and slide_queries[-1][2] == "tb"  # b's own access check
    assert len(client.reads) == 1  # tile bytes reused after b's check passed


def test_cache_not_shared_when_proxy_forwards_one_email(client):
    """Viewer->gateway hop: same X-Forwarded-Email (the viewer app) for different users."""
    same_email = "viewer-app-sp@databricks"
    client.get(f"/api/pathology/v1/item/{SLIDE}/tiles", headers={"X-Forwarded-Access-Token": "user-a", "X-Forwarded-Email": same_email})
    client.get(f"/api/pathology/v1/item/{SLIDE}/tiles", headers={"X-Forwarded-Access-Token": "user-b", "X-Forwarded-Email": same_email})
    tokens = [c[2] for c in client.sql.calls if "WHERE m.slide_id" in c[0]]
    assert tokens == ["user-a", "user-b"]  # each user ran their own access check


def test_phi_associated_images_not_exposed_and_read_only(client):
    assert client.get(f"/api/pathology/v1/item/{SLIDE}/tiles/images").json() == []
    assert client.get("/api/pathology/v1/annotation/folder/x/create").json() is False
    assert client.get("/api/pathology/v1/annotation", params={"itemId": SLIDE}).json() == []


def test_browse_cases_items_and_adjacent(client):
    col = client.get("/api/pathology/v1/collection").json()[0]
    folders = client.get("/api/pathology/v1/folder", params={"parentType": "collection", "parentId": col["_id"]}).json()
    assert [f["name"] for f in folders] == ["case1"]
    items = client.get("/api/pathology/v1/item", params={"folderId": folders[0]["_id"]}).json()
    assert [i["_id"] for i in items] == [SLIDE, OTHER]
    assert client.get(f"/api/pathology/v1/item/{SLIDE}/next_image").json()["_id"] == OTHER
    root = client.get(f"/api/pathology/v1/item/{SLIDE}/rootpath").json()
    assert [r["type"] for r in root] == ["collection", "folder"] and root[1]["object"]["name"] == "case1"


def test_open_image_dialog_routes(client):
    assert client.get("/api/pathology/v1/user", params={"limit": 25}).json() == []
    col = client.get("/api/pathology/v1/collection").json()[0]
    assert client.get(f"/api/pathology/v1/collection/{col['_id']}").json()["name"] == "Pixels WSI"
    assert client.get(f"/api/pathology/v1/collection/{col['_id']}/details").json() == {"nFolders": 1}
    fid = client.get("/api/pathology/v1/folder", params={"parentType": "collection", "parentId": col["_id"]}).json()[0]["_id"]
    assert client.get(f"/api/pathology/v1/folder/{fid}").json()["name"] == "case1"
    assert client.get(f"/api/pathology/v1/folder/{fid}/details").json() == {"nItems": 2, "nFolders": 0}
    assert client.get(f"/api/pathology/v1/folder/{fid}/rootpath").json()[0]["type"] == "collection"
    assert client.get("/api/pathology/v1/folder", params={"parentType": "folder", "parentId": fid}).json() == []
    assert client.get(f"/api/pathology/v1/folder/{'b' * 24}").status_code == 400


def test_item_list_supporting_routes(client):
    st = client.get("/api/pathology/v1/large_image/settings").json()
    assert st["large_image.show_thumbnails"] is True and st["large_image.show_extra"] == "{}"
    assert client.get("/api/pathology/v1/annotation/folder/x/present").json() is False
    assert client.get("/api/pathology/v1/annotation/images", params={"limit": 50}).json() == []
    assert client.get("/api/pathology/v1/annotation/counts", params={"items": f"{SLIDE},{OTHER}"}).json() == {SLIDE: 0, OTHER: 0}
    assert client.get("/api/pathology/v1/annotation/folder/x").json() == []
    first = client.get("/api/pathology/v1/item", params={"limit": 1}).json()
    assert [i["_id"] for i in first] == [SLIDE]  # no folderId -> all slides (default landing)


def test_yaml_config_defaults_match_girder(client):
    cfg = client.get("/api/pathology/v1/folder/x/yaml_config/.large_image_config.yaml").json()
    assert [c["value"] for c in cfg["itemList"]["columns"]] == ["thumbnail", "name", "updated", "size", "controls"]
    assert [c["value"] for c in cfg["itemListDialog"]["columns"]] == ["thumbnail", "name", "updated", "size"]
    assert client.get("/api/pathology/v1/folder/x/yaml_config/.histomicsui_config.yaml").json() is None


def test_thumbnail_reads_tiny_file_not_manifest(client):
    hdr = {"X-Forwarded-Access-Token": "tok-t"}
    r = client.get(f"/api/pathology/v1/item/{SLIDE}/tiles/thumbnail", params={"width": 160, "height": 100}, headers=hdr)
    assert r.status_code == 200 and r.content == THUMB_JPEG and r.headers["content-type"] == "image/jpeg"
    assert client.files == [("/Volumes/c/s/v/wsi_pyramids/x.thumb.jpg", "tok-t")]
    assert not client.reads  # no pyramid range reads
    assert not [c for c in client.sql.calls if "WHERE m.slide_id" in c[0]]  # full manifest never queried
    client.get(f"/api/pathology/v1/item/{SLIDE}/tiles/thumbnail", headers=hdr)
    assert len(client.files) == 1  # cached


def test_thumbnail_falls_back_to_smallest_tile(client):
    client.sql.thumbnail_path = None
    r = client.get(f"/api/pathology/v1/item/{SLIDE}/tiles/thumbnail")
    assert r.status_code == 200 and r.content == TILES[(2, 0, 0)]
    assert not client.files and len(client.reads) == 1  # one range read of the single smallest tile
    assert client.get(f"/api/pathology/v1/item/{'c' * 24}/tiles/thumbnail").status_code == 400


def test_list_queries_cached_per_user(client):
    for _ in range(3):
        client.get("/api/pathology/v1/item", params={"limit": 1}, headers={"X-Forwarded-Access-Token": "u1"})
    assert len([c for c in client.sql.calls if "ORDER BY m.source_path" in c[0]]) == 1
    client.get("/api/pathology/v1/item", params={"limit": 1}, headers={"X-Forwarded-Access-Token": "u2"})
    assert len([c for c in client.sql.calls if "ORDER BY m.source_path" in c[0]]) == 2  # other user, own query
