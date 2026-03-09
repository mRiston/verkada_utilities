import time
import json
from base64 import b64decode
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests

from .io_utils import ensure_dir, normalize_list_response, now_stamp, write_json


@dataclass
class CollectConfig:
    api_key: str
    base_url: str = "https://api.verkada.com"
    token_header: str = "x-verkada-auth"
    output_root: str = "output"
    include_visitors: bool = False
    include_per_user_details: bool = True
    include_group_details: bool = True
    rate_limit_ms: int = 120
    camera_endpoint_candidates: Tuple[str, ...] = (
        "/cameras/v1/devices",
        "/cameras/v1/cameras",
    )
    alarm_keycode_endpoint_candidates: Tuple[str, ...] = (
        "/alarms/v1/sites/{site_id}/keycodes",
        "/alarms/v1/site/{site_id}/keycodes",
        "/alarms/v1/keycodes",
    )
    camera_snapshot_endpoint_candidates: Tuple[str, ...] = (
        "/cameras/v1/footage/thumbnails/latest",
        "/cameras/v1/footage/thumbnails",
        "/cameras/v1/footage/thumbnails/link",
        "/cameras/v1/footage/thumbnails/latest/{camera_id}",
        "/cameras/v1/footage/thumbnails/{camera_id}",
    )
    verbose_camera: bool = False


def _camera_snapshot_cache_path(output_root: str) -> Path:
    return Path(output_root) / "_camera_snapshot_strategy_cache.json"


