"""
WADO-RS / WADO-URI / Path-resolution / Prime handlers.

* GET  /api/dicomweb/studies/{study}/series/{series}/metadata
* GET  /api/dicomweb/studies/{study}/series/{series}/instances/{instance}
* GET  /api/dicomweb/studies/{…}/instances/{instance}/frames/{frameList}
* GET  /api/dicomweb/studies/{…}/instances/{instance}/bulkdata/{tagPath}
* GET  /api/dicomweb/wado?requestType=WADO&studyUID=…&objectUID=…
* POST /api/dicomweb/resolve_paths
* POST /api/dicomweb/prime
"""

import concurrent.futures
import inspect
import json
import os
import threading
import time
import uuid
import zlib
from collections.abc import Iterable, Iterator

import anyio
from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from starlette.concurrency import iterate_in_threadpool

from dbx.pixels.databricks_file import DatabricksFile
from dbx.pixels.logging import LoggerProvider

from .. import timing_decorator
from ..cache import bot_cache
from ..dicom_io import compute_full_bot, file_prefetcher
from ..dicom_tags import TRANSFER_SYNTAX_TO_MIME
from ..request_ctx import current_request_id
from ._common import get_dicomweb_wrapper, lb_utils

logger = LoggerProvider("DICOMweb.WADO")

# Native (uncompressed) pixel data compresses ~2.5x with gzip level 1 at a few
# ms per MB, which matters for large raw frames (e.g. ultrasound cine).
# Encapsulated syntaxes (JPEG, J2K, HTJ2K, …) are already compressed and are
# sent as-is.  ``PIXELS_FRAME_GZIP_LEVEL=0`` disables frame compression.
_UNCOMPRESSED_TRANSFER_SYNTAXES = frozenset(
    {
        "1.2.840.10008.1.2",  # Implicit VR Little Endian
        "1.2.840.10008.1.2.1",  # Explicit VR Little Endian
        "1.2.840.10008.1.2.2",  # Explicit VR Big Endian
    }
)
try:
    _FRAME_GZIP_LEVEL = min(9, max(0, int(os.getenv("PIXELS_FRAME_GZIP_LEVEL", "1"))))
except ValueError:
    _FRAME_GZIP_LEVEL = 1


# Frame responses pull from a blocking generator (it may wait up to minutes for
# a progressive stream to reach the frame).  They get their own thread
# limiter so they can never use up the default AnyIO limiter that every
# other sync route (QIDO, metadata, ...) needs.
try:
    _FRAME_THREAD_TOKENS = max(1, int(os.getenv("DICOMWEB_FRAME_THREAD_TOKENS", "96")))
except ValueError:
    _FRAME_THREAD_TOKENS = 96
_frame_limiter: anyio.CapacityLimiter | None = None

# anyio >= 4.1 renamed ``cancellable`` to ``abandon_on_cancel``.
_ABANDON_KW = (
    "abandon_on_cancel"
    if "abandon_on_cancel" in inspect.signature(anyio.to_thread.run_sync).parameters
    else "cancellable"
)
_DONE = object()


def frame_limiter() -> anyio.CapacityLimiter:
    """Thread limiter for frame requests (created lazily inside the event loop)."""
    global _frame_limiter
    if _frame_limiter is None:
        _frame_limiter = anyio.CapacityLimiter(_FRAME_THREAD_TOKENS)
    return _frame_limiter


async def _iterate_frames(body: Iterator[bytes], cancel: threading.Event):
    """Async view of the blocking frame generator.

    Each ``next()`` runs in a thread from the frame limiter.  When the
    client disconnects, Starlette cancels this iterator; the pending thread
    call is abandoned (its limiter token is released at once) and *cancel*
    is set so the generator's waits return within ``_CANCEL_POLL_S``
    instead of holding the thread until their timeout.
    """
    limiter = frame_limiter()
    try:
        while True:
            chunk = await anyio.to_thread.run_sync(
                next, body, _DONE, limiter=limiter, **{_ABANDON_KW: True}
            )
            if chunk is _DONE:
                return
            yield chunk
    finally:
        cancel.set()


