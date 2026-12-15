import os
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pyspark.sql import SparkSession

# Spark fixtures are opt-in: only tests that request the ``spark`` fixture
# start a Databricks Connect session. They're marked ``spark`` automatically,
# so ``pytest -m "not spark"`` runs everything else without a workspace.

# Catalog and Schema configuration
CATALOG = "main"
SCHEMA = "pixels_solacc_gitactions"

# Volume configuration
VOLUME_NAME = "pixels_volume_test"
VOLUME_UC = f"{CATALOG}.{SCHEMA}.{VOLUME_NAME}"

# Table configuration
TABLE = f"{CATALOG}.{SCHEMA}.object_catalog_test"

# Path configurations
BASE_PATH = f"/Volumes/{CATALOG}/{SCHEMA}/{VOLUME_NAME}/"
CHECKPOINT_BASE_PATH = f"{BASE_PATH}/checkpoints"
UNZIP_BASE_PATH = f"{BASE_PATH}/unzipped"

# Test data paths
ZIP_FILE_PATH = "s3://hls-eng-data-public/dicom/ddsm/benigns_21*zip"
DICOM_FILE_PATH = "s3://hls-eng-data-public/dicom/ddsm/benigns/patient0007/"

# Anonymization configuration
DEFAULT_FP_KEY = "00112233445566778899aabbccddeeff"
DEFAULT_FP_TWEAK = "a1b2c3d4e5f60708"


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "spark: needs a Databricks workspace (Databricks Connect); added automatically"
    )


def pytest_collection_modifyitems(config, items):
    """Mark every test that uses the ``spark`` fixture, so ``-m "not spark"`` runs the rest."""
    for item in items:
        if "spark" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.spark)


@pytest.fixture(scope="session")
def spark() -> "SparkSession":
    """
    Create a SparkSession (the entry point to Spark functionality) on
    the cluster in the remote Databricks workspace. Unit tests do not
    have access to this SparkSession by default.
    """
    from databricks.connect import DatabricksSession

    sparkSession = DatabricksSession.builder.getOrCreate()

    if os.path.exists("./wheels/databricks_pixels.zip"):
        sparkSession.addArtifact("./wheels/databricks_pixels.zip", pyfile=True)
    return sparkSession


@pytest.fixture(scope="session")
def setup_teardown_database(spark: "SparkSession"):
    """
    Session-scoped fixture that creates the database and volume before the first
    Spark test and drops them after all tests are completed. Requested by
    ``cleanup_after_test`` for tests that use the ``spark`` fixture.
    """
    from dbx.pixels import Catalog

    print("CREATING VOLUME AND SCHEMA")

    # Setup: Create database and volume
    spark.sql(f"CREATE DATABASE IF NOT EXISTS {CATALOG}.{SCHEMA}")
    spark.sql(f"CREATE VOLUME IF NOT EXISTS {VOLUME_UC}")
    
    catalog = Catalog(spark, table=TABLE, volume=VOLUME_UC)
    catalog.init_tables()

    yield

    print("DROPPING SCHEMA AND EVERYTHING IN IT")
    
    # Drop database
    spark.sql(f"DROP DATABASE IF EXISTS {CATALOG}.{SCHEMA} CASCADE")

@pytest.fixture(autouse=True)
def cleanup_after_test(request):
    """
    Function-scoped fixture that cleans up tables and folders before each Spark test.
    Tests that don't request ``spark`` skip it, so they need no workspace.
    """
    if "spark" not in request.fixturenames:
        return
    request.getfixturevalue("setup_teardown_database")
    spark = request.getfixturevalue("spark")

    print("CLEANING TABLES AND FOLDERS")
    
    # Clean up tables by truncating them
    if spark.catalog.tableExists(TABLE):
        spark.sql(f"TRUNCATE TABLE {TABLE}")
    if spark.catalog.tableExists(TABLE+"_unzip"):
        spark.sql(f"TRUNCATE TABLE {TABLE}_unzip")
    if spark.catalog.tableExists(TABLE+"_autoseg_result"):
        spark.sql(f"TRUNCATE TABLE {TABLE}_autoseg_result")
    
    # Clean up folders in the volume
    try:
        # Clean up files
        import shutil

        # Clean up folders in the volume
        if os.path.exists(BASE_PATH):
            for folder in os.listdir(BASE_PATH):
                folder_path = os.path.join(BASE_PATH, folder)
                if os.path.isdir(folder_path):
                    shutil.rmtree(folder_path)
                    print(f"Cleaned {folder}")
            
    except Exception as err:
        if "No file or directory exists on path" in str(err):
            print("Folders clean, nothing to do")
        else:
            print(err)
