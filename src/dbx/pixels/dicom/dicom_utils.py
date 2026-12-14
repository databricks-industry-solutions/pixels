import base64
import copy
import hashlib
import hmac
import io
import os
from datetime import datetime, timezone
from typing import Optional

import numpy as np
import pydicom
import pyspark.sql
from pydicom import Dataset

from dbx.pixels.logging import LoggerProvider

logger = LoggerProvider()


def get_current_datetime():
# Get the current UTC time
    now_utc = datetime.now(timezone.utc)
    time_string = now_utc.isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    return time_string


def cloud_open(path: str, anon: bool = False):
    try:
        if path.startswith("s3://"):
            """Read from S3 directly"""
            import s3fs

            fs = s3fs.S3FileSystem(anon)
            fp = fs.open(path)
            fsize = fs.size(path)
        else:
            """Read from local filesystem"""
            fp = open(path, "rb")
            fsize = os.stat(path).st_size
        return fp, fsize
    except Exception as e:
        raise Exception(f"path: {path} is_anon: {anon} exception: {e} exception.args: {e.args}")


def check_pixel_data(ds: Dataset) -> Dataset | None:
    """Check if pixel data exists before attempting to access it.
        pydicom.Dataset.pixel_array will throw an exception if the
        image contains no pixel data.
    params:
        ds -- An object of type pydicom.Dataset
    """
    try:
        a = ds.pixel_array
        # shape is (num_frames, pixel_rows, pixel_cols, optional_color_channels)
        return a
    except AttributeError as e:
        logger.error(f"AttributeError: {e}. pixel_array does not exist in ds")
        return None


# (7FE0,0010) Pixel Data, (7FE0,0008) Float Pixel Data, (7FE0,0009) Double Float Pixel Data
PIXEL_DATA_TAGS = (0x7FE00010, 0x7FE00008, 0x7FE00009)


def has_pixel_data(ds: Dataset) -> bool:
    """True if the dataset carries image pixels (any pixel data element).

    Metadata-only objects (SR, KO, PR, RTSTRUCT, ...) return False. Needs a dataset read without
    ``stop_before_pixels`` (``defer_size`` is fine: presence is checked, values are not loaded).
    """
    return any(tag in ds for tag in PIXEL_DATA_TAGS)


def remove_un_vr_elements(ds: Dataset) -> Dataset:
    """
    Recursively removes all elements with VR='UN' from a pydicom dataset.
    """
    # Create a list of tags to delete so we don't modify the dataset while iterating
    tags_to_delete = []

    for elem in ds:
        if elem.VR == "UN":
            tags_to_delete.append(elem.tag)
        elif elem.VR == "SQ":
            # If the element is a sequence, recursively process each dataset within it
            for item in elem:
                remove_un_vr_elements(item)

    # Delete the identified tags from the current dataset level
    for tag in tags_to_delete:
        del ds[tag]

    return ds


def extract_metadata(ds: Dataset, deep: bool = True, remove_un_tags: bool = False) -> dict:
    """Extract metadata from header of dicom image file
    params:
      path -- local path like /dbfs/mnt/... or s3://<bucket>/path/to/object.dcm
      deep -- True if deep inspection of the Dicom header is required
      remove_un_vr_elements -- True if UN VR elements should be removed from the dataset
    """
    if remove_un_tags:
        ds = remove_un_vr_elements(ds)

    a = None
    js = {}

    # remove binary images
    if "60003000" in ds:
        del ds["60003000"]
    if "7FE00010" in ds:
        del ds["7FE00010"]

    js = ds.to_json_dict()

    # Include file meta header tags (group 0002), which are stored separately
    # from the main dataset and are otherwise missing from the JSON payload.
    if hasattr(ds, "file_meta") and ds.file_meta is not None:
        js.update(ds.file_meta.to_json_dict())

    if deep:
        a = check_pixel_data(ds)
    if deep and a is not None:
        a.flags.writeable = False
        js["has_pixel"] = True
        js["img_min"] = np.min(a).item()
        js["img_max"] = np.max(a).item()
        js["img_avg"] = np.average(a).item()
        js["img_shape_x"] = a.shape[0]
        js["img_shape_y"] = a.shape[1]
    elif deep:
        js["has_pixel"] = False

    return js


