#!/usr/bin/env python

#
# Copyright (C) 2021 Databricks, Inc.
#
# Licensed under the Databricks License;
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/databricks-industry-solutions/pixels/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
from __future__ import print_function

import sys
from io import open
from os import path

from setuptools import setup

with open("requirements.txt") as f:
    required = f.read().splitlines()

DESCRIPTION = "Pixels: pyspark dataframes for image (and object) processing"

this_directory = path.abspath(path.dirname(__file__))
with open(path.join(this_directory, "README.md"), encoding="utf-8") as f:
    LONG_DESCRIPTION = f.read()

try:
    exec(open("src/dbx/pixels/version.py").read())
except IOError:
    print(
        "Failed to load pixels version file for packaging. You must be in pixels root dir.",
        file=sys.stderr,
    )
    sys.exit(-1)
VERSION = __version__  # noqa

from setuptools import find_packages

setup(
    name="databricks-pixels",
    author="Databricks",
    author_email="pixels@databricks.com",
    license="https://github.com/databricks-industry-solutions/pixels/blob/main/LICENSE",
    url="https://github.com/databricks-industry-solutions/pixels",
    project_urls={
        "Bug Tracker": "https://github.com/databricks-industry-solutions/pixels/issues",
        "Documentation": "https://databricks-pixels.readthedocs.io/",
        "Source Code": "https://github.com/databricks-industry-solutions/pixels",
    },
    description=DESCRIPTION,
    long_description=LONG_DESCRIPTION,
    long_description_content_type="text/markdown",
    version=VERSION,
    package_dir={"": "src"},
    packages=find_packages(where="src"),
    platforms=["any"],
    python_requires=">=3.10",
    use_scm_version={
        "write_to": "src/dbx/pixels/version.py",
        "fallback_version": "0.0.0",
        "local_scheme": "no-local-version",
    },
    setup_requires=["setuptools_scm"],
    install_requires=required,
    include_package_data=True,
    package_data={
        "dbx.pixels": [
            "resources/**/*.sql",
            "resources/**/*.txt",
            "resources/**/*.json",
            "resources/**/*.ndjson",
            "resources/**/*.css",
            "resources/**/*.html",
            "resources/**/*.js",
            "resources/**/*.svg",
            "resources/**/*.jp2",
            "resources/**/UI_VERSION",
        ]
    },
    extras_require={
        # Whole Slide Imaging (pathology) deps — kept OUT of the core wheel so the
        # DICOM deployment stays lean. Install with `pip install databricks-pixels[wsi]`
        # (openslide-bin bundles the native OpenSlide C libraries). Validated to install
        # cleanly on Databricks serverless (environment_version 5); tifffile is pure-Python
        # and only used to read TIFF *metadata* in the fallback path.
        # TODO: pin to `==` versions after a release locks known-good versions.
        "wsi": [
            "openslide-python",
            "openslide-bin",
            "tifffile",
        ],
        # Optional: only needed to DECODE pixels from *compressed* generic TIFFs in the
        # tifffile fallback image path (wsi_utils._wsi_tifffile → .asarray(), used by
        # thumbnailing and the VLM PHI detector on non-OpenSlide TIFFs). The OpenSlide
        # path and all metadata extraction do NOT need this. imagecodecs ships C
        # extensions and has failed to build on serverless env v5 — install it only where
        # a prebuilt wheel is available: `pip install databricks-pixels[wsi,wsi-codecs]`.
        "wsi-codecs": [
            "imagecodecs",
        ],
        "dev": [
            "databricks-connect==16.1.0",
            "databricks-sdk==0.88.0",
            "autoflake==2.3.1",
            "black==24.10.0",
            "isort==6.0.1",
            "mypy==1.14.1",
            "pdoc==15.0.1",
            "pre-commit==4.1.0",
            "coverage[toml]==7.6.10",
            "pytest==8.3.4",
            "pytest-cov==4.1.0",
            "pytest-mock==3.14.0",
            # Tests of app code (gateway, viewer middleware) that run without a workspace.
            # fastapi, httpx and psutil pins match apps/dicom-web-gateway/requirements.txt.
            "fastapi==0.115.12",
            "httpx==0.28.1",
            "pytest-asyncio==0.25.3",
            "psutil==6.1.1",
            "build==1.5.0",
        ],
    },
)
