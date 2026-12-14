"""
Tests for VLM-based burned-in PHI de-identification: VLMPhiExtractor parsing helpers, rendering
(dicom_utils.to_display_uint8), redactor fixes (fill value, byte order), VLM detections -> Redactor
jobs, and a known-answer end-to-end redaction of synthetic DICOMs through the Redactor's own per-file
function (redact_file_udf). No network or Spark needed.
"""

import json

import numpy as np
import pydicom
import pytest
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.pixels import pixel_array
from pydicom.uid import ExplicitVRLittleEndian, SecondaryCaptureImageStorage, generate_uid

from dbx.pixels.dicom.dicom_vlm_phi_detector import (
    chat_route,
    normalized_to_pixel_box,
    parse_phi_json,
    parse_pipe_content,
    sample_frame_indices,
)


# ---------------------------------------------------------------- detector helpers
class TestParsePipeContent:
    @pytest.mark.parametrize("content", ["No PHI", " no phi ", "'No PHI'", "", None])
    def test_no_phi(self, content):
        assert parse_pipe_content(content) == []

    def test_multiple(self):
        assert parse_pipe_content("'John Smith'|'04-31-1954'| '123 Drury Lane'") == [
            "John Smith",
            "04-31-1954",
            "123 Drury Lane",
        ]

    def test_single_entity_is_not_split_into_characters(self):
        assert parse_pipe_content("John Smith") == ["John Smith"]


class TestParsePhiJson:
    def test_json_with_surrounding_prose(self):
        content = 'Here: {"phi": [{"text": "DOE^JANE", "type": "name", "box": [10, 20, 300, 60]}]} done'
        assert parse_phi_json(content) == [{"text": "DOE^JANE", "type": "name", "box": [10.0, 20.0, 300.0, 60.0]}]

    def test_empty(self):
        assert parse_phi_json('{"phi": []}') == []

    def test_invalid_box_becomes_none(self):
        out = parse_phi_json('{"phi": [{"text": "x", "type": "id", "box": [1, 2]}, {"text": "y", "box": ["a", 1, 2, 3]}]}')
        assert [e["box"] for e in out] == [None, None]

    @pytest.mark.parametrize("content", ["No PHI", "", None])
    def test_unparseable_raises_instead_of_no_phi(self, content):
        with pytest.raises(ValueError):
            parse_phi_json(content)


class TestBoxesAndFrames:
    def test_normalized_to_pixel_box(self):
        assert normalized_to_pixel_box([0, 0, 1000, 1000], rows=100, cols=200) == [0, 0, 200, 100]
        assert normalized_to_pixel_box([500, 500, 250, 250], rows=100, cols=200) == [50, 25, 100, 50]  # reversed
        assert normalized_to_pixel_box([-10, -5, 1200, 2000], rows=10, cols=10) == [0, 0, 10, 10]  # clipped

    def test_sample_frame_indices(self):
        assert sample_frame_indices(1, 3) == [0]
        assert sample_frame_indices(226, 3) == [0, 112, 225]
        assert sample_frame_indices(5, 0) == [0, 1, 2, 3, 4]
        assert sample_frame_indices(2, 3) == [0, 1]

    def test_chat_route(self):
        assert chat_route("system.ai.gpt-6-luna") == ("/ai-gateway/mlflow/v1/chat/completions", "system.ai.gpt-6-luna")
        assert chat_route("databricks-gpt-6-luna") == ("/serving-endpoints/databricks-gpt-6-luna/invocations", None)


