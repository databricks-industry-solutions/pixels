# Databricks notebook source
# MAGIC %md
# MAGIC # Register NV-Reason-CT Model in Unity Catalog
# MAGIC
# MAGIC Logs the `DBNVReasonCTModel` pyfunc (NVIDIA NV-Reason-CT, 3D CT VLM) and
# MAGIC registers it with a `champion` alias. Reuses the Pixels DICOMweb datastore
# MAGIC (`common/`) + the patched `monailabel` wheel shipped in `vista3d.tar.gz`.
# MAGIC The model weights (a pinned Hugging Face revision, ~10 GB) are logged with the
# MAGIC model as the `nv_reason_ct` artifact, so they live in Unity Catalog and the
# MAGIC serving endpoint does not download them at container start.
# MAGIC
# MAGIC **Express model deployment:** run this notebook on serverless GPU (1xA10,
# MAGIC environment version 6) and it installs the serving environment from
# MAGIC `nvreasonct/conda.yaml` and registers it with `env_pack`, so the endpoint starts
# MAGIC from that packaged environment instead of building a container image (~8 vs ~30
# MAGIC min). On serverless CPU it registers for the regular container build, for regions
# MAGIC without serverless GPU.
# MAGIC
# MAGIC Params (widgets): `catalog`, `schema`, `volume`, `model_uc_name`.

# COMMAND ----------

dbutils.widgets.text("catalog", "main")
dbutils.widgets.text("schema", "pixels_solacc")
dbutils.widgets.text("volume", "main.pixels_solacc.pixels_volume")
dbutils.widgets.text("model_uc_name", "main.pixels_solacc.nv_reason_ct")

catalog = dbutils.widgets.get("catalog")
schema = dbutils.widgets.get("schema")
volume = dbutils.widgets.get("volume")
model_uc_name = dbutils.widgets.get("model_uc_name")

# COMMAND ----------

# DBTITLE 1,Extract code + monailabel wheel from vista3d.tar.gz on the Volume
import os, sys, tarfile, shutil

_vp = volume.split(".")
_volume_base = f"/Volumes/{_vp[0]}/{_vp[1]}/{_vp[2]}"
_tar = os.path.join(_volume_base, "dist", "vista3d.tar.gz")
if not os.path.exists(_tar):
    # /Volumes is not always readable right away on serverless GPU; use the Files API
    from databricks.sdk import WorkspaceClient

    with open("/tmp/vista3d.tar.gz", "wb") as f:
        shutil.copyfileobj(WorkspaceClient().files.download(_tar).contents, f)
    _tar = "/tmp/vista3d.tar.gz"

_model_dir = "/tmp/nvct"
if os.path.isdir(_model_dir):
    subprocess_rm = __import__("subprocess")
    subprocess_rm.run(["chmod", "-R", "u+w", _model_dir], check=False)
    shutil.rmtree(_model_dir, ignore_errors=True)
os.makedirs(_model_dir, exist_ok=True)
with tarfile.open(_tar, "r:gz") as tar:
    tar.extractall(_model_dir)

# archive top-level dir is "vista3d" (renamed from models/monai); it contains
# common/, nvreasonct/, artifacts/ (requires a fresh `make build` that includes
# the nvreasonct/ dir, re-uploaded to the Volume).
_root = os.path.join(_model_dir, "vista3d")
assert os.path.isdir(os.path.join(_root, "common")), "common/ missing in archive"
assert os.path.isdir(os.path.join(_root, "nvreasonct")), "nvreasonct/ missing — rebuild vista3d.tar.gz (make build) and re-upload"
print("extracted ->", _root, "| contents:", os.listdir(_root))

# COMMAND ----------

# DBTITLE 1,Install the serving environment (express) or match the serving env's MLflow
import subprocess

import yaml

if shutil.which("nvidia-smi"):
    # Express model deployment: register_model(env_pack=...) packages this notebook's
    # environment with the model, so install the serving environment itself.
    with open(os.path.join(_root, "nvreasonct", "conda.yaml")) as f:
        _pip = next(d["pip"] for d in yaml.safe_load(f)["dependencies"] if isinstance(d, dict))
    _pip = [os.path.join(_root, p[2:]) if p.startswith("./") else p for p in _pip]
else:
    # Container build: match the serving env's MLflow (older MLflow calls load_context at log time)
    _pip = ["mlflow==3.12.0", "huggingface_hub>=0.34"]
subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", *_pip])
dbutils.library.restartPython()

# COMMAND ----------

# DBTITLE 1,Re-initialize after restart
import os, shutil, sys

catalog = dbutils.widgets.get("catalog")
schema = dbutils.widgets.get("schema")
volume = dbutils.widgets.get("volume")
model_uc_name = dbutils.widgets.get("model_uc_name")

express = shutil.which("nvidia-smi") is not None
_root = "/tmp/nvct/vista3d"
os.chdir(_root)
sys.path.insert(0, _root)
print(f"Express model deployment: {express}")

# COMMAND ----------

# DBTITLE 1,Download NV-Reason-CT weights (pinned Hugging Face revision)
# Logged with the model below, so the weights and the trust_remote_code files are stored in
# Unity Catalog and the serving container loads them locally instead of from Hugging Face.
from nvreasonct.dbnvreasonct import NV_REASON_CT_REVISION, download_nv_reason_ct

