"""DEV ONLY: region-indexed annotation elements, mirroring large_image_annotation's query API.

Stand-in for the production element table (Lakebase / Delta), one row per element:
    annotation_id, element_id, element (JSON), lowx, lowy, highx, highy, size, details
plus an index on the bounding-box columns. Implements what HistomicsUI needs for very
large annotations (e.g. hundreds of thousands of model-detected nuclei):

* region queries: ``left/right/top/bottom`` keep elements whose bbox overlaps the view
* sort by size (largest first) and a ``maxDetails`` budget (sum of points), with at least
  ``minElements`` returned; ``_elementQuery.count`` tells the client the result is partial
* ``centroids=true``: compact binary response (12-byte id + x, y, size, style index)

Semantics follow girder_large_image_annotation 1.37 (models/annotationelement.py
``yieldElements`` / ``_boundingBox`` and rest/annotation.py ``_getAnnotation``).
"""

from __future__ import annotations

import binascii
import json
import math
import struct
from dataclasses import dataclass

import numpy as np

# Must match the client (AnnotationModel.fetchCentroids) and large_image's server
PROPSKEYS = ("type", "fillColor", "lineColor", "lineWidth", "closed")
DEFAULT_PROPS = {"fillColor": "rgba(0,0,0,0)", "lineColor": "rgb(0,0,0)", "lineWidth": 2}
_PACK = struct.Struct("<fffl")


def bounding_box(el: dict) -> tuple[float, float, float, float, int]:
    """(lowx, lowy, highx, highy, details) for one element, as large_image computes it."""
    if el.get("points"):
        xs = [p[0] for p in el["points"]]
        ys = [p[1] for p in el["points"]]
        return min(xs), min(ys), max(xs), max(ys), len(el["points"])
    cx, cy = el["center"][0], el["center"][1]
    if "width" in el:
        w, h = el["width"] * 0.5, el["height"] * 0.5
        if el.get("rotation"):
            s, c = abs(math.sin(el["rotation"])), abs(math.cos(el["rotation"]))
            w, h = max(c * w, s * h), max(s * w, c * h)
        return cx - w, cy - h, cx + w, cy + h, 4
    if "radius" in el:
        r = el["radius"]
        return cx - r, cy - r, cx + r, cy + r, 4
    return cx - 0.5, cy - 0.5, cx + 0.5, cy + 0.5, 1  # point


@dataclass
class ElementIndex:
    """Columnar index for one annotation version (bbox arrays + style ids)."""

    elements: list
    lowx: np.ndarray
    lowy: np.ndarray
    highx: np.ndarray
    highy: np.ndarray
    size: np.ndarray
    details: np.ndarray
    is_point: np.ndarray
    prop_id: np.ndarray
    props: list

    @classmethod
    def build(cls, elements: list) -> "ElementIndex":
        n = len(elements)
        bb = np.empty((n, 5), dtype=np.float64)
        prop_id = np.empty(n, dtype=np.int32)
        is_point = np.zeros(n, dtype=bool)
        lookup, props = {}, []
        for i, el in enumerate(elements):
            bb[i] = bounding_box(el)
            key = tuple(el.get(k) for k in PROPSKEYS)
            if key not in lookup:
                lookup[key] = len(props)
                props.append([el.get(k, DEFAULT_PROPS.get(k)) for k in PROPSKEYS])
            prop_id[i] = lookup[key]
            is_point[i] = el.get("type") == "point"
        size = np.hypot(bb[:, 2] - bb[:, 0], bb[:, 3] - bb[:, 1])
        return cls(elements, bb[:, 0], bb[:, 1], bb[:, 2], bb[:, 3], size,
                   bb[:, 4].astype(np.int64), is_point, prop_id, props)

    def query(self, region: dict, centroids: bool = False):
        """Return (selected element indices, _elementQuery info), large_image semantics."""
        mask = np.ones(len(self.elements), dtype=bool)
        filt = {}
        for key, arr, op in (("left", self.highx, "ge"), ("right", self.lowx, "lt"),
                             ("top", self.highy, "ge"), ("bottom", self.lowy, "lt"),
                             ("minimumSize", self.size, "ge")):
            if region.get(key) not in (None, ""):
                v = float(region[key])
                if op == "ge" and v <= 0:
                    continue  # large_image ignores non-positive lower bounds
                mask &= (arr >= v) if op == "ge" else (arr < v)
                filt[key] = v
        idx = np.nonzero(mask)[0]
        count = int(idx.size)
        if region.get("sort", "size") in ("size", "", None):
            sortdir = int(region.get("sortdir", -1) or -1)
            order = np.argsort(self.size[idx], kind="stable")
            idx = idx[order[::-1]] if sortdir < 0 else idx[order]
        offset = int(region.get("offset") or 0)
        limit = int(region.get("limit") or 0)
        max_details = int(region.get("maxDetails") or 0)
        min_elements = int(region.get("minElements") or 0)
        idx = idx[offset:]
        if limit:
            idx = idx[:limit]
        if max_details and not centroids:
            # Stop once the detail budget is spent, but always return minElements.
            cum = np.cumsum(self.details[idx])
            stop = int(np.searchsorted(cum, max_details, side="left")) + 1
            idx = idx[: max(stop, min(min_elements, idx.size))]
        info = {
            "count": count,
            "returned": int(idx.size),
            "details": int(self.details[idx].sum()) if idx.size else 0,
            "offset": offset,
            "sort": ["bbox.size", -1],
            "filter": filt,
        }
        if max_details:
            info["maxDetails"] = max_details
        if min_elements:
            info["minElements"] = min_elements
        if limit:
            info["limit"] = limit
        if centroids:
            info.update({"centroids": True, "propskeys": list(PROPSKEYS), "props": self.props})
        return idx, info

    def centroid_records(self, idx: np.ndarray) -> bytes:
        """28 bytes per element: 12-byte id (big-endian hex), then <x, y, size, style> LE."""
        cx = (self.lowx[idx] + self.highx[idx]) / 2
        cy = (self.lowy[idx] + self.highy[idx]) / 2
        r = np.where(self.is_point[idx], 0.0, self.size[idx])
        out = bytearray()
        for j, i in enumerate(idx):
            out += binascii.unhexlify(self.elements[i]["id"][:24])
            out += _PACK.pack(float(cx[j]), float(cy[j]), float(r[j]), int(self.prop_id[i]))
        return bytes(out)


def encode_centroid_response(doc: dict, records: bytes, info: dict) -> bytes:
    """large_image's binary layout: <json head>"elements": [\\0<records>\\0]<json tail + _elementQuery>."""
    doc = dict(doc)
    doc["annotation"] = dict(doc["annotation"], elements=[])
    brk = b'"elements": ['
    base = json.dumps(doc, sort_keys=True).encode("utf8").split(brk)
    if len(base) != 2:
        raise ValueError("unexpected annotation document layout")
    tail = base[1].rstrip()
    if not tail.endswith(b"}"):
        raise ValueError("unexpected annotation document layout")
    tail = tail[:-1]  # drop only the outer closing brace (large_image strips all of them)
    return (base[0] + brk + b"\x00" + records + b"\x00" + tail + b', "_elementQuery": '
            + json.dumps(info, sort_keys=True).encode("utf8") + b"}")