# ---------------------------------------------------------------- rendering
class TestToDisplayUint8:
    def _ds(self, photometric):
        ds = Dataset()
        ds.PhotometricInterpretation = photometric
        return ds

    def test_16bit_is_scaled_not_wrapped(self):
        from dbx.pixels.dicom.dicom_utils import to_display_uint8

        arr = np.tile(np.linspace(0, 4095, 256, dtype=np.uint16), (8, 1))
        out = to_display_uint8(arr, self._ds("MONOCHROME2"))
        assert out.dtype == np.uint8
        assert out[0, 0] == 0 and out[0, -1] == 255
        assert np.all(np.diff(out[0].astype(int)) >= 0)  # monotonic: no wrap-around at 256

    def test_monochrome1_inverted(self):
        from dbx.pixels.dicom.dicom_utils import to_display_uint8

        arr = np.tile(np.linspace(0, 4095, 256, dtype=np.uint16), (8, 1))
        out = to_display_uint8(arr, self._ds("MONOCHROME1"))
        assert out[0, 0] == 255 and out[0, -1] == 0

    def test_rgb_passthrough(self):
        from dbx.pixels.dicom.dicom_utils import to_display_uint8

        arr = np.random.default_rng(0).integers(0, 255, (4, 5, 3), dtype=np.uint8)
        assert np.array_equal(to_display_uint8(arr, self._ds("RGB")), arr)


# ---------------------------------------------------------------- redactor
class TestRedactorFixes:
    def test_redact_frame_fill_and_inclusive_corners(self):
        from dbx.pixels.dicom.redactor.utils import redact_frame

        frame = np.full((20, 20), 7, dtype=np.int16)
        redact_frame(frame, {"imagePixelCoordinates": {"topLeft": [12, 15], "bottomRight": [5, 2]}}, fill=-1024)
        assert np.all(frame[2:16, 5:13] == -1024)
        assert frame[1, 5] == 7 and frame[16, 5] == 7 and frame[2, 13] == 7

    @pytest.mark.parametrize("photometric, expected", [("MONOCHROME1", 900), ("MONOCHROME2", 100), ("RGB", 0)])
    def test_black_value(self, photometric, expected):
        from dbx.pixels.dicom.redactor.utils import black_value

        ds = Dataset()
        ds.PhotometricInterpretation = photometric
        assert black_value(ds, np.array([[100, 500], [900, 300]])) == expected

    def test_pad_box_clips(self):
        from dbx.pixels.dicom.dicom_vlm_redactor import pad_box

        assert pad_box([10, 10, 20, 20], rows=100, cols=100, pad_frac=0.0, pad_px=3) == [7, 7, 23, 23]
        assert pad_box([0, 0, 100, 100], rows=100, cols=100) == [0, 0, 99, 99]

    def test_new_series_uid_stable_per_series(self):
        from dbx.pixels.dicom.dicom_vlm_redactor import new_series_uid

        assert new_series_uid("1.2.3") == new_series_uid("1.2.3") != new_series_uid("1.2.4")

    def test_redaction_json_viewer_format_and_skips_unlocalized(self):
        from dbx.pixels.dicom.dicom_vlm_redactor import build_redaction_json

        phi = [{"text": "a", "box": [1, 2, 3, 4]}, {"text": "b", "box": None}]
        rj = build_redaction_json(phi, 50, 50, "/Volumes/c/s/v/x.dcm", "1.1", "1.2", "US", pad_frac=0, pad_px=0)
        assert rj["filesToEdit"] == ["/Volumes/c/s/v/x.dcm"]
        assert rj["globalRedactions"] == [
            {"annotationUID": "vlm-0", "imagePixelCoordinates": {"topLeft": [1, 2], "bottomRight": [3, 4]}}
        ]
        assert rj["frameRedactions"] == {} and rj["enableFileOverwrite"] is False
        assert (rj["totalGlobalRedactions"], rj["totalRedactionAreas"], rj["unlocalizedPhi"]) == (1, 1, 1)
        assert (rj["studyInstanceUID"], rj["seriesInstanceUID"], rj["modality"]) == ("1.1", "1.2", "US")


