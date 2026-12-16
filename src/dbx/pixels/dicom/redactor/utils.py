import copy
import datetime
import hashlib
import os
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from typing import Callable

import numpy as np
import numpy.typing as npt
import pydicom
from pydicom import dcmread
from pydicom.dataset import Dataset, FileDataset
from pydicom.pixels import as_pixel_options, pixel_array
from pydicom.tag import Tag
from pydicom.uid import UID

from dbx.pixels.dicom.dicom_utils import remove_dbfs_prefix
from dbx.pixels.logging import LoggerProvider

logger = LoggerProvider("DicomRedactorUtils")


def _cleanup_temp_files(fragment_list: dict) -> None:
    """Clean up temporary files created during redaction processing."""
    for temp_file_path in fragment_list.values():
        try:
            if temp_file_path and os.path.exists(temp_file_path):
                os.unlink(temp_file_path)
                logger.debug(f"Cleaned up temp file: {temp_file_path}")
        except OSError as e:
            logger.warning(f"Failed to clean up temp file {temp_file_path}: {e}")


def _write_temp_frame(frame_index: int, frame: npt.NDArray) -> str:
    """Write the raw frame bytes to a temporary file and return its path."""
    with tempfile.NamedTemporaryFile(delete=False, suffix=".bin") as temp_file:
        temp_file.write(frame.tobytes())
        logger.debug(f"Frame {frame_index} written to temp file: {temp_file.name}")
        return temp_file.name


def get_frame(file_path: str, frame_index: int = 0) -> npt.NDArray:
    """
    Retrieve pixel data for a specific frame from a DICOM file.

    Only that frame is read from disk (pixel_array on the path), so memory stays at one frame even for
    large uncompressed multiframe files and when frames are processed in parallel.

    Args:
        file_path: Path to the DICOM file
        frame_index: Zero-based index of the frame to retrieve (default: 0)

    Returns:
        NumPy array: Pixel data for the requested frame, in native byte order
    """
    path = remove_dbfs_prefix(file_path)
    hdr = dcmread(path, stop_before_pixels=True)
    if int(hdr.get("NumberOfFrames", 1) or 1) > 1:
        arr = pixel_array(path, index=frame_index)
    else:
        arr = pixel_array(path)
    # Big-endian sources decode to big-endian arrays; frame.tobytes() is re-encoded as little endian.
    return arr.astype(arr.dtype.newbyteorder("="), copy=False)


def black_value(ds: Dataset, frame: npt.NDArray):
    """Value that displays as black for the dataset's photometric interpretation.
    Frames come from get_frame, so YBR data is already RGB (0 is black)."""
    photometric = ds.get("PhotometricInterpretation", "")
    if photometric == "MONOCHROME1":
        return frame.max()
    if photometric == "MONOCHROME2":
        return frame.min()  # e.g. signed CT: 0 is water (grey), the minimum is black
    return 0


def redact_frame(frame: npt.NDArray, redaction: dict, fill=0) -> npt.NDArray:
    """
    Fill the rectangle (inclusive corners, any corner order) with `fill`.

    Args:
        frame: NumPy array representing the pixel data of the frame
        redaction: Dictionary containing redaction coordinates with structure:
            {
                "imagePixelCoordinates": {
                    "topLeft": [x_min, y_min],
                    "bottomRight": [x_max, y_max]
                }
            }
        fill: Pixel value written in the rectangle (default: 0)

    Returns:
        NumPy array: The frame with the redacted region filled
    """
    xa, ya = redaction["imagePixelCoordinates"]["topLeft"]
    xb, yb = redaction["imagePixelCoordinates"]["bottomRight"]
    x0, x1 = sorted((int(xa), int(xb)))
    y0, y1 = sorted((int(ya), int(yb)))
    # Clamp the stop too: a negative stop would count from the end of the axis.
    frame[max(y0, 0) : max(y1 + 1, 0), max(x0, 0) : max(x1 + 1, 0)] = fill
    return frame


