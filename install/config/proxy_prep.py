# Databricks notebook source
import sys, os
from dbruntime.databricks_repl_context import get_context
from databricks.sdk import WorkspaceClient

# Add src/ to path so dbx.pixels is importable from install/ notebooks
_nb_ctx = dbutils.notebook.entry_point.getDbutils().notebook().getContext()
_nb_dir = "/Workspace" + os.path.dirname(_nb_ctx.notebookPath().get())
_repo_root = os.path.normpath(os.path.join(_nb_dir, ".."))
_src_path = os.path.join(_repo_root, "src")
if _src_path not in sys.path:
    sys.path.insert(0, _src_path)

ctx = get_context()
w = WorkspaceClient()


def local_volume_file(path, cache_dir="/tmp"):
  """Return a readable local path for a UC Volume file.

  On serverless GPU the /Volumes mount is not always readable when the notebook
  starts; then download the file once with the Files API.
  """
  if os.path.exists(path):
    return path
  local = os.path.join(cache_dir, os.path.basename(path))
  if not os.path.exists(local):
    import shutil
    with open(local, "wb") as f:
      shutil.copyfileobj(w.files.download(path).contents, f)
  return local


# COMMAND ----------

def init_widgets(show_volume=False):

  dbutils.widgets.text("table", "main.pixels_solacc.object_catalog", label="1.0 Catalog Schema Table to store object metadata into")
  table = dbutils.widgets.get("table")
  dbutils.widgets.text("sqlWarehouseID", "", label="2.0 SQL Warehouse")
  sql_warehouse_id = dbutils.widgets.get("sqlWarehouseID")
  dbutils.widgets.text("lakebase_instance_name", "pixels-lakebase", label="6.0 Lakebase project name")

  if sql_warehouse_id == "":
    sql_warehouse = next(w.warehouses.list())
    sql_warehouse_id = sql_warehouse.id
    dbutils.widgets.text("sqlWarehouseID", sql_warehouse_id, label="2.0 SQL Warehouse")
    print(f"SQL Warehouse is mandatory, taking the first available: '{sql_warehouse.name}'")

  if show_volume:
    dbutils.widgets.text("volume", "main.pixels_solacc.pixels_volume", label="3.0 Catalog Schema Volume where pixel volumes are stored into")
    volume = dbutils.widgets.get("volume")
    return sql_warehouse_id, table, volume 
  
  return sql_warehouse_id, table

# COMMAND ----------

def init_model_serving_widgets():
  dbutils.widgets.text("model_uc_name", "main.pixels_solacc.monai_pixels_model", label="3.0 Model name stored in UC")
  model_uc_name = dbutils.widgets.get("model_uc_name")
  dbutils.widgets.text("serving_endpoint_name", "pixels-monai-uc", label="4.0 Serving Endpoint name")
  serving_endpoint_name = dbutils.widgets.get("serving_endpoint_name")
  dbutils.widgets.dropdown("scale_to_zero_enabled", defaultValue="true", choices=["true", "false"], label="5.0 Scale serving endpoint to zero when idle")
  scale_to_zero_enabled = dbutils.widgets.get("scale_to_zero_enabled").lower() == "true"
  dbutils.widgets.text(
      "serving_workload_type",
      "",
      label="5.1 GPU workload type (empty = cloud default)",
  )

  return model_uc_name, serving_endpoint_name, scale_to_zero_enabled


def serving_gpu_workload_types(host=None):
  """GPU serving types to try, ordered by preference for this cloud.

  Databricks GPU SKUs are cloud-specific: GPU_MEDIUM (A10G / L4) exists on
  AWS and GCP but not Azure, where Vista3D needs GPU_LARGE (A100) rather
  than GPU_SMALL (T4 16GB). An explicit serving_workload_type widget/job
  parameter, if set, is used alone.
  """
  try:
    override = dbutils.widgets.get("serving_workload_type").strip()
  except Exception:
    override = ""
  if override:
    return [override]

  host = (host or os.environ.get("DATABRICKS_HOST") or getattr(ctx, "apiUrl", "") or "").lower()
  if "azuredatabricks.net" in host:
    return ["GPU_LARGE", "GPU_SMALL"]
  return ["GPU_MEDIUM", "GPU_SMALL"]

# COMMAND ----------

def init_env():
  sql_warehouse_id = dbutils.widgets.get("sqlWarehouseID")
  table = dbutils.widgets.get("table")

  if not spark.catalog.tableExists(table):
      raise Exception("The configured table does not exist!")

  if sql_warehouse_id == "":
      raise Exception("SQL Warehouse ID is mandatory!")
  else:
      wh = w.warehouses.get(id=sql_warehouse_id)
      print(f"Using '{wh.as_dict()['name']}' as SQL Warehouse")
  
  os.environ["DATABRICKS_TOKEN"] = ctx.apiToken
  os.environ["DATABRICKS_WAREHOUSE_ID"] = sql_warehouse_id
  os.environ["DATABRICKS_HOST"] = ctx.apiUrl
  os.environ["DATABRICKS_PIXELS_TABLE"] = table

# COMMAND ----------

def get_proxy_url(port:int = 8000):
  host_name = ctx.browserHostName
  ending = f"driver-proxy/o/{get_context().workspaceId}/{get_context().clusterId}/{port}/"
  
  azure = "azuredatabricks.net"
  gcp = "gcp.databricks.com"
  aws = "cloud.databricks.com"

  if azure in host_name:
    shard = int(get_context().workspaceId) % 20
    return f"https://adb-dp-{get_context().workspaceId}.{shard}.{azure}/{ending}"
  elif gcp in host_name:
    shard = int(get_context().workspaceId) % 10
    return f"https://dp-{get_context().workspaceId}.{shard}.{gcp}/{ending}"
  elif aws in host_name:
    dbc_host = '.'.join(host_name.split(".")[1:])
    return f"https://dbc-dp-{get_context().workspaceId}.{dbc_host}/{ending}"

