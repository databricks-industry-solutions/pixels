"""Unit tests for dbx.pixels.wsi.wsi_tiler (pyramidal tiled TIFFs for the pathology viewer).

Self-contained: generates a small tiled TIFF with a gradient + pattern, so no network or
workspace is needed. Run locally with ``--noconftest`` (see tests/dbx/test_wsi.py).
"""

import io

import numpy as np
import pytest

openslide = pytest.importorskip("openslide")
tifffile = pytest.importorskip("tifffile")
PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from dbx.pixels.wsi.wsi_tiler import (  # noqa: E402
    MANIFEST_SCHEMA,
    _split_schema,
    build_pyramid_tiff,
    pyramid_level_dims,
    read_tile,
    slide_id_for,
    tile_slide_to_volume,
)

W, H = 900, 700  # not multiples of 256: exercises edge tiles


@pytest.fixture(scope="module")
def source_tiff(tmp_path_factory):
    """A tiled RGB TIFF OpenSlide opens as generic-tiff (two levels, 0.5 um/px)."""
    yy, xx = np.mgrid[0:H, 0:W]
    img = np.stack([(xx * 255 // W), (yy * 255 // H), ((xx // 32 + yy // 32) % 2) * 200], axis=-1).astype(np.uint8)
    path = tmp_path_factory.mktemp("tiler") / "source.tiff"
    with tifffile.TiffWriter(path) as tw:
        tw.write(img, tile=(256, 256), photometric="rgb", resolution=(2e4, 2e4), resolutionunit="CENTIMETER",
                 subfiletype=0, metadata=None)
        tw.write(img[::2, ::2], tile=(256, 256), photometric="rgb", subfiletype=1, metadata=None)
    return str(path), img


def test_pyramid_level_dims_halves_to_one_tile():
    assert pyramid_level_dims(900, 700) == [(900, 700), (450, 350), (225, 175)]
    assert pyramid_level_dims(51200, 38144)[-1] == (200, 149)
    assert len(pyramid_level_dims(51200, 38144)) == 9
    assert pyramid_level_dims(100, 80) == [(100, 80)]


def test_slide_id_is_stable_24_hex():
    a = slide_id_for("/Volumes/c/s/v/slide.svs")
    assert a == slide_id_for("/Volumes/c/s/v/slide.svs")
    assert len(a) == 24 and int(a, 16) >= 0
    assert a != slide_id_for("/Volumes/c/s/v/other.svs")


def test_manifest_schema_splits_top_level_columns():
    cols = [c.split()[0] for c in _split_schema(MANIFEST_SCHEMA)]
    assert cols[0] == "slide_id" and "levels" in cols and cols[-1] == "error"
    assert len(cols) == len(set(cols))


def test_build_pyramid_is_a_standard_pyramidal_tiff(source_tiff, tmp_path):
    src, _ = source_tiff
    dst = tmp_path / "pyr.tiff"
    m = build_pyramid_tiff(src, str(dst), catalog_path="/Volumes/c/s/v/source.tiff")
    assert [(lv.width, lv.height) for lv in m.levels] == [(900, 700), (450, 350), (225, 175)]
    assert [(lv.tiles_x, lv.tiles_y) for lv in m.levels] == [(4, 3), (2, 2), (1, 1)]
    assert m.tile_count == 12 + 4 + 1
    assert m.slide_id == slide_id_for("/Volumes/c/s/v/source.tiff")
    assert m.mpp_x == pytest.approx(0.5)
    # Other tools see an ordinary pyramidal TIFF with the right resolution
    with openslide.OpenSlide(str(dst)) as s:
        assert openslide.OpenSlide.detect_format(str(dst)) == "generic-tiff"
        assert s.dimensions == (W, H) and s.level_count == 3
        assert float(s.properties["openslide.mpp-x"]) == pytest.approx(0.5, rel=1e-3)


def test_served_tile_bytes_match_openslide_decode(source_tiff, tmp_path):
    src, img = source_tiff
    dst = tmp_path / "pyr.tiff"
    m = build_pyramid_tiff(src, str(dst)).to_dict()
    with openslide.OpenSlide(str(dst)) as s:
        for level, col, row in [(0, 0, 0), (0, 3, 2), (1, 1, 1), (2, 0, 0)]:
            tile = Image.open(io.BytesIO(read_tile(str(dst), m, level, col, row)))
            assert tile.format == "JPEG" and tile.size == (256, 256)
            lv = m["levels"][level]
            x0, y0 = col * 256, row * 256
            w, h = min(256, lv["width"] - x0), min(256, lv["height"] - y0)
            ds = lv["downsample"]
            ref = np.asarray(s.read_region((int(x0 * ds), int(y0 * ds)), level, (w, h)).convert("RGB"))
            got = np.asarray(tile.convert("RGB"))[:h, :w]
            assert np.abs(got.astype(int) - ref.astype(int)).max() == 0  # same bytes, same decode
    # and close to the original pixels (lossy 4:2:0 JPEG; this synthetic hard-edged pattern is a
    # worst case ~29 dB — real H&E tissue measured 33.8 dB at q90 on CMU-1.ndpi)
    with openslide.OpenSlide(str(dst)) as s:
        full = np.asarray(s.read_region((0, 0), 0, (W, H)).convert("RGB")).astype(float)
    psnr = 10 * np.log10(255**2 / ((full - img.astype(float)) ** 2).mean())
    assert psnr > 25


def test_tile_slide_to_volume_copies_and_reports_failures(source_tiff, tmp_path):
    src, _ = source_tiff
    out = tmp_path / "volume" / "wsi_pyramids"
    row = tile_slide_to_volume(src, str(out), catalog_path="/Volumes/c/s/v/source.tiff")
    assert row["status"] == "OK" and row["error"] is None
    assert (out / f"{row['slide_id']}.tiff").exists() and not list(out.glob("*.part"))
    # tiny thumbnail next to the pyramid, so slide lists never need the manifest
    thumb = out / f"{row['slide_id']}.thumb.jpg"
    assert row["thumbnail_path"] == str(thumb) and thumb.exists()
    img = Image.open(thumb)
    assert img.format == "JPEG" and max(img.size) <= 256 and thumb.stat().st_size < 50_000
    bad = tile_slide_to_volume(str(tmp_path / "missing.svs"), str(out))
    assert bad["status"] == "FAILED" and bad["error"] and bad["levels"] == []