_scratch = "/local_disk0/tmp" if os.access("/local_disk0", os.W_OK) else "/tmp"
nv_reason_ct_weights = download_nv_reason_ct(os.path.join(_scratch, "nv_reason_ct"))
_gb = sum(
    os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(nv_reason_ct_weights) for f in fs
) / 1e9
print(f"NV-Reason-CT @ {NV_REASON_CT_REVISION[:12]}: {nv_reason_ct_weights} ({_gb:.1f} GB)")

# COMMAND ----------

# DBTITLE 1,Signature + example payloads
from mlflow.models import ModelSignature
from mlflow.types.schema import ColSpec, DataType, Object, Property, Schema

input_examples = [
    {"input": {"action": "info"}},
    {
        "series_uid": "1.2.156.14702.1.1000.16.1.2020031111365293700020003",
        "params": {
            "prompt": "Describe the findings in this chest CT.",
            "anatomy_region": "chest",
            "max_new_tokens": 1024,
            "pixels_table": f"{catalog}.{schema}.object_catalog",
        },
    },
    {"series_uid": "1.2.156.14702.1.1000.16.1.2020031111365293700020003"},
    {
        "series_uid": "1.2.156.14702.1.1000.16.1.2020031111365293700020003",
        "study_uid": "1.2.156.14702.1.1000.16.0.20200311113603875",
    },
]

# Explicit schema: every field optional. infer_signature marks the params
# properties as required (they all appear together in the one example), which
# makes the endpoint reject any request that omits one of them.
_params = Object(
    [
        Property("prompt", DataType.string, required=False),
        Property("anatomy_region", DataType.string, required=False),
        Property("max_new_tokens", DataType.long, required=False),
        Property("pixels_table", DataType.string, required=False),
        Property("study_uid", DataType.string, required=False),
    ]
)
signature = ModelSignature(
    inputs=Schema(
        [
            ColSpec(Object([Property("action", DataType.string, required=False)]), "input", required=False),
            ColSpec(DataType.string, "series_uid", required=False),
            ColSpec(DataType.string, "study_uid", required=False),  # optional; skips a lookup query
            ColSpec(_params, "params", required=False),
        ]
    ),
    outputs=Schema([ColSpec(DataType.string)]),
)
print(signature)

# COMMAND ----------

# DBTITLE 1,Log + register
import mlflow
import yaml
from mlflow import MlflowClient
from mlflow.utils.env_pack import EnvPackConfig
from nvreasonct.dbnvreasonct import DBNVReasonCTModel

if express:
    # The endpoint runs this notebook's packaged environment (env_pack); the conda.yaml
    # pip list is recorded for the container-build fallback. MLflow's default UC upload
    # (Files API, in parts) handles the weights here; direct S3 upload is denied on GPU.
    with open("./nvreasonct/conda.yaml") as f:
        _env = {"pip_requirements": next(d["pip"] for d in yaml.safe_load(f)["dependencies"] if isinstance(d, dict))}
    _register = {"env_pack": EnvPackConfig(name="databricks_model_serving", install_dependencies=False)}
else:
    # NV-Reason-CT ships weights as a single ~10.7 GB model.safetensors file. MLflow's
    # DatabricksSDKModelsArtifactRepository uses Files API upload (5-min timeout on >5 GB
    # files with older SDKs), so use direct cloud multipart upload with 100 MB chunks.
    os.environ["MLFLOW_USE_DATABRICKS_SDK_MODEL_ARTIFACTS_REPO_FOR_UC"] = "false"
    os.environ["MLFLOW_MULTIPART_UPLOAD_CHUNK_SIZE"] = str(100 * 1024 * 1024)
    _env = {"conda_env": "./nvreasonct/conda.yaml"}
    _register = {}

mlflow.set_registry_uri("databricks-uc")

MODEL_DESCRIPTION = (
    "NVIDIA NV-Reason-CT — a 3D vision-language model for CT (chest/abdomen): "
    "radiology report generation, QA, and multi-step reasoning over CT volumes "
    "(Primus 3D ViT + Qwen3.5-4B, 4.69B params). Served Pixels-style: resolves a "
    "DICOM series_uid to a NIfTI volume via the object_catalog datastore and "
    "returns a text report. Research/educational use only, not for clinical "
    "diagnosis. License OpenMDW-1.1."
)

with mlflow.start_run():
    logged = mlflow.pyfunc.log_model(
        artifact_path="DBNVReasonCTModel",
        python_model=DBNVReasonCTModel(),
        **_env,
        signature=signature,
        # on GPU, validating the example would load the 10 GB model into this notebook
        input_example=None if express else input_examples[1],
        code_paths=["./nvreasonct", "./common"],
        artifacts={
            "monailabel-0.8.6": "./artifacts/monailabel-0.8.6-py3-none-any.whl",
            "nv_reason_ct": nv_reason_ct_weights,
        },
    )

latest = mlflow.register_model(logged.model_uri, model_uc_name, **_register)

mc = MlflowClient()
mc.set_registered_model_tag(model_uc_name, "accelerator", "pixels")
mc.set_registered_model_alias(model_uc_name, "champion", latest.version)
mc.set_model_version_tag(
    model_uc_name, latest.version, "nv_reason_ct_revision", NV_REASON_CT_REVISION
)
mc.set_model_version_tag(model_uc_name, latest.version, "express_model_deployment", str(express).lower())
mc.update_model_version(name=model_uc_name, version=latest.version, description=MODEL_DESCRIPTION)

dbutils.notebook.exit(f"SUCCESS: registered {model_uc_name} v{latest.version} (champion)")
