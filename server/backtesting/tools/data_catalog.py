"""Inventory the backtesting data sources declared in configs/data_catalog.json."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[3]  # repo root
DEFAULT_CATALOG = Path(__file__).resolve().parents[1] / "configs" / "data_catalog.json"


def _matches_detector(path: Path, detector: str) -> bool:
    if detector == "gamma_cache_directory":
        return path.is_dir() and any(path.glob("*.json.gz"))
    if detector == "chainlink_archive":
        return (path.is_file() and path.suffix == ".zip") or (
            path.is_dir() and any(path.glob("*usd_*.parquet"))
        )
    if detector == "chainlink_rtds_log":
        return path.is_file()
    try:
        value = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if detector == "pendulumflow_native_hour":
        return value.get("kind") == "pendulumflow_native_hour_subset" and value.get("complete") is True and ".partial" not in str(path)
    if detector == "pendulumflow_dataset":
        return all(key in value for key in ("markets", "events_sha256"))
    if detector == "pmdata_dataset":
        return value.get("provider") == "PMData" and "files" in value
    if detector == "research_manifest":
        return "features" in value and "counts" in value
    if detector == "unified_reference_manifest":
        return value.get("kind") == "unified_chainlink_reference"
    raise ValueError(f"Unknown catalog detector: {detector}")


def inventory(catalog_path: Path = DEFAULT_CATALOG) -> dict[str, Any]:
    catalog = json.loads(catalog_path.read_text())
    if catalog.get("format_version") != 1:
        raise ValueError("Unsupported data catalog version")
    sources = []
    for source in catalog["sources"]:
        matched: set[Path] = set()
        for pattern in source["patterns"]:
            for path in ROOT.glob(pattern):
                if _matches_detector(path, source["detector"]):
                    matched.add(path)
        for raw_path in source.get("paths", []):
            path = Path(raw_path).expanduser()
            if _matches_detector(path, source["detector"]):
                matched.add(path)
        artifacts = []
        for path in sorted(matched):
            try:
                artifacts.append(str(path.relative_to(ROOT)))
            except ValueError:
                artifacts.append(str(path))
        sources.append(
            {
                **source,
                "status": "available" if matched else "missing",
                "artifacts": artifacts,
            }
        )
    return {"format_version": 1, "catalog": str(catalog_path), "sources": sources}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--json-out", type=Path)
    args = parser.parse_args()
    result = inventory(args.catalog)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(result, indent=2) + "\n")
    for source in result["sources"]:
        print(
            f"{source['id']}: {source['status']} "
            f"({len(source['artifacts'])} artifact(s))"
        )


if __name__ == "__main__":
    main()
