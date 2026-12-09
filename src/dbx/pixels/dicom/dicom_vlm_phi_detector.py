import base64
import io
import json
import re
import time
from dataclasses import dataclass, replace
from typing import Iterator, List, Optional, Tuple

import numpy as np
import pandas as pd
from pyspark.ml.base import Transformer
from pyspark.sql.functions import col, pandas_udf

from dbx.pixels.dicom.dicom_utils import dicom_to_image, remove_dbfs_prefix
from dbx.pixels.logging import LoggerProvider

logger = LoggerProvider()

DEFAULT_PROMPT = """You are an expert in privacy and personal health information (PHI). 
Per HIPAA rules there are 18 fields considered PHI. 
Please identify all of the PHI fields found in the image and return a list of pipe-separated named entities, e.g. 'John Smith'|'04-31-1954'|'123 Drury Lane' and nothing else. 
Don't be fooled by text fields especially acronyms that are not PHI. 
If there's no PHI detect, return 'No PHI' and nothing else. 
Answer concisely as requested without explanations."""

LOCALIZE_PROMPT = """You are an expert in privacy and protected health information (PHI) under HIPAA (18 identifier types).
Find all PHI that is burned into the pixels of the medical image: names, dates (except year), IDs/MRNs/accession numbers, addresses, phone numbers, institution or device serials tied to a person, etc.
Initials are PHI: report every standalone group of 2-4 letters that could be a person's initials (e.g. "AB", "XYZ"), wherever it appears, even if it is the only text in the image.
Ignore non-PHI annotations: laterality markers (L, R, LT, RT), view and position labels (AP, PA, LAT, OBL, PORTABLE, SUPINE, ERECT, UPRIGHT, CC, MLO), scale bars, technical parameters (kV, mAs, depth, gain), body part labels or their abbreviations, and orientation markers.
Return ONLY JSON, no prose: {"phi": [{"text": "<text as seen>", "type": "<phi type>", "box": [x0, y0, x1, y1]}]}
Box coordinates are integers normalized to 0-1000 of the image width (x) and height (y), tightly enclosing the text.
If there is no PHI return {"phi": []}."""

RESULT_SCHEMA = (
    "content array<string>, completion_tokens int, prompt_tokens int, total_tokens int, error string, "
    "phi array<struct<text:string,type:string,frame:int,box:array<int>>>, frames_analyzed array<int>"
)


@dataclass
class VlmResult:
    content: Optional[List[str]]
    completion_tokens: int
    prompt_tokens: int
    total_tokens: int
    error: Optional[str]
    # localize=True only: [{"text", "type", "frame", "box": [x0, y0, x1, y1] in pixels, unpadded}]
    phi: Optional[List[dict]] = None
    frames_analyzed: Optional[List[int]] = None


def chat_route(endpoint: str) -> Tuple[str, Optional[str]]:
    """REST route (and body `model`) for an endpoint name. Three-part Unity Catalog names such as
    ``system.ai.gpt-6-luna`` are Unity Gateway model services; anything else is a serving endpoint."""
    if len(endpoint.split(".")) == 3:
        return "/ai-gateway/mlflow/v1/chat/completions", endpoint
    return f"/serving-endpoints/{endpoint}/invocations", None


def sample_frame_indices(num_frames: int, max_frames: int) -> List[int]:
    """Evenly spaced frame indices (first and last included). max_frames <= 0 means all frames."""
    num_frames = max(int(num_frames or 1), 1)
    if max_frames <= 0 or num_frames <= max_frames:
        return list(range(num_frames))
    return sorted({int(round(i)) for i in np.linspace(0, num_frames - 1, max_frames)})


def parse_pipe_content(content: Optional[str]) -> List[str]:
    """Parse the legacy pipe-separated answer: 'No PHI' -> [], 'a'|'b' -> [a, b], 'a' -> [a]."""
    text = (content or "").strip()
    if not text or text.strip("'\"").strip().lower() == "no phi":
        return []
    return [p.strip().strip("'\"").strip() for p in text.split("|") if p.strip().strip("'\"").strip()]