def _accepts_gzip(request: Request) -> bool:
    """True if ``Accept-Encoding`` allows gzip with q > 0.

    An explicit ``gzip`` entry takes precedence over the ``*`` wildcard.
    """
    qvalues: dict[str, float] = {}
    for coding in request.headers.get("accept-encoding", "").lower().split(","):
        name, _, params = coding.partition(";")
        q = 1.0
        for param in params.split(";"):
            key, _, value = param.partition("=")
            if key.strip() == "q":
                try:
                    q = float(value)
                except ValueError:
                    q = 0.0
        qvalues[name.strip()] = q
    return qvalues.get("gzip", qvalues.get("*", 0.0)) > 0


def _gzip_stream(chunks: Iterable[bytes], level: int) -> Iterator[bytes]:
    """Gzip *chunks* incrementally, yielding compressed output as it is produced."""
    compressor = zlib.compressobj(level, zlib.DEFLATED, 31)
    for chunk in chunks:
        out = compressor.compress(chunk)
        if out:
            yield out
    yield compressor.flush()


# ---------------------------------------------------------------------------
# WADO-RS handlers
# ---------------------------------------------------------------------------


@timing_decorator
def dicomweb_wado_series_metadata(
    request: Request, study_instance_uid: str, series_instance_uid: str
) -> StreamingResponse:
    """GET /api/dicomweb/studies/{study}/series/{series}/metadata

    Streams the JSON array from Arrow batches.  Each ``meta`` is slimmed on
    the warehouse and filtered per instance (``filter_dicom_json``), with
    oversized binary values replaced by ``BulkDataURI`` references.
    """
    logger.debug(
        "WADO_METADATA req_id=%s study=%s series=%s",
        current_request_id(),
        study_instance_uid,
        series_instance_uid,
    )
    try:
        wrapper = get_dicomweb_wrapper(request)
        stream = wrapper.retrieve_series_metadata(study_instance_uid, series_instance_uid)
    except Exception:
        logger.error(
            "WADO_METADATA_FAIL req_id=%s study=%s series=%s",
            current_request_id(),
            study_instance_uid,
            series_instance_uid,
            exc_info=True,
        )
        raise
    return StreamingResponse(iterate_in_threadpool(stream), media_type="application/dicom+json")


@timing_decorator
def dicomweb_wado_study_metadata(
    request: Request, study_instance_uid: str
) -> StreamingResponse:
    """GET /api/dicomweb/studies/{study}/metadata

    Streams the JSON array of DICOM metadata for every instance in a
    study.  Same approach as the series-level variant but scoped to the
    entire study.
    """
    wrapper = get_dicomweb_wrapper(request)
    stream = wrapper.retrieve_study_metadata(study_instance_uid)
    return StreamingResponse(iterate_in_threadpool(stream), media_type="application/dicom+json")


def dicomweb_wado_instance(
    request: Request,
    study_instance_uid: str,
    series_instance_uid: str,
    sop_instance_uid: str,
) -> StreamingResponse:
    """GET /api/dicomweb/studies/{study}/series/{series}/instances/{instance}

    Streams the full DICOM file directly from Databricks Volumes → client
    without buffering the entire file in server memory.
    """
    logger.debug(
        "WADO_INSTANCE req_id=%s study=%s series=%s instance=%s",
        current_request_id(),
        study_instance_uid,
        series_instance_uid,
        sop_instance_uid,
    )
    try:
        wrapper = get_dicomweb_wrapper(request)
        stream, content_length = wrapper.retrieve_instance(
            study_instance_uid,
            series_instance_uid,
            sop_instance_uid,
        )
    except Exception:
        logger.error(
            "WADO_INSTANCE_FAIL req_id=%s study=%s series=%s instance=%s",
            current_request_id(),
            study_instance_uid,
            series_instance_uid,
            sop_instance_uid,
            exc_info=True,
        )
        raise
    headers: dict[str, str] = {"Cache-Control": "private, max-age=3600"}
    if content_length:
        headers["Content-Length"] = content_length
    return StreamingResponse(
        iterate_in_threadpool(stream), media_type="application/dicom", headers=headers
    )