def frame_iterator(
    file_path: str,
    some_fn: Callable,
    executor_type: str = "threadpool",
    max_frames: int = 0,
    **kwargs,
) -> dict:
    """
    Run `some_fn(frame_index=..., file_path=..., **kwargs)` for each frame in parallel.

    Args:
        file_path: Path to the DICOM file
        some_fn: Function applied to each frame
        executor_type: "threadpool" or "processpool" (default: "threadpool")
        max_frames: Process at most this many frames; 0 or less processes all frames
        **kwargs: Extra keyword arguments passed to `some_fn`

    Returns:
        dict: Mapping of frame indices to the result of `some_fn`
    """
    file_path = remove_dbfs_prefix(file_path)
    ds = dcmread(file_path, stop_before_pixels=True)  # header only: frames are read one at a time
    results = {}
    num_frames = ds.get("NumberOfFrames", 1)
    if max_frames <= 0:
        max_frames = num_frames
    else:
        max_frames = min(num_frames, max_frames)

    if num_frames > 0:
        if "process" in executor_type.lower():
            exec = ProcessPoolExecutor()
        else:
            if "thread" not in executor_type.lower():
                logger.warning(
                    f"Invalid executor type: {executor_type}. Defaults to ThreadPoolExecutor"
                )
            exec = ThreadPoolExecutor()
        with exec as executor:
            future_to_idx = {
                executor.submit(some_fn, frame_index=idx, file_path=file_path, **kwargs): idx
                for idx in range(max_frames)
            }
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                results[idx] = future.result()
    else:
        results[0] = some_fn(**kwargs)
    return results


def merge_results_from_frame_iterator(frame_iterator_output: dict) -> dict:
    """
    Extends the frame_iterator_output[0] with frame_iterator_output[i] such that it resembles redaction_json
    """
    redaction_json_all_frames = frame_iterator_output[0]
    for k, v in frame_iterator_output.items():
        if k > 0:
            paths = redaction_json_all_frames["frameRedactions"]
            for path in paths:
                redaction_json_all_frames["frameRedactions"][path].extend(
                    v["frameRedactions"][path]
                )
    return redaction_json_all_frames


def handle_frame_global_redact(frame_index: int, file_path: str, redaction_json: dict) -> str:
    """Apply every global redaction to one frame and return the temp file holding the result."""
    file_path = remove_dbfs_prefix(file_path)
    ds = dcmread(file_path, stop_before_pixels=True)  # header only: frames are read one at a time
    frame = get_frame(file_path, frame_index)
    fill = black_value(ds, frame)
    for global_redaction in redaction_json["globalRedactions"]:
        logger.debug(
            f"Redacting {frame_index} with global redaction {global_redaction['annotationUID']}"
        )
        frame = redact_frame(frame, global_redaction, fill)

    return _write_temp_frame(frame_index, frame)


def handle_global_redaction(file_path: str, redaction_json: dict) -> dict:
    """
    Apply global redactions to all frames in a DICOM file.

    Global redactions are applied to every frame (e.g., for removing a watermark or logo that
    appears on all frames). Frames are processed in parallel, one frame in memory per worker.

    Args:
        file_path: Path to the DICOM file
        redaction_json: Dictionary containing redaction instructions with structure:
            {
                "globalRedactions": [
                    {
                        "annotationUID": str,
                        "imagePixelCoordinates": {
                            "topLeft": [x, y],
                            "bottomRight": [x, y]
                        }
                    },
                    ...
                ]
            }

    Returns:
        dict: Mapping of frame indices to temporary file paths containing
              the redacted frame pixel data
    """
    if "globalRedactions" in redaction_json and len(redaction_json["globalRedactions"]) != 0:
        return frame_iterator(file_path, handle_frame_global_redact, redaction_json=redaction_json)
    else:
        return {}