def parse_phi_json(content: Optional[str]) -> List[dict]:
    """Parse the localize answer {"phi": [{"text", "type", "box"}]} (box normalized 0-1000).
    Raises ValueError on unparseable output so it is never silently read as 'no PHI'."""
    match = re.search(r"\{.*\}", content or "", re.S)
    if not match:
        raise ValueError(f"VLM returned no JSON: {content!r:.300}")
    entities = []
    for e in json.loads(match.group(0)).get("phi") or []:
        box = e.get("box")
        try:
            box = [float(v) for v in box] if box is not None and len(box) == 4 else None
        except (TypeError, ValueError):
            box = None
        entities.append({"text": str(e.get("text", "")), "type": str(e.get("type", "")), "box": box})
    return entities


def normalized_to_pixel_box(box: List[float], rows: int, cols: int) -> List[int]:
    """0-1000 normalized [x0, y0, x1, y1] -> pixel [x0, y0, x1, y1] clipped to the image (no padding)."""
    x0, y0, x1, y1 = [min(max(float(v), 0.0), 1000.0) / 1000.0 for v in box]
    x0, x1 = sorted((x0, x1))
    y0, y1 = sorted((y0, y1))
    return [int(x0 * cols), int(y0 * rows), min(int(np.ceil(x1 * cols)), cols), min(int(np.ceil(y1 * rows)), rows)]


