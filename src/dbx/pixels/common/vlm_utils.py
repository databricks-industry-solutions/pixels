"""
Helpers for the VLM analyzer routes (``register_vlm_routes`` in ``routes.py``).

- the list of models the analyzer dialog offers (2D VLM, NV-Reason-CT when configured)
- NV-Reason-CT calls: invoked directly over HTTP with an explicit timeout, a background
  wake-up for the scale-to-zero endpoint, and formatting of its reply for the dialog
"""

import json
import re
import threading
import time

import requests

from dbx.pixels.common.config import get_nvreasonct_endpoint, get_vlm_model
from dbx.pixels.prompt import get_user_prompts

_ABDOMEN_HINTS = ("abd", "liver", "pelvi", "kidney", "renal", "pancrea")

SINGLE_IMAGE_NOTE = (
    "This series is a single image (e.g. a scout or dose sheet), not a 3D CT volume, "
    "so NV-Reason-CT was skipped. Showing a 2D analysis of the current view.\n\n"
)


def nvreasonct_region(metadata: dict) -> str:
    """NV-Reason-CT takes 'chest' or 'abdomen'; infer it from the series description."""
    text = " ".join(str(metadata.get(k) or "") for k in ("seriesDescription", "studyDescription"))
    return "abdomen" if any(h in text.lower() for h in _ABDOMEN_HINTS) else "chest"


NVREASONCT_MIN_IMAGES = 16
NVREASONCT_TIMEOUT_S = 280
NVREASONCT_WAKE_S = 900  # stop trying to wake the endpoint after this long

# The dialog's built-in quick prompts are written for 2D models. NV-Reason-CT is
# prompt-sensitive (e.g. "Identify any abnormalities…" gets a one-line localization),
# so these get its full structured report instead; typed questions pass through.
QUICK_PROMPTS = {
    "Identify any abnormalities or lesions in this medical image",
    "Describe the anatomical structures visible in this scan",
    "Assess the image quality and diagnostic value",
    "Is there a non-biological foreign object present in this image? Do not identify the "
    "object, just confirm its presence",
    "Provide differential diagnosis based on the imaging findings",
    "Analyze the clinical significance of these imaging findings",
    "Assess the urgency level and recommend next steps",
    "Provide guidance on patient management based on these images",
    "What do you see in this medical image?",
    "Explain the key findings in simple terms",
    "Scan this image for any visible PHI in the image or in the metadata",
    "Help me understand what this image shows",
}


def _nvreasonct_prompts() -> list:
    """Sample prompts for the dialog, from resources/prompts/nvreasonct/user (file name order)."""
    return [
        {
            "name": p.name,
            "description": p.description,
            "prompt": "\n".join(
                line for line in p.content.splitlines() if not line.startswith("#")
            ).strip(),
        }
        for p in sorted(get_user_prompts("nvreasonct"), key=lambda p: p.name)
    ]


# NV-Reason-CT scales to zero when idle and takes ~4 min to start. Selecting it in the dialog
# starts a wake-up (POST /vlm/warmup) tracked here; the viewer app runs a single worker.
_nvreasonct_wake = {"thread": None, "since": 0.0}
_nvreasonct_wake_lock = threading.Lock()


def _nvreasonct_invoke(endpoint, record, timeout):
    from databricks.sdk.core import Config

    config = Config()
    return requests.post(
        f"{config.host}/serving-endpoints/{endpoint}/invocations",
        headers={**config.authenticate(), "Content-Type": "application/json"},
        json={"dataframe_records": [record]},
        timeout=timeout,
    )


def _wake_nvreasonct(endpoint):
    """Send info requests (no inference) until the endpoint answers."""
    deadline = time.time() + NVREASONCT_WAKE_S
    while time.time() < deadline:
        try:
            resp = _nvreasonct_invoke(endpoint, {"input": {"action": "info"}}, (10, 300))
            if resp.status_code < 500 and resp.status_code != 429:
                return  # up, or failing in a way waiting won't fix
        except requests.RequestException:
            pass
        time.sleep(10)


def nvreasonct_status(endpoint) -> str:
    """'ready' if the endpoint answers within a few seconds, else 'starting' (waking it up)."""
    with _nvreasonct_wake_lock:
        thread = _nvreasonct_wake["thread"]
        if thread is None or not thread.is_alive():
            thread = threading.Thread(target=_wake_nvreasonct, args=(endpoint,), daemon=True)
            thread.start()
            _nvreasonct_wake.update(thread=thread, since=time.time())
        elif time.time() - _nvreasonct_wake["since"] > 5:
            return "starting"  # already waking it up
    thread.join(timeout=5)
    return "starting" if thread.is_alive() else "ready"


