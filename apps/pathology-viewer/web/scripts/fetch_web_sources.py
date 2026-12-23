"""Fetch the pinned upstream web-client sources for the pathology viewer build.

HistomicsUI and large_image ship their browser code inside Python wheels that also
require Girder 3. We never install those wheels: we download them (no deps), verify the
sha256 in ``sources.lock.json``, and extract only their ``web_client/`` folders into
``.web-sources/``, which webpack aliases as ``@girder/<plugin>``.

Usage (from apps/pathology-viewer/web):
    python3 scripts/fetch_web_sources.py
"""

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent
LOCK = WEB / "sources.lock.json"
OUT = WEB / ".web-sources"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    lock = json.loads(LOCK.read_text())
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        specs = [f"{w['name']}=={w['version']}" for w in lock["wheels"]]
        subprocess.run(
            [sys.executable, "-m", "pip", "download", "--no-deps", "--only-binary=:all:", "-q", "-d", str(tmp), *specs],
            check=True,
        )
        if OUT.exists():
            shutil.rmtree(OUT)
        OUT.mkdir()
        for w in lock["wheels"]:
            whl = tmp / w["file"]
            if not whl.exists():
                raise SystemExit(f"expected {w['file']} not downloaded")
            got = sha256(whl)
            if got != w["sha256"]:
                raise SystemExit(f"sha256 mismatch for {w['file']}: {got} != {w['sha256']}")
            pkg = w["name"].replace("-", "_")
            prefix = f"{pkg}/web_client/"
            dest = OUT / pkg
            with zipfile.ZipFile(whl) as z:
                members = [m for m in z.namelist() if m.startswith(prefix)]
                if not members:
                    raise SystemExit(f"{w['file']} has no {prefix}")
                for m in members:
                    target = dest / m[len(f"{pkg}/"):]
                    if m.endswith("/"):
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(z.read(m))
            print(f"ok  {w['name']}=={w['version']}  ->  .web-sources/{pkg}/web_client ({len(members)} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