class VLMPhiExtractor:
    """
    Initialize a VLM for PHI extraction, setting the endpoint, system_prompt and model parameters temperature, num_output_tokens
    """

    def __init__(
        self,
        endpoint,
        system_prompt: str = None,
        temperature: Optional[float] = None,
        num_output_tokens: Optional[int] = None,
        host: Optional[str] = None,
        token: Optional[str] = None,
        localize: bool = False,
        max_frames: int = 1,
        min_width: int = 0,
        image_detail: Optional[str] = None,
        retries: int = 3,
    ):
        """
        Args:
            endpoint: Unity Gateway model service (e.g. ``system.ai.gpt-6-luna``) or serving endpoint name.
            temperature: sent only if not None (some models, e.g. gpt-6-luna, reject non-default values).
            num_output_tokens: max_tokens; defaults to 2000 with localize (reasoning models need room), else 200.
            host: workspace URL. On Spark workers pass the driver's ``WorkspaceClient().config.host``; the
                worker's default host can be a regional URL that does not serve the workspace routes.
            token: API token; defaults to the runtime credentials.
            localize: ask for JSON with bounding boxes (for Redactor jobs, see dicom_vlm_redactor) instead of pipe-separated text.
            max_frames: frames sampled per multiframe DICOM (evenly spaced); <= 0 means all frames.
            min_width: upscale narrower images to this width before sending (0 = never).
            image_detail: optional OpenAI-style image ``detail`` ("low" downsizes to 512 px: small text is lost).
        """
        self.endpoint = endpoint
        self.temperature = temperature
        self.localize = localize
        self.num_output_tokens = num_output_tokens or (2000 if localize else 200)
        self.max_frames = max_frames
        self.min_width = min_width
        self.image_detail = image_detail
        self.retries = retries
        self.route, self.model = chat_route(endpoint)
        try:
            from databricks.sdk import WorkspaceClient

            if not host or not token:
                from mlflow.utils.databricks_utils import get_databricks_host_creds

                creds = get_databricks_host_creds("databricks")
                host, token = host or creds.host, token or creds.token
            self.client = WorkspaceClient(host=host, token=token).api_client
        except Exception as e:
            logger.error(f"Error initializing Databricks API client: {host} / {endpoint}: {str(e)}")
            raise e

        self.system_prompt = system_prompt or (LOCALIZE_PROMPT if localize else DEFAULT_PROMPT)

    def chat(self, image_base64: str) -> dict:
        """One Chat Completions request with the image; returns the parsed JSON response."""
        image_url = {"url": f"data:image/jpeg;base64,{image_base64}"}
        if self.image_detail:
            image_url["detail"] = self.image_detail
        user_content = [{"type": "image_url", "image_url": image_url}]
        if self.localize:
            user_content.insert(0, {"type": "text", "text": "Identify and localize burned-in PHI in this image."})
        body = {
            "max_tokens": int(self.num_output_tokens),
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        if self.model:
            body["model"] = self.model
        if self.temperature is not None:
            body["temperature"] = float(self.temperature)
        for attempt in range(self.retries):
            try:
                return self.client.do("POST", self.route, body=body)
            except Exception:
                if attempt == self.retries - 1:
                    raise
                time.sleep(2**attempt * 2)

    def extract(
        self, path: str, input_type: str = "dicom", max_width: int = 768
    ) -> Tuple[Optional[List[str]], int, int, int, Optional[str]]:
        """
        Do VLM inferencing with one input (image in base64 string) to return a list of named entities and metadata (e.g. total tokens)

        Args:
            path: dicom file path ending with .dcm
            input_type: dicom, image or base64 for .dcm file path, image path or image base64 string respectively
            max_width: max width of image in pixels allowed. Resized to this dimension if max_width>0. Set to 0 to disable resizing

        Returns:
            Tuple containing:
            - List of detected PHI strings (or None if error)
            - Number of completion tokens
            - Number of prompt tokens
            - Total number of tokens
            - Error message (or None if successful)
        """
        null_result = VlmResult(None, 0, 0, 0, None)

        try:
            # list of (frame_index, image_base64, rows, cols); rows/cols map boxes back to pixels
            images = []
            if input_type == "dicom":
                import pydicom

                header = pydicom.dcmread(remove_dbfs_prefix(path), stop_before_pixels=True)
                if "Rows" not in header or "Columns" not in header:
                    return replace(null_result, error=f"{path} has no image (no Rows/Columns), e.g. SR/RTSTRUCT")
                rows, cols = int(header.Rows), int(header.Columns)
                num_frames = int(header.get("NumberOfFrames", 1) or 1)
                for i in sample_frame_indices(num_frames, self.max_frames):
                    image_base64 = dicom_to_image(
                        path, max_width=max_width, return_type="str", frame_index=i, min_width=self.min_width
                    )
                    if not image_base64:
                        error_msg = f"dicom_to_image returned None for frame {i}. Check that path is a valid .dcm file containing a pixel numpy array"
                        logger.error(error_msg)
                        return replace(null_result, error=error_msg)
                    images.append((i, image_base64, rows, cols))
            # if image path, convert to base64 string
            elif input_type == "image":
                path = remove_dbfs_prefix(path)
                with open(path, "rb") as image_file:
                    image_base64 = base64.b64encode(image_file.read()).decode("utf-8")
                images.append((0, image_base64) + _image_rows_cols(image_base64))
            # if base64 str provided, use as is
            elif input_type == "base64":
                images.append((0, path) + _image_rows_cols(path))
            else:
                error_msg = f"Invalid input_type: {input_type}. Valid values are: dicom, image, base64 for dicom file path, image path or image base64 string respectively"
                logger.error(error_msg)
                return replace(null_result, error=error_msg)

            content_all, phi_all = [], []
            completion_tokens = prompt_tokens = total_tokens = 0
            for frame_index, image_base64, rows, cols in images:
                response = self.chat(image_base64)
                usage = response.get("usage") or {}
                completion_tokens += int(usage.get("completion_tokens") or 0)
                prompt_tokens += int(usage.get("prompt_tokens") or 0)
                total_tokens += int(usage.get("total_tokens") or 0)
                content = response["choices"][0]["message"]["content"]
                if self.localize:
                    for e in parse_phi_json(content):
                        e["frame"] = frame_index
                        e["box"] = normalized_to_pixel_box(e["box"], rows, cols) if e["box"] else None
                        phi_all.append(e)
                        content_all.append(e["text"])
                else:
                    content_all.extend(parse_pipe_content(content))

            return VlmResult(
                content_all,
                completion_tokens,
                prompt_tokens,
                total_tokens,
                None,
                phi_all if self.localize else None,
                [i for i, *_ in images],
            )

        except Exception as e:
            error_msg = f"Possible VLM failure: {str(e)}. Check inputs: {path}, {self.endpoint}, {input_type}, {self.temperature}, {self.num_output_tokens}"
            logger.error(error_msg)
            return replace(null_result, error=error_msg)


def _image_rows_cols(image_base64: str) -> Tuple[int, int]:
    from PIL import Image

    with Image.open(io.BytesIO(base64.b64decode(image_base64))) as img:
        return img.height, img.width


class VLMPhiDetector(Transformer):
    """
    Transformer class to detect PHI in DICOM image using VLM

    Args:
        endpoint: name of the Databricks serving endpoint for the VLM model for detecting PHI.
        system_prompt: override default system prompt with custom prompt if any
        temperature: temperature for VLM; None (default) omits it (gpt-6-luna rejects non-default values)
        num_output_tokens: number of output tokens for VLM (default 2000 with localize, else 200)
        inputCol: input column name (default to path)
        outputCol: output column name (default to response)
        input_type: dicom, image or base64 for .dcm file path, image path or image base64 string respectively
        max_width: max width of image in pixels allowed. Resized to this dimension if max_width>0. Set to 0 to disable resizing
        localize: return PHI bounding boxes in ``<outputCol>.phi`` (pixel coordinates), needed by vlm_redaction_jobs
        max_frames: frames sampled per multiframe DICOM (evenly spaced, default 1 = first frame); <= 0 = all
        min_width: upscale narrower images to this width before sending (0 = never)
        host: workspace URL used by the workers; defaults to the driver's ``WorkspaceClient().config.host``

    Output struct: content (PHI texts), completion/prompt/total tokens, error, phi (localize only:
    text, type, frame, box [x0, y0, x1, y1]), frames_analyzed.
    """

    def __init__(
        self,
        endpoint,
        system_prompt: str = None,
        temperature: Optional[float] = None,
        num_output_tokens: Optional[int] = None,
        inputCol: str = "path",
        outputCol: str = "response",
        input_type: str = "dicom",
        max_width: int = 768,
        localize: bool = False,
        max_frames: int = 1,
        min_width: int = 0,
        host: Optional[str] = None,
    ):
        super().__init__()
        self.inputCol = inputCol
        self.outputCol = outputCol
        self.endpoint = endpoint
        self.system_prompt = system_prompt
        self.temperature = temperature
        self.num_output_tokens = num_output_tokens
        self.input_type = input_type
        self.max_width = max_width
        self.localize = localize
        self.max_frames = max_frames
        self.min_width = min_width
        self.host = host

    def _transform(self, df):
        """
        Pandas UDF wrapper around VLMPhiExtractor.extract to apply on pyspark DF
        """
        host = self.host
        if not host:
            try:  # resolve on the driver: worker default credentials may point at a regional host
                from databricks.sdk import WorkspaceClient

                host = WorkspaceClient().config.host
            except Exception as e:
                logger.warn(f"Could not resolve workspace host on the driver, using worker defaults: {e}")
        kwargs = dict(
            endpoint=self.endpoint,
            system_prompt=self.system_prompt,
            temperature=self.temperature,
            num_output_tokens=self.num_output_tokens,
            host=host,
            localize=self.localize,
            max_frames=self.max_frames,
            min_width=self.min_width,
        )
        input_type, max_width = self.input_type, self.max_width

        @pandas_udf(RESULT_SCHEMA)
        def extract_udf(paths: Iterator[pd.Series]) -> Iterator[pd.DataFrame]:
            extractor = VLMPhiExtractor(**kwargs)
            for batch in paths:
                # Process each image in the batch
                results = []
                for path in batch:
                    response = extractor.extract(path, input_type=input_type, max_width=max_width)
                    results.append(response.__dict__)
                yield pd.DataFrame(results, columns=list(VlmResult.__dataclass_fields__))

        return df.withColumn(self.outputCol, extract_udf(col(self.inputCol)))
