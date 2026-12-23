"""DEV ONLY: generate a realistic-scale "model output" annotation (nucleus segmentation).

Finds tissue on a low-resolution level of the slide, scatters nucleus-sized octagons
(radius 3-7 px at level 0, i.e. ~3-7 um at 0.5 mpp) across it at a target count, in three
classes coloured with the Pixels categorical palette, and POSTs them as ONE annotation to
the dev mock gateway — the shape a model job (e.g. the NVIDIA pathology model) would write.

Usage:
    python large_annotation_generator.py <slide> <item_id> <n_nuclei> [--api URL] [--dump file.json]
"""

import argparse
import json
import math
import sys
import time
import urllib.request
import uuid

import numpy as np
import openslide

CLASSES = [  # name, line, fill (Pixels categorical palette cat-1..3)
    ("tumor", "rgb(38,98,217)", "rgba(38,98,217,0.35)"),
    ("lymphocyte", "rgb(46,184,138)", "rgba(46,184,138,0.35)"),
    ("stroma", "rgb(232,140,48)", "rgba(232,140,48,0.35)"),
]


def tissue_mask(slide: openslide.OpenSlide):
    level = slide.level_count - 1
    w, h = slide.level_dimensions[level]
    img = np.asarray(slide.read_region((0, 0), level, (w, h)).convert("RGB")).astype(np.int16)
    sat = img.max(axis=2) - img.min(axis=2)
    mask = (sat > 25) & (img.sum(axis=2) < 690)  # coloured and not glass-white
    return mask, slide.level_downsamples[level]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("slide")
    ap.add_argument("item_id")
    ap.add_argument("n", type=int)
    ap.add_argument("--api", default="http://127.0.0.1:8765/api/pathology/v1")
    ap.add_argument("--dump", help="also write the annotation JSON to this file")
    args = ap.parse_args()

    slide = openslide.OpenSlide(args.slide)
    mask, ds = tissue_mask(slide)
    ys, xs = np.nonzero(mask)
    print(f"tissue: {mask.mean():.1%} of level {slide.level_count - 1} ({mask.shape[1]}x{mask.shape[0]}, ds={ds:.0f})")
    rng = np.random.default_rng(42)
    pick = rng.integers(0, xs.size, args.n)
    cx = (xs[pick] + rng.random(args.n)) * ds
    cy = (ys[pick] + rng.random(args.n)) * ds
    rad = rng.uniform(3, 7, args.n)
    cls = rng.choice(len(CLASSES), args.n, p=[0.45, 0.35, 0.20])
    ang = np.arange(8) * (math.pi / 4)
    elements = []
    for i in range(args.n):
        name, line, fill = CLASSES[cls[i]]
        pts = np.stack([cx[i] + rad[i] * np.cos(ang), cy[i] + rad[i] * np.sin(ang)], axis=1).round(1)
        elements.append({
            "id": uuid.uuid4().hex[:24], "type": "polyline", "closed": True,
            "points": [[float(x), float(y), 0] for x, y in pts],
            "group": name, "lineColor": line, "fillColor": fill, "lineWidth": 1,
            "user": {"score": round(float(rng.uniform(0.5, 1.0)), 3)},
        })
    body = {"name": f"Nuclei ({args.n:,}, synthetic model output)",
            "description": "Synthetic stand-in for nucleus segmentation at realistic scale",
            "attributes": {"model": "synthetic-nuclei-v0", "mpp": 0.5},
            "elements": elements}
    data = json.dumps(body).encode()
    if args.dump:
        with open(args.dump, "wb") as f:
            f.write(data)
    t = time.time()
    req = urllib.request.Request(f"{args.api}/annotation?itemId={args.item_id}", data=data,
                                 method="POST", headers={"Content-Type": "application/json"})
    resp = json.load(urllib.request.urlopen(req, timeout=600))
    print(f"posted {args.n:,} elements ({sum(len(e['points']) for e in elements):,} points), "
          f"{len(data) / 1e6:.0f} MB JSON in {time.time() - t:.1f}s -> annotation {resp['_id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