@timing_decorator
def dicomweb_wado_bulkdata(
    request: Request,
    study_instance_uid: str,
    series_instance_uid: str,
    sop_instance_uid: str,
    tag_path: str,
) -> Response:
    """GET /api/dicomweb/studies/{study}/series/{series}/instances/{instance}/bulkdata/{tagPath}

    Returns the bytes of one oversized element that the metadata routes
    replaced with a ``BulkDataURI``.  Single part ``application/octet-stream``
    by default (what OHIF requests with ``singlepart: bulkdata``), or
    ``multipart/related`` when the ``Accept`` header asks for it.
    """
    try:
        wrapper = get_dicomweb_wrapper(request)
        data = wrapper.retrieve_bulkdata(
            study_instance_uid,
            series_instance_uid,
            sop_instance_uid,
            tag_path,
        )
    except Exception:
        logger.error(
            "WADO_BULKDATA_FAIL req_id=%s study=%s series=%s instance=%s tag_path=%s",
            current_request_id(),
            study_instance_uid,
            series_instance_uid,
            sop_instance_uid,
            tag_path,
            exc_info=True,
        )
        raise
    headers = {"Cache-Control": "private, max-age=3600"}
    if "multipart/related" in request.headers.get("accept", "").lower():
        boundary = f"BOUNDARY_{uuid.uuid4()}"
        body = (
            f"--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n".encode()
            + data
            + f"\r\n--{boundary}--\r\n".encode()
        )
        return Response(
            content=body,
            media_type=f"multipart/related; type=application/octet-stream; boundary={boundary}",
            headers=headers,
        )
    return Response(content=data, media_type="application/octet-stream", headers=headers)


@timing_decorator
def dicomweb_wado_instance_frames(
    request: Request,
    study_instance_uid: str,
    series_instance_uid: str,
    sop_instance_uid: str,
    frame_list: str,
) -> StreamingResponse:
    """GET /…/instances/{instance}/frames/{frameList}

    Streams the multipart response frame-by-frame: the client receives
    each frame as soon as it arrives from the Volumes byte-range read,
    without waiting for all frames to be fetched first.
    """
    wrapper = get_dicomweb_wrapper(request)

    try:
        frame_numbers = [int(f.strip()) for f in frame_list.split(",")]
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid frame list format")

    logger.debug(
        "WADO_FRAMES req_id=%s study=%s series=%s instance=%s frames=%s",
        current_request_id(),
        study_instance_uid,
        series_instance_uid,
        sop_instance_uid,
        frame_numbers,
    )

    cancel = threading.Event()
    try:
        # BOT resolution (cache/compute) happens eagerly — errors surface now
        frame_stream, transfer_syntax_uid = wrapper.retrieve_instance_frames(
            study_instance_uid,
            series_instance_uid,
            sop_instance_uid,
            frame_numbers,
            cancel=cancel,
        )

        mime_type = TRANSFER_SYNTAX_TO_MIME.get(transfer_syntax_uid, "application/octet-stream")
        boundary = f"BOUNDARY_{uuid.uuid4()}"

        def multipart_generator():
            """Yield multipart parts as each frame arrives from Volumes."""
            for idx, frame_data in enumerate(frame_stream):
                logger.debug(
                    f"Frame {idx + 1}: {len(frame_data)} bytes, "
                    f"first 4 bytes: {frame_data[:4].hex() if len(frame_data) >= 4 else 'N/A'}"
                )
                part_header = (
                    f"--{boundary}\r\n"
                    f"Content-Type: {mime_type};transfer-syntax={transfer_syntax_uid}\r\n\r\n"
                )
                yield part_header.encode() + frame_data + b"\r\n"
            yield f"--{boundary}--\r\n".encode()

        body = multipart_generator()
        headers = {"Cache-Control": "private, max-age=3600"}
        if (
            _FRAME_GZIP_LEVEL
            and transfer_syntax_uid in _UNCOMPRESSED_TRANSFER_SYNTAXES
            and _accepts_gzip(request)
        ):
            body = _gzip_stream(body, _FRAME_GZIP_LEVEL)
            headers["Content-Encoding"] = "gzip"
            headers["Vary"] = "Accept-Encoding"

        return StreamingResponse(
            _iterate_frames(body, cancel),
            media_type=f"multipart/related; type={mime_type}; boundary={boundary}",
            headers=headers,
        )
    except Exception:
        cancel.set()
        logger.error(
            "WADO_FRAMES_FAIL req_id=%s study=%s series=%s instance=%s frames=%s",
            current_request_id(),
            study_instance_uid,
            series_instance_uid,
            sop_instance_uid,
            frame_numbers,
            exc_info=True,
        )
        raise


