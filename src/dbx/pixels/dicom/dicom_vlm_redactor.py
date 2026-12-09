"""Turn ``VLMPhiDetector(localize=True)`` detections into redaction jobs for the existing ``Redactor``.

Each DICOM with localized PHI becomes one row in the ``<object_catalog>_redaction`` table format (the
same jobs the OHIF viewer creates for manual redaction): the padded PHI boxes are ``globalRedactions``,
applied to every frame (burned-in annotations are usually static across a cine loop). Then either:

    jobs = vlm_redaction_jobs(detections)
    # batch, no table
    results = Redactor(spark).redact(jobs, volume="catalog.schema.volume", dest_base_path="/redacted")
    # or queue them for the redactor job (reviewable, status tracked in the table)
    jobs.write.mode("append").saveAsTable("catalog.schema.object_catalog_redaction")
    Redactor(spark).process_from_table(source_table=..., volume=..., dest_base_path=..., checkpoint_location=...)

Files where the VLM reported PHI without a usable box get no job: find them in the detections with
``exists(response.phi, e -> e.box IS NULL)`` and review them manually.
"""

import json
import os
from datetime import datetime, timezone
from typing import Iterable, List

import pandas as pd
from pyspark.sql import functions as F

from dbx.pixels.dicom.dicom_utils import remove_dbfs_prefix
from dbx.pixels.logging import LoggerProvider

logger = LoggerProvider("VLMRedactionJobs")

JOB_SCHEMA = (
    "redaction_json string, study_instance_uid string, series_instance_uid string, "
    "new_series_instance_uid string, modality string, n_boxes int, error string"
)


def pad_box(box, rows: int, cols: int, pad_frac: float = 0.02, pad_px: int = 3) -> List[int]:
    """Pad a pixel box [x0, y0, x1, y1] (VLM boxes tend to be slightly tight) and clip it to the image.
    Returns inclusive corners, as used by ``redactor.utils.redact_frame``."""
    x0, y0, x1, y1 = [int(v) for v in box]
    px, py = int(cols * pad_frac) + pad_px, int(rows * pad_frac) + pad_px
    return [max(x0 - px, 0), max(y0 - py, 0), min(x1 + px, cols - 1), min(y1 + py, rows - 1)]


def _has_box(entity: dict) -> bool:
    box = entity.get("box")
    return box is not None and len(box) == 4


def new_series_uid(series_uid: str) -> str:
    """Deterministic new SeriesInstanceUID: every file of a source series gets the same redacted series."""
    from pydicom.uid import generate_uid

    return generate_uid(entropy_srcs=[str(series_uid), "dbx.pixels.VLMPhiDetector"])


def build_redaction_json(
    phi: Iterable[dict],
    rows: int,
    cols: int,
    file_path: str,
    study_uid: str = None,
    series_uid: str = None,
    modality: str = None,
    pad_frac: float = 0.02,
    pad_px: int = 3,
) -> dict:
    """Redaction JSON in the viewer / Redactor format for one file: one global (all-frames) redaction
    per localized PHI entity."""
    phi = list(phi)
    boxes = [pad_box(e["box"], rows, cols, pad_frac, pad_px) for e in phi if _has_box(e)]
    return {
        "filesToEdit": [file_path],
        "globalRedactions": [
            {"annotationUID": f"vlm-{i}", "imagePixelCoordinates": {"topLeft": b[:2], "bottomRight": b[2:]}}
            for i, b in enumerate(boxes)
        ],
        "frameRedactions": {},
        "studyInstanceUID": study_uid,
        "seriesInstanceUID": series_uid,
        "modality": modality,
        "enableFileOverwrite": False,
        "exportTimestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "totalFilesInSeries": 1,
        "totalGlobalRedactions": len(boxes),
        "totalFrameSpecificRedactions": 0,
        "totalRedactionAreas": len(boxes),
        "source": "VLMPhiDetector",
        "unlocalizedPhi": sum(1 for e in phi if not _has_box(e)),
    }


def detect_pixel_phi(path: str, extractor, max_width: int = 1024):
    """Detect burned-in PHI in one DICOM with a ``VLMPhiExtractor(localize=True)``. Reads only, writes nothing.

    Raises if detection fails or PHI is reported without a usable box (fail closed: the caller must
    not write a de-identified file for it).

    Returns:
        (phi, info): phi entities with pixel boxes, and {"phi_boxes", "boxes", "frames_analyzed",
        "prompt_tokens", "completion_tokens"}. ``boxes`` holds frame, type and pixel box of each
        entity (unpadded): info never contains PHI text, so it is safe to store.
    """
    local = remove_dbfs_prefix(path)
    if "://" in local:
        raise RuntimeError(f"pixel PHI detection needs a locally readable path (e.g. /Volumes/...), got {path}")
    res = extractor.extract(local, input_type="dicom", max_width=max_width)
    if res.error:
        raise RuntimeError(f"VLM pixel PHI detection failed: {res.error}")
    phi = res.phi or []
    unlocalized = sum(1 for e in phi if not _has_box(e))
    if unlocalized:
        raise RuntimeError(f"{unlocalized} pixel PHI item(s) reported without a box: manual review needed")
    return phi, {
        "phi_boxes": len(phi),
        "boxes": [{"frame": e.get("frame"), "type": e.get("type"), "box": [int(v) for v in e["box"]]} for e in phi],
        "frames_analyzed": res.frames_analyzed or [],
        "prompt_tokens": res.prompt_tokens,
        "completion_tokens": res.completion_tokens,
    }


