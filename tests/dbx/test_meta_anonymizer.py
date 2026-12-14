import sys
import types

import pytest
from pydicom.dataset import Dataset, FileDataset
from pydicom.tag import Tag

from dbx.pixels.dicom.dicom_utils import (
    CLINICAL_TRIAL_RULES,
    DUMMY_VALUE,
    TEXT_ALPHABET,
    anonymize_metadata,
    dicognito_seed,
    apply_removal_rules,
    decrypt_text,
    decrypt_uid_part,
    encrypt_text,
    encrypt_uid_part,
    make_text_cipher,
)


def _build_dataset() -> FileDataset:
    ds = FileDataset("unit-test", {}, file_meta=Dataset(), preamble=b"\0" * 128)
    ds.add_new(Tag(0x0010, 0x0010), "PN", "John^Doe")
    ds.add_new(Tag(0x0010, 0x0020), "LO", "PATIENT123")
    ds.add_new(Tag(0x0008, 0x0050), "SH", "1234")
    ds.add_new(Tag(0x0020, 0x000D), "UI", "1.2.840.123456.9")
    ds.add_new(Tag(0x0020, 0x000E), "UI", "1.2.840.654321.9")
    ds.add_new(Tag(0x0008, 0x0018), "UI", "1.2.840.777777.9")
    ds.add_new(Tag(0x0008, 0x0020), "DA", "20260303")
    return ds


def _mock_crypto_and_dicognito(monkeypatch):
    anonymize_called = {"value": False}

    class FakeFF3Cipher:
        maxLen = 28

        def __init__(self, key, tweak):
            self.key = key
            self.tweak = tweak
            self.alphabet = ""

        @classmethod
        def withCustomAlphabet(cls, key, tweak, alphabet):
            c = cls(key, tweak)
            c.alphabet = alphabet
            return c

        def encrypt(self, value):
            return f"ENC[{value}]"

        def encrypt_with_tweak(self, value, tweak):
            return f"ENC[{value}]"

    class FakeAnonymizer:
        def __init__(self, seed=None, **kwargs):
            anonymize_called["seed"] = seed

        def anonymize(self, ds):
            anonymize_called["value"] = True
            # Simulate generic de-identification pass changing fields.
            ds.PatientName = "MASKED^NAME"
            ds.StudyDate = "19000101"

    ff3_module = types.ModuleType("ff3")
    ff3_module.FF3Cipher = FakeFF3Cipher

    dicognito_module = types.ModuleType("dicognito")
    dicognito_anonymizer_module = types.ModuleType("dicognito.anonymizer")
    dicognito_anonymizer_module.Anonymizer = FakeAnonymizer
    dicognito_module.anonymizer = dicognito_anonymizer_module

    monkeypatch.setitem(sys.modules, "ff3", ff3_module)
    monkeypatch.setitem(sys.modules, "dicognito", dicognito_module)
    monkeypatch.setitem(sys.modules, "dicognito.anonymizer", dicognito_anonymizer_module)
    return anonymize_called


def test_anonymize_metadata_encrypts_and_keeps_expected_tags(monkeypatch):
    anonymize_called = _mock_crypto_and_dicognito(monkeypatch)
    ds = _build_dataset()

    original_study_date = ds.StudyDate

    anonymize_metadata(
        ds=ds,
        fp_key="00112233445566778899aabbccddeeff",
        fp_tweak="a1b2c3d4e5f60708",
        keep_tags=("StudyDate", "StudyTime", "SeriesDate"),
        encrypt_tags=(
            "StudyInstanceUID",
            "SeriesInstanceUID",
            "SOPInstanceUID",
            "AccessionNumber",
            "PatientID",
        ),
    )

    assert anonymize_called["value"] is True
    assert ds.PatientID.startswith("ENC[")
    assert ds.AccessionNumber == ""  # non-UID shorter than 6 chars -> blank
    assert "ENC[" in ds.StudyInstanceUID and "." in ds.StudyInstanceUID
    assert ds.StudyDate == original_study_date  # restored from keep_tags
    assert ds.PatientName == "MASKED^NAME"


def test_anonymize_metadata_raises_when_encrypt_tag_missing(monkeypatch):
    _mock_crypto_and_dicognito(monkeypatch)
    ds = _build_dataset()
    del ds[Tag(0x0008, 0x0050)]  # AccessionNumber

    with pytest.raises(KeyError):
        anonymize_metadata(
            ds=ds,
            fp_key="00112233445566778899aabbccddeeff",
            fp_tweak="a1b2c3d4e5f60708",
            keep_tags=("StudyDate",),
            encrypt_tags=("AccessionNumber",),
        )