# ---------------------------------------------------------------------------
# WADO-URI handler (legacy query-parameter style)
# ---------------------------------------------------------------------------


@timing_decorator
def dicomweb_wado_uri(request: Request) -> StreamingResponse | Response:
    """
    WADO-URI endpoint — legacy query-parameter object retrieval.

    Spec reference: DICOM PS3.18 §6.2
    https://dicom.nema.org/medical/dicom/current/output/chtml/part18/sect_6.2.html

    Required query parameters::

        requestType=WADO
        studyUID=<Study Instance UID>
        seriesUID=<Series Instance UID>
        objectUID=<SOP Instance UID>

    Optional query parameters::

        contentType   — ``application/dicom`` (default) returns the raw
                        DICOM Part-10 file.  Other values (e.g.
                        ``image/jpeg``, ``image/png``) are **not yet
                        supported** and will return 406.
        frameNumber   — 1-indexed frame number.  When provided, only that
                        single frame is returned (multipart response,
                        same as WADO-RS frames).
        transferSyntax — requested Transfer Syntax UID (informational;
                         the file is returned as-is).

    Example request::

        GET /api/dicomweb/wado?requestType=WADO
            &studyUID=1.2.3
            &seriesUID=1.2.3.4
            &objectUID=1.2.3.4.5
            &contentType=application%2Fdicom

    Returns:
        ``StreamingResponse`` with the DICOM file, or a single-frame
        multipart response when ``frameNumber`` is specified.
    """
    params = dict(request.query_params)

    logger.debug(
        "WADO_URI req_id=%s qs=%s",
        current_request_id(),
        str(request.query_params),
    )

    # ── Validate requestType ────────────────────────────────────────
    request_type = params.get("requestType", "")
    if request_type.upper() != "WADO":
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid or missing requestType: '{request_type}'. "
                "WADO-URI requires requestType=WADO"
            ),
        )

    # ── Required UIDs ───────────────────────────────────────────────
    study_uid = params.get("studyUID")
    series_uid = params.get("seriesUID")
    object_uid = params.get("objectUID")

    if not study_uid or not object_uid:
        raise HTTPException(
            status_code=400,
            detail="WADO-URI requires at least studyUID and objectUID query parameters",
        )

    # seriesUID is technically optional in the spec but most
    # implementations require it.  We need it for our SQL queries.
    if not series_uid:
        raise HTTPException(
            status_code=400,
            detail="seriesUID is required by this server",
        )

    # ── Content type negotiation ────────────────────────────────────
    content_type = params.get("contentType", "application/dicom")
    if content_type not in ("application/dicom", "application/dicom;", "*/*"):
        raise HTTPException(
            status_code=406,
            detail=(
                f"Unsupported contentType: '{content_type}'. "
                "Only application/dicom is supported."
            ),
        )

    logger.info(
        f"WADO-URI: study={study_uid}, series={series_uid}, "
        f"object={object_uid}, contentType={content_type}"
    )

    wrapper = get_dicomweb_wrapper(request)

    # ── Optional frameNumber → delegate to frame retrieval ──────────
    frame_number_str = params.get("frameNumber")
    if frame_number_str:
        try:
            frame_number = int(frame_number_str)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid frameNumber: '{frame_number_str}'",
            )

        logger.info(f"WADO-URI: frame {frame_number} requested")

        cancel = threading.Event()
        frame_stream, transfer_syntax_uid = wrapper.retrieve_instance_frames(
            study_uid,
            series_uid,
            object_uid,
            [frame_number],
            cancel=cancel,
        )

        mime_type = TRANSFER_SYNTAX_TO_MIME.get(
            transfer_syntax_uid,
            "application/octet-stream",
        )
        boundary = f"BOUNDARY_{uuid.uuid4()}"

        def single_frame_generator():
            for frame_data in frame_stream:
                part_header = (
                    f"--{boundary}\r\n"
                    f"Content-Type: {mime_type};"
                    f"transfer-syntax={transfer_syntax_uid}\r\n\r\n"
                )
                yield part_header.encode() + frame_data + b"\r\n"
            yield f"--{boundary}--\r\n".encode()

        return StreamingResponse(
            _iterate_frames(single_frame_generator(), cancel),
            media_type=(f"multipart/related; type={mime_type}; boundary={boundary}"),
            headers={"Cache-Control": "private, max-age=3600"},
        )

    # ── Full instance retrieval (default) ───────────────────────────
    stream, content_length = wrapper.retrieve_instance(
        study_uid,
        series_uid,
        object_uid,
    )
    headers: dict[str, str] = {"Cache-Control": "private, max-age=3600"}
    if content_length:
        headers["Content-Length"] = content_length
    return StreamingResponse(
        iterate_in_threadpool(stream),
        media_type="application/dicom",
        headers=headers,
    )