def handle_frame_redact(
    frame_index: int,
    file_path: str,
    frame_redaction: list,
    dtype: np.dtype,
    shape: tuple,
    fragment_list: dict | None = None,
) -> str | None:
    """
    Apply the frame-specific redactions that target `frame_index`.

    Starts from the frame already in `fragment_list` (e.g. globally redacted) when present.

    Returns:
        str | None: Temp file path with the redacted frame, or None if no redaction targets the frame
    """
    if fragment_list is None:
        fragment_list = {}

    file_path = remove_dbfs_prefix(file_path)
    ds = dcmread(file_path, stop_before_pixels=True)  # header only: frames are read one at a time
    num_frames = ds.get("NumberOfFrames", 1)
    frame = None

    for redaction in frame_redaction:
        if num_frames == 1 or redaction["frameIndex"] == frame_index:
            logger.info(
                f"Redacting frame {frame_index} with redaction {redaction['annotationUID']}"
            )
            if frame is None:
                if fragment_list.get(frame_index):
                    logger.info(f"Reading {fragment_list[frame_index]}")
                    with open(fragment_list[frame_index], "rb") as buf:
                        frame = copy.deepcopy(np.frombuffer(buf.read(), dtype=dtype).reshape(shape))
                else:
                    frame = get_frame(file_path, frame_index)
            frame = redact_frame(frame, redaction, black_value(ds, frame))

    if frame is None:
        return None
    return _write_temp_frame(frame_index, frame)


def handle_frame_redaction(
    file_path: str,
    redaction_json: dict,
    dtype: np.dtype,
    shape: tuple,
    fragment_list: dict | None = None,
) -> dict:
    """
    Apply frame-specific redactions to individual frames in a DICOM file.

    Redactions are applied only to the frames listed in the redaction JSON, on top of frames
    already processed by previous steps (e.g. global redactions) in `fragment_list`.

    Args:
        file_path: Path to the DICOM file
        redaction_json: Dictionary containing redaction instructions with frameRedactions
        dtype: NumPy dtype for frame pixel data
        shape: Shape tuple for frame pixel data
        fragment_list: Optional dict mapping frame indices to temp file paths from
                       previous processing steps. Defaults to None (empty dict).

    Returns:
        dict: Updated fragment_list mapping frame indices to temp file paths
    """
    if fragment_list is None:
        fragment_list = {}

    file_path = remove_dbfs_prefix(file_path)

    if (
        "frameRedactions" not in redaction_json
        or len(redaction_json["frameRedactions"]) == 0
        or file_path not in redaction_json["frameRedactions"]
    ):
        logger.debug(f"No frameRedactions for file_path {file_path}")
        return fragment_list

    results = frame_iterator(
        file_path,
        handle_frame_redact,
        frame_redaction=redaction_json["frameRedactions"][file_path],
        dtype=dtype,
        shape=shape,
        fragment_list=fragment_list,
    )
    # Frames without a frame-specific redaction return None: keep their previous fragment
    # (e.g. the globally redacted frame) instead of dropping it.
    for idx, temp_file_path in results.items():
        if temp_file_path is None:
            continue
        previous = fragment_list.get(idx)
        if previous and previous != temp_file_path:
            _cleanup_temp_files({idx: previous})
        fragment_list[idx] = temp_file_path
    return fragment_list


def handle_frame_transcode(
    frame_index: int,
    file_path: str,
    compressor: UID,
    encoder_opts: dict,
    fragment_list: dict | None = None,
) -> bytes:
    """Encode one frame (redacted fragment if present, original frame otherwise) with `compressor`."""
    from pydicom.pixels import get_encoder

    if fragment_list is None:
        fragment_list = {}

    file_path = remove_dbfs_prefix(file_path)
    ds = dcmread(file_path, stop_before_pixels=True)  # header only: frames are read one at a time
    encoder = get_encoder(compressor)

    if encoder.UID == pydicom.uid.JPEG2000:
        encoder_opts["j2k_cr"] = [ds.get("LossyImageCompressionRatio", 100)]

    if fragment_list.get(frame_index):
        with open(fragment_list[frame_index], "rb") as f:
            arr = f.read()
    else:
        arr = get_frame(file_path, frame_index).tobytes()

    return encoder.encode(src=arr, index=0, **encoder_opts)