# ---------------------------------------------------------------- pipeline modes
class TestDicomPhiPipelineMode:
    def _stages(self, **kw):
        from dbx.pixels.dicom.dicom_phi import DicomPhiPipeline

        p = DicomPhiPipeline(endpoint="system.ai.gpt-6-luna", **kw)
        return p, [type(s).__name__ for s in p.getStages()]

    def test_detect_mode_only_runs_detector_without_output_dir(self):
        p, stages = self._stages(mode="detect", redactor="vlm")
        assert stages == ["VLMPhiDetector"]
        assert p.detector.localize is True and p.redactor is None

    def test_detect_mode_ocr_has_no_boxes(self):
        p, stages = self._stages(mode="detect")
        assert stages == ["VLMPhiDetector"] and p.detector.localize is False

    def test_redact_mode_vlm_points_to_redactor(self):
        with pytest.raises(ValueError, match="Redactor"):
            self._stages(output_dir="/tmp/out", redactor="vlm")

    def test_redact_mode_ocr(self):
        _, stages = self._stages(output_dir="/tmp/out")
        assert stages == ["VLMPhiDetector", "FilterTransformer", "OcrRedactor"]

    def test_redact_mode_is_default_and_needs_output_dir(self):
        with pytest.raises(ValueError, match="output_dir"):
            self._stages()

    def test_invalid_mode(self):
        with pytest.raises(ValueError, match="mode"):
            self._stages(mode="both", output_dir="/tmp/out")


# ---------------------------------------------------------------- known-answer end to end
def _write_dicom(path, frames: np.ndarray, photometric: str = "MONOCHROME2", series_uid: str = None) -> str:
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = Dataset()
    ds.file_meta = meta
    ds.SOPClassUID, ds.SOPInstanceUID = meta.MediaStorageSOPClassUID, meta.MediaStorageSOPInstanceUID
    ds.StudyInstanceUID, ds.SeriesInstanceUID = generate_uid(), series_uid or generate_uid()
    ds.Modality = "OT"
    ds.set_pixel_data(frames, photometric, bits_stored=12)
    pydicom.dcmwrite(str(path), ds, enforce_file_format=True)
    return str(path)


def _frames(path) -> np.ndarray:
    ds = pydicom.dcmread(path)
    arr = pixel_array(ds)
    return arr if int(ds.get("NumberOfFrames", 1) or 1) > 1 else arr[None]


@pytest.fixture
def need_jpeg2000():
    pytest.importorskip("openjpeg")  # pylibjpeg-openjpeg: redact_dcm re-encodes as JPEG 2000


def redact_with_redactor(path, phi, dest, pad_frac=0, pad_px=0, redaction_id="job-1"):
    """VLM detections -> job -> the Redactor's per-file function, exactly as Redactor runs it."""
    from dbx.pixels.dicom.dicom_vlm_redactor import redaction_job_for_file
    from dbx.pixels.dicom.redactor.Redactor import redact_file_udf

    job = redaction_job_for_file(path, phi, pad_frac, pad_px)
    result = redact_file_udf.func(
        path, job["redaction_json"], redaction_id, job["new_series_instance_uid"], None, dest
    )
    return job, result