# ---------------------------------------------------------------------------
# Frame range resolution handler
# ---------------------------------------------------------------------------


@timing_decorator
async def dicomweb_resolve_frame_ranges(request: Request) -> Response:
    """POST /api/dicomweb/resolve_frame_ranges — resolve frame byte ranges.

    Returns file path, transfer syntax, and per-frame byte offsets so
    callers can read directly from Volumes without routing frame data
    through a serving endpoint.

    Request body (JSON)::

        {
            "studyInstanceUID": "1.2.840.113619...",
            "seriesInstanceUID": "1.2.840.113619...",
            "sopInstanceUID": "1.2.840.113619..."
        }

    Response body (JSON)::

        {
            "file_path": "/Volumes/catalog/schema/volume/path/to/file.dcm",
            "transfer_syntax_uid": "1.2.840.10008.1.2.4.70",
            "num_frames": 200,
            "frames": [
                {"frame_number": 0, "start_pos": 12345, "end_pos": 67890, "frame_size": 55545},
                ...
            ]
        }
    """
    body = await request.json()

    study_uid = body.get("studyInstanceUID")
    series_uid = body.get("seriesInstanceUID")
    sop_uid = body.get("sopInstanceUID")

    logger.debug(
        "WADO_RESOLVE_FRAME_RANGES req_id=%s study=%s series=%s instance=%s",
        current_request_id(),
        study_uid,
        series_uid,
        sop_uid,
    )

    if not study_uid or not series_uid or not sop_uid:
        raise HTTPException(
            status_code=400,
            detail="studyInstanceUID, seriesInstanceUID, and sopInstanceUID are all required",
        )

    try:
        wrapper = get_dicomweb_wrapper(request)
        result = wrapper.resolve_frame_ranges(study_uid, series_uid, sop_uid)
    except Exception:
        logger.error(
            "WADO_RESOLVE_FRAME_RANGES_FAIL req_id=%s study=%s series=%s instance=%s",
            current_request_id(),
            study_uid,
            series_uid,
            sop_uid,
            exc_info=True,
        )
        raise

    return Response(
        content=json.dumps(result),
        media_type="application/json",
    )


