# Databricks notebook source
# MAGIC %md
# MAGIC # Register Vista3D Model in Unity Catalog
# MAGIC
# MAGIC Idempotent: checks if a model version already exists before installing
# MAGIC heavy dependencies and logging a new version.
# MAGIC
# MAGIC **Express model deployment:** run on serverless GPU (the install job's
# MAGIC `register_model_express` task, `express_model_deployment=true`) and the notebook
# MAGIC installs the serving environment from `vista3d/conda.yaml` and registers it with
# MAGIC `env_pack`, so the serving endpoint starts from that packaged environment instead
# MAGIC of building a container image (~8 vs ~30 min). On CPU it registers as before.

# COMMAND ----------

# MAGIC %run ./config/proxy_prep

# COMMAND ----------

# DBTITLE 1,Check for Existing Model (skip if unchanged)
model_uc_name, serving_endpoint_name, _ = init_model_serving_widgets()

import shutil, subprocess, mlflow
from mlflow import MlflowClient

mc = MlflowClient()

# Express model deployment when running on serverless GPU (register_model_express task)
express = shutil.which("nvidia-smi") is not None
print(f"Express model deployment: {express}")

# Compute a fingerprint of the vista3d tarball on the UC Volume.
# If the tarball is missing, fall back to always registering.
_volume = dbutils.widgets.get("volume")
_vol_parts = _volume.split(".")
_volume_base = f"/Volumes/{_vol_parts[0]}/{_vol_parts[1]}/{_vol_parts[2]}"
_vista3d_tar = os.path.join(_volume_base, "dist", "vista3d.tar.gz")

tree_hash = None
try:
    import hashlib
    _h = hashlib.md5()
    with open(local_volume_file(_vista3d_tar), "rb") as _f:
        for _chunk in iter(lambda: _f.read(1 << 20), b""):
            _h.update(_chunk)
    tree_hash = _h.hexdigest()
    print(f"Model tarball hash: {tree_hash}")
except Exception as e:
    print(f"Tarball hash unavailable ({e}), will register unconditionally")

# Check if the champion alias already exists — skip if unchanged
try:
    champion = mc.get_model_version_by_alias(model_uc_name, "champion")
    stored_hash = champion.tags.get("model_tree_hash", "")
    stored_express = champion.tags.get("express_model_deployment", "false") == "true"
    if tree_hash and stored_hash == tree_hash and stored_express == express:
        print(f"Model {model_uc_name} champion v{champion.version} already matches tree hash — skipping registration")
        dbutils.notebook.exit(f"SKIP: model unchanged (champion v{champion.version}, hash={tree_hash[:12]})")
    elif not tree_hash:
        # No git available (DAB workspace sync) — champion exists, skip re-registration
        # to avoid triggering a lengthy container rebuild on the serving endpoint.
        print(f"Model {model_uc_name} champion v{champion.version} exists (git unavailable, skipping)")
        dbutils.notebook.exit(f"SKIP: champion v{champion.version} exists (no git to compare)")
    else:
        print(f"Tree hash or express mode changed ({stored_hash[:12]}→{tree_hash[:12]}, express {stored_express}→{express}), registering new version")
except Exception as e:
    print(f"No champion alias found, proceeding with registration: {e}")

# COMMAND ----------

# DBTITLE 1,Extract Model Artifacts from Volume and Install Dependencies
import subprocess, sys, os, tarfile, shutil

# Extract vista3d.tar.gz from the UC Volume (uploaded by init-schema)
_volume = dbutils.widgets.get("volume")
_vol_parts = _volume.split(".")
_volume_base = f"/Volumes/{_vol_parts[0]}/{_vol_parts[1]}/{_vol_parts[2]}"
_vista3d_tar = os.path.join(_volume_base, "dist", "vista3d.tar.gz")

_model_dir = "/tmp/vista3d"
if os.path.isdir(_model_dir):
    subprocess.run(["chmod", "-R", "u+w", _model_dir], check=False)
    shutil.rmtree(_model_dir, ignore_errors=True)
