"""
Post-install surface checks for a deployed Pixels install.

Scripted version of the CLAUDE.md "Post-Install Integration Tests". Each check
writes `<out>/<surface>.json` ({surface, status, detail, evidence, seconds}) and
the run prints a summary table. Status is PASS, FAIL, WARN or SKIP.

Usage:
    python scripts/validate/check_surfaces.py --profile MY_FEVM \\
        --catalog my_catalog --schema pixels_pr254 \\
        --surfaces gateway_health,gateway_qido,viewer_obo \\
        [--nifti auto|enabled|disabled] [--out .validate/pr-254/results]

Exit code 1 if any surface FAILs.
"""

import argparse
import io
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import requests
from databricks.sdk import WorkspaceClient
from databricks.sdk.errors.base import DatabricksError

VIEWER_APP = "pixels-dicomweb"
GATEWAY_APP = "pixels-dicomweb-gateway"
SERVING_ENDPOINT = "pixels-monai-uc"
LAKEBASE_INSTANCE = "pixels-lakebase"
VS_ENDPOINT = "pixels_vs_endpoint"
WAREHOUSE_NAME = "Serverless Starter Warehouse"

# Demo data ingested by install/dcm-demo.ipynb (COVID lung CT).
DEMO_STUDY = "1.2.156.14702.1.1000.16.0.20200311113603875"
DEMO_SERIES = "1.2.156.14702.1.1000.16.1.2020031111365289000020001"
EXPECTED_STUDY_COUNT = "9"
INFERENCE_LABELS = [20, 23, 28, 29, 30, 31, 32, 132]

BENIGN_LOG_PATTERNS = [r"cloudpickle", r"HF_TOKEN", r"affine"]


class Skip(Exception):
    """Raised by a check to report SKIP with a reason."""


class Warn(Exception):
    """Raised by a check to report WARN (non-blocking issue) with a reason."""


class Ctx:
    def __init__(self, args):
        self.args = args
        self.ws = WorkspaceClient(profile=args.profile)
        self.host = self.ws.config.host.rstrip("/")
        self.table = f"{args.catalog}.{args.schema}.object_catalog"
        self.volume = f"/Volumes/{args.catalog}/{args.schema}/pixels_volume"
        self._app_urls: dict = {}
        self._warehouse_id = args.warehouse_id

    # -- HTTP helpers -----------------------------------------------------

    def headers(self, extra: dict | None = None) -> dict:
        h = dict(self.ws.config.authenticate())
        h.update(extra or {})
        return h

    def app_url(self, name: str) -> str:
        if name not in self._app_urls:
            app = self.ws.apps.get(name)
            state = app.compute_status.state.value if app.compute_status else "UNKNOWN"
            if not app.url:
                raise AssertionError(f"app {name} has no URL (compute state {state})")
            self._app_urls[name] = app.url.rstrip("/")
        return self._app_urls[name]

    def get(self, url: str, timeout: int = 60, **kw) -> requests.Response:
        return requests.get(
            url, headers=self.headers(kw.pop("headers", None)), timeout=timeout, **kw
        )

    def post(self, url: str, timeout: int = 60, **kw) -> requests.Response:
        return requests.post(
            url, headers=self.headers(kw.pop("headers", None)), timeout=timeout, **kw
        )

    # -- SQL helper -------------------------------------------------------

    def warehouse_id(self) -> str:
        if not self._warehouse_id:
            wh = [w for w in self.ws.warehouses.list() if w.name == WAREHOUSE_NAME]
            if not wh:
                raise AssertionError(f"warehouse '{WAREHOUSE_NAME}' not found; pass --warehouse-id")
            self._warehouse_id = wh[0].id
        return self._warehouse_id

    def sql(self, statement: str) -> list:
        resp = self.ws.statement_execution.execute_statement(
            statement=statement, warehouse_id=self.warehouse_id(), wait_timeout="50s"
        )
        while resp.status.state.value in ("PENDING", "RUNNING"):
            time.sleep(3)
            resp = self.ws.statement_execution.get_statement(resp.statement_id)
        if resp.status.state.value != "SUCCEEDED":
            raise AssertionError(
                f"SQL failed: {resp.status.error.message if resp.status.error else resp.status.state}"
            )
        return (resp.result.data_array or []) if resp.result else []


