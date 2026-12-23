# Databricks notebook source
# /// script
# [tool.databricks.environment]
# environment_version = "5"
# ///
# DBTITLE 1,Configuration
# Same widgets as 01-ingest-wsi (table, volume), plus the outputs of the later steps.
# Leave the optional fields empty to use the defaults derived from `table` / `volume`.
dbutils.widgets.text(
    "table", "main.pixels.wsi_object_catalog", label="1.0 Catalog.Schema.Table for WSI metadata"
)
dbutils.widgets.text(
    "volume", "main.pixels.pixels_volume", label="2.0 Catalog.Schema.Volume (checkpoints, scratch)"
)
dbutils.widgets.text("manifest_table", "", label="3.0 Pyramid manifest table (default: <catalog>.<schema>.wsi_pyramids)")
dbutils.widgets.text("pyramid_dir", "", label="4.0 Pyramid folder (default: /Volumes/<volume>/wsi_pyramids)")
dbutils.widgets.text("phi_results_table", "", label="5.0 PHI results table (default: <table>_phi_results)")
dbutils.widgets.dropdown("remove_catalog", "yes", ["yes", "no"], label="6.1 Remove WSI metadata table")
dbutils.widgets.dropdown("remove_phi_results", "yes", ["yes", "no"], label="6.2 Remove PHI results table")
dbutils.widgets.dropdown("remove_pyramids", "yes", ["yes", "no"], label="6.3 Remove pyramid manifest + TIFFs")
dbutils.widgets.dropdown("remove_checkpoints", "yes", ["yes", "no"], label="6.4 Remove Auto Loader checkpoints")
dbutils.widgets.dropdown("mode", "dry_run", ["dry_run", "delete"], label="7.0 Mode (dry_run lists only)")

# COMMAND ----------

# DBTITLE 1,WSI Clean-up — Overview
# MAGIC %md
# MAGIC # Reset the WSI pipeline outputs
# MAGIC
# MAGIC Removes what `01-ingest-wsi`, the pyramid tiler (`WSITiler`) and `02-phi-pixel-detection`
# MAGIC created, so the pipeline can be re-run from scratch while testing. **Not part of the
# MAGIC pipeline job** — run it by hand.
# MAGIC
# MAGIC | Widget | Removes |
# MAGIC |---|---|
# MAGIC | `remove_catalog` | the WSI metadata table (`table`) |
# MAGIC | `remove_phi_results` | the PHI detection results table |
# MAGIC | `remove_pyramids` | the pyramid manifest table **and** the pyramid TIFFs in `pyramid_dir` |
# MAGIC | `remove_checkpoints` | Auto Loader checkpoints for `table`, so a streaming re-run re-reads every slide |
# MAGIC
# MAGIC **Never touched:** the source slide folders. `mode = dry_run` (default) only lists what would
# MAGIC be removed; set `mode = delete` to remove it.

# COMMAND ----------

# DBTITLE 1,Resolve targets
TABLE = dbutils.widgets.get("table").strip()
VOLUME = dbutils.widgets.get("volume").strip()
REMOVE = {r for r in ("catalog", "phi_results", "pyramids", "checkpoints")
          if dbutils.widgets.get(f"remove_{r}") == "yes"}
MODE = dbutils.widgets.get("mode")

cat, sch, _ = TABLE.split(".")
vcat, vsch, vname = VOLUME.split(".")
VOLUME_ROOT = f"/Volumes/{vcat}/{vsch}/{vname}"
MANIFEST_TABLE = dbutils.widgets.get("manifest_table").strip() or f"{cat}.{sch}.wsi_pyramids"
PYRAMID_DIR = (dbutils.widgets.get("pyramid_dir").strip() or f"{VOLUME_ROOT}/wsi_pyramids").rstrip("/")
PHI_TABLE = dbutils.widgets.get("phi_results_table").strip() or f"{TABLE}_phi_results"
CHECKPOINTS = [f"{VOLUME_ROOT}/checkpoints/{TABLE}", f"{VOLUME_ROOT}/checkpoints/{TABLE}_unzip"]

# Safety: only plain three-part names reach DROP TABLE (typos fail here instead).
import re
for _name in (TABLE, PHI_TABLE, MANIFEST_TABLE, VOLUME):
    if not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", _name):
        raise ValueError(f"expected catalog.schema.name, got {_name!r}")

# Safety: the pyramid folder must be a dedicated sub-folder of a Volume, never a Volume root
# (where source slides may live).
_parts = PYRAMID_DIR.strip("/").split("/")
if not (PYRAMID_DIR.startswith("/Volumes/") and len(_parts) >= 5):
    raise ValueError(f"pyramid_dir must be a sub-folder inside a Volume, got {PYRAMID_DIR!r}")

print(f"Mode:      {MODE}")
print(f"Remove:    {sorted(REMOVE)}")
print(f"Catalog:   {TABLE}")
print(f"PHI:       {PHI_TABLE}")
print(f"Manifest:  {MANIFEST_TABLE}")
print(f"Pyramids:  {PYRAMID_DIR}")
print(f"Checkpts:  {CHECKPOINTS}")

# COMMAND ----------

# DBTITLE 1,Inventory (what would be removed)
import os


def table_rows(name):
    if not spark.catalog.tableExists(name):
        return None
    return spark.table(name).count()


def dir_summary(path):
    if not os.path.isdir(path):
        return None
    n = size = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            n += 1
            size += os.path.getsize(os.path.join(root, f))
    return n, size


plan = []
if "catalog" in REMOVE:
    plan.append(("table", TABLE, table_rows(TABLE)))
if "phi_results" in REMOVE:
    plan.append(("table", PHI_TABLE, table_rows(PHI_TABLE)))
if "pyramids" in REMOVE:
    plan.append(("table", MANIFEST_TABLE, table_rows(MANIFEST_TABLE)))
    plan.append(("folder", PYRAMID_DIR, dir_summary(PYRAMID_DIR)))
if "checkpoints" in REMOVE:
    for cp in CHECKPOINTS:
        plan.append(("folder", cp, dir_summary(cp)))

for kind, name, info in plan:
    if info is None:
        print(f"  (not found)  {kind:6} {name}")
    elif kind == "table":
        print(f"  {info:>10,} rows  table  {name}")
    else:
        print(f"  {info[0]:>6} files {info[1] / 1e6:>9.1f} MB  folder {name}")

# COMMAND ----------

# DBTITLE 1,Remove (only when mode = delete)
import shutil

if MODE != "delete":
    print("Dry run: nothing removed. Set mode = delete to remove the items listed above.")
else:
    for kind, name, info in plan:
        if info is None:
            continue
        if kind == "table":
            spark.sql(f"DROP TABLE IF EXISTS {name}")
        else:
            shutil.rmtree(name)
        print(f"  removed {kind} {name}")
    print("Done. Re-run 01-ingest-wsi to rebuild.")