def test_anonymize_metadata_with_real_dicognito_and_ff3():
    pytest.importorskip("dicognito.anonymizer")
    ff3 = pytest.importorskip("ff3")

    ds = _build_dataset()
    original_study_instance_uid = str(ds.StudyInstanceUID)
    original_patient_id = str(ds.PatientID)
    original_study_date = str(ds.StudyDate)

    key = "00112233445566778899aabbccddeeff"
    tweak = "a1b2c3d4e5f60708"
    cipher = ff3.FF3Cipher(key, tweak)

    expected_uid = ".".join(
        [
            encrypt_uid_part(cipher, part) if len(part) > 5 else part
            for part in original_study_instance_uid.split(".")
        ]
    )
    expected_patient_id = encrypt_text(make_text_cipher(key, tweak), original_patient_id, tweak)

    anonymize_metadata(
        ds=ds,
        fp_key=key,
        fp_tweak=tweak,
        keep_tags=("StudyDate",),
        encrypt_tags=("StudyInstanceUID", "PatientID"),
    )

    assert ds.StudyInstanceUID == expected_uid
    assert ds.PatientID == expected_patient_id
    assert ds.StudyDate == original_study_date


KEY, TWEAK = "00112233445566778899aabbccddeeff", "a1b2c3d4e5f60708"


def _random_uid_parts(n=3000, seed=0):
    import random

    rnd = random.Random(seed)
    return [
        str(rnd.randint(1, 9)) + "".join(rnd.choices("0123456789", k=rnd.randint(5, 39)))
        for _ in range(n)
    ]


def test_encrypted_uid_parts_never_have_leading_zero():
    ff3 = pytest.importorskip("ff3")
    cipher = ff3.FF3Cipher(KEY, TWEAK)
    parts = _random_uid_parts()
    cipher.alphabet = "0123456789"
    raw = [cipher.encrypt(p) for p in parts]
    assert any(r.startswith("0") for r in raw)  # plain FF3 does produce them (~10%)

    enc = [encrypt_uid_part(cipher, p) for p in parts]
    assert not any(e.startswith("0") for e in enc)
    assert all(len(e) == len(p) for e, p in zip(enc, parts))
    # outputs that were already valid are unchanged (stable mapping for existing data)
    assert all(e == r for e, r in zip(enc, raw) if not r.startswith("0"))


def test_encrypted_uid_parts_are_reversible_and_injective():
    ff3 = pytest.importorskip("ff3")
    cipher = ff3.FF3Cipher(KEY, TWEAK)
    parts = _random_uid_parts()
    enc = [encrypt_uid_part(cipher, p) for p in parts]
    assert [decrypt_uid_part(cipher, e) for e in enc] == parts
    assert len(set(enc)) == len(set(parts))


def test_anonymized_uids_are_valid_dicom_uids():
    ff3 = pytest.importorskip("ff3")
    pytest.importorskip("dicognito")
    import re

    cipher = ff3.FF3Cipher(KEY, TWEAK)
    cipher.alphabet = "0123456789"
    # a component whose plain FF3 encryption starts with "0"
    bad = next(p for p in _random_uid_parts() if cipher.encrypt(p).startswith("0"))
    ds = _build_dataset()
    ds.StudyInstanceUID = f"1.2.840.{bad}.9"
    anonymize_metadata(ds=ds, fp_key=KEY, fp_tweak=TWEAK, keep_tags=(), encrypt_tags=("StudyInstanceUID",))
    uid = str(ds.StudyInstanceUID)
    assert re.fullmatch(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*))*", uid), uid
    assert len(uid) <= 64


def _random_text_values(n=2000, seed=1):
    import random

    rnd = random.Random(seed)
    values = []
    for _ in range(n):
        v = "".join(rnd.choices(TEXT_ALPHABET, k=rnd.randint(6, 64))).strip(" ")
        if len(v) > 5:
            values.append(v)
    # realistic IDs with spaces and slashes, plus lengths around the 28-char FF3 limit
    values += ["PATIENT123", "8617589698", "MRN 0012/34", "ACC-2026/11 B", "x" * 28, "y" * 29, "z" * 64]
    return values


