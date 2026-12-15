"""
Map changed files to the Pixels surfaces a PR must regression-test.

Reads `.claude/skills/validate-pr/impact-map.yml` and prints JSON:

    {"mode": "docs_only" | "targeted" | "full", "surfaces": [...],
     "matched_rules": {...}, "unmatched_files": [...], "deploy_vars": {...}}

Usage:
    gh pr diff 254 --name-only | python scripts/validate/impact.py
    python scripts/validate/impact.py --files src/dbx/pixels/lakebase.py apps/dicom-web/app.py
"""

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MAP = REPO_ROOT / ".claude" / "skills" / "validate-pr" / "impact-map.yml"


def _glob_to_regex(pattern: str) -> re.Pattern:
    """Translate a glob where `**` spans directories and `*` stays within one."""
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def matches(path: str, patterns: list) -> bool:
    # Extension patterns ("*.md") match at any depth; other patterns
    # ("requirements*.txt", "Makefile") are anchored at the repo root.
    for p in patterns:
        rx = _glob_to_regex(p)
        if rx.match(path) or (
            p.startswith("*") and "/" not in p and rx.match(path.rsplit("/", 1)[-1])
        ):
            return True
    return False


def analyze(files: list, impact_map: dict) -> dict:
    files = [f.strip() for f in files if f.strip()]
    all_surfaces = list(impact_map["surfaces"])
    smoke = list(impact_map.get("smoke", []))

    if files and all(matches(f, impact_map.get("docs_only", [])) for f in files):
        return {
            "mode": "docs_only",
            "surfaces": [],
            "matched_rules": {},
            "unmatched_files": [],
            "deploy_vars": {},
        }

    full_hits = [f for f in files if matches(f, impact_map.get("full_suite", []))]
    surfaces = set(smoke)
    matched_rules = {}
    deploy_vars = {}
    unmatched = []

    for f in files:
        hit = False
        for rule in impact_map.get("rules", []):
            if matches(f, rule["paths"]):
                hit = True
                surfaces.update(rule.get("surfaces", []))
                deploy_vars.update(rule.get("deploy_vars", {}))
                matched_rules.setdefault(rule["name"], []).append(f)
        if not hit and f not in full_hits and not matches(f, impact_map.get("docs_only", [])):
            unmatched.append(f)

    if full_hits:
        matched_rules["full_suite"] = full_hits
        surfaces = set(all_surfaces)

    # Keep the map's declaration order so reports are stable.
    ordered = [s for s in all_surfaces if s in surfaces]
    return {
        "mode": "full" if full_hits else "targeted",
        "surfaces": ordered,
        "matched_rules": matched_rules,
        "unmatched_files": unmatched,
        "deploy_vars": deploy_vars,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Map changed files to Pixels surfaces")
    parser.add_argument("--files", nargs="*", help="Changed files (default: read stdin)")
    parser.add_argument("--map", default=str(DEFAULT_MAP), help="Path to impact-map.yml")
    args = parser.parse_args()

    files = args.files if args.files is not None else sys.stdin.read().splitlines()
    impact_map = yaml.safe_load(Path(args.map).read_text())
    print(json.dumps(analyze(files, impact_map), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