# ---------------------------------------------------------------------------
# Path resolution handler
# ---------------------------------------------------------------------------


@timing_decorator
async def dicomweb_resolve_paths(request: Request) -> Response:
    """POST /api/dicomweb/resolve_paths — resolve file paths for a series.

    Request body (JSON)::

        {
            "studyInstanceUID": "1.2.840.113619...",
            "seriesInstanceUID": "1.2.840.113619..."
        }

    Response body (JSON)::

        {
            "paths": {
                "1.2.840.113619.SOP1": "/Volumes/catalog/schema/volume/path/to/file1.dcm",
                "1.2.840.113619.SOP2": "/Volumes/catalog/schema/volume/path/to/file2.dcm"
            }
        }
    """
    body = await request.json()

    study_uid = body.get("studyInstanceUID")
    series_uid = body.get("seriesInstanceUID")

    logger.debug(
        "WADO_RESOLVE_PATHS req_id=%s study=%s series=%s",
        current_request_id(),
        study_uid,
        series_uid,
    )

    if not study_uid or not series_uid:
        raise HTTPException(
            status_code=400,
            detail="Both 'studyInstanceUID' and 'seriesInstanceUID' are required",
        )

    try:
        wrapper = get_dicomweb_wrapper(request)
        paths = wrapper.resolve_instance_paths(study_uid, series_uid)
    except Exception:
        logger.error(
            "WADO_RESOLVE_PATHS_FAIL req_id=%s study=%s series=%s",
            current_request_id(),
            study_uid,
            series_uid,
            exc_info=True,
        )
        raise

    return Response(
        content=json.dumps({"paths": paths}, indent=2),
        media_type="application/json",
    )


# ---------------------------------------------------------------------------
# Series priming — prefetch + BOT computation for all instances
# ---------------------------------------------------------------------------


def _compute_and_cache_bot(
    token: str,
    local_path: str,
    sop_uid: str,
    uc_table: str,
    user_groups: list[str] | None,
) -> dict:
    """
    Compute the full BOT for a single instance, cache in tier 1 + tier 2.

    Returns a summary dict for the response payload.
    """
    db_file = DatabricksFile.from_full_path(local_path)
    filename = db_file.full_path

    # Skip if already cached in tier 1
    cached = bot_cache.get(filename, uc_table)
    if cached:
        return {
            "sopInstanceUID": sop_uid,
            "status": "already_cached",
            "num_frames": cached.get("num_frames", len(cached.get("frames", []))),
        }

    try:
        t0 = time.time()
        bot_data = compute_full_bot(token, db_file)
        elapsed = time.time() - t0

        bot_cache.put(filename, uc_table, bot_data)

        # Persist to Lakebase (tier 2)
        frames = bot_data.get("frames", [])
        if lb_utils and frames:
            try:
                lb_utils.insert_frame_ranges(
                    filename,
                    frames,
                    uc_table,
                    transfer_syntax_uid=bot_data.get("transfer_syntax_uid"),
                    allowed_groups=user_groups,
                )
            except Exception as exc:
                logger.warning(f"Prime: Lakebase persist failed for {sop_uid}: {exc}")

        return {
            "sopInstanceUID": sop_uid,
            "status": "computed",
            "num_frames": bot_data.get("num_frames", len(frames)),
            "elapsed_s": round(elapsed, 3),
        }
    except Exception as exc:
        logger.warning(f"Prime: BOT computation failed for {sop_uid}: {exc}")
        return {
            "sopInstanceUID": sop_uid,
            "status": "error",
            "error": str(exc),
        }


