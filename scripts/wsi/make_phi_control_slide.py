"""Build a synthetic Aperio-style SVS whose label/macro images and metadata carry FAKE PHI.

Tissue pixels come from the public OpenSlide test slide CMU-1-Small-Region.svs.
All identifiers below are invented for testing the Pixels PHI detectors.
"""
import sys
import numpy as np
import openslide
import tifffile
from PIL import Image, ImageDraw, ImageFont

src, out = sys.argv[1], sys.argv[2]
FAKE = {"name": "DOE, JANE M", "dob": "DOB 04/12/1961", "mrn": "MRN 00482913", "acc": "S26-004417 A1", "date": "11/03/26"}

slide = openslide.OpenSlide(src)
w, h = slide.dimensions
base = np.asarray(slide.read_region((0, 0), 0, (w, h)).convert("RGB"))
lvl1 = np.asarray(Image.fromarray(base).resize((w // 4, h // 4), Image.LANCZOS))
thumb = Image.fromarray(base).copy(); thumb.thumbnail((768, 768)); thumb = np.asarray(thumb)

def font(size):
    for f in ("/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/System/Library/Fonts/Helvetica.ttc", "/Library/Fonts/Arial.ttf"):
        try:
            return ImageFont.truetype(f, size)
        except OSError:
            pass
    return ImageFont.load_default()

# Label: printed sticker with patient details + barcode-like stripes
label = Image.new("RGB", (600, 560), "white")
d = ImageDraw.Draw(label)
d.rectangle([8, 8, 591, 551], outline="black", width=4)
d.text((30, 30), "ST. ELSEWHERE PATHOLOGY", font=font(30), fill="black")
for i, key in enumerate(("name", "dob", "mrn", "acc")):
    d.text((30, 90 + i * 58), FAKE[key], font=font(42), fill="black")
rng = np.random.default_rng(7)
x = 40
while x < 560:
    bw = int(rng.integers(2, 7))
    d.rectangle([x, 340, x + bw, 520], fill="black")
    x += bw + int(rng.integers(2, 6))
label = np.asarray(label)

# Macro: whole glass slide photo = label sticker on the left, tissue on the right
macro = Image.new("RGB", (1600, 560), (225, 228, 232))
macro.paste(Image.fromarray(label), (0, 0))
t = Image.fromarray(base).copy(); t.thumbnail((900, 520))
macro.paste(t, (650, 20))
macro = np.asarray(macro)

hdr = "Aperio Image Library v12.0.15"
desc0 = (f"{hdr}\n{w}x{h} [0,0 {w}x{h}] (256x256) RGB|AppMag = 20|MPP = 0.4990|"
         f"Filename = {FAKE['acc'].split()[0]}_DOE_JANE|Date = {FAKE['date']}|Time = 09:14:22|"
         f"ScanScope ID = SS1234|User = jdoe")
with tifffile.TiffWriter(out, bigtiff=False) as tif:
    kw = dict(photometric="rgb", compression="zlib", metadata=None)
    tif.write(base, tile=(256, 256), description=desc0, **kw)                       # level 0
    tif.write(thumb, rowsperstrip=16, description=f"{hdr}\n{w}x{h} -> {thumb.shape[1]}x{thumb.shape[0]} - ", **kw)  # thumbnail
    tif.write(lvl1, tile=(256, 256), description=f"{hdr}\n{w}x{h} -> {lvl1.shape[1]}x{lvl1.shape[0]} - ", **kw)     # level 1
    tif.write(label, rowsperstrip=16, description=f"{hdr}\nlabel {label.shape[1]}x{label.shape[0]}", subfiletype=1, **kw)
    tif.write(macro, rowsperstrip=16, description=f"{hdr}\nmacro {macro.shape[1]}x{macro.shape[0]}", subfiletype=9, **kw)

s = openslide.OpenSlide(out)
print("vendor:", openslide.OpenSlide.detect_format(out), "| levels:", s.level_count, s.level_dimensions,
      "| associated:", sorted(s.associated_images), "| mpp:", s.properties.get("openslide.mpp-x"),
      "| filename prop:", s.properties.get("aperio.Filename"))
s.associated_images["label"].save(out.rsplit(".", 1)[0] + "_label_preview.png")