with tarfile.open(local_volume_file(_vista3d_tar), "r:gz") as tar:
    tar.extractall("/tmp")
print(f"Extracted vista3d model artifacts to {_model_dir}")

if express:
    # Install the serving environment itself (the pip list of vista3d/conda.yaml):
    # register_model(env_pack=...) packages this notebook's environment with the model.
    import yaml

    with open(f"{_model_dir}/vista3d/conda.yaml") as f:
        _pip = next(d["pip"] for d in yaml.safe_load(f)["dependencies"] if isinstance(d, dict))
    _pip = [os.path.join(_model_dir, p[2:]) if p.startswith("./") else p for p in _pip]
    subprocess.check_call([sys.executable, "-m", "pip", "install", *_pip])
else:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-r", f"{_model_dir}/vista3d/requirements.txt"])
    subprocess.check_call([sys.executable, "-m", "pip", "install", f"{_model_dir}/artifacts/monailabel-0.8.6-py3-none-any.whl", "--no-deps"])
    subprocess.check_call([sys.executable, "-m", "pip", "install", "torch==2.10.0", "torchvision==0.25.0", "torchaudio==2.10.0", "--index-url", "https://download.pytorch.org/whl/cpu"])
    subprocess.check_call([sys.executable, "-m", "pip", "install", "monai==1.6.2", "pytorch-ignite", "--no-deps"])

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

# MAGIC %run ./config/proxy_prep

# COMMAND ----------

# DBTITLE 1,Re-initialize After Restart
sql_warehouse_id, table, volume = init_widgets(show_volume=True)
model_uc_name, serving_endpoint_name, _ = init_model_serving_widgets()
init_env()

import os, subprocess, sys, tarfile, shutil

express = shutil.which("nvidia-smi") is not None
_vol_parts = volume.split(".")
_volume_base = f"/Volumes/{_vol_parts[0]}/{_vol_parts[1]}/{_vol_parts[2]}"
os.environ["DEST_DIR"] = f"{_volume_base}/monai_serving/vista3d/"

# Re-extract model artifacts from Volume (state lost after restartPython)
_model_dir = "/tmp/vista3d"
if not os.path.isdir(_model_dir):
    _vista3d_tar = os.path.join(_volume_base, "dist", "vista3d.tar.gz")
    with tarfile.open(local_volume_file(_vista3d_tar), "r:gz") as tar:
        tar.extractall("/tmp")

os.chdir(_model_dir)
sys.path.insert(0, _model_dir)

# Recompute tarball hash (lost after restartPython)
tree_hash = None
try:
    import hashlib
    _h = hashlib.md5()
    with open(local_volume_file(os.path.join(_volume_base, "dist", "vista3d.tar.gz")), "rb") as _f:
        for _chunk in iter(lambda: _f.read(1 << 20), b""):
            _h.update(_chunk)
    tree_hash = _h.hexdigest()
except Exception:
    pass

# COMMAND ----------

