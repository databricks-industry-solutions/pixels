"""
DICOMweb handler package — re-exports all public handler functions.

Submodules
----------
_common   — Shared singletons, authentication, and wrapper factory
_qido     — QIDO-RS (study / series / instance search)
_wado     — WADO-RS, WADO-URI, and path resolution
_stow     — STOW-RS (instance storage with early return + caching)
_nifti    — NIfTI segmentation overlay routes (optional, feature-gated)
"""

from ._nifti import nifti_fetch, nifti_related
from ._qido import (
    dicomweb_qido_all_series,
    dicomweb_qido_instances,
    dicomweb_qido_series,
    dicomweb_qido_studies,
)
from ._stow import dicomweb_stow_studies
from ._wado import (
    dicomweb_prime_series,
    dicomweb_resolve_frame_ranges,
    dicomweb_resolve_paths,
    dicomweb_wado_bulkdata,
    dicomweb_wado_instance,
    dicomweb_wado_instance_frames,
    dicomweb_wado_series_metadata,
    dicomweb_wado_study_metadata,
    dicomweb_wado_uri,
    frame_limiter,
)

__all__ = [
    # QIDO-RS
    "dicomweb_qido_studies",
    "dicomweb_qido_series",
    "dicomweb_qido_all_series",
    "dicomweb_qido_instances",
    # WADO-RS / WADO-URI
    "dicomweb_wado_series_metadata",
    "dicomweb_wado_study_metadata",
    "dicomweb_wado_bulkdata",
    "dicomweb_wado_instance",
    "dicomweb_wado_instance_frames",
    "frame_limiter",
    "dicomweb_wado_uri",
    # STOW-RS
    "dicomweb_stow_studies",
    # Path / frame range resolution
    "dicomweb_resolve_paths",
    "dicomweb_resolve_frame_ranges",
    # Priming (cache warm-up)
    "dicomweb_prime_series",
    # NIfTI segmentation overlays
    "nifti_related",
    "nifti_fetch",
]