def write_deidentified(
    source_path: str, header, phi: List[dict], dest_path: str, pad_frac: float = 0.02, pad_px: int = 3
) -> bool:
    """Write the single de-identified output file.

    With PHI boxes: frames are read one at a time from ``source_path``, masked (all frames) and
    re-encoded by ``redact_dcm``, under ``header`` (e.g. de-identified in memory, UIDs kept). Without:
    ``header`` (a full dataset incl. PixelData) is saved as is. Nothing else is written.

    Returns True if pixels were redacted.
    """
    from dbx.pixels.dicom.redactor.utils import redact_dcm

    source = remove_dbfs_prefix(source_path)
    dest_path = remove_dbfs_prefix(dest_path)
    if not phi:
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        header.save_as(dest_path)
        return False
    redaction_json = build_redaction_json(
        phi, int(header.Rows), int(header.Columns), source,
        header.get("StudyInstanceUID"), header.get("SeriesInstanceUID"), header.get("Modality"),
        pad_frac, pad_px,
    )
    redact_dcm(source, redaction_json, header=header, dest_path=dest_path)
    return True


def redaction_job_for_file(path: str, phi: List[dict], pad_frac: float = 0.02, pad_px: int = 3) -> dict:
    """Redaction job fields (JOB_SCHEMA) for one DICOM and its detected PHI entities."""
    import pydicom

    local = remove_dbfs_prefix(path)
    header = pydicom.dcmread(local, stop_before_pixels=True)
    study_uid, series_uid = header.get("StudyInstanceUID"), header.get("SeriesInstanceUID")
    modality = header.get("Modality")
    redaction_json = build_redaction_json(
        phi, int(header.Rows), int(header.Columns), local, study_uid, series_uid, modality, pad_frac, pad_px
    )
    return {
        "redaction_json": json.dumps(redaction_json),
        "study_instance_uid": None if study_uid is None else str(study_uid),
        "series_instance_uid": None if series_uid is None else str(series_uid),
        "new_series_instance_uid": new_series_uid(series_uid or local),
        "modality": None if modality is None else str(modality),
        "n_boxes": redaction_json["totalGlobalRedactions"],
        "error": None,
    }


def vlm_redaction_jobs(
    detections,
    detectCol: str = "response",
    pathCol: str = "path",
    pad_frac: float = 0.02,
    pad_px: int = 3,
    created_by: str = None,
):
    """
    Build ``Redactor`` jobs (``<object_catalog>_redaction`` table columns, status PENDING) from the output
    of ``VLMPhiDetector(localize=True)`` / ``DicomPhiPipeline(mode='detect', redactor='vlm')``.
    One job per file with at least one localized PHI box; files without PHI produce no job. Files whose
    job cannot be built (e.g. unreadable header) are returned with status FAILED and the error, so they
    are not silently skipped.

    Args:
        detections: DataFrame with `pathCol` and the detector struct `detectCol` (uses `<detectCol>.phi`)
        pad_frac, pad_px: box padding as a fraction of the image size plus pixels (VLM boxes are often tight)
        created_by: value for the created_by audit column (default: current_user())
    """

    @F.pandas_udf(JOB_SCHEMA)
    def job_udf(paths: pd.Series, phi_json: pd.Series) -> pd.DataFrame:
        out = []
        for path, phi_str in zip(paths, phi_json):
            phi = json.loads(phi_str) if isinstance(phi_str, str) else None
            if path is None or not phi:
                out.append({"n_boxes": 0})
                continue
            try:
                out.append(redaction_job_for_file(path, phi, pad_frac, pad_px))
            except Exception as e:
                logger.error(f"Could not build a redaction job for {path}: {e}")
                # keep the file in filesToEdit so the FAILED job can be traced back to its DICOM
                out.append({"n_boxes": 0, "error": str(e), "redaction_json": json.dumps(
                    {"filesToEdit": [remove_dbfs_prefix(path)], "source": "VLMPhiDetector"})})
        return pd.DataFrame(out, columns=[f.split()[0] for f in JOB_SCHEMA.split(", ")])

    null_ts, null_arr = F.lit(None).cast("timestamp"), F.lit(None).cast("array<string>")
    return (
        detections.withColumn("_job", job_udf(F.col(pathCol), F.to_json(F.col(f"{detectCol}.phi"))))
        .where("_job.n_boxes > 0 OR _job.error IS NOT NULL")
        .select(
            F.expr("uuid()").alias("redaction_id"),
            F.col("_job.study_instance_uid").alias("study_instance_uid"),
            F.col("_job.series_instance_uid").alias("series_instance_uid"),
            F.col("_job.modality").alias("modality"),
            F.parse_json(F.col("_job.redaction_json")).alias("redaction_json"),
            F.col("_job.n_boxes").alias("global_redactions_count"),
            F.lit(0).alias("frame_specific_redactions_count"),
            F.col("_job.n_boxes").alias("total_redaction_areas"),
            F.col("_job.new_series_instance_uid").alias("new_series_instance_uid"),
            null_arr.alias("output_file_paths"),
            F.when(F.col("_job.error").isNull(), "PENDING").otherwise("FAILED").alias("status"),
            F.when(F.col("_job.error").isNotNull(), F.array(F.col("_job.error"))).otherwise(null_arr).alias("error_messages"),
            F.current_timestamp().alias("insert_timestamp"),
            null_ts.alias("update_timestamp"),
            null_ts.alias("processing_start_timestamp"),
            null_ts.alias("processing_end_timestamp"),
            F.lit(None).cast("double").alias("processing_duration_seconds"),
            (F.lit(created_by) if created_by else F.expr("current_user()")).alias("created_by"),
            F.current_timestamp().alias("export_timestamp"),
        )
    )
