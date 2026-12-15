"""Unit tests for scripts/validate/impact.py.

The repo-root conftest.py needs a Spark session, so run these with:
    .venv/bin/pytest --noconftest scripts/validate
"""

from pathlib import Path

import yaml
from impact import DEFAULT_MAP, analyze, matches

IMPACT_MAP = yaml.safe_load(Path(DEFAULT_MAP).read_text())


def test_map_rules_reference_declared_surfaces():
    declared = set(IMPACT_MAP["surfaces"])
    assert set(IMPACT_MAP["smoke"]) <= declared
    for rule in IMPACT_MAP["rules"]:
        assert set(rule["surfaces"]) <= declared, rule["name"]


def test_glob_semantics():
    assert matches("apps/dicom-web/app.py", ["apps/dicom-web/**"])
    assert not matches("apps/dicom-web-gateway/app.py", ["apps/dicom-web/**"])
    assert matches("install/deploy-nvreasonct-endpoint.py", ["install/*nvreasonct*"])
    assert matches("docs/sub/INSTALL.md", ["*.md"])
    assert matches("requirements-ai.txt", ["requirements*.txt"])
    assert not matches("models/monai/vista3d/requirements.txt", ["requirements*.txt"])


def test_docs_only_skips_deploy():
    result = analyze(["README.md", "wiki/Home.md", "docs/INSTALL.md"], IMPACT_MAP)
    assert result["mode"] == "docs_only"
    assert result["surfaces"] == []


def test_gateway_change_targets_gateway_and_smoke():
    result = analyze(["apps/dicom-web-gateway/utils/handlers/_wado.py"], IMPACT_MAP)
    assert result["mode"] == "targeted"
    for s in ["gateway_wado", "browser_ohif", "stow", *IMPACT_MAP["smoke"]]:
        assert s in result["surfaces"]
    assert "serving_inference" not in result["surfaces"]


def test_nifti_change_targets_nifti():
    result = analyze(["apps/dicom-web-gateway/utils/queries_nifti.py"], IMPACT_MAP)
    assert "nifti" in result["surfaces"]


def test_requirements_change_runs_everything():
    result = analyze(["requirements.txt", "docs/INSTALL.md"], IMPACT_MAP)
    assert result["mode"] == "full"
    assert result["surfaces"] == list(IMPACT_MAP["surfaces"])


def test_unmatched_files_are_reported():
    result = analyze(["some/new/dir/thing.py"], IMPACT_MAP)
    assert result["unmatched_files"] == ["some/new/dir/thing.py"]
    assert result["surfaces"] == [s for s in IMPACT_MAP["surfaces"] if s in IMPACT_MAP["smoke"]]