UID_DIGITS = "0123456789"


def _uid_part_valid(part: str) -> bool:
    # DICOM PS3.5 9.1: UID components are digits, no leading zero unless the component is "0"
    return part == "0" or not part.startswith("0")


def encrypt_uid_part(cipher, part: str) -> str:
    """Format-preserving encryption of one UID component that never yields a leading zero.

    FF3 permutes all n-digit strings, so ~10% of outputs start with "0" (invalid UID). Cycle-walking
    (re-encrypt until valid) restricts the permutation to valid components: deterministic,
    same length, reversible with ``decrypt_uid_part``. Already-valid outputs are unchanged.
    """
    cipher.alphabet = UID_DIGITS
    out = cipher.encrypt(part)
    while not _uid_part_valid(out):
        out = cipher.encrypt(out)
        if out == part:  # input outside the valid set (has a leading zero) and its cycle has none
            raise ValueError(f"cannot encrypt UID component {part!r} to a valid component")
    return out


def decrypt_uid_part(cipher, part: str) -> str:
    """Inverse of ``encrypt_uid_part`` for components produced from valid inputs."""
    cipher.alphabet = UID_DIGITS
    out = cipher.decrypt(part)
    while not _uid_part_valid(out):
        out = cipher.decrypt(out)
    return out


# Printable ASCII except backslash (the DICOM multi-value delimiter): 94 symbols.
TEXT_ALPHABET = "".join(chr(i) for i in range(0x20, 0x7F) if chr(i) != "\\")


def make_text_cipher(fp_key: str, fp_tweak: str):
    """FF3 cipher over ``TEXT_ALPHABET``. ``withCustomAlphabet`` sets radix = len(alphabet);
    assigning ``.alphabet`` on a radix-10 cipher does not (the old, non-reversible behaviour)."""
    from ff3 import FF3Cipher

    return FF3Cipher.withCustomAlphabet(fp_key, fp_tweak, TEXT_ALPHABET)


def _chunk_tweak(fp_tweak: str, i: int) -> str:
    # chunk 0 uses the configured tweak; later chunks get a derived 56-bit tweak
    return fp_tweak if i == 0 else hashlib.sha256(f"{fp_tweak}{i}".encode()).hexdigest()[:14]