def handle_frame_transcoding(
    file_path: str,
    compressor: UID,
    encoder_opts: dict,
    fragment_list: dict | None = None,
) -> dict:
    """Encode every frame of the file in parallel; returns a mapping of frame index to bytes."""
    if fragment_list is None:
        fragment_list = {}

    return frame_iterator(
        file_path,
        handle_frame_transcode,
        compressor=compressor,
        encoder_opts=encoder_opts,
        fragment_list=fragment_list,
        executor_type="process",
    )


def handle_metadata_redaction(new_ds: FileDataset, redaction_json: dict) -> FileDataset:
    """
    Apply metadataRedactions (remove, redact, modify, hash) to the dataset.

    Args:
        new_ds: PyDICOM dataset to update in place
        redaction_json: Dictionary containing redaction instructions with metadataRedactions

    Returns:
        FileDataset: The updated dataset
    """
    if "metadataRedactions" not in redaction_json or len(redaction_json["metadataRedactions"]) == 0:
        return new_ds

    for redaction in redaction_json["metadataRedactions"]:
        logger.info(f"Redacting metadata using {redaction}")

        tag = Tag(redaction["tag"].replace("(", "").replace(")", "").split(","))

        if new_ds.get(tag, None) is None and redaction["action"] != "modify":
            continue

        match redaction["action"]:
            case "remove":
                del new_ds[tag]
            case "redact":
                new_ds[tag].value = "***"  # Redact somehow
            case "modify":
                if tag in new_ds:
                    new_ds[tag].value = redaction["newValue"]
                else:
                    # Tag doesn't exist, add it with VR from redaction or default to LO
                    vr = redaction.get("vr", "LO")
                    new_ds.add_new(tag, vr, redaction["newValue"])
            case "hash":
                # Convert value to string before encoding to handle non-string values
                val = str(new_ds[tag].value)
                new_ds[tag].value = hashlib.sha256(val.encode()).hexdigest()
            case _:
                raise ValueError(f"Invalid action {redaction['action']}")

    new_ds.add_new(Tag("00120063"), "LO", "Databricks PIXELS - Manual Redaction")
    return new_ds


