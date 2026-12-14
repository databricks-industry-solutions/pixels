"""
Preflight checks before validating a Pixels PR on a fresh workspace.

Verifies auth, that the workspace has no existing Pixels install (one PR per
workspace avoids the hardcoded-name collisions in apps/endpoints/Lakebase/Genie),
lists candidate catalogs, and checks the warehouse and foundation-model endpoints
the install job relies on. Prints a JSON summary; exits 1 on a blocking failure.

Usage:
    python scripts/validate/preflight.py --profile MY_FEVM [--catalog my_catalog] [--allow-existing]
"""

import argparse
import json
import shutil
import subprocess
import sys

from databricks.sdk import WorkspaceClient
from databricks.sdk.errors.base import DatabricksError

WAREHOUSE_NAME = "Serverless Starter Warehouse"
APPS = ["pixels-dicomweb", "pixels-dicomweb-gateway"]
SERVING_ENDPOINT = "pixels-monai-uc"
LAKEBASE_INSTANCE = "pixels-lakebase"
INSTALL_JOB_SUFFIX = "Pixels Install"
# Defaults from databricks.yml — the install job calls these pay-per-token endpoints.
FOUNDATION_ENDPOINTS = [
    "databricks-claude-sonnet-4-6",
    "databricks-llama-4-maverick",
    "databricks-claude-3-7-sonnet",
    "databricks-bge-large-en",
]
SYSTEM_CATALOGS = {"system", "samples", "hive_metastore", "__databricks_internal"}


def _check(results: list, name: str, ok: bool, detail: str, blocking: bool = True) -> None:
    results.append(
        {
            "check": name,
            "status": "PASS" if ok else ("FAIL" if blocking else "WARN"),
            "detail": detail,
        }
    )


def _exists(fn, *args) -> bool:
    try:
        fn(*args)
        return True
    except DatabricksError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Pixels PR-validation preflight")
    parser.add_argument("--profile", required=True)
    parser.add_argument("--catalog", help="Catalog to install into (verified if given)")
    parser.add_argument(
        "--allow-existing",
        action="store_true",
        help="Do not fail when a Pixels install already exists (e.g. --resume)",
    )
    args = parser.parse_args()

    results: list = []
    summary: dict = {"profile": args.profile}

    try:
        ws = WorkspaceClient(profile=args.profile)
        me = ws.current_user.me()
        summary.update(host=ws.config.host, user=me.user_name)
        _check(results, "auth", True, f"{me.user_name} @ {ws.config.host}")
    except Exception as e:  # noqa: BLE001
        _check(results, "auth", False, f"{type(e).__name__}: {str(e)[:200]}")
        print(json.dumps({"summary": summary, "checks": results}, indent=2))
        return 1

    # Fresh workspace: no prior Pixels install.
    existing = [a for a in APPS if _exists(ws.apps.get, a)]
    if _exists(ws.serving_endpoints.get, SERVING_ENDPOINT):
        existing.append(f"endpoint {SERVING_ENDPOINT}")
    if _exists(ws.database.get_database_instance, LAKEBASE_INSTANCE):
        existing.append(f"lakebase {LAKEBASE_INSTANCE}")
    for j in ws.jobs.list():
        name = j.settings.name if j.settings else ""
        if name and name.endswith(INSTALL_JOB_SUFFIX):
            existing.append(f"job '{name}'")
    _check(
        results,
        "fresh_workspace",
        not existing,
        "no Pixels resources found" if not existing else f"existing: {', '.join(existing)}",
        blocking=not args.allow_existing,
    )

    # Catalogs.
    catalogs = sorted(
        c.name for c in ws.catalogs.list() if c.name and c.name not in SYSTEM_CATALOGS
    )
    # FEVM metastores are shared, so many catalogs are visible; suggest the ones
    # named after this workspace (e.g. fevm-pixels-agent-test → pixels_agent_test_catalog).
    ws_slug = ws.config.host.split("//")[-1].split(".")[0].removeprefix("fevm-").replace("-", "_")
    suggested = [c for c in catalogs if ws_slug in c] or (catalogs if len(catalogs) <= 10 else [])
    summary.update(catalog_count=len(catalogs), suggested_catalogs=suggested)
    if args.catalog:
        _check(results, "catalog", args.catalog in catalogs, f"{args.catalog} visible")
    else:
        _check(
            results,
            "catalog",
            bool(catalogs),
            f"{len(catalogs)} visible; suggested: {suggested or 'none — pass --catalog'}",
        )

    # SQL warehouse looked up by name in databricks.yml.
    wh = [w for w in ws.warehouses.list() if w.name == WAREHOUSE_NAME]
    summary["warehouse_id"] = wh[0].id if wh else None
    _check(
        results, "warehouse", bool(wh), WAREHOUSE_NAME + (f" id={wh[0].id}" if wh else " missing")
    )

    # Foundation-model endpoints (missing ones break redaction/VLM/Genie VS, not the core install).
    missing_fm = [e for e in FOUNDATION_ENDPOINTS if not _exists(ws.serving_endpoints.get, e)]
    _check(
        results,
        "foundation_models",
        not missing_fm,
        "all present" if not missing_fm else f"missing: {missing_fm}",
        blocking=False,
    )

    # Feature APIs the install needs: Apps and Lakebase.
    try:
        list(ws.apps.list())
        _check(results, "apps_api", True, "Apps API reachable")
    except DatabricksError as e:
        _check(results, "apps_api", False, str(e)[:200])
    try:
        list(ws.database.list_database_instances())
        _check(results, "lakebase_api", True, "Lakebase API reachable")
    except DatabricksError as e:
        _check(results, "lakebase_api", False, str(e)[:200])

    # Local tooling.
    for tool in ["databricks", "gh", "make"]:
        _check(
            results,
            f"tool_{tool}",
            shutil.which(tool) is not None,
            shutil.which(tool) or "not on PATH",
        )
    if shutil.which("gh"):
        gh = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
        _check(results, "gh_auth", gh.returncode == 0, (gh.stdout + gh.stderr).strip()[:200])

    print(json.dumps({"summary": summary, "checks": results}, indent=2))
    return 1 if any(r["status"] == "FAIL" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