def _expect(resp: requests.Response, status: int = 200) -> requests.Response:
    if resp.status_code != status:
        raise AssertionError(
            f"{resp.request.method} {resp.url} → {resp.status_code}: {resp.text[:300]}"
        )
    return resp


def _tag(item: dict, tag: str):
    """Read a DICOM JSON attribute value (first element)."""
    vals = item.get(tag, {}).get("Value") or [None]
    return vals[0]


# -- Checks -----------------------------------------------------------------
# Each returns (detail, evidence) on success or raises AssertionError / Skip / Warn.


def check_dashboard(ctx: Ctx):
    resp = ctx.ws.api_client.do("GET", "/api/2.0/lakeview/dashboards", query={"page_size": 100})
    dashes = [d for d in resp.get("dashboards", []) if "Pixels" in d.get("display_name", "")]
    if not dashes:
        raise AssertionError("no dashboard with 'Pixels' in its name")
    d = ctx.ws.api_client.do("GET", f"/api/2.0/lakeview/dashboards/{dashes[0]['dashboard_id']}")
    spec = json.loads(d.get("serialized_dashboard") or "{}")
    pages, datasets = len(spec.get("pages", [])), len(spec.get("datasets", []))
    problems = []
    if d.get("lifecycle_state") != "ACTIVE":
        problems.append(f"lifecycle_state={d.get('lifecycle_state')}")
    if not d.get("warehouse_id"):
        problems.append("no warehouse assigned")
    if not pages or not datasets:
        problems.append(f"pages={pages} datasets={datasets}")
    if problems:
        raise AssertionError("; ".join(problems))
    return (
        f"'{d['display_name']}' ACTIVE, {pages} pages, {datasets} datasets",
        {"dashboard_id": d["dashboard_id"], "url": f"{ctx.host}/dashboardsv3/{d['dashboard_id']}"},
    )


def check_genie(ctx: Ctx):
    spaces = ctx.ws.api_client.do("GET", "/api/2.0/genie/spaces").get("spaces", [])
    space = next(
        (s for s in spaces if "Pixels" in s.get("title", "") and "Genie" in s.get("title", "")),
        None,
    )
    if not space:
        raise AssertionError("no 'Pixels - Genie' space")
    sid = space["space_id"]
    msg = ctx.ws.api_client.do(
        "POST",
        f"/api/2.0/genie/spaces/{sid}/start-conversation",
        body={"content": "How many DICOM studies are there?"},
    )
    cid, mid = msg["conversation_id"], msg["message_id"]
    base = f"/api/2.0/genie/spaces/{sid}/conversations/{cid}/messages/{mid}"
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        m = ctx.ws.api_client.do("GET", base)
        if m.get("status") in ("COMPLETED", "FAILED", "CANCELLED"):
            break
        time.sleep(5)
    if m.get("status") != "COMPLETED":
        raise AssertionError(f"Genie status {m.get('status')}: {m.get('error')}")

    answer_bits = []
    for att in m.get("attachments", []):
        if att.get("text"):
            answer_bits.append(att["text"].get("content", ""))
        if att.get("query"):
            qr = ctx.ws.api_client.do(
                "GET", f"{base}/attachments/{att['attachment_id']}/query-result"
            )
            rows = qr.get("statement_response", {}).get("result", {}).get("data_array", [])
            answer_bits.append(json.dumps(rows))
    answer = " ".join(answer_bits)
    if not re.search(rf"\b{EXPECTED_STUDY_COUNT}\b", answer):
        raise AssertionError(f"expected {EXPECTED_STUDY_COUNT} studies, got: {answer[:300]}")
    return f"answered {EXPECTED_STUDY_COUNT} studies", {"space_id": sid, "answer": answer[:500]}