@timing_decorator
async def dicomweb_prime_series(request: Request) -> Response:
    """POST /api/dicomweb/prime — pre-warm all caches for a series.

    Performs the full priming pipeline for every instance in a series:

    1. **Path resolution** — resolves SOP Instance UID → file path for all
       instances (populates ``instance_path_cache`` tier 1 + Lakebase tier 2).
    2. **File prefetching** — schedules background downloads from Volumes
       so that subsequent WADO-RS instance retrieval is instant.
    3. **BOT computation** — computes the Basic Offset Table (frame byte
       ranges) for every instance and caches the result in
       ``bot_cache`` (tier 1) + Lakebase (tier 2).  This is the expensive
       step that normally happens lazily on the first frame request.

    After priming, all subsequent WADO-RS frame requests for the series
    hit the fast path (µs cache lookups + byte-range reads).

    Request body (JSON)::

        {
            "studyInstanceUID": "1.2.840.113619...",
            "seriesInstanceUID": "1.2.840.113619..."
        }

    Response body (JSON)::

        {
            "studyInstanceUID": "...",
            "seriesInstanceUID": "...",
            "instances_resolved": 150,
            "prefetch_scheduled": 42,
            "bot_results": [ ... per-instance summary ... ],
            "summary": {
                "already_cached": 10,
                "computed": 130,
                "errors": 10,
                "total_elapsed_s": 12.34
            }
        }
    """
    body = await request.json()

    study_uid = body.get("studyInstanceUID")
    series_uid = body.get("seriesInstanceUID")

    logger.debug(
        "WADO_PRIME req_id=%s study=%s series=%s",
        current_request_id(),
        study_uid,
        series_uid,
    )

    if not study_uid or not series_uid:
        raise HTTPException(
            status_code=400,
            detail="Both 'studyInstanceUID' and 'seriesInstanceUID' are required",
        )

    t_start = time.time()
    wrapper = get_dicomweb_wrapper(request)
    token = wrapper._token
    uc_table = wrapper._table
    user_groups = wrapper._user_groups

    # ── Step 1: Resolve all instance paths ────────────────────────────
    logger.info(f"Prime: resolving paths for study={study_uid}, series={series_uid}")
    paths = wrapper.resolve_instance_paths(study_uid, series_uid)
    logger.info(f"Prime: resolved {len(paths)} instance paths")

    # ── Step 2: Schedule file prefetching ─────────────────────────────
    prefetch_paths = list(paths.values())
    n_prefetch = file_prefetcher.schedule(token, prefetch_paths)
    logger.info(f"Prime: {n_prefetch} new prefetch downloads scheduled")

    # ── Step 3: Compute BOT for every instance (concurrent) ───────────
    max_workers = min(8, len(paths))
    bot_results: list[dict] = []

    if max_workers > 0:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(
                    _compute_and_cache_bot,
                    token,
                    local_path,
                    sop_uid,
                    uc_table,
                    user_groups,
                ): sop_uid
                for sop_uid, local_path in paths.items()
            }
            for future in concurrent.futures.as_completed(futures):
                bot_results.append(future.result())

    total_elapsed = time.time() - t_start

    # ── Build summary ─────────────────────────────────────────────────
    already_cached = sum(1 for r in bot_results if r["status"] == "already_cached")
    computed = sum(1 for r in bot_results if r["status"] == "computed")
    errors = sum(1 for r in bot_results if r["status"] == "error")

    logger.info(
        f"Prime complete: {len(paths)} instances, "
        f"{already_cached} cached, {computed} computed, {errors} errors, "
        f"{total_elapsed:.2f}s total"
    )

    result = {
        "studyInstanceUID": study_uid,
        "seriesInstanceUID": series_uid,
        "instances_resolved": len(paths),
        "prefetch_scheduled": n_prefetch,
        "bot_results": bot_results,
        "summary": {
            "already_cached": already_cached,
            "computed": computed,
            "errors": errors,
            "total_elapsed_s": round(total_elapsed, 3),
        },
    }

    return Response(
        content=json.dumps(result, indent=2),
        media_type="application/json",
    )