def test_text_cipher_uses_full_alphabet_radix():
    pytest.importorskip("ff3")
    cipher = make_text_cipher(KEY, TWEAK)
    assert len(TEXT_ALPHABET) == 94 and "\\" not in TEXT_ALPHABET
    assert cipher.radix == 94
    assert (cipher.minLen, cipher.maxLen) == (4, 28)


def test_encrypt_text_round_trips_and_is_injective():
    pytest.importorskip("ff3")
    cipher = make_text_cipher(KEY, TWEAK)
    values = _random_text_values()
    assert any(" " in v for v in values) and any("/" in v for v in values)
    assert any(len(v) > cipher.maxLen for v in values)
    enc = [encrypt_text(cipher, v, TWEAK) for v in values]
    assert [decrypt_text(cipher, e, TWEAK) for e in enc] == values
    assert all(len(e) == len(v) for e, v in zip(enc, values))
    assert all(set(e) <= set(TEXT_ALPHABET) for e in enc)
    assert len(set(enc)) == len(set(values))


def test_encrypt_text_has_no_edge_spaces_and_is_deterministic():
    pytest.importorskip("ff3")
    cipher = make_text_cipher(KEY, TWEAK)
    values = _random_text_values()
    enc = [encrypt_text(cipher, v, TWEAK) for v in values]
    assert not any(e.startswith(" ") or e.endswith(" ") for e in enc)
    assert enc == [encrypt_text(make_text_cipher(KEY, TWEAK), v, TWEAK) for v in values]


def test_encrypt_text_short_values_blank_and_non_ascii_fails_closed():
    pytest.importorskip("ff3")
    cipher = make_text_cipher(KEY, TWEAK)
    assert encrypt_text(cipher, "1234", TWEAK) == ""
    assert encrypt_text(cipher, "  12345  ", TWEAK) == ""  # edge spaces are insignificant
    with pytest.raises(ValueError, match="outside the FF3 text alphabet"):
        encrypt_text(cipher, "Müller-123", TWEAK)
    with pytest.raises(ValueError):
        encrypt_text(cipher, "ID\\123456", TWEAK)


def test_old_radix10_pattern_is_gone():
    ff3 = pytest.importorskip("ff3")
    # old bug: 66-char alphabet assigned to a radix-10 cipher -> patterned, undecryptable output
    old = ff3.FF3Cipher(KEY, TWEAK)
    old.alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz.,^_-"
    old_out = old.encrypt("PATIENT123")
    assert old.decrypt(old_out) != "PATIENT123"

    ds = _build_dataset()
    anonymize_metadata(ds=ds, fp_key=KEY, fp_tweak=TWEAK, keep_tags=(), encrypt_tags=("PatientID",))
    new_out = str(ds.PatientID)
    assert new_out != old_out
    assert decrypt_text(make_text_cipher(KEY, TWEAK), new_out, TWEAK) == "PATIENT123"


def test_clinical_trial_rule_keywords_are_valid_group_0012_tags():
    from pydicom.datadict import tag_for_keyword

    for keyword, action in CLINICAL_TRIAL_RULES.items():
        tag = tag_for_keyword(keyword)
        assert tag is not None, f"unknown DICOM keyword {keyword}"  # a typo would silently no-op
        assert tag >> 16 == 0x0012, keyword
        assert action in ("dummy", "empty", "delete")
    assert "ClinicalTrialSponsorName" not in CLINICAL_TRIAL_RULES  # retained on purpose


def _add_clinical_trial(ds):
    ds.ClinicalTrialSponsorName = "ACME Pharma"
    ds.ClinicalTrialProtocolID = "PROT-123"
    ds.ClinicalTrialProtocolName = "Lung Study"
    ds.ClinicalTrialSiteID = "SITE-9"
    ds.ClinicalTrialSiteName = "Springfield General"
    ds.ClinicalTrialSubjectID = "PATIENT123"
    ds.ClinicalTrialTimePointID = "TP-2"
    ds.ClinicalTrialTimePointDescription = "Baseline 2026-01-05"
    return ds


def test_apply_removal_rules_actions_and_skip():
    ds = _add_clinical_trial(_build_dataset())
    changed = apply_removal_rules(ds, skip=("ClinicalTrialSiteName",))
    assert ds.ClinicalTrialProtocolID == DUMMY_VALUE and ds.ClinicalTrialSubjectID == DUMMY_VALUE  # Type 1/1C
    assert ds.ClinicalTrialProtocolName == "" and ds.ClinicalTrialSiteID == ""  # Type 2: present, empty
    assert ds.ClinicalTrialTimePointID == "" and "ClinicalTrialProtocolName" in ds
    assert "ClinicalTrialTimePointDescription" not in ds  # Type 3: deleted
    assert ds.ClinicalTrialSiteName == "Springfield General"  # skipped
    assert ds.ClinicalTrialSponsorName == "ACME Pharma"  # no rule
    assert "ClinicalTrialSiteName" not in changed and "ClinicalTrialSubjectID" in changed


