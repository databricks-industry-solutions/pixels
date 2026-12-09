from pyspark.ml import Pipeline

from dbx.pixels.dicom.dicom_easyocr_redactor import FilterTransformer, OcrRedactor
from dbx.pixels.dicom.dicom_vlm_phi_detector import VLMPhiDetector

VLM_REDACT_HINT = (
    "With redactor='vlm' run mode='detect', then redact with the existing Redactor: "
    "jobs = dbx.pixels.dicom.dicom_vlm_redactor.vlm_redaction_jobs(detections); "
    "Redactor(spark).redact(jobs, volume=..., dest_base_path=...) or append jobs to "
    "<object_catalog>_redaction and run Redactor(spark).process_from_table(...)"
)


class DicomPhiPipeline(Pipeline):
    """
    A pipeline for detecting and redacting PHI in DICOM files.

    Args:
        endpoint: name of the Databricks serving endpoint for the VLM model for detecting PHI.
        output_dir: output directory where the redacted files will be saved (as .dcm files).
            Required for mode='redact', ignored for mode='detect'.
        mode: 'redact' (default) detects and writes redacted files; 'detect' only runs the VLM detector
            (adds `detectCol`, writes no files). With redactor='vlm', detect mode also returns the PHI boxes
            (`<detectCol>.phi`); redact them with the existing Redactor (see VLM_REDACT_HINT), directly or
            through the <object_catalog>_redaction table after review.
        redact_even_if_undetected: whether to redact more text even if PHI is not detected. Default is False.
        inputCol: input column name (default to path)
        outputCol: output column name (default to path_redacted)
        input_type: dicom, image or base64 for .dcm file path, image path or image base64 string respectively
        system_prompt: override default system prompt with custom prompt if any
        temperature: temperature of the VLM detector; None (default) omits it (gpt-6-luna rejects non-default values).
        num_output_tokens: number of output tokens for the VLM model (default 2000 with redactor='vlm', else 200)
        max_width: max width of image in pixels allowed. Resized to this dimension if max_width>0. Set to 0 to disable resizing
        redactor: 'ocr' (default) finds text boxes with EasyOCR; 'vlm' asks the VLM for the boxes
            (VLMPhiDetector(localize=True), no OCR) and is used with mode='detect' + Redactor.
        max_frames: frames sampled per multiframe DICOM for detection (default 1; 3 recommended with 'vlm').
        min_width: upscale images narrower than this before sending them to the VLM (0 = never).
        kwargs: passed to the OcrRedactor.
    """

    def __init__(
        self,
        endpoint: str,
        output_dir: str = None,
        redact_even_if_undetected: bool = False,
        inputCol: str = "path",
        outputCol: str = "path_redacted",
        detectCol: str = "response",
        input_type: str = "dicom",
        system_prompt: str = None,
        temperature: float = None,
        num_output_tokens: int = None,
        max_width: int = 768,
        redactor: str = "ocr",
        max_frames: int = 1,
        min_width: int = 0,
        mode: str = "redact",
        **kwargs
    ):
        if mode not in ("detect", "redact"):
            raise ValueError(f"mode must be 'detect' or 'redact', got {mode!r}")
        if mode == "redact" and redactor != "vlm" and not output_dir:
            raise ValueError("output_dir is required for mode='redact'")
        self.mode = mode
        self.output_dir = output_dir
        self.redact_even_if_undetected = redact_even_if_undetected
        self.inputCol = inputCol
        self.outputCol = outputCol
        if redactor not in ("ocr", "vlm"):
            raise ValueError(f"redactor must be 'ocr' or 'vlm', got {redactor!r}")
        if redactor == "vlm" and mode == "redact":
            raise ValueError(VLM_REDACT_HINT)

        self.detector = VLMPhiDetector(
            endpoint=endpoint,
            inputCol=self.inputCol,
            input_type=input_type,
            system_prompt=system_prompt,
            temperature=temperature,
            num_output_tokens=num_output_tokens,
            outputCol=detectCol,
            max_width=max_width,
            localize=redactor == "vlm",
            max_frames=max_frames,
            min_width=min_width,
        )

        if mode == "detect":
            self.filterTransformer = None
            self.redactor = None
            stages = [self.detector]

        elif not self.redact_even_if_undetected:
            # Add a postdetector filter to nullify the rows without PHI detected by vlm_detector
            # Update the redactor to use the filtered column as input instead of the original path
            self.filterTransformer = FilterTransformer(inputCol=self.inputCol, outputCol="filtered")
            self.redactor = OcrRedactor(
                inputCol="filtered",
                outputCol=self.outputCol,
                output_dir=self.output_dir,
                **kwargs
            )
            stages = [self.detector, self.filterTransformer, self.redactor]

        else:
            self.filterTransformer = None
            self.redactor = OcrRedactor(
                inputCol=self.inputCol,
                outputCol=self.outputCol,
                output_dir=self.output_dir,
                **kwargs
            )
            stages = [self.detector, self.redactor]

        super().__init__(stages=stages)
