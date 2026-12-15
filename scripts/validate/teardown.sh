#!/bin/bash
# Tear down a Pixels PR-validation install in a dedicated workspace.
#
# Runs install/uninstall.py, then removes what it intentionally keeps or misses:
# the vector search index and endpoint, the pixels_scope secret scope, the UC
# schema holding the demo data, and the bundle-managed resources (bundle destroy).
#
# ONLY run this against a workspace dedicated to this validation run: the
# uninstall matches apps, Genie spaces and dashboards by name.
#
# Usage:
#   scripts/validate/teardown.sh --profile MY_FEVM --catalog my_catalog \
#     --schema pixels_pr254 --bundle-dir ../pixels-pr254 [--target prod] [--yes]
#
# --bundle-dir is the PR checkout that ran `make deploy`; its .databricks/ holds
# the bundle state that `bundle destroy` needs. Defaults to this repo.

set -uo pipefail

PROFILE=""
CATALOG=""
SCHEMA=""
TARGET="prod"
YES=""
BUNDLE_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile) PROFILE="$2"; shift 2 ;;
    --catalog) CATALOG="$2"; shift 2 ;;
    --schema)  SCHEMA="$2"; shift 2 ;;
    --target)  TARGET="$2"; shift 2 ;;
    --bundle-dir) BUNDLE_DIR="$2"; shift 2 ;;
    --yes|-y)  YES="--yes"; shift ;;
    -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$PROFILE" || -z "$CATALOG" || -z "$SCHEMA" ]]; then
  echo "Missing required --profile, --catalog or --schema" >&2
  exit 2
fi

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
BUNDLE_DIR="${BUNDLE_DIR:-$REPO_ROOT}"
PY="${REPO_ROOT}/.venv/bin/python"
[[ -x "$PY" ]] || PY=python3
FAILED=0

step() { echo; echo "== $*"; }
run()  { echo "+ $*"; "$@" || { echo "  ✗ failed (continuing)"; FAILED=1; }; }

if [[ -z "$YES" ]]; then
  read -r -p "Tear down Pixels in ${CATALOG}.${SCHEMA} on profile ${PROFILE}? [y/N] " ans
  [[ "$ans" =~ ^[Yy]$ ]] || { echo "Aborted."; exit 1; }
fi

step "Pixels uninstall (apps, endpoint, jobs, Lakebase, Genie, dashboard, model)"
run "$PY" "${REPO_ROOT}/install/uninstall.py" --profile "$PROFILE" \
  --catalog "$CATALOG" --schema "$SCHEMA" --yes

step "Vector search index + endpoint"
run databricks vector-search-indexes delete-index "${CATALOG}.${SCHEMA}.dicom_tags_vs" -p "$PROFILE"
run databricks vector-search-endpoints delete-endpoint pixels_vs_endpoint -p "$PROFILE"

step "Secret scope"
run databricks secrets delete-scope pixels_scope -p "$PROFILE"

step "UC schema ${CATALOG}.${SCHEMA} (demo data, synced tables, volume)"
WAREHOUSE_ID=$(databricks warehouses list -p "$PROFILE" --output json \
  | "$PY" -c "import sys,json; print(next((w['id'] for w in json.load(sys.stdin) if w['name']=='Serverless Starter Warehouse'),''))")
if [[ -n "$WAREHOUSE_ID" ]]; then
  run databricks api post /api/2.0/sql/statements -p "$PROFILE" --json \
    "{\"warehouse_id\":\"${WAREHOUSE_ID}\",\"wait_timeout\":\"50s\",\"statement\":\"DROP SCHEMA IF EXISTS \`${CATALOG}\`.\`${SCHEMA}\` CASCADE\"}"
else
  echo "  ✗ no 'Serverless Starter Warehouse'; drop ${CATALOG}.${SCHEMA} manually"; FAILED=1
fi

step "Bundle destroy (target ${TARGET})"
pushd "$BUNDLE_DIR" >/dev/null || exit 2
run databricks bundle destroy -t "$TARGET" -p "$PROFILE" --auto-approve \
  --var catalog="$CATALOG" --var schema="$SCHEMA"
popd >/dev/null

echo
if [[ $FAILED -eq 0 ]]; then
  echo "Teardown complete."
else
  echo "Teardown finished with errors. Review the output above."
fi
exit $FAILED