def test_anonymize_metadata_removes_clinical_trial_phi():
    pytest.importorskip("ff3")
    pytest.importorskip("dicognito")
    ds = _add_clinical_trial(_build_dataset())
    anonymize_metadata(ds=ds, fp_key=KEY, fp_tweak=TWEAK, keep_tags=("StudyDate",),
                       encrypt_tags=("StudyInstanceUID", "PatientID"))
    values = " ".join(str(ds.get(k, "")) for k in CLINICAL_TRIAL_RULES)
    for original in ("PROT-123", "Lung Study", "SITE-9", "Springfield", "PATIENT123", "TP-2", "Baseline"):
        assert original not in values, original
    assert ds.ClinicalTrialSponsorName == "ACME Pharma"


def test_dicognito_is_seeded_from_the_key(monkeypatch):
    called = _mock_crypto_and_dicognito(monkeypatch)
    anonymize_metadata(ds=_build_dataset(), fp_key=KEY, fp_tweak=TWEAK, keep_tags=(), encrypt_tags=())
    assert called["seed"] == dicognito_seed(KEY, TWEAK)
    assert dicognito_seed(KEY, TWEAK) == dicognito_seed(KEY, TWEAK)
    assert dicognito_seed(KEY, TWEAK) != dicognito_seed("ff" * 16, TWEAK)  # key-dependent
    assert dicognito_seed(KEY, TWEAK) != dicognito_seed(KEY, "0011223344556677")  # tweak-dependent
    assert KEY not in dicognito_seed(KEY, TWEAK)  # the key itself is not exposed


def _shared_series_files():
    """Two instances of one series sharing non-encrypted UIDs and dates."""
    out = []
    for sop in ("1.2.840.777777.1", "1.2.840.777777.2"):
        ds = _build_dataset()
        ds.SOPInstanceUID = sop
        ds.FrameOfReferenceUID = "1.2.840.555555.7"
        ds.ReferencedSOPInstanceUID = "1.2.840.444444.3"
        ds.SeriesDate = "20260303"
        ds.AcquisitionDate = "20260304"
        out.append(ds)
    return out


def test_replaced_uids_and_dates_consistent_across_files():
    pytest.importorskip("ff3")
    pytest.importorskip("dicognito")
    a, b = _shared_series_files()
    for ds in (a, b):
        anonymize_metadata(ds=ds, fp_key=KEY, fp_tweak=TWEAK, keep_tags=(),
                           encrypt_tags=("StudyInstanceUID", "SeriesInstanceUID", "SOPInstanceUID"))
    assert a.FrameOfReferenceUID == b.FrameOfReferenceUID != "1.2.840.555555.7"
    assert a.ReferencedSOPInstanceUID == b.ReferencedSOPInstanceUID != "1.2.840.444444.3"
    assert a.SeriesDate == b.SeriesDate != "20260303" and a.AcquisitionDate == b.AcquisitionDate
    assert a.SOPInstanceUID != b.SOPInstanceUID


def test_different_keys_give_different_replacements():
    pytest.importorskip("ff3")
    pytest.importorskip("dicognito")
    a, b = _shared_series_files()
    anonymize_metadata(ds=a, fp_key=KEY, fp_tweak=TWEAK, keep_tags=(), encrypt_tags=())
    anonymize_metadata(ds=b, fp_key="ff" * 16, fp_tweak=TWEAK, keep_tags=(), encrypt_tags=())
    assert a.FrameOfReferenceUID != b.FrameOfReferenceUID


def test_keep_tags_override_removal_rules():
    pytest.importorskip("ff3")
    pytest.importorskip("dicognito")
    ds = _add_clinical_trial(_build_dataset())
    anonymize_metadata(ds=ds, fp_key=KEY, fp_tweak=TWEAK,
                       keep_tags=("ClinicalTrialTimePointID",), encrypt_tags=("StudyInstanceUID",))
    assert ds.ClinicalTrialTimePointID == "TP-2"
    assert ds.ClinicalTrialSubjectID == DUMMY_VALUE
