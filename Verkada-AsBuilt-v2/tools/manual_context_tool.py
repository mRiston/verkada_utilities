#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import yaml


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg"}


def _read_yaml(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError("YAML root must be a mapping")
    return data


def _normalize_text(value: Any) -> str:
    return str(value or "").strip()


def _normalize_paths(raw: Any) -> List[str]:
    out: List[str] = []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return out
    for item in raw:
        path = _normalize_text(item)
        if path:
            out.append(path)
    return out


def _check_image_paths(paths: List[str]) -> List[str]:
    errors: List[str] = []
    for p in paths:
        ext = Path(p).suffix.lower()
        if ext and ext not in IMAGE_EXTENSIONS:
            errors.append(f"unsupported image extension: {p}")
        if not Path(p).exists():
            errors.append(f"image path not found: {p}")
    return errors


def _normalize(data: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    errors: List[str] = []
    normalized: Dict[str, Any] = {"sites": []}
    sites = data.get("sites")
    if not isinstance(sites, list):
        return normalized, ["'sites' must be a list"]

    for idx, site in enumerate(sites, start=1):
        if not isinstance(site, dict):
            errors.append(f"sites[{idx}] must be a mapping")
            continue
        site_name = _normalize_text(site.get("site_name"))
        if not site_name:
            errors.append(f"sites[{idx}] missing site_name")
            continue

        site_out: Dict[str, Any] = {
            "site_name": site_name,
            "comments": [_normalize_text(c) for c in (site.get("comments") or []) if _normalize_text(c)],
            "floorplans": [],
            "doors": [],
            "cameras": [],
        }

        for f_idx, floor in enumerate(site.get("floorplans") or [], start=1):
            if not isinstance(floor, dict):
                errors.append(f"{site_name} floorplans[{f_idx}] must be a mapping")
                continue
            image_path = _normalize_text(floor.get("image_path"))
            if image_path:
                errors.extend(_check_image_paths([image_path]))
            site_out["floorplans"].append(
                {
                    "name": _normalize_text(floor.get("name")),
                    "image_path": image_path,
                    "notes": _normalize_text(floor.get("notes")),
                }
            )

        for d_idx, door in enumerate(site.get("doors") or [], start=1):
            if not isinstance(door, dict):
                errors.append(f"{site_name} doors[{d_idx}] must be a mapping")
                continue
            image_paths = _normalize_paths(door.get("image_paths"))
            errors.extend(_check_image_paths(image_paths))
            site_out["doors"].append(
                {
                    "door_name": _normalize_text(door.get("door_name")),
                    "door_id": _normalize_text(door.get("door_id")),
                    "placement_notes": _normalize_text(door.get("placement_notes")),
                    "switch_name": _normalize_text(door.get("switch_name")),
                    "switch_port": _normalize_text(door.get("switch_port")),
                    "image_paths": image_paths,
                    "comments": _normalize_text(door.get("comments")),
                }
            )

        for c_idx, camera in enumerate(site.get("cameras") or [], start=1):
            if not isinstance(camera, dict):
                errors.append(f"{site_name} cameras[{c_idx}] must be a mapping")
                continue
            image_paths = _normalize_paths(camera.get("image_paths"))
            errors.extend(_check_image_paths(image_paths))
            site_out["cameras"].append(
                {
                    "camera_name": _normalize_text(camera.get("camera_name")),
                    "camera_id": _normalize_text(camera.get("camera_id")),
                    "camera_serial": _normalize_text(camera.get("camera_serial")),
                    "placement_notes": _normalize_text(camera.get("placement_notes")),
                    "switch_name": _normalize_text(camera.get("switch_name")),
                    "switch_port": _normalize_text(camera.get("switch_port")),
                    "image_paths": image_paths,
                    "comments": _normalize_text(camera.get("comments")),
                }
            )

        normalized["sites"].append(site_out)

    return normalized, errors


def _cmd_init(root: Path) -> None:
    src = root / "manual_context.yaml.example"
    dst = root / "manual_context.yaml"
    if dst.exists():
        print(f"Already exists: {dst}")
        return
    if not src.exists():
        raise FileNotFoundError(f"Template not found: {src}")
    dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"Created: {dst}")


def _cmd_validate(file_path: Path) -> int:
    normalized, errors = _normalize(_read_yaml(file_path))
    print(f"Sites parsed: {len(normalized.get('sites', []))}")
    if errors:
        print("Validation errors:")
        for err in errors:
            print(f"- {err}")
        return 2
    print("Validation passed.")
    return 0


def _cmd_build(file_path: Path, out_file: Path) -> int:
    normalized, errors = _normalize(_read_yaml(file_path))
    if errors:
        print("Validation errors:")
        for err in errors:
            print(f"- {err}")
        return 2
    out_file.write_text(json.dumps(normalized, indent=2), encoding="utf-8")
    print(f"Wrote normalized context: {out_file}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage manual physical-context metadata for Verkada AsBuilt reports.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create manual_context.yaml from template")
    p_init.add_argument("--root", default=".", help="Project root path")

    p_validate = sub.add_parser("validate", help="Validate manual context YAML")
    p_validate.add_argument("--file", default="manual_context.yaml", help="Path to context YAML")

    p_build = sub.add_parser("build", help="Validate and write normalized JSON")
    p_build.add_argument("--file", default="manual_context.yaml", help="Path to context YAML")
    p_build.add_argument("--out", default="manual_context.normalized.json", help="Output JSON path")

    args = parser.parse_args()
    if args.command == "init":
        _cmd_init(Path(args.root))
        return 0
    if args.command == "validate":
        return _cmd_validate(Path(args.file))
    if args.command == "build":
        return _cmd_build(Path(args.file), Path(args.out))
    raise RuntimeError(f"unsupported command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