# DBTITLE 1,Model Description
MODEL_DESCRIPTION = """\
**VISTA3D** (Versatile Imaging SegmenTation and Annotation model) is an \
interactive, AI-powered foundation model designed by NVIDIA and its research \
partners to automate the segmentation and annotation of 3D Computed Tomography \
(CT) medical images. It acts as a specialized tool for researchers and \
clinicians to quickly create high-quality, ground-truth data for 3D human \
anatomy, supporting 127 different organ and lesion classes.

**Key Features and Capabilities**

- **Unified Architecture:** Combines automatic segmentation (auto-branch) with \
interactive refinement (interactive-branch) in one model.
- **3D Precision:** Operates directly on 3D CT volumes (using NIfTI format) \
rather than 2D slices, allowing it to understand the full spatial context of \
anatomy.
- **Interactive Refinement:** Allows users to refine automatic segmentation \
results through point-and-click prompts (adding positive/negative points).
- **Zero-Shot Learning:** Capable of segmenting unseen or rare anatomical \
structures (novel classes) without specific prior training on those classes.
- **High Performance:** Achieves state-of-the-art performance on 3D CT \
benchmarks, often outperforming or matching specialized (non-foundation) models.

**Core Workflows**

1. **Segment Everything:** Automatically segments a large number of pre-defined \
organs and structures in a full-body scan.
2. **Segment using Class:** Focuses on specific organs or structures (e.g., \
"liver," "tumor") via text or label prompts.
3. **Segment Point Prompts (Interactive):** Allows users to "click" to correct \
or identify structures, enabling "human-in-the-loop" refinement.

**Technical Details and Training**

- **Training Data:** Trained on a massive, diverse dataset of over 11,000 3D \
CT scans.
- **Model Architecture:** Utilizes a Transformer-based architecture (SegResNet \
+ Prompt Encoding).
- **Distillation:** Uses a novel 3D supervoxel method to distill knowledge \
from pre-trained 2D models (like Meta's SAM) to enhance its 3D capabilities.
- **Inference Speed:** Accelerated through NVIDIA TensorRT, making it faster \
than traditional ensemble methods like TotalSegmentator.

**Clinical and Research Utility**

VISTA3D is part of the NVIDIA MONAI framework for healthcare AI. It is \
designed to significantly reduce the time needed to annotate CT scans — a \
critical bottleneck in training new medical AI models — speeding up workflows \
by enabling rapid, accurate annotation. Note: Current versions are for \
research purposes, not clinical diagnosis.\
"""

# COMMAND ----------

# DBTITLE 1,Build Model Signature
from mlflow.models import infer_signature

input_examples = [
    {"input": {"action": "info"}},
    {"input": {"action": "activelearning/random"}},
    {
        "input": {
            "train": {
                "name": "train_01",
                "pretrained": True,
                "device": ["NVIDIA A10G"],
                "max_epochs": 50,
                "early_stop_patience": -1,
                "val_split": 0.2,
                "train_batch_size": 1,
                "val_batch_size": 1,
                "multi_gpu": True,
                "gpus": "all",
                "dataset": "SmartCacheDataset",
                "dataloader": "ThreadDataLoader",
                "tracking": "mlflow",
                "tracking_uri": "",
                "tracking_experiment_name": "",
                "model": "segmentation",
            }
        }
    },
    {
        "input": {
            "train": {
                "name": "train_01",
                "pretrained": True,
                "max_epochs": 50,
                "val_split": 0.2,
                "train_batch_size": 1,
                "val_batch_size": 1,
                "gpus": "all",
                "model": "segmentation",
            }
        }
    },
    {
        "input": {
            "infer": {
                "largest_cc": False,
                "device": ["NVIDIA A10G"],
                "result_extension": ".nrrd",
                "result_dtype": "uint16",
                "result_compress": False,
                "restore_label_idx": False,
                "model": "vista3d",
                "image": "1.2.156.14702.1.1000.16.1.2020031111365289000020001",
                "export_metrics": False,
                "export_overlays": False,
                "points": [[10, 10, 10], [20, 20, 20]],
                "point_labels": [0, 1],
                "pixels_table": "main.pixels_solacc.object_catalog",
            }
        }
    },
    {
        "input": {
            "infer": {
                "model": "vista3d",
                "image": "1.2.156.14702.1.1000.16.1.2020031111365289000020001",
                "study_uid": "1.2.156.14702.1.1000.16.0.20200311113603875",
                "label_prompt": [1, 26],
            }
        }
    },
    {
        "input": {
            "get_file": "/tmp/vista/bundles/vista3d/models/prediction/1.2.156.14702.1.1000.16.1.2020031111365289000020001/1.2.156.14702.1.1000.16.1.2020031111365289000020001_seg.nii.gz",
            "result_dtype": "uint8",
        }
    },
    {
        "series_uid": "1.2.156.14702.1.1000.16.1.2020031111365293700020003",
        "params": {
            "label_prompt": [1, 26],
            "export_metrics": False,
            "export_overlays": False,
            "points": [[100, 100, 100], [200, 200, 200]],
            "point_labels": [0, 1],
            "dest_dir": "/Volumes/main/pixels_solacc/pixels_volume/monai_serving/vista3d",
            "pixels_table": "main.pixels_solacc.object_catalog",
            "torch_device": 0,
        },
    },
    {
        "series_uid": "1.2.156.14702.1.1000.16.1.2020031111365293700020003",
        "study_uid": "1.2.156.14702.1.1000.16.0.20200311113603875",
        "params": {},
    },
    {"series_uid": "1.2.156.14702.1.1000.16.1.2020031111365293700020003"},
]