class TestKnownAnswerRedaction:
    def _phantom(self, num_frames):
        rng = np.random.default_rng(42)
        frames = rng.integers(200, 1500, (num_frames, 64, 80), dtype=np.uint16)
        frames[:, 10:21, 30:41] = 4000  # burned-in "text", identical on every frame
        return frames

    def test_multiframe_monochrome2_all_frames_masked(self, tmp_path, need_jpeg2000):
        frames = self._phantom(3)
        src = _write_dicom(tmp_path / "mf.dcm", frames)
        phi = [{"text": "DOE^JANE", "type": "name", "frame": 1, "box": [30, 10, 40, 20]}]
        job, res = redact_with_redactor(src, phi, str(tmp_path / "out"))
        assert res["status"] == "SUCCESS", res["error_message"]
        out = _frames(res["output_file_path"])
        assert out.shape == frames.shape
        box = np.zeros(frames.shape[1:], bool)
        box[10:21, 30:41] = True
        for i in range(3):  # PHI seen on frame 1 is masked on every frame, with that frame's black
            assert np.all(out[i][box] == frames[i][~box].min())
            assert np.array_equal(out[i][~box], frames[i][~box])  # lossless outside the box
        new_ds = pydicom.dcmread(res["output_file_path"], stop_before_pixels=True)
        assert new_ds.SeriesInstanceUID == job["new_series_instance_uid"]
        assert new_ds.SeriesInstanceUID != pydicom.dcmread(src, stop_before_pixels=True).SeriesInstanceUID
        assert res["output_file_path"] == str(tmp_path / "out" / "job-1" / "mf.dcm")  # per-job folder

    def test_monochrome1_masked_with_max(self, tmp_path, need_jpeg2000):
        frames = self._phantom(1)
        src = _write_dicom(tmp_path / "m1.dcm", frames[0], photometric="MONOCHROME1")
        _, res = redact_with_redactor(src, [{"text": "x", "box": [30, 10, 40, 20]}], str(tmp_path / "out"))
        out = _frames(res["output_file_path"])[0]
        assert np.all(out[10:21, 30:41] == frames[0].max())  # max displays black in MONOCHROME1

    def test_unlocalized_phi_gives_no_redaction_area(self, tmp_path):
        from dbx.pixels.dicom.dicom_vlm_redactor import redaction_job_for_file

        src = _write_dicom(tmp_path / "u.dcm", self._phantom(1)[0])
        job = redaction_job_for_file(src, [{"text": "x", "box": None}])
        assert job["n_boxes"] == 0 and json.loads(job["redaction_json"])["unlocalizedPhi"] == 1

    def test_big_endian_source_not_byte_swapped(self, tmp_path, need_jpeg2000):
        try:
            from pydicom.data import get_testdata_file

            src = get_testdata_file("MR_small_bigendian.dcm")
        except Exception:
            src = None
        if not src:
            pytest.skip("pydicom test file MR_small_bigendian.dcm not available")
        orig = pixel_array(pydicom.dcmread(src))
        orig = orig.astype(orig.dtype.newbyteorder("="))
        _, res = redact_with_redactor(src, [{"text": "x", "box": [0, 0, 3, 3]}], str(tmp_path / "out"))
        assert res["status"] == "SUCCESS", res["error_message"]
        out = _frames(res["output_file_path"])[0]
        assert np.array_equal(out[10:, 10:], orig[10:, 10:])


# ---------------------------------------------------------------- one-shot pixel step (DicomAnonymizerExtractor)
class _FakeExtractor:
    """Stands in for VLMPhiExtractor(localize=True): returns fixed PHI boxes, no network."""

    def __init__(self, phi=None, error=None):
        self.phi, self.error = phi, error

    def extract(self, path, input_type="dicom", max_width=1024):
        from dbx.pixels.dicom.dicom_vlm_phi_detector import VlmResult

        return VlmResult([e["text"] for e in (self.phi or [])], 5, 10, 15, self.error, self.phi, [0])


