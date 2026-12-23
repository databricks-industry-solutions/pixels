"""DEV ONLY: Girder-shaped mock of the pathology gateway API (FastAPI + OpenSlide).

Serves the built viewer (../../web/public) and the /api/pathology/v1 routes HistomicsUI calls,
backed by a local slide folder and a JSON annotation store, so the UI can be developed
and visually tested without a workspace. The production routes will live in the
DICOMweb gateway behind a feature flag, backed by Unity Catalog / Lakebase / Volumes.

Every /api/pathology/v1 request is appended to .data/requests.jsonl (with whether a route handled
it), which is how the needed endpoint set was discovered.

Run (from this folder):  uvicorn app:app --port 8765 --reload
"""

import json
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

HERE = Path(__file__).resolve().parent
PUBLIC = HERE.parent.parent / "web" / "public"
DATA = HERE / ".data"
DATA.mkdir(exist_ok=True)
LOG = DATA / "requests.jsonl"
# Same API root as the deployed gateway routes, so one viewer build serves both.
API = "/api/pathology/v1"

app = FastAPI()
# Annotation outlines are large JSON; gzip cuts transfer several-fold (the real gateway should too).
app.add_middleware(GZipMiddleware, minimum_size=4096, compresslevel=5)


@app.middleware("http")
async def log_api(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(API):
        route = request.scope.get("route")
        with LOG.open("a") as f:
            f.write(
                json.dumps(
                    {
                        "t": round(time.time(), 3),
                        "method": request.method,
                        "path": request.url.path,
                        "query": request.url.query,
                        "status": response.status_code,
                        "route": getattr(route, "path", None),
                    }
                )
                + "\n"
            )
    return response


# --- Girder-compatible routes get registered here as the spike discovers them ---
from routes import router  # noqa: E402

app.include_router(router, prefix=API)


@app.api_route(API + "/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def not_implemented(rest: str):
    return JSONResponse({"message": f"No such route: {rest}", "type": "rest"}, status_code=404)


app.mount("/static", StaticFiles(directory=PUBLIC / "static"), name="static")


@app.get("/favicon.ico")
async def favicon():
    return FileResponse(PUBLIC / "static/built/plugins/histomicsui/favicon.png")


@app.get("/")
async def index():
    return FileResponse(PUBLIC / "index.html")