def check_vector_search(ctx: Ctx):
    ep = ctx.ws.vector_search_endpoints.get_endpoint(VS_ENDPOINT)
    state = ep.endpoint_status.state.value if ep.endpoint_status else "UNKNOWN"
    if state != "ONLINE":
        raise AssertionError(f"{VS_ENDPOINT} state {state}")
    index_name = f"{ctx.args.catalog}.{ctx.args.schema}.dicom_tags_vs"
    idx = ctx.ws.vector_search_indexes.get_index(index_name)
    ready = bool(idx.status and idx.status.ready)
    if not ready:
        raise AssertionError(f"{index_name} not ready: {idx.status.message if idx.status else ''}")
    return f"{VS_ENDPOINT} ONLINE, {index_name} ready", {}


def check_gateway_health(ctx: Ctx):
    url = ctx.app_url(GATEWAY_APP)
    body = _expect(ctx.get(f"{url}/health")).json()
    if body.get("status") != "ok":
        raise AssertionError(f"/health body {body}")
    return "/health ok", {"url": url}


def check_gateway_qido(ctx: Ctx):
    url = ctx.app_url(GATEWAY_APP)
    studies = _expect(ctx.get(f"{url}/api/dicomweb/studies", params={"limit": 50})).json()
    uids = [_tag(s, "0020000D") for s in studies]
    if DEMO_STUDY not in uids:
        raise AssertionError(f"demo study missing from QIDO ({len(uids)} studies returned)")
    series = _expect(ctx.get(f"{url}/api/dicomweb/studies/{DEMO_STUDY}/series")).json()
    if not series:
        raise AssertionError("demo study has no series")
    s_uid = _tag(series[0], "0020000E")
    inst = _expect(
        ctx.get(f"{url}/api/dicomweb/studies/{DEMO_STUDY}/series/{s_uid}/instances")
    ).json()
    if not inst:
        raise AssertionError(f"series {s_uid} has no instances")
    return (
        f"{len(uids)} studies, {len(series)} series in demo study, {len(inst)} instances in first series",
        {"studies": len(uids), "series": len(series)},
    )


def check_gateway_wado(ctx: Ctx):
    url = ctx.app_url(GATEWAY_APP)
    base = f"{url}/api/dicomweb/studies/{DEMO_STUDY}/series/{DEMO_SERIES}"
    meta = _expect(ctx.get(f"{base}/metadata", timeout=120)).json()
    if not meta:
        raise AssertionError("empty series metadata")
    sop = _tag(meta[0], "00080018")
    t0 = time.monotonic()
    frame = _expect(
        ctx.get(
            f"{base}/instances/{sop}/frames/1",
            headers={
                "Accept": 'multipart/related; type="application/octet-stream"; transfer-syntax=*'
            },
            timeout=120,
        )
    )
    if len(frame.content) < 1024:
        raise AssertionError(f"frame payload only {len(frame.content)} bytes")
    return (
        f"metadata for {len(meta)} instances, frame 1 = {len(frame.content)} bytes "
        f"in {time.monotonic() - t0:.1f}s",
        {"sop_uid": sop, "content_type": frame.headers.get("content-type")},
    )


def check_viewer_ui(ctx: Ctx):
    url = ctx.app_url(VIEWER_APP)
    resp = _expect(ctx.get(f"{url}/ohif/"))
    if "<html" not in resp.text.lower():
        raise AssertionError("OHIF shell did not return HTML")
    return "OHIF SPA shell served", {
        "url": f"{url}/ohif/monai-label?StudyInstanceUIDs={DEMO_STUDY}"
    }


