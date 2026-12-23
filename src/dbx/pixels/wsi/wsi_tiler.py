"""Convert whole-slide images into standard pyramidal tiled TIFFs for serving.

Databricks Apps can't open slide files directly (no ``/Volumes`` mount; files are read
through the Files API over HTTP), so the pathology viewer serves **pre-built tiles**.
Each slide becomes ONE pyramidal tiled TIFF (the Cloud-Optimized-GeoTIFF pattern):

* every zoom level from full resolution down to a single tile, each level half the
  previous (what tiled viewers such as HistomicsUI / GeoJS expect);
* 256 px JPEG tiles, each a complete JPEG stream, so a tile can be served to the
  browser as-is with **one HTTP byte-range read** of the file;
* resolution tags (microns per pixel) set, so OpenSlide, tifffile, QuPath, vips etc.
  open it as an ordinary pyramidal TIFF — the files stay usable outside Databricks;
* per-level tile byte offsets / counts returned as a manifest (stored in Delta and
  synced to Lakebase), so the gateway never has to parse TIFF headers per request.

One file per slide avoids the small-file problem of one-file-per-tile pyramids.

JPEG tiles are encoded with Pillow and written as pre-compressed bytes, so no
``imagecodecs`` is needed (it doesn't build on serverless).
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import time
from dataclasses import asdict, dataclass, field
from typing import Iterator, List, Optional

TILER_VERSION = "1"
DEFAULT_TILE_SIZE = 256
DEFAULT_JPEG_QUALITY = 90
THUMBNAIL_SIZE = 256  # max side of the per-slide thumbnail written next to the pyramid


def slide_id_for(path: str) -> str:
    """Stable 24-hex id for a slide, derived from its catalog path."""
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:24]


def pyramid_level_dims(width: int, height: int, tile_size: int = DEFAULT_TILE_SIZE) -> List[tuple]:
    """(width, height) of every level, full resolution first, halving until one tile."""
    dims = [(width, height)]
    while max(dims[-1]) > tile_size:
        w, h = dims[-1]
        dims.append((max(1, math.ceil(w / 2)), max(1, math.ceil(h / 2))))
    return dims


@dataclass
class PyramidLevel:
    level: int  # 0 = full resolution
    width: int
    height: int
    tiles_x: int
    tiles_y: int
    downsample: float
    offsets: List[int] = field(default_factory=list)  # row-major, one per tile
    bytecounts: List[int] = field(default_factory=list)


@dataclass
class PyramidManifest:
    slide_id: str
    source_path: str
    pyramid_path: str
    tiler_version: str
    tile_size: int
    tile_format: str
    jpeg_quality: int
    width: int
    height: int
    mpp_x: Optional[float]
    mpp_y: Optional[float]
    magnification: Optional[float]
    file_size: int
    tile_count: int
    thumbnail_path: Optional[str]
    seconds: float
    levels: List[PyramidLevel]

    def to_dict(self) -> dict:
        return asdict(self)


def _encode_jpeg(img, tile_size: int, quality: int) -> bytes:
    """Full-size RGB JPEG tile (edge tiles padded white), 4:2:0 like most scanners."""
    from PIL import Image

    if img.size != (tile_size, tile_size):
        canvas = Image.new("RGB", (tile_size, tile_size), (255, 255, 255))
        canvas.paste(img, (0, 0))
        img = canvas
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, subsampling=2, optimize=False)
    return buf.getvalue()


def _allow_precompressed_jpeg() -> None:
    """Let tifffile write pre-encoded JPEG tiles without ``imagecodecs``.

    tifffile writes iterator ``bytes`` as-is (never calling the encoder) but still resolves
    the JPEG encoder up front, which needs imagecodecs. Register a guard that raises if it
    is ever actually called, so a silent re-encode can't happen.
    """
    import tifffile

    codecs = getattr(tifffile.TIFF.COMPRESSORS, "_codecs", None)
    if codecs is None:  # tifffile internals changed; fall back to imagecodecs if installed
        return
    if 7 not in codecs:
        try:
            import imagecodecs  # noqa: F401  (real encoder available: leave tifffile alone)

            if hasattr(imagecodecs, "jpeg_encode"):
                return
        except ImportError:
            pass

        def _precompressed_only(*_args, **_kwargs):
            raise RuntimeError("wsi_tiler writes pre-encoded JPEG tiles; raw pixel data reached tifffile")

        codecs[7] = _precompressed_only


def _read_mpp(slide) -> tuple:
    import openslide

    props = slide.properties

    def _f(key):
        try:
            v = float(props.get(key))
            return v if math.isfinite(v) and v > 0 else None
        except (TypeError, ValueError):
            return None

    mpp_x, mpp_y = _f(openslide.PROPERTY_NAME_MPP_X), _f(openslide.PROPERTY_NAME_MPP_Y)
    # Implausible values (e.g. generic TIFFs reporting 1000 um/px) are dropped, not propagated.
    if mpp_x and not (0.01 <= mpp_x <= 100):
        mpp_x = None
    if mpp_y and not (0.01 <= mpp_y <= 100):
        mpp_y = None
    return mpp_x, mpp_y, _f(openslide.PROPERTY_NAME_OBJECTIVE_POWER)


def build_pyramid_tiff(
    source_path: str,
    dest_path: str,
    tile_size: int = DEFAULT_TILE_SIZE,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
    catalog_path: Optional[str] = None,
) -> PyramidManifest:
    """Write ``source_path`` (any OpenSlide format) as a pyramidal tiled TIFF at ``dest_path``.

    ``dest_path`` should be on local disk (random-access writes); copy it to the Volume
    afterwards (see :func:`tile_slide_to_volume`). ``catalog_path`` (default
    ``source_path``) is what the slide id is derived from.
    """
    import numpy as np
    import openslide
    import tifffile
    from openslide.deepzoom import DeepZoomGenerator

    t0 = time.time()
    _allow_precompressed_jpeg()
    catalog_path = catalog_path or source_path
    with openslide.OpenSlide(source_path) as slide:
        dz = DeepZoomGenerator(slide, tile_size=tile_size, overlap=0, limit_bounds=False)
        width, height = slide.dimensions
        dims = pyramid_level_dims(width, height, tile_size)
        top = dz.level_count - 1  # DeepZoom: highest level = full resolution
        if tuple(dz.level_dimensions[top]) != (width, height):
            raise RuntimeError(f"unexpected DeepZoom dimensions for {source_path}")
        mpp_x, mpp_y, mag = _read_mpp(slide)

        levels: List[PyramidLevel] = []
        os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
        description = json.dumps({
            "pixels_pyramid": TILER_VERSION,
            "slide_id": slide_id_for(catalog_path),
            "source": os.path.basename(catalog_path),
            "mpp_x": mpp_x, "mpp_y": mpp_y, "magnification": mag,
        })
        with tifffile.TiffWriter(dest_path, bigtiff=True) as tif:
            for k, (w, h) in enumerate(dims):
                dz_level = top - k
                if tuple(dz.level_dimensions[dz_level]) != (w, h):
                    raise RuntimeError(f"level {k} size mismatch: {dz.level_dimensions[dz_level]} vs {(w, h)}")
                tx, ty = math.ceil(w / tile_size), math.ceil(h / tile_size)

                def tiles(dz_level=dz_level, tx=tx, ty=ty) -> Iterator[bytes]:
                    for row in range(ty):
                        for col in range(tx):
                            yield _encode_jpeg(dz.get_tile(dz_level, (col, row)).convert("RGB"),
                                               tile_size, jpeg_quality)

                ds = width / w
                kwargs = {}
                if mpp_x and mpp_y:
                    # pixels per centimetre at this level
                    kwargs["resolution"] = (1e4 / (mpp_x * ds), 1e4 / (mpp_y * ds))
                    kwargs["resolutionunit"] = "CENTIMETER"
                tif.write(
                    tiles(), shape=(h, w, 3), dtype=np.uint8, tile=(tile_size, tile_size),
                    compression="jpeg", photometric="ycbcr", subsampling=(2, 2),
                    subfiletype=0 if k == 0 else 1, description=description if k == 0 else None,
                    metadata=None, **kwargs,
                )
                levels.append(PyramidLevel(level=k, width=w, height=h, tiles_x=tx, tiles_y=ty, downsample=ds))

    # Record where every tile landed in the file (read back from the IFDs).
    with tifffile.TiffFile(dest_path) as tf:
        if len(tf.pages) != len(levels):
            raise RuntimeError(f"wrote {len(levels)} levels but file has {len(tf.pages)} pages")
        for lvl, page in zip(levels, tf.pages):
            lvl.offsets = [int(o) for o in page.dataoffsets]
            lvl.bytecounts = [int(c) for c in page.databytecounts]
            if len(lvl.offsets) != lvl.tiles_x * lvl.tiles_y:
                raise RuntimeError(f"level {lvl.level}: {len(lvl.offsets)} tiles, expected {lvl.tiles_x * lvl.tiles_y}")

    return PyramidManifest(
        slide_id=slide_id_for(catalog_path), source_path=catalog_path, pyramid_path=dest_path,
        tiler_version=TILER_VERSION, tile_size=tile_size, tile_format="jpeg", jpeg_quality=jpeg_quality,
        width=width, height=height, mpp_x=mpp_x, mpp_y=mpp_y, magnification=mag,
        file_size=os.path.getsize(dest_path), tile_count=sum(len(lv.offsets) for lv in levels),
        thumbnail_path=None, seconds=round(time.time() - t0, 2), levels=levels,
    )


def write_thumbnail(slide_path: str, dest_path: str, size: int = THUMBNAIL_SIZE, quality: int = 85) -> str:
    """Small JPEG overview of a slide (max ``size`` px per side) for slide lists / pickers.

    Lets a viewer show a slide without touching its pyramid manifest: one small file, one read.
    Works on the source slide or on a pyramid TIFF this module wrote.
    """
    import openslide

    with openslide.OpenSlide(slide_path) as slide:
        img = slide.get_thumbnail((size, size)).convert("RGB")
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    img.save(dest_path, "JPEG", quality=quality)
    return dest_path


def read_tile(pyramid_path: str, manifest: dict, level: int, col: int, row: int) -> bytes:
    """Read one tile's JPEG bytes using the manifest offsets (what the gateway does via a
    Files API byte-range request)."""
    lv = manifest["levels"][level]
    i = row * lv["tiles_x"] + col
    with open(pyramid_path, "rb") as f:
        f.seek(lv["offsets"][i])
        return f.read(lv["bytecounts"][i])


# ---------------------------------------------------------------------------
# Spark job: tile every catalogued slide that has no current pyramid yet
# ---------------------------------------------------------------------------

MANIFEST_SCHEMA = (
    "slide_id string, source_path string, pyramid_path string, tiler_version string, "
    "tile_size int, tile_format string, jpeg_quality int, width bigint, height bigint, "
    "mpp_x double, mpp_y double, magnification double, file_size bigint, tile_count bigint, "
    "thumbnail_path string, "
    "seconds double, levels array<struct<level:int, width:bigint, height:bigint, tiles_x:int, "
    "tiles_y:int, downsample:double, offsets:array<bigint>, bytecounts:array<int>>>, "
    "status string, error string"
)


# Formats whose slide is spread over several files (can't be staged as one copy).
_MULTI_FILE_EXTENSIONS = (".mrxs", ".vms", ".vmu")


def tile_slide_to_volume(
    source_path: str,
    pyramid_dir: str,
    tile_size: int = DEFAULT_TILE_SIZE,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
    catalog_path: Optional[str] = None,
    stage_source: bool = True,
) -> dict:
    """Build the pyramid on local disk, then copy it to ``pyramid_dir`` (a UC Volume path).

    TIFF writing needs random-access writes, so the file is never written in place on
    the Volume. With ``stage_source`` (default) a single-file slide is first copied to
    local disk: OpenSlide does many small random reads, which are slow through the
    Volume's FUSE mount, while one sequential copy is fast. Returns a manifest row
    (``MANIFEST_SCHEMA``); failures are returned with ``status='FAILED'`` and the error,
    never silently skipped.
    """
    import shutil
    import tempfile

    catalog_path = catalog_path or source_path
    sid = slide_id_for(catalog_path)
    dest = os.path.join(pyramid_dir, f"{sid}.tiff")
    tmpdir = tempfile.mkdtemp(prefix="pixels_pyramid_")
    try:
        local = os.path.join(tmpdir, f"{sid}.tiff")
        read_from = source_path
        if stage_source and source_path.startswith("/Volumes/") and not source_path.lower().endswith(
                _MULTI_FILE_EXTENSIONS):
            read_from = os.path.join(tmpdir, "source" + os.path.splitext(source_path)[1])
            shutil.copyfile(source_path, read_from)
        m = build_pyramid_tiff(read_from, local, tile_size, jpeg_quality, catalog_path=catalog_path)
        thumb_local = write_thumbnail(local, os.path.join(tmpdir, f"{sid}.thumb.jpg"))
        os.makedirs(pyramid_dir, exist_ok=True)
        thumb_dest = os.path.join(pyramid_dir, f"{sid}.thumb.jpg")
        for src, dst in ((thumb_local, thumb_dest), (local, dest)):  # pyramid last: its presence = done
            part = dst + ".part"
            shutil.copyfile(src, part)
            os.replace(part, dst)
        row = m.to_dict()
        row.update(pyramid_path=dest, thumbnail_path=thumb_dest, status="OK", error=None)
        return row
    except Exception as exc:  # noqa: BLE001 — recorded per slide, surfaced by the job
        return {"slide_id": sid, "source_path": catalog_path, "pyramid_path": dest,
                "tiler_version": TILER_VERSION, "tile_size": tile_size, "tile_format": "jpeg",
                "jpeg_quality": jpeg_quality, "levels": [], "status": "FAILED",
                "error": f"{type(exc).__name__}: {exc}"[:2000]}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


class WSITiler:
    """Tile catalogued slides into pyramidal TIFFs and record them in a Delta manifest.

    Incremental: only slides with no ``status='OK'`` row for the current tiler version
    (or whose source changed since) are processed. One slide per Spark task.

    Args:
        spark: SparkSession
        catalog_table: the WSI catalog written by ``WSICatalog`` (``wsi_object_catalog``)
        manifest_table: Delta table for pyramid manifests (created if missing)
        pyramid_dir: UC Volume folder for the pyramid TIFFs, e.g.
            ``/Volumes/<catalog>/<schema>/<volume>/wsi_pyramids``
    """

    def __init__(self, spark, catalog_table: str, manifest_table: str, pyramid_dir: str,
                 tile_size: int = DEFAULT_TILE_SIZE, jpeg_quality: int = DEFAULT_JPEG_QUALITY):
        self.spark = spark
        self.catalog_table = catalog_table
        self.manifest_table = manifest_table
        self.pyramid_dir = pyramid_dir.rstrip("/")
        self.tile_size = tile_size
        self.jpeg_quality = jpeg_quality

    def ensure_manifest_table(self) -> None:
        self.spark.sql(
            f"CREATE TABLE IF NOT EXISTS {self.manifest_table} ({MANIFEST_SCHEMA}, "
            "source_modified timestamp, created_at timestamp) CLUSTER BY (slide_id)"
        )
        # Upgrade manifests created before per-slide thumbnails existed.
        if "thumbnail_path" not in self.spark.table(self.manifest_table).columns:
            self.spark.sql(f"ALTER TABLE {self.manifest_table} ADD COLUMNS (thumbnail_path string)")

    def backfill_thumbnails(self) -> dict:
        """Write thumbnails for already-tiled slides that have none (from their pyramid TIFF)."""
        import pandas as pd

        self.ensure_manifest_table()
        todo = self.spark.sql(
            f"SELECT slide_id, pyramid_path FROM {self.manifest_table} "
            "WHERE status = 'OK' AND thumbnail_path IS NULL"
        )
        n = todo.count()
        if n == 0:
            return {"pending": 0, "written": 0}

        def _thumbs(batches):
            for pdf in batches:
                out = []
                for sid, pyr in zip(pdf["slide_id"], pdf["pyramid_path"]):
                    local_pyr = pyr[len("dbfs:"):] if pyr.startswith("dbfs:") else pyr
                    dest = os.path.join(os.path.dirname(local_pyr), f"{sid}.thumb.jpg")
                    try:
                        write_thumbnail(local_pyr, dest)
                        out.append((sid, dest))
                    except Exception:  # noqa: BLE001 — leave NULL; the gateway falls back to the smallest tile
                        out.append((sid, None))
                yield pd.DataFrame(out, columns=["slide_id", "thumbnail_path"])

        staging = f"{self.manifest_table}__thumbs"
        (todo.repartition(n).mapInPandas(_thumbs, schema="slide_id string, thumbnail_path string")
         .write.mode("overwrite").saveAsTable(staging))
        self.spark.sql(f"""
            MERGE INTO {self.manifest_table} t USING {staging} s ON t.slide_id = s.slide_id
            WHEN MATCHED AND s.thumbnail_path IS NOT NULL THEN UPDATE SET thumbnail_path = s.thumbnail_path
        """)
        written = self.spark.table(staging).where("thumbnail_path IS NOT NULL").count()
        self.spark.sql(f"DROP TABLE IF EXISTS {staging}")
        return {"pending": n, "written": written}

    def pending(self, limit: Optional[int] = None):
        """Catalog rows that still need a pyramid (DataFrame of path, local_path, modificationTime)."""
        self.ensure_manifest_table()
        df = self.spark.sql(f"""
            SELECT c.path, c.local_path, c.modificationTime
            FROM {self.catalog_table} c
            LEFT ANTI JOIN (
                SELECT source_path, source_modified FROM {self.manifest_table}
                WHERE status = 'OK' AND tiler_version = '{TILER_VERSION}'
            ) m
            ON m.source_path = c.path AND m.source_modified >= c.modificationTime
        """)
        return df.limit(limit) if limit else df

    def run(self, limit: Optional[int] = None, partitions: Optional[int] = None) -> dict:
        """Tile pending slides; MERGE results into the manifest. Returns a summary."""
        import pandas as pd
        from pyspark.sql import functions as F

        todo = self.pending(limit)
        n = todo.count()
        if n == 0:
            return {"pending": 0, "ok": 0, "failed": 0}
        pyramid_dir, tile_size, q = self.pyramid_dir, self.tile_size, self.jpeg_quality
        out_cols = [c.split()[0] for c in _split_schema(MANIFEST_SCHEMA)]

        def _tile(batches):
            for pdf in batches:
                rows = []
                for path, local_path, mtime in zip(pdf["path"], pdf["local_path"], pdf["modificationTime"]):
                    row = tile_slide_to_volume(local_path, pyramid_dir, tile_size, q, catalog_path=path)
                    row["source_modified"] = mtime
                    rows.append(row)
                yield pd.DataFrame(rows, columns=out_cols + ["source_modified"])

        result = (
            todo.repartition(partitions or n)
            .mapInPandas(_tile, schema=f"{MANIFEST_SCHEMA}, source_modified timestamp")
            .withColumn("created_at", F.current_timestamp())
        )
        # Results are written once (each action would re-tile otherwise), then merged.
        staging = f"{self.manifest_table}__staging"
        result.write.mode("overwrite").option("overwriteSchema", "true").saveAsTable(staging)
        self.spark.sql(f"""
            MERGE INTO {self.manifest_table} t USING {staging} s ON t.slide_id = s.slide_id
            WHEN MATCHED THEN UPDATE SET *
            WHEN NOT MATCHED THEN INSERT *
        """)
        summary = (
            self.spark.table(staging).groupBy("status").count().collect()
        )
        self.spark.sql(f"DROP TABLE IF EXISTS {staging}")
        counts = {r["status"]: r["count"] for r in summary}
        return {"pending": n, "ok": counts.get("OK", 0), "failed": counts.get("FAILED", 0)}


def _split_schema(schema: str) -> List[str]:
    """Split a DDL schema string on top-level commas (ignores commas inside <...>)."""
    parts, depth, cur = [], 0, ""
    for ch in schema:
        depth += ch == "<"
        depth -= ch == ">"
        if ch == "," and depth == 0:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur.strip())
    return parts