class TestSingleWriteDeidentification:
    """COMPLETE/IMAGE: detect on the input, de-identified header in memory, one output write."""

    def _deid_header(self, src):
        ds = pydicom.dcmread(src)  # full dataset, header changed in memory only
        ds.PatientName, ds.PatientID = "ANON^X", "ENC123"
        ds.SeriesInstanceUID = "1.2.3.999"
        return ds

    def test_masked_frames_under_deidentified_header_one_file(self, tmp_path, need_jpeg2000):
        from dbx.pixels.dicom.dicom_vlm_redactor import detect_pixel_phi, write_deidentified

        frames = TestKnownAnswerRedaction()._phantom(3)
        src = _write_dicom(tmp_path / "mf.dcm", frames)
        src_bytes = open(src, "rb").read()
        phi, info = detect_pixel_phi(src, _FakeExtractor([{"text": "x", "box": [30, 10, 40, 20]}]))
        assert info["phi_boxes"] == 1
        dest = str(tmp_path / "out" / "a" / "deid.dcm")
        assert write_deidentified(src, self._deid_header(src), phi, dest, pad_frac=0, pad_px=0)
        out = _frames(dest)
        assert np.all(out[:, 10:21, 30:41] == frames.min())  # masked on every frame
        assert np.array_equal(out[:, 25:, :], frames[:, 25:, :])
        hdr = pydicom.dcmread(dest, stop_before_pixels=True)
        assert (str(hdr.PatientName), hdr.PatientID, hdr.SeriesInstanceUID) == ("ANON^X", "ENC123", "1.2.3.999")
        assert open(src, "rb").read() == src_bytes  # input untouched
        assert [p.name for p in (tmp_path / "out").rglob("*.dcm")] == ["deid.dcm"]  # exactly one output

    def test_no_phi_saves_deidentified_dataset_once(self, tmp_path):
        from dbx.pixels.dicom.dicom_vlm_redactor import detect_pixel_phi, write_deidentified

        frame = TestKnownAnswerRedaction()._phantom(1)[0]
        src = _write_dicom(tmp_path / "clean.dcm", frame)
        phi, info = detect_pixel_phi(src, _FakeExtractor([]))
        dest = str(tmp_path / "out" / "deid.dcm")
        assert write_deidentified(src, self._deid_header(src), phi, dest) is False
        assert pydicom.dcmread(dest).PatientID == "ENC123"
        assert np.array_equal(_frames(dest)[0], frame)

    @pytest.mark.parametrize(
        "extractor, match",
        [(_FakeExtractor(error="timeout"), "detection failed"), (_FakeExtractor([{"text": "x", "box": None}]), "without a box")],
    )
    def test_detection_fails_closed_without_writing(self, tmp_path, extractor, match):
        from dbx.pixels.dicom.dicom_vlm_redactor import detect_pixel_phi

        src = _write_dicom(tmp_path / "u.dcm", TestKnownAnswerRedaction()._phantom(1)[0])
        with pytest.raises(RuntimeError, match=match):
            detect_pixel_phi(src, extractor)
        assert [p.name for p in tmp_path.rglob("*.dcm")] == ["u.dcm"]

    def test_remote_path_rejected(self):
        from dbx.pixels.dicom.dicom_vlm_redactor import detect_pixel_phi

        with pytest.raises(RuntimeError, match="locally readable"):
            detect_pixel_phi("s3://bucket/x.dcm", _FakeExtractor([]))


class TestAnonymizerPixelModes:
    KEY, TWEAK = "00112233445566778899aabbccddeeff", "0011223344556677"

    def _make(self, **kw):
        from dbx.pixels.dicom.dicom_anonymizer_extractor import DicomAnonymizerExtractor

        return DicomAnonymizerExtractor(
            catalog=None, fp_key=self.KEY, fp_tweak=self.TWEAK, anonymization_base_path="/tmp/anon/", **kw
        )

    @pytest.mark.parametrize("mode", ["COMPLETE", "IMAGE"])
    def test_pixel_modes_need_saved_copy(self, mode):
        with pytest.raises(Exception, match="save_anonymized_dicom"):
            self._make(anonym_mode=mode, save_anonymized_dicom=False)

    def test_complete_defaults(self):
        a = self._make(anonym_mode="COMPLETE")
        assert a.vlm_endpoint == "system.ai.gpt-6-luna" and a.max_frames == 3 and a.anonym_mode in a.PIXEL_MODES

    def test_metadata_mode_unchanged(self):
        assert self._make(anonym_mode="METADATA").anonym_mode not in ("COMPLETE", "IMAGE")

    def test_image_mode_needs_no_key_but_header_modes_do(self):
        from dbx.pixels.dicom.dicom_anonymizer_extractor import DicomAnonymizerExtractor

        a = DicomAnonymizerExtractor(catalog=None, anonym_mode="IMAGE", anonymization_base_path="/tmp/anon/")
        assert a.fp_key is None
        for mode in ("COMPLETE", "METADATA"):
            with pytest.raises(Exception, match="fp_key"):
                DicomAnonymizerExtractor(catalog=None, anonym_mode=mode, anonymization_base_path="/tmp/anon/")

    def test_catalog_none_needs_base_path(self):
        from dbx.pixels.dicom.dicom_anonymizer_extractor import DicomAnonymizerExtractor

        with pytest.raises(Exception, match="anonymization_base_path"):
            DicomAnonymizerExtractor(catalog=None, anonym_mode="IMAGE")