def nvreasonct_starting_s() -> float:
    """How long a still-running wake-up has been going (0 if none)."""
    thread = _nvreasonct_wake["thread"]
    return time.time() - _nvreasonct_wake["since"] if thread and thread.is_alive() else 0.0


def list_vlm_models() -> list:
    """Models the VLM analyzer offers; the frontend greys out ones that don't fit the viewport."""
    vlm_model = get_vlm_model()
    models = [
        {
            "id": vlm_model,
            "label": f"{vlm_model.removeprefix('databricks-')} (2D, current view)",
            "type": "2d",
            "modalities": [],
            "min_images": 0,
            "reasoning": False,
            "description": "Analyzes a screenshot of the current viewport.",
        }
    ]
    if get_nvreasonct_endpoint():
        models.append(
            {
                "id": get_nvreasonct_endpoint(),
                "label": "NV-Reason-CT (3D CT volume)",
                "type": "ct3d",
                "modalities": ["CT"],
                "min_images": NVREASONCT_MIN_IMAGES,
                "reasoning": True,
                "description": "Analyzes the full CT series. About 10-60 s depending on the answer length; the first call after idle can take a few minutes.",
                "prompts": _nvreasonct_prompts(),
            }
        )
    return models


def call_nvreasonct(
    endpoint, series_uid, prompt, region, max_new_tokens, pixels_table, study_uid=None
) -> dict:
    """Run NV-Reason-CT on a full DICOM series; it fetches the series itself.

    ``study_uid`` is optional and lets the model skip a series -> study lookup query.
    A ``prompt`` of None uses the model's own radiology-report prompt.

    Called directly rather than through the MLflow deploy client: that client goes through
    the Databricks SDK, which times out after 60 s and retries, so a long CT report (or a
    queued / cold endpoint) would be re-sent as duplicate GPU inferences.
    """
    record = {
        "series_uid": series_uid,
        "params": {
            "anatomy_region": region,
            "max_new_tokens": int(max_new_tokens),
            "pixels_table": pixels_table,
        },
    }
    if prompt:
        record["params"]["prompt"] = prompt
    if study_uid:
        record["study_uid"] = study_uid
    # one attempt; finish before the Databricks Apps proxy gives up (~300 s)
    resp = _nvreasonct_invoke(endpoint, record, (10, NVREASONCT_TIMEOUT_S))
    if resp.status_code != 200:
        raise Exception(f"NV-Reason-CT endpoint returned {resp.status_code}: {resp.text[:500]}")
    predictions = resp.json()["predictions"]
    return json.loads(predictions) if isinstance(predictions, str) else predictions


def format_nvreasonct_report(result: dict, metadata: dict, show_reasoning: bool = False) -> str:
    """Format an NV-Reason-CT reply for the dialog: optional reasoning, report, labels, timing."""
    report = result.get("report", "")
    # Replies can contain more than one </think>; the final answer follows the last one.
    reasoning, _, answer = report.rpartition("</think>")
    labels = re.findall(r"<answer>(.*?)</answer>", answer, re.S)
    answer = re.sub(r"<answer>.*?</answer>", "", answer, flags=re.S).strip()
    answer = re.sub(r":[ \t]*\n\s*\n", ":\n", answer)

    series = metadata.get("seriesDescription") or "CT series"
    out = f"NV-Reason-CT, full 3D series analysis ({series})"
    reasoning = re.sub(r"</?think>", "\n", reasoning).strip()
    if show_reasoning and reasoning:
        out += f"\n\nReasoning:\n{reasoning}\n\nReport:"
    out += f"\n\n{answer}"
    if labels:
        out += f"\n\nLabels: {labels[-1].strip()}"
    t = result.get("timings") or {}
    if t:
        loading = t.get("fetch_s", 0) + t.get("convert_s", 0)
        slices = f"{result['slices']} slices, " if result.get("slices") else ""
        out += (
            f"\n\nTiming: {slices}data loading {loading:.0f} s (DICOM fetch {t.get('fetch_s', 0):.0f} s, "
            f"NIfTI {t.get('convert_s', 0):.0f} s), model inference {t.get('inference_s', 0):.0f} s"
        )
    return out
