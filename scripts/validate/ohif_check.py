"""
Headless OHIF render check for the Pixels viewer, with no interactive SSO.

Databricks Apps accept the workspace OAuth bearer token. This script attaches
that token (from the CLI profile) to requests for the viewer's own origin only,
opens the demo study in MONAI Label mode, and checks:

- the DICOMweb calls (studies, series, metadata/frames) return 2xx and none
  return 4xx/5xx under /api/dicomweb or /api/monai
- the viewport canvases are present and the rendered area is not blank
- the page has no uncaught console errors that mention dicomweb/cornerstone/monai

It writes <out>/result.json and screenshots. Exit code 1 means FAIL.

Usage:
    python scripts/validate/ohif_check.py --profile MY_FEVM --out .validate/pr-254/browser \\
        [--study 1.2.156.14702.1.1000.16.0.20200311113603875] [--wait 120]

Requires `pip install playwright pillow` and a Chromium (`playwright install chromium`,
or a local Google Chrome, which is used automatically when present).
"""

import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from databricks.sdk import WorkspaceClient
from playwright.sync_api import sync_playwright

VIEWER_APP = "pixels-dicomweb"
DEMO_STUDY = "1.2.156.14702.1.1000.16.0.20200311113603875"
API_RX = re.compile(r"/api/(dicomweb|monai)/")
FRAME_RX = re.compile(r"/(frames/|metadata|instances/[^/]+$)")


def _non_blank_fraction(png_path: Path) -> float:
    """Fraction of pixels in the central region that are clearly not background."""
    try:
        from PIL import Image
    except ImportError:
        return -1.0
    img = Image.open(png_path).convert("L")
    w, h = img.size
    # The viewport grid sits in the middle; skip the header and the side panels.
    crop = img.crop((int(w * 0.25), int(h * 0.15), int(w * 0.75), int(h * 0.9)))
    pixels = list(
        crop.get_flattened_data() if hasattr(crop, "get_flattened_data") else crop.getdata()
    )
    return sum(1 for p in pixels if p > 40) / max(len(pixels), 1)


def main() -> int:
    parser = argparse.ArgumentParser(description="Headless OHIF render check")
    parser.add_argument("--profile", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--study", default=DEMO_STUDY)
    parser.add_argument("--wait", type=int, default=120, help="Seconds to wait for frames")
    parser.add_argument("--min-content", type=float, default=0.05, help="Min non-blank fraction")
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ws = WorkspaceClient(profile=args.profile)
    viewer = ws.apps.get(VIEWER_APP).url.rstrip("/")
    viewer_host = urlparse(viewer).netloc
    auth = dict(ws.config.authenticate())

    api_calls: list = []
    console_errors: list = []
    url = f"{viewer}/ohif/monai-label?StudyInstanceUIDs={args.study}"

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception:  # noqa: BLE001 — fall back to Playwright's bundled Chromium
            browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1600, "height": 1000})

        def add_auth(route):
            # Never send the workspace token to any other origin.
            if urlparse(route.request.url).netloc == viewer_host:
                route.continue_(headers={**route.request.headers, **auth})
            else:
                route.continue_()

        context.route("**/*", add_auth)
        page = context.new_page()
        page.on(
            "response",
            lambda r: (
                api_calls.append({"url": r.url.replace(viewer, ""), "status": r.status})
                if API_RX.search(r.url)
                else None
            ),
        )
        page.on(
            "console",
            lambda m: console_errors.append(m.text[:300]) if m.type == "error" else None,
        )
        page.on("pageerror", lambda e: console_errors.append(f"pageerror: {str(e)[:300]}"))

        t0 = time.monotonic()
        page.goto(url, wait_until="domcontentloaded", timeout=90_000)
        landed = page.url
        # Wait for frames: at least one frame/metadata fetch plus a quiet period.
        deadline = t0 + args.wait
        while time.monotonic() < deadline:
            frames = [c for c in api_calls if FRAME_RX.search(c["url"]) and c["status"] < 300]
            if len(frames) >= 3 and page.locator("canvas").count() > 0:
                break
            page.wait_for_timeout(2000)
        page.wait_for_timeout(8000)  # let the MPR viewports finish drawing
        canvases = page.locator("canvas").count()
        body_text = page.inner_text("body")[:5000]
        shot = out / "baseline.png"
        page.screenshot(path=str(shot), full_page=False)
        elapsed = round(time.monotonic() - t0, 1)
        browser.close()

    failures = [c for c in api_calls if c["status"] >= 400]
    ok_series = any(
        re.search(r"/studies/[^/]+/series($|\?)", c["url"]) and c["status"] < 300 for c in api_calls
    )
    ok_frames = [c for c in api_calls if FRAME_RX.search(c["url"]) and c["status"] < 300]
    relevant_errors = [
        e for e in console_errors if re.search(r"dicomweb|cornerstone|monai", e, re.I)
    ]
    content = _non_blank_fraction(shot)

    problems = []
    if "login" in landed or "okta" in landed:
        problems.append(f"redirected to login: {landed[:120]}")
    if failures:
        problems.append(f"{len(failures)} API calls failed, e.g. {failures[:3]}")
    if not ok_series:
        problems.append("no successful /studies/{uid}/series call")
    if not ok_frames:
        problems.append("no successful frame/metadata fetch")
    if canvases == 0:
        problems.append("no viewport canvases rendered")
    if 0 <= content < args.min_content:
        problems.append(f"viewport area looks blank (non-blank fraction {content:.3f})")
    if relevant_errors:
        problems.append(f"console errors: {relevant_errors[:3]}")

    result = {
        "status": "FAIL" if problems else "PASS",
        "url": url,
        "seconds": elapsed,
        "canvases": canvases,
        "non_blank_fraction": round(content, 3),
        "api_calls_ok": sum(c["status"] < 300 for c in api_calls),
        "api_calls_failed": failures[:20],
        "frame_fetches_ok": len(ok_frames),
        "console_errors": console_errors[:20],
        "mentions_lung_ct": bool(re.search(r"LUNG|CT", body_text)),
        "problems": problems,
        "screenshots": [shot.name],
    }
    (out / "result.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