class VerkadaClient:
    def __init__(self, base_url: str, token_header: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.token_header = token_header
        self.api_key = api_key
        self.session = requests.Session()
        self.token: Optional[str] = None

    def close(self) -> None:
        self.session.close()

    def _abs_url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        if not path.startswith("/"):
            path = f"/{path}"
        return f"{self.base_url}{path}"

    def _get_json(
        self,
        path: str,
        params: Optional[Dict[str, str]] = None,
        allow_404: bool = False,
    ) -> Any:
        headers = {"Accept": "application/json"}
        if self.token:
            headers[self.token_header] = self.token
        url = self._abs_url(path)
        resp = self.session.get(url, headers=headers, params=params, timeout=90)
        if allow_404 and resp.status_code in (400, 404, 405):
            return {"_unsupported": True, "status": resp.status_code, "path": path, "body": (resp.text or "").strip()}
        resp.raise_for_status()
        if not resp.text.strip():
            return None
        return resp.json()

    def _get_response(
        self,
        path: str,
        params: Optional[Dict[str, str]] = None,
        allow_404: bool = False,
    ) -> requests.Response:
        headers = {"Accept": "application/json"}
        if self.token:
            headers[self.token_header] = self.token
        url = self._abs_url(path)
        resp = self.session.get(url, headers=headers, params=params, timeout=90)
        if allow_404 and resp.status_code in (400, 404, 405):
            return resp
        resp.raise_for_status()
        return resp

    def _post_json(self, path: str, headers: Optional[Dict[str, str]] = None, body: Optional[Dict[str, Any]] = None) -> Any:
        url = self._abs_url(path)
        final_headers = headers or {}
        resp = self.session.post(url, headers=final_headers, json=(body or {}), timeout=90)
        resp.raise_for_status()
        if not resp.text.strip():
            return None
        return resp.json()

    def acquire_token(self) -> str:
        token_resp = self._post_json(
            "/token",
            headers={"x-api-key": self.api_key, "Accept": "application/json"},
            body={},
        )
        if isinstance(token_resp, dict):
            for key in ("token", "api_token", "access_token", "jwt"):
                value = token_resp.get(key)
                if isinstance(value, str) and value.strip():
                    self.token = value.strip()
                    return self.token
        if isinstance(token_resp, str) and token_resp.strip():
            self.token = token_resp.strip()
            return self.token
        raise RuntimeError("Could not extract token from /token response.")

    def get_access_users(self, include_visitors: bool) -> Any:
        if include_visitors:
            return self._get_json("/access/v1/access_users", params={"include_visitors": "true"})
        return self._get_json("/access/v1/access_users")

    def get_access_groups(self) -> Any:
        return self._get_json("/access/v1/access_groups")

    def get_doors(self) -> Any:
        return self._get_json("/access/v1/doors")

    def get_access_levels(self) -> Any:
        return self._get_json("/access/v1/door/access_level")

    def get_access_level_detail(self, level_id: str) -> Any:
        return self._get_json(f"/access/v1/door/access_level/{level_id}")

    def get_user_detail(self, user_id: str) -> Any:
        return self._get_json("/access/v1/access_users/user", params={"user_id": user_id})

    def get_group_detail(self, group_id: str) -> Any:
        detail = self._get_json("/access/v1/access_groups/group", params={"group_id": group_id}, allow_404=True)
        if isinstance(detail, dict) and detail.get("_unsupported"):
            detail = self._get_json(f"/access/v1/access_groups/{group_id}", allow_404=True)
        return detail

    def get_first_working_endpoint(self, paths: Sequence[str]) -> Dict[str, Any]:
        failures: List[Dict[str, Any]] = []
        for path in paths:
            try:
                payload = self._get_json(path)
                return {"path": path, "payload": payload, "failures": failures}
            except Exception as exc:
                failures.append({"path": path, "error": str(exc)})
        return {"path": None, "payload": None, "failures": failures}

    def get_first_working_endpoint_for_site(self, paths: Sequence[str], site_id: str) -> Dict[str, Any]:
        failures: List[Dict[str, Any]] = []
        for path_template in paths:
            path = path_template.replace("{site_id}", site_id)
            params = None
            if "{site_id}" not in path_template and "site_id=" not in path_template:
                params = {"site_id": site_id}
            # Try token auth first (normal mode), then x-api-key fallback if forbidden.
            auth_modes: Sequence[str] = ("token", "api_key")
            for auth_mode in auth_modes:
                headers = {"Accept": "application/json"}
                if auth_mode == "token":
                    if self.token:
                        headers[self.token_header] = self.token
                else:
                    headers["x-api-key"] = self.api_key
                url = self._abs_url(path)
                try:
                    resp = self.session.get(url, headers=headers, params=params, timeout=90)
                    if resp.status_code == 403 and auth_mode == "token":
                        failures.append(
                            {
                                "path_template": path_template,
                                "path": path,
                                "params": params,
                                "auth_mode": auth_mode,
                                "error": "forbidden (403)",
                            }
                        )
                        continue
                    if resp.status_code in (400, 404, 405):
                        failures.append(
                            {
                                "path_template": path_template,
                                "path": path,
                                "params": params,
                                "auth_mode": auth_mode,
                                "error": f"unsupported ({resp.status_code})",
                                "detail": (resp.text or "").strip()[:300],
                            }
                        )
                        break
                    resp.raise_for_status()
                    payload = None
                    if resp.text.strip():
                        payload = resp.json()
                    return {
                        "path_template": path_template,
                        "path": path,
                        "params": params,
                        "auth_mode": auth_mode,
                        "payload": payload,
                        "failures": failures,
                    }
                except Exception as exc:
                    failures.append(
                        {
                            "path_template": path_template,
                            "path": path,
                            "params": params,
                            "auth_mode": auth_mode,
                            "error": str(exc),
                        }
                    )
                    # If token mode failed for reasons other than 403, skip api_key fallback
                    # and continue to the next candidate path.
                    break
        return {"path_template": None, "path": None, "params": None, "payload": None, "failures": failures}

    def get_camera_snapshot(
        self,
        camera_id: str,
        paths: Sequence[str],
        assets_folder: Path,
        preferred_attempt: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> Dict[str, Any]:
        failures: List[Dict[str, Any]] = []
        assets_folder.mkdir(parents=True, exist_ok=True)
        valid_resolutions: Tuple[Optional[str], ...] = (None, "low-res", "hi-res")
        attempted_keys = set()
        attempt_plan: List[Tuple[str, str, Dict[str, str], Optional[str], bool]] = []
        preferred_key: Optional[Tuple[str, Optional[str]]] = None

        if isinstance(preferred_attempt, dict):
            preferred_template = preferred_attempt.get("path_template")
            preferred_resolution = preferred_attempt.get("resolution")
            if isinstance(preferred_resolution, str) and not preferred_resolution.strip():
                preferred_resolution = None
            if isinstance(preferred_template, str) and preferred_resolution in valid_resolutions:
                preferred_key = (preferred_template, preferred_resolution)

        for path_template in paths:
            path = path_template.replace("{camera_id}", camera_id)
            for res in valid_resolutions:
                key = (path_template, res)
                params: Dict[str, str] = {}
                if "{camera_id}" not in path_template:
                    params["camera_id"] = camera_id
                if res:
                    params["resolution"] = res
                if "/thumbnails" in path and "latest" not in path:
                    now = int(time.time())
                    params.setdefault("timestamp", str(now))
                    params.setdefault("from", str(max(0, now - 300)))
                    params.setdefault("to", str(now))
                if path.endswith("/thumbnails/link"):
                    # API expects link lifetime seconds in [3600, 604800].
                    params["expiry"] = "7200"

                if preferred_key == key:
                    attempt_plan.insert(0, (path_template, path, params, res, True))
                    attempted_keys.add(key)
                else:
                    attempt_plan.append((path_template, path, params, res, False))

        if verbose and preferred_key:
            print(f"[camera:{camera_id}] cached strategy first path={preferred_key[0]} resolution={preferred_key[1]}")

        for path_template, path, params, res, is_cached_attempt in attempt_plan:
            key = (path_template, res)
            if key in attempted_keys and not is_cached_attempt:
                continue
            attempted_keys.add(key)
            try:
                if verbose:
                    print(f"[camera:{camera_id}] try path={path} params={params}")
                headers = {
                    "Accept": "image/jpeg,application/json,*/*",
                }
                if self.token:
                    headers[self.token_header] = self.token
                resp = self.session.get(self._abs_url(path), headers=headers, params=params, timeout=90)
                if resp.status_code in (400, 404, 405):
                    body_sample = (resp.text or "").strip().replace("\n", " ")[:200]
                    failures.append(
                        {
                            "path_template": path_template,
                            "path": path,
                            "params": params,
                            "resolution": res,
                            "error": f"unsupported ({resp.status_code})",
                            "body_sample": body_sample,
                        }
                    )
                    if verbose:
                        print(f"[camera:{camera_id}] unsupported status={resp.status_code} body={body_sample}")
                    continue
                if resp.status_code == 403:
                    failures.append(
                        {
                            "path_template": path_template,
                            "path": path,
                            "params": params,
                            "resolution": res,
                            "error": "forbidden (403) - camera footage scope may be missing",
                        }
                    )
                    if verbose:
                        print(f"[camera:{camera_id}] forbidden 403")
                    continue
                resp.raise_for_status()

                content_type = (resp.headers.get("content-type") or "").lower()
                if content_type.startswith("image/"):
                    ext = "jpg"
                    if "png" in content_type:
                        ext = "png"
                    elif "webp" in content_type:
                        ext = "webp"
                    rel = f"assets/camera_snapshots/{camera_id}.{ext}"
                    out = assets_folder / f"{camera_id}.{ext}"
                    out.write_bytes(resp.content)
                    if verbose:
                        print(f"[camera:{camera_id}] saved image -> {out}")
                    return {
                        "camera_id": camera_id,
                        "endpoint_template": path_template,
                        "endpoint_path": path,
                        "saved_path": rel,
                        "resolution": res,
                        "used_cached_strategy": is_cached_attempt,
                        "content_type": content_type,
                        "failures": failures,
                    }

                body = resp.text or ""
                data: Any = None
                try:
                    data = resp.json()
                except Exception:
                    data = None

                if isinstance(data, dict):
                    for k in ("thumbnail_base64", "image_base64", "snapshot_base64"):
                        b64 = data.get(k)
                        if isinstance(b64, str) and b64.strip():
                            raw = b64.strip()
                            if "," in raw and raw.split(",", 1)[0].startswith("data:"):
                                raw = raw.split(",", 1)[1]
                            img = b64decode(raw)
                            rel = f"assets/camera_snapshots/{camera_id}.jpg"
                            out = assets_folder / f"{camera_id}.jpg"
                            out.write_bytes(img)
                            if verbose:
                                print(f"[camera:{camera_id}] saved base64 image -> {out}")
                            return {
                                "camera_id": camera_id,
                                "endpoint_template": path_template,
                                "endpoint_path": path,
                                "saved_path": rel,
                                "resolution": res,
                                "used_cached_strategy": is_cached_attempt,
                                "content_type": "image/jpeg(base64)",
                                "failures": failures,
                            }

                    for k in ("thumbnail_url", "snapshot_url", "image_url", "url", "link"):
                        url_val = data.get(k)
                        if not isinstance(url_val, str) or not url_val.strip():
                            continue
                        try:
                            headers2 = {}
                            if self.token:
                                headers2[self.token_header] = self.token
                            iresp = self.session.get(url_val.strip(), headers=headers2, timeout=90)
                            iresp.raise_for_status()
                            ctype = (iresp.headers.get("content-type") or "").lower()
                            if ctype.startswith("image/"):
                                ext = "jpg"
                                if "png" in ctype:
                                    ext = "png"
                                elif "webp" in ctype:
                                    ext = "webp"
                                rel = f"assets/camera_snapshots/{camera_id}.{ext}"
                                out = assets_folder / f"{camera_id}.{ext}"
                                out.write_bytes(iresp.content)
                                if verbose:
                                    print(f"[camera:{camera_id}] saved url image -> {out}")
                                return {
                                    "camera_id": camera_id,
                                    "endpoint_template": path_template,
                                    "endpoint_path": path,
                                    "saved_path": rel,
                                    "resolution": res,
                                    "used_cached_strategy": is_cached_attempt,
                                    "content_type": ctype,
                                    "failures": failures,
                                }
                        except Exception as inner_exc:
                            failures.append(
                                {
                                    "path_template": path_template,
                                    "path": path,
                                    "params": params,
                                    "resolution": res,
                                    "error": f"snapshot url fetch failed: {inner_exc}",
                                }
                            )
                            continue

                failures.append(
                    {
                        "path_template": path_template,
                        "path": path,
                        "params": params,
                        "resolution": res,
                        "error": f"unsupported response (content-type={content_type}, body_sample={body[:120]})",
                    }
                )
                if verbose:
                    print(f"[camera:{camera_id}] unsupported response content_type={content_type}")
            except Exception as exc:
                failures.append(
                    {
                        "path_template": path_template,
                        "path": path,
                        "params": params,
                        "resolution": res,
                        "error": str(exc),
                    }
                )
                if verbose:
                    print(f"[camera:{camera_id}] exception={exc}")
        return {
            "camera_id": camera_id,
            "endpoint_template": None,
            "endpoint_path": None,
            "saved_path": None,
            "resolution": None,
            "used_cached_strategy": False,
            "failures": failures,
        }


def _collect_cameras_block(
    client: VerkadaClient,
    config: CollectConfig,
    raw_folder: Path,
    assets_folder: Path,
    doors_list: List[Dict[str, Any]],
    snapshot_cache_path: Optional[Path] = None,
) -> Dict[str, Any]:
    if snapshot_cache_path is None:
        snapshot_cache_path = _camera_snapshot_cache_path(config.output_root)
    snapshot_cache_obj = {}
    try:
        if snapshot_cache_path.exists():
            snapshot_cache_obj = json.loads(snapshot_cache_path.read_text(encoding="utf-8"))
            if not isinstance(snapshot_cache_obj, dict):
                snapshot_cache_obj = {}
    except Exception:
        snapshot_cache_obj = {}

    cache_entries_before = len(snapshot_cache_obj)
    cache_hits = 0
    cache_hit_success = 0
    cache_invalidated = 0
    cache_miss = 0
    cache_fallback = 0

    print("Collecting cameras...")
    if config.verbose_camera:
        print(f"[camera] inventory candidates={list(config.camera_endpoint_candidates)}")
    cameras = client.get_first_working_endpoint(config.camera_endpoint_candidates)
    write_json(raw_folder / "cameras.json", cameras)
    if config.verbose_camera:
        print(f"[camera] inventory selected_path={cameras.get('path') if isinstance(cameras, dict) else None}")
        for f in (cameras.get("failures", []) if isinstance(cameras, dict) else []):
            print(f"[camera] inventory failure path={f.get('path')} error={f.get('error')}")

    print("Collecting camera snapshots...")
    camera_payload = cameras.get("payload") if isinstance(cameras, dict) else cameras
    camera_list = normalize_list_response(camera_payload, ("cameras", "devices", "items", "results", "data"))
    camera_ids: Dict[str, Dict[str, str]] = {}
    camera_ids_from_inventory = 0
    camera_ids_from_doors = 0

    for cam in camera_list:
        if not isinstance(cam, dict):
            continue
        cid = None
        for key in ("camera_id", "device_id", "id"):
            value = cam.get(key)
            if isinstance(value, str) and value.strip():
                cid = value.strip()
                break
        if not cid:
            continue
        if cid not in camera_ids:
            camera_ids_from_inventory += 1
        camera_ids[cid] = {
            "camera_name": str(cam.get("name") or cam.get("camera_name") or cam.get("device_name") or cid),
        }

    for door in doors_list:
        if not isinstance(door, dict):
            continue
        cinfo = door.get("camera_info")
        if not isinstance(cinfo, dict):
            continue
        for key in ("inside_camera_id", "outside_camera_id", "intercom_camera_id"):
            value = cinfo.get(key)
            if isinstance(value, str) and value.strip():
                cid = value.strip()
                if cid not in camera_ids:
                    camera_ids_from_doors += 1
                camera_ids.setdefault(cid, {"camera_name": cid})

    snapshots: List[Dict[str, Any]] = []
    snapshot_success = 0
    snapshot_fail = 0
    status_counts: Dict[str, int] = {}
    for camera_id, meta in sorted(camera_ids.items()):
        if config.verbose_camera:
            print(f"[camera:{camera_id}] snapshot attempt start name={meta.get('camera_name')}")
        preferred_attempt = None
        if isinstance(snapshot_cache_obj.get(camera_id), dict):
            preferred_attempt = snapshot_cache_obj.get(camera_id)
            cache_hits += 1
        else:
            cache_miss += 1

        result = client.get_camera_snapshot(
            camera_id=camera_id,
            paths=config.camera_snapshot_endpoint_candidates,
            assets_folder=assets_folder,
            preferred_attempt=preferred_attempt,
            verbose=config.verbose_camera,
        )
        saved_path = result.get("saved_path")
        if isinstance(saved_path, str) and saved_path.strip():
            snapshot_success += 1
            snapshot_cache_obj[camera_id] = {
                "path_template": result.get("endpoint_template"),
                "resolution": result.get("resolution") if isinstance(result.get("resolution"), str) else "",
                "updated_at": int(time.time()),
            }
            if result.get("used_cached_strategy"):
                cache_hit_success += 1
            elif preferred_attempt:
                cache_fallback += 1
        else:
            snapshot_fail += 1
            if preferred_attempt and camera_id in snapshot_cache_obj:
                del snapshot_cache_obj[camera_id]
                cache_invalidated += 1

        # Roll up last-attempt failure statuses to speed debugging.
        for f in result.get("failures", []) or []:
            if not isinstance(f, dict):
                continue
            err = str(f.get("error") or "")
            if "403" in err:
                status_counts["403"] = status_counts.get("403", 0) + 1
            elif "404" in err:
                status_counts["404"] = status_counts.get("404", 0) + 1
            elif "405" in err:
                status_counts["405"] = status_counts.get("405", 0) + 1
            elif "500" in err:
                status_counts["500"] = status_counts.get("500", 0) + 1
            elif err:
                status_counts["other"] = status_counts.get("other", 0) + 1

        snapshots.append(
            {
                "camera_id": camera_id,
                "camera_name": meta.get("camera_name"),
                "saved_path": saved_path,
                "endpoint_path": result.get("endpoint_path"),
                "endpoint_template": result.get("endpoint_template"),
                "resolution": result.get("resolution"),
                "content_type": result.get("content_type"),
                "used_cached_strategy": bool(result.get("used_cached_strategy")),
                "failures": result.get("failures", []),
            }
        )
        if config.verbose_camera:
            print(
                f"[camera:{camera_id}] done saved_path={result.get('saved_path')} endpoint={result.get('endpoint_path')}"
            )
        time.sleep(config.rate_limit_ms / 1000.0)
    write_json(raw_folder / "camera_snapshots.json", snapshots)

    summary = {
        "inventory_endpoint_path": cameras.get("path") if isinstance(cameras, dict) else None,
        "inventory_failures": cameras.get("failures") if isinstance(cameras, dict) else [],
        "camera_ids_total": len(camera_ids),
        "camera_ids_from_inventory": camera_ids_from_inventory,
        "camera_ids_from_doors": camera_ids_from_doors,
        "snapshot_success_count": snapshot_success,
        "snapshot_failure_count": snapshot_fail,
        "snapshot_failure_status_counts": status_counts,
        "snapshot_assets_folder": str(assets_folder),
    }
    write_json(raw_folder / "camera_diagnostics_summary.json", summary)
    if config.verbose_camera:
        print(f"[camera] summary={summary}")

    try:
        snapshot_cache_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_cache_path.write_text(json.dumps(snapshot_cache_obj, indent=2, sort_keys=True), encoding="utf-8")
    except Exception:
        pass

    summary["snapshot_strategy_cache_path"] = str(snapshot_cache_path)
    summary["snapshot_strategy_cache_entries_before"] = cache_entries_before
    summary["snapshot_strategy_cache_entries_after"] = len(snapshot_cache_obj)
    summary["snapshot_strategy_cache_hits"] = cache_hits
    summary["snapshot_strategy_cache_hit_success"] = cache_hit_success
    summary["snapshot_strategy_cache_miss"] = cache_miss
    summary["snapshot_strategy_cache_fallback"] = cache_fallback
    summary["snapshot_strategy_cache_invalidated"] = cache_invalidated
    write_json(raw_folder / "camera_diagnostics_summary.json", summary)
    return summary


def collect_run(config: CollectConfig) -> Path:
    run_folder = Path(config.output_root) / now_stamp()
    raw_folder = run_folder / "raw"
    assets_folder = run_folder / "assets" / "camera_snapshots"
    ensure_dir(raw_folder)
    ensure_dir(assets_folder)

    client = VerkadaClient(
        base_url=config.base_url,
        token_header=config.token_header,
        api_key=config.api_key,
    )
    try:
        print("Acquiring token...")
        client.acquire_token()

        print("Collecting access users...")
        users_raw = client.get_access_users(include_visitors=config.include_visitors)
        write_json(raw_folder / "access_users.json", users_raw)
        users_list = normalize_list_response(users_raw, ("access_members", "users", "items", "results", "data"))

        print("Collecting access groups...")
        groups_raw = client.get_access_groups()
        write_json(raw_folder / "access_groups.json", groups_raw)
        groups_list = normalize_list_response(groups_raw, ("access_groups", "groups", "items", "results", "data"))

        print("Collecting doors...")
        doors_raw = client.get_doors()
        write_json(raw_folder / "doors.json", doors_raw)
        doors_list = normalize_list_response(doors_raw, ("doors", "items", "results", "data"))

        print("Collecting access levels...")
        levels_raw = client.get_access_levels()
        write_json(raw_folder / "access_levels.json", levels_raw)
        levels_list = normalize_list_response(levels_raw, ("access_levels", "levels", "items", "results", "data"))

        print("Collecting access level details...")
        level_details_rows: List[Dict[str, Any]] = []
        level_detail_errors: List[Dict[str, Any]] = []
        for level in levels_list:
            if not isinstance(level, dict):
                continue
            level_id = None
            for key in ("access_level_id", "id", "level_id", "accessLevelId"):
                value = level.get(key)
                if isinstance(value, str) and value.strip():
                    level_id = value.strip()
                    break
            if not level_id:
                continue
            try:
                detail = client.get_access_level_detail(level_id)
                level_details_rows.append({"access_level_id": level_id, "detail": detail})
            except Exception as exc:
                level_details_rows.append({"access_level_id": level_id, "detail": None})
                level_detail_errors.append({"access_level_id": level_id, "error": str(exc)})
            time.sleep(config.rate_limit_ms / 1000.0)
        write_json(raw_folder / "access_level_details_by_id.json", level_details_rows)
        if level_detail_errors:
            write_json(raw_folder / "_errors_access_level_details.json", level_detail_errors)

        if config.include_per_user_details:
            print("Collecting user details...")
            detail_rows: List[Dict[str, Any]] = []
            errors: List[Dict[str, Any]] = []
            for user in users_list:
                if not isinstance(user, dict):
                    continue
                user_id = None
                for key in ("user_id", "id", "userId"):
                    value = user.get(key)
                    if isinstance(value, str) and value.strip():
                        user_id = value.strip()
                        break
                if not user_id:
                    continue
                try:
                    detail = client.get_user_detail(user_id)
                    detail_rows.append({"user_id": user_id, "detail": detail})
                except Exception as exc:
                    detail_rows.append({"user_id": user_id, "detail": None})
                    errors.append({"user_id": user_id, "error": str(exc)})
                time.sleep(config.rate_limit_ms / 1000.0)
            write_json(raw_folder / "user_details_by_id.json", detail_rows)
            if errors:
                write_json(raw_folder / "_errors_user_details.json", errors)

        if config.include_group_details:
            print("Collecting group details...")
            detail_rows = []
            errors = []
            for group in groups_list:
                if not isinstance(group, dict):
                    continue
                group_id = None
                for key in ("group_id", "id", "groupId"):
                    value = group.get(key)
                    if isinstance(value, str) and value.strip():
                        group_id = value.strip()
                        break
                if not group_id:
                    continue
                try:
                    detail = client.get_group_detail(group_id)
                    detail_rows.append({"group_id": group_id, "detail": detail})
                    if isinstance(detail, dict) and detail.get("_unsupported"):
                        errors.append({"group_id": group_id, "error": "unsupported endpoint", "detail": detail})
                except Exception as exc:
                    errors.append({"group_id": group_id, "error": str(exc)})
                time.sleep(config.rate_limit_ms / 1000.0)
            write_json(raw_folder / "access_group_details_by_id.json", detail_rows)
            if errors:
                write_json(raw_folder / "_errors_group_details.json", errors)

        camera_summary = _collect_cameras_block(
            client=client,
            config=config,
            raw_folder=raw_folder,
            assets_folder=assets_folder,
            doors_list=doors_list,
            snapshot_cache_path=_camera_snapshot_cache_path(config.output_root),
        )

        print("Collecting alarms keycodes by site...")
        site_id_to_name: Dict[str, str] = {}
        for door in doors_list:
            if not isinstance(door, dict):
                continue
            site = door.get("site")
            if not isinstance(site, dict):
                continue
            site_id = site.get("site_id") or site.get("id")
            site_name = site.get("name") or "Unknown Site"
            if isinstance(site_id, str) and site_id.strip():
                site_id_to_name[site_id.strip()] = str(site_name)

        keycodes_by_site: List[Dict[str, Any]] = []
        keycode_errors: List[Dict[str, Any]] = []
        for site_id, site_name in sorted(site_id_to_name.items()):
            result = client.get_first_working_endpoint_for_site(config.alarm_keycode_endpoint_candidates, site_id)
            keycodes_by_site.append(
                {
                    "site_id": site_id,
                    "site_name": site_name,
                    "endpoint_path": result.get("path"),
                    "endpoint_template": result.get("path_template"),
                    "payload": result.get("payload"),
                    "failures": result.get("failures", []),
                }
            )
            if result.get("path") is None:
                keycode_errors.append({"site_id": site_id, "site_name": site_name, "failures": result.get("failures", [])})
            time.sleep(config.rate_limit_ms / 1000.0)
        write_json(raw_folder / "alarm_keycodes_by_site.json", keycodes_by_site)
        if keycode_errors:
            write_json(raw_folder / "_errors_alarm_keycodes.json", keycode_errors)

        metadata = {
            "base_url": config.base_url,
            "token_header": config.token_header,
            "include_visitors": config.include_visitors,
            "include_per_user_details": config.include_per_user_details,
            "include_group_details": config.include_group_details,
            "camera_endpoint_candidates": list(config.camera_endpoint_candidates),
            "alarm_keycode_endpoint_candidates": list(config.alarm_keycode_endpoint_candidates),
            "camera_snapshot_endpoint_candidates": list(config.camera_snapshot_endpoint_candidates),
            "camera_summary": camera_summary,
        }
        write_json(raw_folder / "_run_metadata.json", metadata)
    finally:
        client.close()

    return run_folder


def collect_cameras_run(config: CollectConfig) -> Path:
    run_folder = Path(config.output_root) / now_stamp()
    raw_folder = run_folder / "raw"
    assets_folder = run_folder / "assets" / "camera_snapshots"
    ensure_dir(raw_folder)
    ensure_dir(assets_folder)

    client = VerkadaClient(
        base_url=config.base_url,
        token_header=config.token_header,
        api_key=config.api_key,
    )
    try:
        print("Acquiring token...")
        client.acquire_token()

        print("Collecting doors (for camera fallback mapping)...")
        doors_list: List[Dict[str, Any]] = []
        try:
            doors_raw = client.get_doors()
            write_json(raw_folder / "doors.json", doors_raw)
            doors_list = normalize_list_response(doors_raw, ("doors", "items", "results", "data"))
        except Exception as exc:
            write_json(raw_folder / "_errors_doors_camera_mode.json", {"error": str(exc)})

        camera_summary = _collect_cameras_block(
            client=client,
            config=config,
            raw_folder=raw_folder,
            assets_folder=assets_folder,
            doors_list=doors_list,
            snapshot_cache_path=_camera_snapshot_cache_path(config.output_root),
        )

        metadata = {
            "mode": "cameras_only",
            "base_url": config.base_url,
            "token_header": config.token_header,
            "camera_endpoint_candidates": list(config.camera_endpoint_candidates),
            "camera_snapshot_endpoint_candidates": list(config.camera_snapshot_endpoint_candidates),
            "camera_summary": camera_summary,
        }
        write_json(raw_folder / "_run_metadata.json", metadata)
    finally:
        client.close()

    return run_folder