def check_viewer_obo(ctx: Ctx):
    url = ctx.app_url(VIEWER_APP)
    studies = _expect(ctx.get(f"{url}/api/dicomweb/studies", params={"limit": 50})).json()
    uids = [_tag(s, "0020000D") for s in studies]
    if DEMO_STUDY not in uids:
        raise AssertionError(f"viewer proxy returned {len(uids)} studies without the demo study")
    return f"viewer → gateway proxy returned {len(uids)} studies", {}


def check_monai_proxy(ctx: Ctx):
    url = ctx.app_url(VIEWER_APP)
    body = _expect(ctx.get(f"{url}/api/monai/", timeout=120)).json()
    missing = [k for k in ("name", "version", "labels", "models") if k not in body]
    if missing:
        raise AssertionError(f"MONAI info missing keys {missing}: {str(body)[:300]}")
    return f"{body['name']} v{body['version']}, {len(body['labels'])} labels", {
        "models": list(body["models"])
    }


def check_nifti(ctx: Ctx):
    url = ctx.app_url(GATEWAY_APP)
    params = {"study": DEMO_STUDY, "series": DEMO_SERIES}
    resp = ctx.get(f"{url}/api/dicomweb/nifti/related", params=params)
    disabled = resp.status_code == 404 and "disabled" in resp.text
    # databricks.yml enables the routes by default (nifti_segmentation_table defaults to
    # <catalog>.<schema>.nifti_segmentations); --nifti only pins the expected mode.
    if ctx.args.nifti == "disabled" or (ctx.args.nifti == "auto" and disabled):
        if disabled:
            return "routes disabled (documented 404)", {}
        raise AssertionError(f"expected disabled-404, got {resp.status_code}: {resp.text[:200]}")
    overlays = _expect(resp).json()
    if not isinstance(overlays, list):
        raise AssertionError(f"/related returned {type(overlays).__name__}, expected list")
    if any("path" in o for o in overlays):
        raise AssertionError("/related leaks the 'path' column")
    if not overlays:
        raise Warn("feature enabled but no overlays for the demo series; /fetch not exercised")
    fetch = _expect(
        ctx.get(f"{url}/api/dicomweb/nifti/fetch", params={**params, "id": overlays[0]["id"]})
    )
    if fetch.content[:2] != b"\x1f\x8b" or not fetch.headers.get("etag"):
        raise AssertionError("fetch did not return gzipped bytes with an ETag")
    return f"{len(overlays)} overlays, fetched {len(fetch.content)} bytes", {
        "etag": fetch.headers["etag"]
    }


def _invoke(ctx: Ctx, payload: dict, timeout: int) -> requests.Response:
    return ctx.post(
        f"{ctx.host}/serving-endpoints/{ctx.args.endpoint}/invocations",
        json=payload,
        headers={"Content-Type": "application/json"},
        timeout=timeout,
    )


def check_serving_info(ctx: Ctx):
    ep = ctx.ws.serving_endpoints.get(ctx.args.endpoint)
    ready = ep.state.ready.value if ep.state and ep.state.ready else "UNKNOWN"
    if ready != "READY":
        raise AssertionError(f"endpoint {ctx.args.endpoint} state {ready}")
    t0 = time.monotonic()
    resp = _expect(
        _invoke(ctx, {"dataframe_records": [{"input": {"action": "info"}}]}, timeout=600)
    )
    text = resp.text
    if "vista3d" not in text.lower():
        raise AssertionError(f"info response does not mention Vista3D: {text[:300]}")
    return f"READY, info in {time.monotonic() - t0:.1f}s", {"response": text[:500]}


def check_serving_inference(ctx: Ctx):
    payload = {
        "dataframe_records": [
            {
                "series_uid": DEMO_SERIES,
                "params": {
                    "label_prompt": INFERENCE_LABELS,
                    "export_metrics": False,
                    "export_overlays": False,
                    "dest_dir": f"{ctx.volume}/monai_serving/vista3d",
                    "pixels_table": ctx.table,
                    "torch_device": 0,
                },
            }
        ]
    }
    t0 = time.monotonic()
    resp = _expect(_invoke(ctx, payload, timeout=900))
    if "file_path" not in resp.text:
        raise AssertionError(f"no file_path in response: {resp.text[:300]}")
    return f"segmentation in {time.monotonic() - t0:.0f}s", {"response": resp.text[:500]}