def _text_chunks(value: str, max_len: int) -> list:
    n = -(-len(value) // max_len)
    size, extra = divmod(len(value), n)
    out, pos = [], 0
    for i in range(n):
        step = size + (1 if i < extra else 0)
        out.append(value[pos : pos + step])
        pos += step
    return out


def _chunk_valid(chunk: str, i: int, n: int) -> bool:
    # DICOM strips leading/trailing spaces of SH/LO values, so the full output must not have them
    return not ((i == 0 and chunk.startswith(" ")) or (i == n - 1 and chunk.endswith(" ")))


def _walk_text(cipher, value: str, fp_tweak: str, encrypt: bool) -> str:
    step = cipher.encrypt_with_tweak if encrypt else cipher.decrypt_with_tweak
    chunks = _text_chunks(value, cipher.maxLen)
    n = len(chunks)
    out = []
    for i, chunk in enumerate(chunks):
        tweak = _chunk_tweak(fp_tweak, i)
        res = step(chunk, tweak)
        while not _chunk_valid(res, i, n):
            res = step(res, tweak)
            if res == chunk:  # guard: cycle has no valid element
                raise ValueError("cannot map text chunk to a value without edge spaces")
        out.append(res)
    return "".join(out)


def encrypt_text(cipher, value: str, fp_tweak: str) -> str:
    """Reversible format-preserving encryption of a short text value (PatientID, AccessionNumber).

    ``cipher`` must come from ``make_text_cipher`` with the same ``fp_tweak``. Leading/trailing
    spaces are stripped first (insignificant in DICOM); values of 5 characters or fewer become "".
    Output has the same length, no edge spaces and only ``TEXT_ALPHABET`` characters. Values longer
    than ``cipher.maxLen`` are split into near-equal chunks, each with its own tweak. Characters
    outside the alphabet raise ``ValueError`` (fail closed).
    """
    value = str(value).strip(" ")
    if len(value) <= 5:
        return ""
    bad = sorted(set(value) - set(TEXT_ALPHABET))
    if bad:
        raise ValueError(
            f"value contains {len(bad)} character(s) outside the FF3 text alphabet "
            f"(printable ASCII except backslash): {[hex(ord(ch)) for ch in bad]}"
        )
    return _walk_text(cipher, value, fp_tweak, encrypt=True)


def decrypt_text(cipher, value: str, fp_tweak: str) -> str:
    """Inverse of ``encrypt_text`` for values longer than 5 characters."""
    return _walk_text(cipher, str(value), fp_tweak, encrypt=False)


# Clinical Trial attributes that dicognito leaves in place (MIDI-B: 0% removed before this rule).
# Actions follow DICOM PS3.15 Basic Profile, keeping the file valid: "dummy" for Type 1/1C
# (value replaced), "empty" for Type 2 (zero length), "delete" for Type 3.
# ClinicalTrialSponsorName (0012,0010) is kept on purpose (TCIA / MIDI-B retain it).
CLINICAL_TRIAL_RULES = {
    "ClinicalTrialProtocolID": "dummy",  # (0012,0020) Type 1
    "ClinicalTrialProtocolName": "empty",  # (0012,0021) Type 2
    "ClinicalTrialSiteID": "empty",  # (0012,0030) Type 2
    "ClinicalTrialSiteName": "empty",  # (0012,0031) Type 2
    "ClinicalTrialSubjectID": "dummy",  # (0012,0040) Type 1C, often equal to PatientID
    "ClinicalTrialSubjectReadingID": "dummy",  # (0012,0042) Type 1C
    "ClinicalTrialTimePointID": "empty",  # (0012,0050) Type 2
    "ClinicalTrialTimePointDescription": "delete",  # (0012,0051) Type 3
    "ClinicalTrialCoordinatingCenterName": "empty",  # (0012,0060) Type 2
    "ClinicalTrialSeriesID": "delete",  # (0012,0071) Type 3
    "ClinicalTrialSeriesDescription": "delete",  # (0012,0072) Type 3
    "ClinicalTrialProtocolEthicsCommitteeName": "dummy",  # (0012,0081) Type 1C
    "ClinicalTrialProtocolEthicsCommitteeApprovalNumber": "delete",  # (0012,0082) Type 3
}
DUMMY_VALUE = "REMOVED"


def apply_removal_rules(ds: Dataset, rules: dict = CLINICAL_TRIAL_RULES, skip: tuple = ()) -> list:
    """Apply dummy/empty/delete rules to top-level attributes; tags in ``skip`` are untouched.

    Returns the keywords that were changed.
    """
    changed = []
    for keyword, action in rules.items():
        if keyword in skip or keyword not in ds:
            continue
        if action == "delete":
            del ds[keyword]
        elif action == "empty":
            ds[keyword].value = ""
        elif action == "dummy":
            ds[keyword].value = DUMMY_VALUE
        else:
            raise ValueError(f"unknown removal action {action!r} for {keyword}")
        changed.append(keyword)
    return changed


def dicognito_seed(fp_key: str, fp_tweak: str) -> str:
    """Secret, deterministic seed for dicognito, derived from the FPE key.

    dicognito derives every replacement (UIDs, names, IDs, addresses) and its single date offset
    from the seed. Unseeded, each Anonymizer is random: the same UID or date gets a different
    value in every file. A key-derived seed keeps them consistent across files, runs and workers,
    while a public seed would let anyone rebuild the mapping from known originals.
    """
    msg = b"pixels/dicognito-seed/" + fp_tweak.encode()
    return hmac.new(bytes.fromhex(fp_key), msg, hashlib.sha256).hexdigest()


def anonymize_metadata(
    ds: Dataset, fp_key: str, fp_tweak: str, keep_tags: tuple, encrypt_tags: tuple
):
    """
    Anonymizes metadata of a DICOM file.
    Args:
        ds (Dataset): DICOM dataset.
        fp_key (str): Key for encryption.
        fp_tweak (str): Tweak for encryption.
        keep_tags (tuple): Tuple of DICOM tags to keep unchanged.
        encrypt_tags (tuple): Tuple of DICOM tags to encrypt.
    Returns:
        Dataset: Anonymized DICOM dataset.

    After dicognito, ``CLINICAL_TRIAL_RULES`` are applied (tags in keep_tags/encrypt_tags excluded).
    """
    import dicognito.anonymizer
    from ff3 import FF3Cipher

    c = FF3Cipher(fp_key, fp_tweak)  # radix 10, UIDs only
    text_cipher = make_text_cipher(fp_key, fp_tweak)
    # seeded: replaced UIDs and the date shift are consistent across files (same key -> same values)
    anonymizer = dicognito.anonymizer.Anonymizer(seed=dicognito_seed(fp_key, fp_tweak))

    keep_values = [copy.deepcopy(ds[element]) for element in keep_tags if element in ds]
    encrypted_values = []

    for element in encrypt_tags:
        if element in ds:
            if "UID" in element:
                ds[element].value = ".".join(
                    encrypt_uid_part(c, part) if len(part) > 5 else part
                    for part in ds[element].value.split(".")
                )
            else:
                value = ds[element].value
                if isinstance(value, pydicom.multival.MultiValue):
                    ds[element].value = [encrypt_text(text_cipher, v, fp_tweak) for v in value]
                else:
                    ds[element].value = encrypt_text(text_cipher, value, fp_tweak)

        # outside the `if` on purpose: a missing encrypt tag raises KeyError (fail closed)
        encrypted_values.append(copy.deepcopy(ds[element]))

    anonymizer.anonymize(ds)

    with Dataset() as dataset:
        for values in encrypted_values + keep_values:
            dataset.add(values)
        ds.update(dataset)

    apply_removal_rules(ds, CLINICAL_TRIAL_RULES, skip=tuple(keep_tags) + tuple(encrypt_tags))


def remove_dbfs_prefix(path: str) -> str:
    """Remove 'dbfs:' prefix from path if present

    Args:
        path (str): _description_

    Returns:
        str: _description_
    """
    try:
        if path.startswith("dbfs:/Volumes"):
            path = path.replace("dbfs:", "")
    except Exception as e:
        logger.error(f"Exception error: {e}. Path {path} may not be a string")
    return path


def dicom_to_8bitarray(path: str) -> np.ndarray:
    """
    Read .dcm DICOM file (typically monochrome) and convert its image to a 8bit array for subsequent easyOCR processing
    """
    try:
        path = remove_dbfs_prefix(path)
        dcm = pydicom.dcmread(path)
        pixel_array = check_pixel_data(dcm)
        if isinstance(pixel_array, np.ndarray):
            im = np.asfarray(pixel_array, dtype=np.float32)
            rescaled_image = (np.maximum(im, 0) / im.max()) * 255
            image = np.uint8(rescaled_image)
            return image
        elif pixel_array is None:
            logger.error("No pixel_array in dcm")
            return None
        else:
            logger.error("pixel_array is not a np.ndarray but of type {type(pixel_array)}")
            return None
    except Exception:
        logger.exception(
            "Pixel array must be a numpy array that can be converted from np.float32 to uint8"
        )
        return None


def to_display_uint8(arr: np.ndarray, ds: Dataset) -> np.ndarray:
    """Scale one decoded frame to 8-bit for display or VLM input.

    Grayscale: modality LUT, then the DICOM window / VOI LUT if present, then 0.5-99.5 percentile
    scaling (MONOCHROME1 is inverted). This avoids the value wrap-around of a plain
    ``astype(uint8)`` on 12/16-bit data. Color (rows, cols, 3|4): returned as 8-bit RGB.
    """
    from pydicom.pixels import apply_modality_lut, apply_voi_lut

    arr = np.asarray(arr)
    if arr.ndim == 3 and arr.shape[-1] in (3, 4):
        rgb = arr[..., :3]
        if rgb.dtype == np.uint8:
            return rgb
        return (rgb.astype(np.float64) / max(float(rgb.max()), 1.0) * 255).astype(np.uint8)

    data = arr.astype(np.float64)
    try:
        data = apply_modality_lut(data, ds)
        if "WindowCenter" in ds or "VOILUTSequence" in ds:
            data = apply_voi_lut(data, ds)
    except Exception as e:  # fall back to percentile scaling of stored values
        logger.debug(f"LUT not applied: {e}")
    lo, hi = np.percentile(data, [0.5, 99.5])
    if hi <= lo:
        lo, hi = float(data.min()), float(data.max())
        hi = hi if hi > lo else lo + 1
    out = (np.clip((data - lo) / (hi - lo), 0, 1) * 255).astype(np.uint8)
    if ds.get("PhotometricInterpretation", "") == "MONOCHROME1":
        out = 255 - out
    return out


def dicom_to_array(
    path: str, dtype: str = "uint8", frame_index: Optional[int] = None, scale: bool = True
) -> np.ndarray:
    """Function to convert DICOM to numpy array of pixel data.
    Args:
        path (str): Path to input DICOM file
        dtype (str): Data type of the output array. Default is 'uint8'.
        frame_index (int): Frame to decode (only that frame is decoded). If None, the first frame
            of a multiframe file is used.
        scale (bool): For uint8 output, window/level and scale to 8-bit (see ``to_display_uint8``)
            instead of a plain dtype cast.
    Returns:
        np.NDArray: Numpy array of pixel data
    """
    #    from pydicom.pixel_data_handlers.util import apply_voi_lut
    from pydicom.pixels import apply_voi_lut
    from pydicom.pixels import pixel_array as decode_pixels

    try:
        path = remove_dbfs_prefix(path)
        if frame_index is None:
            header = pydicom.dcmread(path, stop_before_pixels=True)
            if int(header.get("NumberOfFrames", 1) or 1) > 1:
                frame_index = 0
        if frame_index is not None:
            ds = pydicom.dcmread(path, stop_before_pixels=True)
            pixel_array = decode_pixels(path, index=frame_index)
        else:
            ds = pydicom.dcmread(path)
            pixel_array = check_pixel_data(ds)

        if scale and str(dtype) == "uint8" and isinstance(pixel_array, np.ndarray):
            return to_display_uint8(pixel_array, ds)

        if isinstance(pixel_array, np.ndarray) and "VOILUTSequence" in ds:
            data = apply_voi_lut(pixel_array, ds)
        elif isinstance(pixel_array, np.ndarray) and "VOILUTSequence" not in ds:
            data = pixel_array
        elif pixel_array is None:
            logger.error(f"No pixel_array in {path}")
            return None
        else:
            logger.error(f"pixel_array in {path} is not a numpy array")
            return None

        # Convert to specified dtype if necessary
        if data.dtype != dtype:
            data = data.astype(dtype)
        return data

    except Exception as e:
        logger.exception(
            f"{e}. Path must be a string ending with .dcm for a dicom file and contains a pixel numpy array. Check for valid dtype {dtype}"
        )
        return None


def array_to_image(
    px_array: np.ndarray,
    max_width: int = 768,
    output_path: str = None,
    return_type: str = "str",
    min_width: int = 0,
):
    """Convert a pixel array to an image. ``min_width`` > 0 upscales narrower images (e.g. 256 px
    MR/PET) so small burned-in text stays legible to a VLM."""
    from PIL import Image

    default_format = "JPEG"

    try:
        # Create an image from the pixel data
        image = Image.fromarray(px_array)

        if min_width > 0 and image.width < min_width:
            ratio = min_width / image.width
            image = image.resize((min_width, max(1, round(image.height * ratio))), Image.LANCZOS)

        # Resize the image if max_width>0
        if max_width > 0:
            if image.width > max_width:
                ratio = max_width / image.width
                new_size = (max_width, int(image.height * ratio))
                image = image.resize(new_size, Image.LANCZOS)
        else:
            logger.info(
                "Set min_width > 0 to resize the image otherwise no resizing will be performed."
            )

        # Save image if output_path is not None
        if output_path:
            extension = output_path.split(".")[-1].lower()
            if extension in ["jpg", "jpeg"]:
                format = "JPEG"
            elif extension == "png":
                format = "PNG"
            elif extension == "bmp":
                format = "BMP"
            elif extension == "gif":
                format = "GIF"
            elif extension == "tiff":
                format = "TIFF"
            else:
                format = default_format
                logger.warn(
                    f"Invalid output format: {extension}. Defaulting to .jpg. Valid formats are: jpg, jpeg, png, bmp, gif, tiff"
                )
            image.save(output_path, format=format)

        # Convert to requested return_type
        if return_type == "binary":  # Convert image to jpg
            with io.BytesIO() as output:
                image.save(output, format=default_format)
                jpg_binary = output.getvalue()
            return jpg_binary
        elif return_type == "str":
            with io.BytesIO() as output:
                image.save(output, format=default_format)
                jpg_binary = output.getvalue()
                base64_str = base64.b64encode(jpg_binary).decode("utf-8")
            return base64_str
        else:
            logger.warn(
                f"Invalid image return_type: {return_type}. Returning None. Valid return_types are: binary, str"
            )
            return None

    except Exception as e:
        logger.exception(f"{e}. Input must be numpy pixel array of a DICOM file")
        return None


def dicom_to_image(
    path: str,
    max_width: int = 768,
    output_path: str = None,
    return_type: str = "str",
    frame_index: Optional[int] = None,
    min_width: int = 0,
):
    """Function to convert DICOM to image. Save to file or return as binary or base64 string
    Args:
        path (str): Path to input DICOM file
        max_width (int): Maximum width for the output image. If 0, no resizing is performed.
        output_path (str): Path where image will be saved. If None, image will not be saved.
        return_type (str): Type of the output image. Valid values are: binary, str. Default is 'str'.
        frame_index (int): Frame of a multiframe file to render (default: first frame).
        min_width (int): Upscale images narrower than this (0 = never upscale).
    """
    try:
        px_array = dicom_to_array(path, frame_index=frame_index)
        image = array_to_image(px_array, max_width, output_path, return_type, min_width=min_width)
        return image
    except Exception as e:
        logger.exception(
            f"{e}. path {path} must be a DICOM file path containing a pixel numpy array"
        )
        return None


def replace_pixel_array(
    path: str, new_array: np.ndarray, output_path: str
) -> pydicom.dataset.FileDataset:
    try:
        # remove 'dbfs:' prefix if present
        path = remove_dbfs_prefix(path)
        ds = pydicom.dcmread(path)

        new_array = new_array.astype(ds.pixel_array.dtype)
        ds.PixelData = new_array.tobytes()
        ds.Rows, ds.Columns = new_array.shape[:2]
        ds.save_as(output_path)
        return ds
    except Exception as e:
        raise Exception(
            f"Exception error: {str(e)}. Check input path {path} exists and new_array is a 2D numpy array of pixels of 8-bit integers"
        )


def get_classifer_metrics(
    df: pyspark.sql.DataFrame,
    col_truth: str = "has_phi",
    col_pred: str = "phi_detected",
) -> dict:
    from sklearn.metrics import (
        accuracy_score,
        confusion_matrix,
        f1_score,
        precision_score,
        recall_score,
    )

    # sklearn expects a pandas, not spark df
    p_df = df.toPandas()
    precision = precision_score(p_df[col_truth], p_df[col_pred])
    recall = recall_score(p_df[col_truth], p_df[col_pred])
    f1 = f1_score(p_df[col_truth], p_df[col_pred])
    accuracy = accuracy_score(p_df[col_truth], p_df[col_pred])

    tn, fp, fn, tp = confusion_matrix(p_df[col_truth], p_df[col_pred]).ravel()
    specificity = tn / (tn + fp) if (tn + fp) != 0 else float("nan")
    npv = tn / (tn + fn) if (tn + fn) != 0 else float("nan")

    return {
        "precision": precision,
        "specificity": specificity,
        "npv": npv,
        "recall": recall,
        "f1": f1,
        "accuracy": accuracy,
    }