signature = infer_signature(input_examples, model_output="")

# COMMAND ----------

# DBTITLE 1,Download Tools
try:
    from common.utils import download_dcmqi_tools

    download_dcmqi_tools("./artifacts")
except Exception as e:
    print(f"dcmqi download skipped: {e}")

# COMMAND ----------

# DBTITLE 1,Download VISTA3D Weights (pinned, SHA-256 verified)
# The weights are logged with the model so they are stored in Unity Catalog and
# the serving endpoint does not download them at container start.
from common.utils import VISTA3D_BUNDLE_VERSION, download_vista3d_weights

vista3d_weights = download_vista3d_weights("./artifacts/vista3d")
print(f"VISTA3D v{VISTA3D_BUNDLE_VERSION} weights: {vista3d_weights}")

# COMMAND ----------

# DBTITLE 1,Log and Register Model
import mlflow
from mlflow import MlflowClient
from vista3d.code.dbvista3dmodel import DBVISTA3DModel

# Express model deployment: the endpoint runs the packaged environment of this notebook
# (env_pack). The conda.yaml pip list is still recorded, for the container-build fallback.
_env = {"conda_env": "./vista3d/conda.yaml"}
_register = {}
if express:
    import yaml
    from mlflow.utils.env_pack import EnvPackConfig

    with open("./vista3d/conda.yaml") as f:
        _env = {"pip_requirements": next(d["pip"] for d in yaml.safe_load(f)["dependencies"] if isinstance(d, dict))}
    _register = {"env_pack": EnvPackConfig(name="databricks_model_serving", install_dependencies=False)}

with mlflow.start_run():
    logged_model_info = mlflow.pyfunc.log_model(
        name="DBVISTA3DModel",
        python_model=DBVISTA3DModel(),
        **_env,
        signature=signature,
        input_example=input_examples[4],
        code_paths=["./vista3d", "./common", "./lib"],
        artifacts={
            "monailabel-0.8.6": "./artifacts/monailabel-0.8.6-py3-none-any.whl",
            "itkimage2segimage": "./artifacts/itkimage2segimage",
            "vista3d_model": vista3d_weights,
        },
    )

latest_model = mlflow.register_model(logged_model_info.model_uri, model_uc_name, **_register)

mc = MlflowClient()
mc.set_registered_model_tag(model_uc_name, "accelerator", "pixels")
mc.set_registered_model_alias(model_uc_name, "champion", latest_model.version)
mc.update_model_version(
    name=model_uc_name,
    version=latest_model.version,
    description=MODEL_DESCRIPTION,
)

# Store the tree hash so future runs can skip registration when unchanged
if tree_hash:
    mc.set_model_version_tag(model_uc_name, latest_model.version, "model_tree_hash", tree_hash)
mc.set_model_version_tag(model_uc_name, latest_model.version, "vista3d_bundle_version", VISTA3D_BUNDLE_VERSION)
mc.set_model_version_tag(model_uc_name, latest_model.version, "express_model_deployment", str(express).lower())

dbutils.notebook.exit(f"SUCCESS: registered version {latest_model.version} with champion alias (hash={tree_hash[:12] if tree_hash else 'n/a'})")