def test_detect_info_has_boxes_but_no_phi_text(tmp_path):
    from dbx.pixels.dicom.dicom_vlm_redactor import detect_pixel_phi

    src = _write_dicom(tmp_path / "a.dcm", TestKnownAnswerRedaction()._phantom(1)[0])
    phi = [{"text": "DOE^JANE", "type": "name", "box": [30, 10, 40, 20], "frame": 0}]
    _, info = detect_pixel_phi(src, _FakeExtractor(phi))
    assert info["boxes"] == [{"frame": 0, "type": "name", "box": [30, 10, 40, 20]}]
    assert "DOE" not in str(info)  # info goes to output columns: never the PHI text


def test_localize_prompt_treats_initials_as_phi():
    # Measured on MIDI-B: with "ignore ... generic acronyms" the VLM flip-flopped or never reported
    # 2-3 letter initials (5-6 of 15 PHI images missed); the explicit rule caught 15/15 in every run.
    from dbx.pixels.dicom.dicom_vlm_phi_detector import LOCALIZE_PROMPT

    assert "generic acronyms" not in LOCALIZE_PROMPT
    assert "Initials are PHI" in LOCALIZE_PROMPT
    for label in ("AP", "PA", "LAT", "PORTABLE", "CC", "MLO"):  # still ignored
        assert label in LOCALIZE_PROMPT


def _write_sr(path) -> str:
    """Minimal Basic Text SR: header + content, no pixel data element."""
    ds = Dataset()
    ds.SOPClassUID = "1.2.840.10008.5.1.4.1.1.88.11"  # Basic Text SR
    ds.SOPInstanceUID = generate_uid()
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.Modality = "SR"
    ds.PatientName = "Doe^Jane"
    ds.PatientID = "PATIENT123"
    ds.AccessionNumber = "ACC123456"
    item = Dataset()
    item.ValueType = "TEXT"
    item.TextValue = "Findings: normal"
    ds.ContentSequence = [item]
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = ds.SOPClassUID
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.save_as(path, enforce_file_format=True)
    return str(path)


class TestMetadataOnlyObjects:
    KEY, TWEAK = "00112233445566778899aabbccddeeff", "0011223344556677"
    ENCRYPT = ("StudyInstanceUID", "SeriesInstanceUID", "SOPInstanceUID", "AccessionNumber", "PatientID")

    def test_has_pixel_data(self, tmp_path):
        from dbx.pixels.dicom.dicom_utils import has_pixel_data

        img = _write_dicom(tmp_path / "img.dcm", np.zeros((1, 8, 8), dtype=np.uint16))
        sr = _write_sr(tmp_path / "sr.dcm")
        assert has_pixel_data(pydicom.dcmread(img, defer_size=1000)) is True
        assert has_pixel_data(pydicom.dcmread(sr, defer_size=1000)) is False

    def test_sr_gets_header_only_deidentification(self, tmp_path):
        pytest.importorskip("ff3")
        pytest.importorskip("dicognito")
        from dbx.pixels.dicom.dicom_utils import anonymize_metadata, has_pixel_data
        from dbx.pixels.dicom.dicom_vlm_redactor import write_deidentified

        src = _write_sr(tmp_path / "sr.dcm")
        orig = pydicom.dcmread(src)
        ds = pydicom.dcmread(src, defer_size=1000)
        assert not has_pixel_data(ds)  # the UDF skips the VLM for this object
        anonymize_metadata(ds, self.KEY, self.TWEAK, keep_tags=(), encrypt_tags=self.ENCRYPT)
        dest = tmp_path / "out" / "sr.dcm"
        assert write_deidentified(src, ds, [], str(dest)) is False  # no PHI boxes -> header save

        out = pydicom.dcmread(dest)
        assert out.Modality == "SR" and not has_pixel_data(out)
        for tag in ("StudyInstanceUID", "SeriesInstanceUID", "SOPInstanceUID", "PatientID", "AccessionNumber"):
            assert str(out[tag].value) != str(orig[tag].value), tag
        assert str(out.PatientName) != "Doe^Jane"
        assert out.ContentSequence[0].TextValue == "Findings: normal"  # SR free text is not scrubbed
