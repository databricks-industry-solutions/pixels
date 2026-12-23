# Pathology viewer (prototype)

HistomicsUI-based whole-slide-image viewer for Pixels, built **without Girder or MongoDB**:
we keep HistomicsUI's front end and serve the Girder-shaped REST routes it calls from our
own backend (eventually the DICOMweb gateway, on Unity Catalog / Lakebase / Volumes with
OBO auth). Status: prototype — not deployed by the bundle yet.

Design notes: [`docs/PATHOLOGY_VIEWER_DESIGN.md`](../../docs/PATHOLOGY_VIEWER_DESIGN.md).

## Layout

| Path | What |
|---|---|
| `web/` | Viewer build: pinned npm deps, webpack config, entry, `slicer_cli_web` stub, Pixels theme, `index.html` |
| `web/sources.lock.json` | Pinned HistomicsUI / large_image wheels (version + sha256); only their `web_client/` is used |
| `web/VERSIONS.md` | Every pinned version + upgrade procedure |
| `dev/mock_gateway/` | DEV ONLY FastAPI + OpenSlide mock of the API (local slides, JSON annotation store) |
| `tests/visual/` | Screenshot check + approved baselines; run on every version bump or theme change |

## Build

```bash
cd apps/pathology-viewer/web
npm ci                 # exact versions from package-lock.json — never `npm install`
npm run fetch          # download pinned wheels, verify sha256, extract web_client/ -> .web-sources/
npm run build          # webpack -> public/static/built/ (+ runtime extras: geojs, plotly, sinon)
```

Node 25 works with this webpack 5 setup (no legacy OpenSSL flags needed).

## Run locally against the mock

```bash
cd apps/pathology-viewer/dev/mock_gateway
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
mkdir -p slides && curl -sSL -o slides/CMU-1-Small-Region.svs \
  https://openslide.cs.cmu.edu/download/openslide-testdata/Aperio/CMU-1-Small-Region.svs
.venv/bin/uvicorn app:app --port 8765 --reload
curl -s http://127.0.0.1:8765/api/pathology/v1/spike/slides     # -> item id
open "http://127.0.0.1:8765/#?image=<item id>"
```

Simulate model output (e.g. nuclei) through the annotation API:
`.venv/bin/python fake_model_output.py slides/CMU-1-Small-Region.svs <item id> 7` (~14k polygons).

## Visual check

Capture the states listed in `tests/visual/screenshot_check.py` into `tests/visual/current/`
(same viewport, same slide, same annotations), then:

```bash
python3 tests/visual/screenshot_check.py     # fails if >2% of pixels changed; writes diff/
```

## How the build replaces `girder build`

- `@girder/core` / `@girder/jobs` 3.2.19 come from npm; HistomicsUI + large_image client
  code comes from their wheels (`npm run fetch`).
- Babel compiles modules to CommonJS with `assumptions.constantReexports` — the annotation
  plugin patches the large_image viewer by assigning into an imported namespace.
- `slicer_cli_web` (analysis panel) is stubbed (`web/stubs/`); its side-effect import of
  `bootstrap-colorpicker` is kept because the save-annotation dialog needs it.
- `public/index.html` replaces Girder's server-rendered `webroot.mako`.
- The Pixels theme (`web/theme/`) is imported last; no upstream source is edited.
