"""Screenshot check for the themed HistomicsUI build.

Compare fresh captures (current/<name>.png) against the approved baselines
(baseline/<name>.png), both in this folder. Run after ANY HistomicsUI / large_image / @girder/core
version bump (VERSIONS.md) or theme change. A big diff usually means upstream renamed a
CSS class the Pixels theme targets, or changed the layout.

Capture states (same viewport, same slide, same annotations loaded):
  01-viewer-annotations      viewer open on CMU-1-Small-Region.svs, all annotations shown
  02-create-annotation-dialog  "New" annotation dialog open

Usage: python screenshot_check.py [--threshold 0.02]   (needs numpy + Pillow)
"""
import argparse
import sys
from pathlib import Path

import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
BASE, CUR, DIFF = (HERE / d for d in ("baseline", "current", "diff"))


def compare(a: Path, b: Path, tol: int = 24):
    x = np.asarray(Image.open(a).convert("RGB")).astype(np.int16)
    y = np.asarray(Image.open(b).convert("RGB").resize((x.shape[1], x.shape[0]))).astype(np.int16)
    changed = (np.abs(x - y).max(axis=2) > tol)
    return changed.mean(), changed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--threshold", type=float, default=0.02, help="max fraction of changed pixels")
    args = ap.parse_args()
    DIFF.mkdir(parents=True, exist_ok=True)
    failed = 0
    for base in sorted(BASE.glob("*.png")):
        cur = CUR / base.name
        if not cur.exists():
            print(f"MISSING  {base.name}: capture current/{base.name}")
            failed += 1
            continue
        frac, mask = compare(base, cur)
        ok = frac <= args.threshold
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}     {base.name}: {frac:.2%} pixels changed")
        if not ok:
            img = np.asarray(Image.open(cur).convert("RGB").resize((mask.shape[1], mask.shape[0]))).copy()
            img[mask] = [255, 0, 255]
            Image.fromarray(img).save(DIFF / base.name)
            print(f"         diff highlighted in diff/{base.name}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
