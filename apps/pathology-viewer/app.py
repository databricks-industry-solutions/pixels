"""
Pixels Pathology Viewer — Databricks App serving the HistomicsUI-based whole-slide
viewer (built from ``web/``) and reverse-proxying its API calls to the DICOMweb
gateway's pathology routes (``/api/pathology/v1``, enabled with PATHOLOGY_ENABLED).

Same shape as the OHIF viewer app (apps/dicom-web):

* the static build (``pathology-viewer.tar.gz``, produced by ``make build``) is uploaded
  to the UC Volume by ``deploy_prep`` and extracted into ``/tmp`` at startup;
* API calls are forwarded to ``DICOMWEB_GATEWAY_URL`` with the user's token tunnelled in
  ``x-pixels-user-token`` (the gateway's Apps proxy strips ``Authorization`` on
  app-to-app calls), so slide metadata queries and tile reads run with the end user's
  Unity Catalog permissions (OBO).
"""

import os
import shutil
import tarfile
import uuid

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from dbx.pixels.logging import LoggerProvider

logger = LoggerProvider("Pathology.Viewer")

API_PREFIX = "/api/pathology/v1"
GATEWAY_URL = os.getenv("DICOMWEB_GATEWAY_URL", "").rstrip("/")
_LOCAL_DIR = "/tmp/pathology-viewer"


# ---------------------------------------------------------------------------
# Static bootstrap: download + extract the viewer build from the UC Volume
# ---------------------------------------------------------------------------


def _bootstrap_static() -> str:
    """Return the directory holding index.html + static/ (extracting from the Volume if needed)."""
    src = os.environ.get("PATHOLOGY_VIEWER_STATIC_DIR", "")
    if not src.startswith("/Volumes/"):
        return src or os.path.join(os.path.dirname(__file__), "web", "public")  # local dev
    from databricks.sdk import WorkspaceClient

    archive = src.rstrip("/") + ".tar.gz"
    stamp_file = "/tmp/pathology-viewer.archive-stamp"
    w = WorkspaceClient()
    try:
        meta = w.files.get_metadata(archive)
        stamp = f"{meta.content_length}:{meta.last_modified}"
    except Exception as exc:  # never block startup on the freshness check
        logger.warning("Could not read viewer archive metadata (%s): %s", archive, exc)
        stamp = None
    try:
        with open(stamp_file) as f:
            current = f.read()
    except OSError:
        current = ""
    if (stamp is not None and current != stamp) or not os.path.isdir(_LOCAL_DIR):
        logger.info("Downloading pathology viewer from %s ...", archive)
        resp = w.files.download(archive)
        with open("/tmp/pathology-viewer.tar.gz", "wb") as f:
            shutil.copyfileobj(resp.contents, f)
        shutil.rmtree(_LOCAL_DIR, ignore_errors=True)
        os.makedirs(_LOCAL_DIR, exist_ok=True)
        with tarfile.open("/tmp/pathology-viewer.tar.gz", "r:gz") as tar:
            tar.extractall(_LOCAL_DIR, filter="data")
        os.remove("/tmp/pathology-viewer.tar.gz")
        if stamp is not None:
            with open(stamp_file, "w") as f:
                f.write(stamp)
    return _LOCAL_DIR


STATIC_ROOT = _bootstrap_static()

# ---------------------------------------------------------------------------
# Reverse proxy to the gateway
# ---------------------------------------------------------------------------

_SKIP = frozenset({
    "host", "content-length", "transfer-encoding", "x-forwarded-access-token", "x-forwarded-user",
    "x-forwarded-email", "x-forwarded-preferred-username", "x-forwarded-host", "x-forwarded-for",
    "x-forwarded-proto", "x-real-ip", "traceparent", "tracestate",
})
_SKIP_PREFIXES = ("x-databricks-", "x-envoy-")  # set by the receiving app's proxy; never replay
_client = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0), http2=True,
                            limits=httpx.Limits(max_connections=200, max_keepalive_connections=100))

app = FastAPI(title="Pixels Pathology Viewer", docs_url=None, redoc_url=None)


def _forward_headers(request: Request) -> dict:
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in _SKIP and not k.lower().startswith(_SKIP_PREFIXES)}
    token = request.headers.get("x-forwarded-access-token")
    if token:
        headers["authorization"] = f"Bearer {token}"
        headers["x-pixels-user-token"] = token
    email = request.headers.get("x-forwarded-email")
    if email:
        headers["x-pixels-user-email"] = email  # display only; gateway never authorizes on it
    headers["x-request-id"] = request.headers.get("x-request-id") or f"rq-{uuid.uuid4().hex[:12]}"
    return headers


@app.api_route(API_PREFIX + "/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(request: Request, path: str) -> Response:
    if not GATEWAY_URL:
        return JSONResponse({"message": "DICOMWEB_GATEWAY_URL not configured", "type": "rest"}, status_code=503)
    url = f"{GATEWAY_URL}{request.url.path}"
    if request.url.query:
        url += f"?{request.url.query}"
    body = await request.body() if request.method in ("POST", "PUT", "PATCH") else None
    try:
        upstream = await _client.send(
            _client.build_request(request.method, url, headers=_forward_headers(request), content=body),
            stream=True)
    except httpx.HTTPError as exc:
        logger.error("PATHOLOGY_PROXY_ERROR %s %s: %s", request.method, request.url.path, exc)
        return JSONResponse({"message": "Gateway unreachable", "type": "rest"}, status_code=502)
    headers = {k: v for k, v in upstream.headers.items()
               if k.lower() not in ("transfer-encoding", "connection", "content-encoding", "content-length")}
    # aiter_bytes() decodes any upstream gzip, hence content-encoding/length are dropped above
    return StreamingResponse(upstream.aiter_bytes(),
                             status_code=upstream.status_code, headers=headers,
                             background=BackgroundTask(upstream.aclose))


# ---------------------------------------------------------------------------
# Static viewer
# ---------------------------------------------------------------------------


@app.get("/health")
def health():
    return {"status": "ok", "gateway": bool(GATEWAY_URL), "static_root": STATIC_ROOT}


@app.get("/favicon.ico")
def favicon():
    return FileResponse(os.path.join(STATIC_ROOT, "static/built/plugins/histomicsui/favicon.png"))


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_ROOT, "index.html"), headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=os.path.join(STATIC_ROOT, "static")), name="static")
