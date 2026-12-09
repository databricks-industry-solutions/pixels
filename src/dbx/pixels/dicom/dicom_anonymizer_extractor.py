import hashlib
import os
import re

import pyspark.sql.types as t
from pyspark.ml.pipeline import Transformer
from pyspark.sql.functions import col, expr, from_json, lit, replace, udf

from dbx.pixels.dicom.dicom_utils import (
    anonymize_metadata,
    cloud_open,
    extract_metadata,
    has_pixel_data,
)


class DicomAnonymizerExtractor(Transformer):
    """
    Transformer class to transform paths to Dicom files to Dicom metadata in JSON format.

    This class provides functionality to extract metadata from Dicom files, anonymize the metadata and image based on specified modes,
    and optionally save the anonymized Dicom files.

    To know more about which tags dicognito will mask all the tags mentioned here: https://github.com/blairconrad/dicognito?tab=readme-ov-file#exactly-what-does-dicognito-do
    These tags will not be encrypted but masked, this operation is irreversible!
    Use encrypt_tags to specify which tags you want to encrypt and keep_tags to specify which tags you want to remain as is.

    Parameters:
    - catalog: The catalog object containing configuration and utility methods. May be None for
      inputs that are already listed (local /Volumes paths): then ``is_anon`` is False and
      anonymization_base_path is required.
    - inputCol: The input column name containing the local paths to Dicom files.
    - outputCol: The output column name where the extracted metadata in JSON format will be stored.
    - basePath: The base path for accessing Dicom files.
    - anonym_mode: The mode of anonymization to apply. Options are:
        "METADATA": header only (dicognito + FPE encryption of encrypt_tags).
        "COMPLETE": header, then burned-in pixel PHI detected with a VLM and masked on every frame.
        "IMAGE": pixel PHI only, header unchanged.
      Pixel modes run the VLM on the input first, de-identify the header in memory, then write each
      output file once (masked frames streamed from the input, all frames). If VLM detection fails, or
      PHI is reported without a box, nothing is written and the row is returned as an error with a
      null path, so a file that may still contain pixel PHI is never returned as de-identified.
      Objects without any pixel data element (SR, KO, PR, RTSTRUCT, ...) skip the VLM: COMPLETE
      de-identifies their header only, IMAGE copies them unchanged; ``has_pixel_data`` is False.
      Free text inside SR content items (e.g. TextValue) is not scrubbed by the header step.
      Pixel modes need a locally readable input path (e.g. /Volumes/...).
    - fp_key: A format-preserving key used for encryption during the anonymization process
      (COMPLETE/METADATA only; IMAGE leaves the header unchanged and needs no key).
    - fp_tweak: A tweak string used for encryption during the anonymization process.
    - encrypt_tags: A tuple of Dicom tags to be encrypted during anonymization.
    - keep_tags: A tuple of Dicom tags to be retained during anonymization.
    - anonymization_base_path: The base path where anonymized Dicom files will be saved.
    - save_anonymized_dicom: Boolean flag to save anonymized Dicom files (required for pixel modes).
    - vlm_endpoint: VLM model service for pixel PHI (pixel modes), e.g. "system.ai.gpt-6-luna".
    - max_frames: frames sent to the VLM per multiframe file (evenly sampled); boxes are masked on all frames.
    - max_width, min_width: image width sent to the VLM (small images are upscaled to min_width).
    - pad_frac, pad_px: padding of the VLM boxes (fraction of the image size plus pixels).
    - vlm_host: workspace URL used by the workers for VLM calls (default: the driver's host).

    Output columns in pixel modes: ``pixel_phi_boxes``, ``pixel_redacted``, ``has_pixel_data``,
    ``vlm_tokens``, ``pixel_phi`` (frame, type and unpadded pixel box of each detected entity, no
    PHI text) and ``vlm_frames`` (frame indices sent to the VLM).

    Methods:
    - check_input_type: Validates the input schema to ensure the input column is of StringType.
    - _transform: Transforms the input DataFrame by extracting and optionally anonymizing Dicom metadata.
    """

    ANONYMIZATION_MODES = ["COMPLETE", "METADATA", "IMAGE"]
    PIXEL_MODES = ("COMPLETE", "IMAGE")
    PIXEL_PHI_SCHEMA = "array<struct<frame:int,type:string,box:array<int>>>"

    def __init__(
        self,
        catalog,
        inputCol="local_path",
        outputCol="meta",
        basePath="dbfs:/",
        anonym_mode: str = None,
        fp_key: str = None,
        fp_tweak: str = None,
        encrypt_tags: tuple = (
            "StudyInstanceUID",
            "SeriesInstanceUID",
            "SOPInstanceUID",
            "AccessionNumber",
            "PatientID",
        ),
        keep_tags: tuple = ("StudyDate", "StudyTime", "SeriesDate"),
        anonymization_base_path: str = None,
        save_anonymized_dicom: bool = True,
        useVariant=True,
        permissive=False,
        vlm_endpoint: str = "system.ai.gpt-6-luna",
        max_frames: int = 3,
        max_width: int = 1024,
        min_width: int = 1024,
        pad_frac: float = 0.02,
        pad_px: int = 3,
        vlm_host: str = None,
    ):
        self.inputCol = inputCol
        self.outputCol = outputCol
        self.basePath = basePath
        self.catalog = catalog
        self.permissive = permissive

        self.anonym_mode = anonym_mode
        self.fp_key = fp_key
        self.fp_tweak = fp_tweak
        self.encrypt_tags = encrypt_tags
        self.keep_tags = keep_tags

        if anonym_mode not in self.ANONYMIZATION_MODES:
            raise Exception(
                f"Invalid anonymization mode {anonym_mode}, must be one of {self.ANONYMIZATION_MODES}"
            )

        hex_pattern = r"^[0-9a-fA-F]+$"

        if anonym_mode in ("COMPLETE", "METADATA"):  # the header step encrypts with the key
            if not re.match(hex_pattern, fp_key or "") or len(fp_key) * 4 not in [128, 192, 256]:
                raise Exception("Invalid hex string for fp_key")
            if not re.match(hex_pattern, fp_tweak or "") or len(fp_tweak) * 4 not in [64]:
                raise Exception("Invalid hex string for fp_teak")

        if anonymization_base_path is not None:
            self.anonymization_base_path = anonymization_base_path
        elif catalog is not None:
            self.anonymization_base_path = catalog._anonymization_base_path
        else:
            raise Exception("anonymization_base_path is required when catalog is None")

        self.save_anonymized_dicom = save_anonymized_dicom
        self.useVariant = useVariant

        self.vlm_endpoint = vlm_endpoint
        self.max_frames = max_frames
        self.max_width = max_width
        self.min_width = min_width
        self.pad_frac = pad_frac
        self.pad_px = pad_px
        self.vlm_host = vlm_host
        if anonym_mode in self.PIXEL_MODES:
            if not save_anonymized_dicom:
                raise Exception(f"anonym_mode={anonym_mode} redacts a saved copy: set save_anonymized_dicom=True")
            if not vlm_endpoint:
                raise Exception(f"anonym_mode={anonym_mode} needs vlm_endpoint for pixel PHI detection")

    def check_input_type(self, schema):
        field = schema[self.inputCol]
        # assert that field is a datetype
        if field.dataType != t.StringType():
            raise Exception(
                f"DicomMetaExtractor field {self.inputCol}, input type {field.dataType} did not match input type StringType"
            )

        field = schema["extension"]  # file extension
        # assert that field is a datetype
        if field.dataType != t.StringType():
            raise Exception(
                f"DicomMetaExtractor field {field.name}, input type {field.dataType} did not match input type StringType"
            )

    def _transform(self, df):
        """
        Perform Dicom to metadata transformation.
        Input:
          col('extension')
          col('is_anon')
        Output:
          col(self.outputCol) # Dicom metadata header in JSON format
        """

        fp_key = self.fp_key
        fp_tweak = self.fp_tweak
        encrypt_tags = self.encrypt_tags
        keep_tags = self.keep_tags
        anonym_mode = self.anonym_mode
        save_anonymized_dicom = self.save_anonymized_dicom
        anonymization_base_path = self.anonymization_base_path

        pixel_mode = anonym_mode in self.PIXEL_MODES
        vlm_cfg = None
        if pixel_mode:
            host = self.vlm_host
            if not host:  # resolve on the driver: workers may default to a regional host
                from databricks.sdk import WorkspaceClient

                host = WorkspaceClient().config.host
            vlm_cfg = dict(endpoint=self.vlm_endpoint, host=host, localize=True,
                           max_frames=self.max_frames, min_width=self.min_width)
        max_width, pad_frac, pad_px = self.max_width, self.pad_frac, self.pad_px
        _extractor = {}  # one VLMPhiExtractor per Python worker

        @udf(returnType=t.MapType(t.StringType(), t.StringType()))
        def dicom_meta_anonym_udf(path: str, anon: bool = False) -> dict:
            """Extract metadata from header of dicom image file
            params:
            path -- local path like /dbfs/mnt/... or s3://<bucket>/path/to/object.dcm
            anon -- Set to True if accessing S3 and the bucket is public
            """
            import simplejson as json
            from pydicom import dcmread

            anonymized_file_path = None
            written = False
            try:
                pixel, phi = {}, []
                fp, fsize = cloud_open(path, anon)
                with dcmread(fp, defer_size=1000, stop_before_pixels=False) as dataset:
                    if pixel_mode:
                        pixel["has_pixel_data"] = has_pixel_data(dataset)
                    if pixel_mode and pixel["has_pixel_data"]:
                        # 1. Burned-in PHI detected on the raw input (pixels are identical); nothing
                        #    written yet, raises on VLM error or unlocalized PHI so no output is produced.
                        from dbx.pixels.dicom.dicom_vlm_phi_detector import VLMPhiExtractor
                        from dbx.pixels.dicom.dicom_vlm_redactor import detect_pixel_phi

                        if "x" not in _extractor:
                            _extractor["x"] = VLMPhiExtractor(**vlm_cfg)
                        phi, info = detect_pixel_phi(path, _extractor["x"], max_width)
                        pixel.update(info)
                    elif pixel_mode:
                        pixel["phi_boxes"] = 0  # metadata-only object: no image, no VLM call
                        pixel["boxes"], pixel["frames_analyzed"] = [], []

                    # 2. Header de-identified in memory
                    match anonym_mode:
                        case "COMPLETE" | "METADATA":
                            anonymize_metadata(
                                dataset,
                                fp_key=fp_key,
                                fp_tweak=fp_tweak,
                                encrypt_tags=encrypt_tags,
                                keep_tags=keep_tags,
                            )
                        case "IMAGE":
                            pass  # header unchanged, pixels only

                    if anonym_mode is not None and save_anonymized_dicom:
                        anonymized_path = f"{anonymization_base_path}{dataset['StudyInstanceUID'].value}/{dataset['SeriesInstanceUID'].value}"
                        anonymized_file_path = (
                            f"{anonymized_path}/{dataset['SOPInstanceUID'].value}.dcm"
                        )

                        # exist_ok: parallel tasks writing the same series race on this directory
                        os.makedirs(anonymized_path, exist_ok=True)

                        # 3. Single write: de-identified header + (masked) pixels, straight to the output
                        if pixel_mode:
                            from dbx.pixels.dicom.dicom_vlm_redactor import write_deidentified

                            written = True  # from here on, a failure must not leave a partial output
                            pixel["redacted"] = write_deidentified(
                                path, dataset, phi, anonymized_file_path, pad_frac, pad_px
                            )
                        else:
                            dataset.save_as(anonymized_file_path)

                    meta_js = extract_metadata(dataset, deep=False)
                    meta_js["hash"] = hashlib.sha1(fp.read()).hexdigest()
                    meta_js["file_size"] = fsize

                if pixel_mode:
                    if pixel["redacted"]:  # metadata and hash of the file actually written
                        with dcmread(anonymized_file_path, stop_before_pixels=True) as redacted:
                            meta_js = extract_metadata(redacted, deep=False)
                        with open(anonymized_file_path, "rb") as f:
                            meta_js["hash"] = hashlib.sha1(f.read()).hexdigest()
                        meta_js["file_size"] = os.path.getsize(anonymized_file_path)

                return {
                    "meta": json.dumps(meta_js, ignore_nan=True),
                    "path": "dbfs:" + anonymized_file_path,
                    "pixel_phi_boxes": str(pixel.get("phi_boxes")) if pixel_mode else None,
                    "pixel_redacted": str(pixel.get("redacted")).lower() if pixel_mode else None,
                    "has_pixel_data": str(pixel.get("has_pixel_data")).lower() if pixel_mode else None,
                    "vlm_tokens": json.dumps({k: pixel.get(k) for k in ("prompt_tokens", "completion_tokens")})
                    if pixel_mode else None,
                    "pixel_phi": json.dumps(pixel.get("boxes")) if pixel_mode else None,  # boxes only
                    "vlm_frames": json.dumps(pixel.get("frames_analyzed")) if pixel_mode else None,
                }
            except Exception as err:
                if written and os.path.exists(anonymized_file_path):
                    os.remove(anonymized_file_path)  # partial output of this call: never leave it behind
                except_str = {
                    "meta": json.dumps(
                        {
                            "udf": "dicom_meta_anonym_udf",
                            "error": str(err),
                            "args": str(err.args),
                            "path": str(path),
                        }
                    ),
                    # pixel modes: no path, so the (possibly PHI-bearing) input is never taken as output
                    "path": None if pixel_mode else "dbfs:" + str(path),
                }
                return except_str

        self.check_input_type(df.schema)
        df = (
            df.withColumn("is_anon", lit(self.catalog.is_anon() if self.catalog is not None else False))
            .withColumn("anonym_res", dicom_meta_anonym_udf(col(self.inputCol), col("is_anon")))
            .withColumn("path", col("anonym_res.path"))
            .withColumn("local_path", replace(col("path"), lit("dbfs:"), lit("")))
            .withColumn(
                "relative_path", replace(col("local_path"), lit("/Volumes/"), lit("Volumes/"))
            )
            .withColumn("meta", col("anonym_res.meta"))
        )
        if pixel_mode:
            df = (
                df.withColumn("pixel_phi_boxes", col("anonym_res.pixel_phi_boxes").cast("int"))
                .withColumn("pixel_redacted", col("anonym_res.pixel_redacted") == lit("true"))
                .withColumn("vlm_tokens", col("anonym_res.vlm_tokens"))
                .withColumn("has_pixel_data", col("anonym_res.has_pixel_data") == lit("true"))
                .withColumn("pixel_phi", from_json(col("anonym_res.pixel_phi"), self.PIXEL_PHI_SCHEMA))
                .withColumn("vlm_frames", from_json(col("anonym_res.vlm_frames"), "array<int>"))
            )
        df = (
            df.drop("anonym_res")
        )

        if self.useVariant:
            if self.permissive:
                df = df.withColumn(
                    "_corrupt_record",
                    expr("CASE WHEN try_parse_json(meta) IS NULL THEN meta ELSE NULL END"),
                )
                df = df.withColumn("meta", expr("try_parse_json(meta)"))
            else:
                df = df.withColumn("meta", expr("parse_json(meta)"))

        return df
