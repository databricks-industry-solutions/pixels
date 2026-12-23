"""DEV ONLY: stand-in for a nucleus-segmentation model writing results via the annotation API.

Usage: python fake_model_output.py <slide.svs> <item_id> [cell_px]

Places a small hexagon on every dark (haematoxylin-rich) 12 px cell of the slide.
Real model output would be per-nucleus contours; the API shape is identical.
"""
import json, math, sys, time, urllib.request
import numpy as np, openslide

slide = openslide.OpenSlide(sys.argv[1]); item_id = sys.argv[2]
api = "http://127.0.0.1:8765/api/pathology/v1"
w, h = slide.dimensions
img = np.asarray(slide.read_region((0, 0), 0, (w, h)).convert("RGB")).astype(np.int16)
r, g, b = img[..., 0], img[..., 1], img[..., 2]
dark = (r + g + b < 330) & (b > g)  # purple/blue nuclear stain, rough
cell = int(sys.argv[3]) if len(sys.argv) > 3 else 12
elements = []
for y in range(0, h - cell, cell):
    for x in range(0, w - cell, cell):
        if dark[y:y + cell, x:x + cell].mean() > 0.45:
            cx, cy, rad = x + cell / 2, y + cell / 2, cell * 0.45
            pts = [[round(cx + rad * math.cos(k * math.pi / 3), 1), round(cy + rad * math.sin(k * math.pi / 3), 1), 0] for k in range(6)]
            elements.append({"type": "polyline", "closed": True, "points": pts, "group": "nucleus",
                             "lineColor": "rgb(0,200,255)", "fillColor": "rgba(0,200,255,0.25)", "lineWidth": 1,
                             "user": {"score": round(float(dark[y:y + cell, x:x + cell].mean()), 3), "model": "fake-nuclei-v0"}})
body = {"name": "Nuclei (fake model output)", "description": "Synthetic stand-in for model inference", "elements": elements,
        "attributes": {"model": "fake-nuclei-v0", "params": {"cell_px": cell}}}
data = json.dumps(body).encode()
t = time.time()
req = urllib.request.Request(f"{api}/annotation?itemId={item_id}", data=data, method="POST", headers={"Content-Type": "application/json"})
resp = json.load(urllib.request.urlopen(req))
print(f"posted {len(elements)} elements, {len(data)/1e6:.1f} MB JSON, {time.time()-t:.2f}s -> annotation {resp['_id']}")
