# Pathology Viewer — Design Sheet (DRAFT v0.1)

_One look and feel across the radiology viewer (OHIF), the pathology viewer (HistomicsUI) and the Pixels app pages, even when deployed as separate modules._
_Started 2026-12-23. Prototype: [`apps/pathology-viewer`](../apps/pathology-viewer/README.md) (theme in `web/theme/`)._

## 1. Principle
**Adopt OHIF's look; don't change OHIF.** OHIF's colours are compiled into the prebuilt `ohif.tar.gz` (Tailwind / ui-next tokens), so re-theming OHIF means rebuilding it. HistomicsUI is built by us, so it takes the theme via one stylesheet loaded last in the bundle, with no upstream source edits.

## 2. Tokens
Source: OHIF build in `apps/dicom-web/ohif/*.css` (`:root` HSL tokens → hex). File: `apps/pathology-viewer/web/theme/pixels-tokens.css`.

| Token | Hex | OHIF token | Used for |
|---|---|---|---|
| `--px-bg` | `#000000` | `--background` | Page / viewport background |
| `--px-surface` | `#090c2a` | `--card` | Header, side panels |
| `--px-surface-raised` | `#041c49` | `--popover` | Dialogs, menus, secondary buttons |
| `--px-surface-input` | `#0d326e` | `--accent` | Inputs, hover rows |
| `--px-border` | `#262626` | `--border` | Dividers |
| `--px-border-strong` | `#252a74` | `--input` | Input / button outlines |
| `--px-text` | `#fafafa` | `--foreground` | Body text |
| `--px-text-muted` | `#7db3cf` | `--muted-foreground` | Labels, breadcrumb, secondary text |
| `--px-text-subtle` | `#7f94ad` | `--neutral` | Hints |
| `--px-primary` | `#358cfd` | `--primary` | Primary buttons, focus ring |
| `--px-primary-strong` | `#205497` | `--secondary` | Pressed / selected |
| `--px-highlight` | `#5bcde6` | `--highlight` | Active tool, sliders, links |
| `--px-danger` | `#7f1d1d` | `--destructive` | Delete / destructive |

**Annotation / segmentation categorical palette** (OHIF `--chart-1..5`), used in the same order in both viewers so a class looks the same on CT and on a slide:
`#2662d9` · `#2eb88a` · `#e88c30` · `#af57db` · `#e23670`

**Type:** Inter (OHIF bundles it), fallback `system-ui, Segoe UI, Roboto, Helvetica Neue, Arial`. Base size 13 px. Mono: Menlo/Monaco/Consolas.
**Shape:** radius 0.5 rem (dialogs, cards), 0.25 rem (buttons).

## 3. Components (HistomicsUI mapping)
| Element | Treatment |
|---|---|
| Header | `--px-surface`, brand text "Pixels \| Pathology" in `--px-text` (HistomicsUI `brandName`/`brandColor`/`bannerColor` settings) |
| Breadcrumb | `--px-text-muted`, current item `--px-text` |
| Side panels | `--px-surface`, titles bold `--px-text`, dividers `--px-border` |
| Buttons (default) | `--px-surface-raised` fill, `--px-border-strong` outline |
| Buttons (primary) | `--px-primary` fill, white text |
| Active tool / toggle | `--px-primary-strong` fill, `--px-highlight` outline + text |
| Inputs | `--px-surface-input` fill, `--px-border-strong` outline, focus `--px-primary` |
| Sliders | `accent-color: --px-highlight` |
| Dialogs / menus | `--px-surface-raised`, radius 0.5 rem |
| Scale bar / overlays on slide | `--px-text` |
| Viewport | `--px-bg`; map element stays transparent (it sits under the panels) |

## 4. Shared shell (both modules)
- **Product name and logo:** "Pixels" + module name ("Radiology" / "Pathology"). OHIF logo set via `app-config.js` white-labeling (no rebuild). _TODO: pick logo asset (`src/dbx/pixels/resources/` has Databricks logos and `PixelsLogo.jp2`)._
- **Login / token page:** reuse `src/dbx/pixels/common/pages.py` (already Databricks-branded).
- **Cross-links:** header link between Radiology and Pathology **only when both modules are deployed** (design doc §13).
- **App pages** (`apps/dicom-web/pages/*.html`) currently use a slate palette (`#0f172a` / `#38bdf8`, Outfit font). _Decision needed: move them to these tokens for full consistency._