def _synthetic_ct() -> tuple:
    """Build a tiny valid CT instance with fresh UIDs; return (study_uid, bytes)."""
    import numpy as np
    from pydicom.dataset import FileDataset, FileMetaDataset
    from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid

    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = CTImageStorage
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = FileDataset(None, {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.PatientID = f"PRVALIDATE-{uuid.uuid4().hex[:8]}"
    ds.PatientName = "Validate^Synthetic"
    ds.Modality = "CT"
    ds.StudyDescription = "pixels pr-validation synthetic"
    ds.SeriesNumber, ds.InstanceNumber = 1, 1
    ds.Rows = ds.Columns = 64
    ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
    ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 16, 16, 15, 0
    ds.PixelData = (np.arange(64 * 64, dtype=np.uint16) % 4096).tobytes()
    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    return ds.StudyInstanceUID, buf.getvalue()


def check_stow(ctx: Ctx):
    url = ctx.app_url(GATEWAY_APP)
    study_uid, payload = _synthetic_ct()
    boundary = f"pixels-{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\nContent-Type: application/dicom\r\n\r\n".encode()
        + payload
        + f"\r\n--{boundary}--\r\n".encode()
    )
    resp = ctx.post(
        f"{url}/api/dicomweb/studies",
        data=body,
        headers={
            "Content-Type": f'multipart/related; type="application/dicom"; boundary={boundary}'
        },
        timeout=300,
    )
    if resp.status_code not in (200, 202):
        raise AssertionError(f"STOW → {resp.status_code}: {resp.text[:300]}")

    # The STOW processor job extracts metadata asynchronously; poll QIDO.
    deadline = time.monotonic() + ctx.args.stow_timeout
    while time.monotonic() < deadline:
        found = ctx.get(
            f"{url}/api/dicomweb/studies", params={"StudyInstanceUID": study_uid}
        ).json()
        if any(_tag(s, "0020000D") == study_uid for s in found or []):
            return (
                f"uploaded {len(payload)} bytes, visible via QIDO",
                {"study_uid": study_uid, "stow_status": resp.status_code},
            )
        time.sleep(20)
    ops = ctx.sql(
        f"SELECT status, count(*) FROM {ctx.args.catalog}.{ctx.args.schema}.stow_operations GROUP BY status"
    )
    raise AssertionError(
        f"study {study_uid} not visible via QIDO after {ctx.args.stow_timeout}s; stow_operations={ops}"
    )


def check_lakebase(ctx: Ctx):
    try:
        proj = ctx.ws.api_client.do("GET", f"/api/2.0/postgres/projects/{LAKEBASE_INSTANCE}")
        state = json.dumps(proj)[:200]
    except DatabricksError:
        inst = ctx.ws.database.get_database_instance(LAKEBASE_INSTANCE)
        state = inst.state.value if inst.state else "UNKNOWN"
        if state != "AVAILABLE":
            raise AssertionError(f"Lakebase instance state {state}")
    rows = ctx.sql(f"SELECT count(*) FROM {ctx.args.catalog}.{ctx.args.schema}.instance_paths")
    count = int(rows[0][0]) if rows else 0
    if count == 0:
        raise AssertionError("instance_paths synced table is empty")
    return f"instance_paths has {count} rows", {"lakebase": state}


def check_logs(ctx: Ctx):
    findings = {}
    for app in (GATEWAY_APP, VIEWER_APP):
        out = subprocess.run(
            ["databricks", "apps", "logs", app, "-p", ctx.args.profile, "--tail-lines", "1000"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        lines = (out.stdout + out.stderr).splitlines()
        bad = [
            line
            for line in lines
            if re.search(r"Traceback|\bERROR\b|\bCRITICAL\b", line)
            and not any(re.search(p, line, re.I) for p in BENIGN_LOG_PATTERNS)
        ]
        findings[app] = bad[:20]
    ep = ctx.ws.serving_endpoints.get(ctx.args.endpoint)
    for entity in (ep.config.served_entities or []) if ep.config else []:
        logs = ctx.ws.serving_endpoints.logs(ctx.args.endpoint, entity.name).logs or ""
        bad = [
            line
            for line in logs.splitlines()
            if re.search(r"Traceback|\bERROR\b", line)
            and not any(re.search(p, line, re.I) for p in BENIGN_LOG_PATTERNS)
        ]
        findings[f"serving:{entity.name}"] = bad[:20]
    total = sum(len(v) for v in findings.values())
    if total:
        # Errors in logs need a human/agent look but are not an automatic failure.
        raise Warn(
            f"{total} error lines across {[k for k, v in findings.items() if v]}: {json.dumps(findings)[:1500]}"
        )
    return "no unexpected errors in app or serving logs", {}


CHECKS = {
    "dashboard": check_dashboard,
    "genie": check_genie,
    "vector_search": check_vector_search,
    "gateway_health": check_gateway_health,
    "gateway_qido": check_gateway_qido,
    "gateway_wado": check_gateway_wado,
    "viewer_ui": check_viewer_ui,
    "viewer_obo": check_viewer_obo,
    "monai_proxy": check_monai_proxy,
    "nifti": check_nifti,
    "serving_info": check_serving_info,
    "serving_inference": check_serving_inference,
    "stow": check_stow,
    "lakebase": check_lakebase,
    "logs": check_logs,
}


def run_one(ctx: Ctx, surface: str) -> dict:
    t0 = time.monotonic()
    result = {"surface": surface, "status": "PASS", "detail": "", "evidence": {}}
    try:
        result["detail"], result["evidence"] = CHECKS[surface](ctx)
    except Skip as e:
        result.update(status="SKIP", detail=str(e))
    except Warn as e:
        result.update(status="WARN", detail=str(e))
    except Exception as e:  # noqa: BLE001
        result.update(status="FAIL", detail=f"{type(e).__name__}: {str(e)[:1500]}")
    result["seconds"] = round(time.monotonic() - t0, 1)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Pixels post-install surface checks")
    parser.add_argument("--profile", required=True)
    parser.add_argument("--catalog", required=True)
    parser.add_argument("--schema", required=True)
    parser.add_argument("--surfaces", default=",".join(CHECKS), help="Comma-separated; default all")
    parser.add_argument("--endpoint", default=SERVING_ENDPOINT)
    parser.add_argument("--warehouse-id")
    parser.add_argument(
        "--nifti",
        choices=["auto", "enabled", "disabled"],
        default="auto",
        help="Expected NIfTI route mode (auto accepts either, checking the one deployed)",
    )
    parser.add_argument(
        "--stow-timeout", type=int, default=900, help="Seconds to wait for STOW ingest"
    )
    parser.add_argument("--out", help="Directory for per-surface JSON results")
    args = parser.parse_args()

    requested = [s.strip() for s in args.surfaces.split(",") if s.strip()]
    unknown = [s for s in requested if s not in CHECKS]
    if unknown:
        parser.error(f"unknown surfaces {unknown}; scripted ones are {list(CHECKS)}")

    ctx = Ctx(args)
    out_dir = Path(args.out) if args.out else None
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for surface in requested:
        r = run_one(ctx, surface)
        results.append(r)
        print(
            f"{r['status']:<5} {surface:<18} {r['seconds']:>6.1f}s  {r['detail'][:150]}", flush=True
        )
        if out_dir:
            (out_dir / f"{surface}.json").write_text(json.dumps(r, indent=2))

    counts = {s: sum(r["status"] == s for r in results) for s in ("PASS", "FAIL", "WARN", "SKIP")}
    print(json.dumps(counts))
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