def redact_dcm(
    file_path: str,
    redaction_json: dict,
    redaction_id: str = None,
    volume: str = None,
    dest_base_path: str = None,
    header: Dataset = None,
    dest_path: str = None,
) -> str:
    """
    Redact a single DICOM file based on the redaction JSON.

    Args:
        file_path: Path to the DICOM file
        redaction_json: Dictionary containing redaction instructions
        redaction_id: redaction job id; when set, output goes to a per-job sub folder so files with the
            same name from different series/jobs do not overwrite each other
        volume: 'catalog.schema.volume'; when set, a relative dest_base_path (e.g. '/redacted') is
            resolved inside /Volumes/catalog/schema/volume
        dest_base_path: output directory (absolute, or relative to `volume`)
        header: optional pydicom Dataset used for the output header and file meta instead of the
            header of `file_path` (e.g. a header de-identified in memory). Pixels are still read
            frame by frame from `file_path`; the header's UIDs are kept as they are.
        dest_path: optional explicit output file path (overrides enableFileOverwrite/dest_base_path)

    Returns:
        dest_path: Path to the redacted DICOM file
    """
    if file_path is None:
        return None

    start_time = time.time()
    logger.info(f"Starting redaction of {file_path} at {datetime.datetime.now().isoformat()}")
    file_path = remove_dbfs_prefix(file_path)
    # header only: dtype/shape come from get_frame, PixelData is rebuilt from the redacted frames
    ds = pydicom.dcmread(file_path, stop_before_pixels=True)

    PhotometricInterpretation = "RGB"
    if "MONOCHROME" in ds.get("PhotometricInterpretation"):
        PhotometricInterpretation = ds.get("PhotometricInterpretation")

    # get first frame np dtype and shape (native byte order, as returned by get_frame)
    first = get_frame(file_path, 0)
    dtype, shape = first.dtype, first.shape

    encoder_opts = as_pixel_options(ds)
    encoder_opts["number_of_frames"] = 1  # Force to process one frame
    encoder_opts["photometric_interpretation"] = PhotometricInterpretation

    compressor = pydicom.uid.JPEG2000Lossless
    if ds.get("LossyImageCompression", "00") == "01":
        compressor = pydicom.uid.JPEG2000

    if dest_path:
        dest_path = remove_dbfs_prefix(dest_path)
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    elif redaction_json["enableFileOverwrite"]:
        dest_path = file_path
    else:
        # TODO: too restrictive. Just let users set dest_path directly
        vol_base_path = (dest_base_path or "").rstrip("/")
        if volume and not vol_base_path.startswith("/Volumes/"):
            catalog_name, schema_name, volume_name = volume.split(".")
            volume_root = f"/Volumes/{catalog_name}/{schema_name}/{volume_name}"
            vol_base_path = f"{volume_root}/{vol_base_path.strip('/')}".rstrip("/")
        if redaction_id:
            vol_base_path = f"{vol_base_path}/{redaction_id}"
        # TODO: this assumes file_path must be in vol
        base_file_path = file_path.split("/")[-1]
        dest_path = f"{vol_base_path}/{base_file_path}"
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        logger.info(f"Destination path: {dest_path}")

    fragment_list = {}
    try:
        fragment_list = handle_global_redaction(file_path, redaction_json)
        fragment_list = handle_frame_redaction(
            file_path, redaction_json, dtype, shape, fragment_list
        )

        logger.info(
            f"{len(fragment_list)} frames patched and transcoded at {datetime.datetime.now().isoformat()}"
        )

        # Collect all frame fragments and transcode them
        frame_bytes = handle_frame_transcoding(file_path, compressor, encoder_opts, fragment_list)

        # Copy the header (original, or the supplied one) except for PixelData
        src_hdr = header if header is not None else ds
        new_ds = FileDataset(
            dest_path, {}, file_meta=src_hdr.file_meta, preamble=getattr(src_hdr, "preamble", None)
        )
        for elem in src_hdr:
            if elem.tag != (0x7FE0, 0x0010):  # PixelData
                new_ds.add(copy.deepcopy(elem))
        for elem in src_hdr.file_meta:
            new_ds.file_meta.add(copy.deepcopy(elem))

        if header is None and not redaction_json["enableFileOverwrite"]:
            # TODO: is new_series_instance_uid a new JSON key?
            new_ds.SeriesInstanceUID = redaction_json.get("new_series_instance_uid")

        new_ds.update(handle_metadata_redaction(new_ds, redaction_json))

        logger.debug(
            f"{len(frame_bytes)} Frames collected at {datetime.datetime.now().isoformat()}"
        )

        new_ds.file_meta.TransferSyntaxUID = compressor
        new_ds.PhotometricInterpretation = PhotometricInterpretation

        new_ds.PixelData = pydicom.encaps.encapsulate(
            [frame_bytes[idx] for idx in sorted(frame_bytes.keys())]
        )

        logger.debug(
            f"Encapsulated {len(frame_bytes)} frames at {datetime.datetime.now().isoformat()}"
        )

        new_ds.save_as(dest_path)

        logger.info(f"Redaction completed in {time.time() - start_time:.2f} seconds")
        return dest_path
    finally:
        # Clean up temporary files to prevent resource leak
        _cleanup_temp_files(fragment_list)