## 5. Version control of the HistomicsUI build
All HistomicsUI-side versions are pinned exactly; upgrades are deliberate (`apps/pathology-viewer/web/VERSIONS.md`):
- Wheels (web client source only, `web/sources.lock.json` with sha256): histomicsui **1.8.1**, girder-large-image **1.37.0**, girder-large-image-annotation **1.37.0**
- npm: `@girder/core` **3.2.19**, `@girder/jobs` **3.2.19**, geojs **1.22.0**, … all exact in `package.json`, locked in `package-lock.json`, `.npmrc save-exact=true`; rebuild with `npm ci`, never `npm install` / `npm update`
- Upgrade procedure: bump versions → `npm ci` → `npm run fetch` → `npm run build` → **visual check** → review → update baselines

## 6. Screenshot check
`apps/pathology-viewer/tests/visual/screenshot_check.py` compares fresh captures with approved baselines (`tests/visual/baseline/`) and fails when more than 2% of pixels change, writing a highlighted diff. Run on every HistomicsUI / large_image / `@girder/core` bump and every theme change; a failure usually means upstream renamed a class the theme targets.
- Baselines today: `01-viewer-annotations`, `02-create-annotation-dialog`
- Verified: passes the current build; fails the first broken theme attempt (8.9% changed)
- _Later: automate capture (Playwright, headless) in CI alongside the build; add states for the draw panel and Open-image dialog._

## 7. Open decisions
1. Move the app pages (`pages/*.html`) to these tokens?
2. Logo: Databricks logo, a Pixels mark, or text only?
3. Light mode: not planned (both viewers are dark; dark is standard for diagnostic viewing) — confirm.
4. Annotation default colours: HistomicsUI's default draw style is black lines; switch to `--px-cat-1` (or the highlight colour) so new annotations are visible on dark-stained tissue?

## 8. Viability checks

### 8.1 Large annotation sets — PASS (2026-12-23, dev mock gateway, MacBook Chrome)
300,000 synthetic nuclei (8-point polygons, 3 classes, 2.4M points) as one annotation on CMU-1.ndpi
(51,200 × 38,144 px, 0.46 µm/px). Mock implements large_image's protocol (`dev/mock_gateway/element_index.py`):
bbox-indexed elements, region queries, size-sorted `maxDetails` budget, binary centroids.

| Step | Request | Time | Transfer | Drawn |
|---|---|---|---|---|
| Open slide, show annotations | centroids (binary) | 0.5 s | 6.1 MB gz (8.4 MB) | 300,000 dots in 0.87 s |
| … then outlines for the view | region, `maxDetails=500k` | 0.67 s | 4.4 MB gz (22 MB) | 62,500 outlines at 2.0 s |
| Zoom to ~13× on dense tissue | region | 0.27 s | 1.2 MB | 17,074 outlines |
| Zoom to 40× | region | 0.07 s | 0.14 MB | ~400 outlines |

- Panning stays ~110–120 fps at every zoom level; 0 console errors.
- **Backend contract this implies for the real store** (Lakebase/Delta element table): one row per element with
  `lowx, lowy, highx, highy, size, details` columns + an index on the bbox; queries filter by bbox overlap, sort by
  size desc, stop at the details budget, and return the total `count`. Centroid responses are 28 bytes/element.
- Serialize outline responses directly (framework JSON encoders were 5× slower) and gzip them (5× smaller).
- **Risk to manage:** browser heap reaches ~0.8–1.0 GB once ~60k full outlines are loaded at low zoom. Options:
  lower the client's `maxDetails` budget when zoomed out (outlines are sub-pixel there anyway), or cap at the
  server. Tune with real model output before release.
- Found and fixed during this check: the stubbed `slicer_cli_web` had dropped the panel-group positioning CSS, so the
  slide painted over the side panels; restored in `web/stubs/slicer_cli_web/panel-group.css`. Add a zoomed-in
  large-slide state to the visual baselines.
