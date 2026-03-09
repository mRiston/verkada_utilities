import csv
import datetime as dt
import re
import struct
import zipfile
from itertools import count
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, DefaultDict, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .io_utils import ensure_dir, first_non_empty_str, normalize_list_response, read_json


WEEKDAY_ORDER = {"MO": 1, "TU": 2, "WE": 3, "TH": 4, "FR": 5, "SA": 6, "SU": 7}


@dataclass
class DoorInfo:
    door_id: str
    door_name: str
    site_id: str
    site_name: str
    timezone: str


@dataclass
class AccessLevelInfo:
    level_id: str
    level_name: str
    door_ids: List[str]
    group_ids: Set[str]
    schedule_text: str


def _safe_list(obj: Any) -> List[Any]:
    if obj is None:
        return []
    if isinstance(obj, list):
        return obj
    return [obj]


def _slug(value: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (value or "").strip().lower())
    return s.strip("-") or "unknown-site"


def _as_path_payload(obj: Any) -> Any:
    if isinstance(obj, dict) and "payload" in obj:
        return obj.get("payload")
    return obj


def _schedule_from_events(events: Sequence[Any]) -> str:
    rows: List[Tuple[int, str, str, str]] = []
    for item in events:
        if not isinstance(item, dict):
            continue
        day = first_non_empty_str(item, ("weekday", "day", "dow")) or "??"
        start = first_non_empty_str(item, ("start_time", "start", "from")) or "??"
        end = first_non_empty_str(item, ("end_time", "end", "to")) or "??"
        rows.append((WEEKDAY_ORDER.get(day, 99), day, start, end))
    rows.sort(key=lambda x: (x[0], x[2], x[3]))
    if not rows:
        return "Always/Unknown"
    return "; ".join(f"{day} {start}-{end}" for _, day, start, end in rows)


def _extract_group_ids(obj: Any) -> Set[str]:
    out: Set[str] = set()
    for item in _safe_list(obj):
        if isinstance(item, str) and item.strip():
            out.add(item.strip())
        elif isinstance(item, dict):
            gid = first_non_empty_str(item, ("group_id", "id", "groupId"))
            if gid:
                out.add(gid)
    return out


def _normalize_group_tokens_from_level(level_obj: Dict[str, Any]) -> List[str]:
    raw = None
    for key in ("access_groups", "group_ids", "access_group_ids", "groups"):
        if key in level_obj:
            raw = level_obj.get(key)
            break
    if raw is None:
        return []

    out: List[str] = []
    for item in _safe_list(raw):
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, dict):
            gid = first_non_empty_str(item, ("group_id", "id", "groupId"))
            if gid:
                out.append(gid)
                continue
            name = first_non_empty_str(item, ("name", "group_name", "groupName"))
            if name:
                out.append(name)
    return out


def _resolve_group_ids(tokens: Sequence[str], group_id_by_name: Dict[str, str]) -> Set[str]:
    out: Set[str] = set()
    for token in tokens:
        t = (token or "").strip()
        if not t:
            continue
        if re.match(r"^[0-9a-fA-F-]{36}$", t):
            out.add(t)
        else:
            gid = group_id_by_name.get(t)
            if gid:
                out.add(gid)
    return out


def _extract_door_ids(obj: Any) -> List[str]:
    out: List[str] = []
    for item in _safe_list(obj):
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, dict):
            did = first_non_empty_str(item, ("door_id", "id", "doorId"))
            if did:
                out.append(did)
    return out


def _extract_user_ids(obj: Any) -> Set[str]:
    out: Set[str] = set()
    for item in _safe_list(obj):
        if isinstance(item, str) and item.strip():
            out.add(item.strip())
        elif isinstance(item, dict):
            uid = first_non_empty_str(item, ("user_id", "id", "userId"))
            if uid:
                out.add(uid)
    return out


def _extract_user_groups_from_user_detail(detail: Any) -> Set[str]:
    if not isinstance(detail, dict):
        return set()
    return _extract_group_ids(detail.get("access_groups"))


def _extract_child_group_ids(group_detail: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    candidate_keys = (
        "group_ids",
        "groups",
        "child_groups",
        "children",
        "member_groups",
        "member_group_ids",
        "included_groups",
        "nested_groups",
        "subgroups",
        "access_groups",
    )
    for key in candidate_keys:
        if key not in group_detail:
            continue
        for item in _safe_list(group_detail.get(key)):
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
            elif isinstance(item, dict):
                gid = first_non_empty_str(item, ("group_id", "id", "groupId", "member_group_id"))
                if gid:
                    out.append(gid)
    members = group_detail.get("members")
    for item in _safe_list(members):
        if not isinstance(item, dict):
            continue
        member_type = (first_non_empty_str(item, ("type", "member_type", "memberType")) or "").lower()
        if member_type and member_type not in {"group", "access_group"}:
            continue
        gid = first_non_empty_str(item, ("member_group_id", "group_id", "id", "groupId"))
        if gid:
            out.append(gid)
    return out


def _build_group_parent_edges(
    group_details_by_id: Dict[str, Any],
    group_id_by_name: Dict[str, str],
    known_group_ids: Set[str],
    overrides_obj: Any,
) -> Dict[str, Set[str]]:
    parent_by_child: Dict[str, Set[str]] = {}

    for parent_gid, detail in group_details_by_id.items():
        if not isinstance(detail, dict):
            continue
        for child_token in _extract_child_group_ids(detail):
            child_gid = child_token if child_token in known_group_ids else group_id_by_name.get(child_token)
            if not child_gid or child_gid == parent_gid:
                continue
            parent_by_child.setdefault(child_gid, set()).add(parent_gid)

    def resolve_gid(token: Any) -> Optional[str]:
        if not isinstance(token, str):
            return None
        t = token.strip()
        if not t:
            return None
        if t in known_group_ids:
            return t
        return group_id_by_name.get(t)

    def add_edge(child_token: Any, parent_token: Any) -> None:
        child = resolve_gid(child_token)
        parent = resolve_gid(parent_token)
        if child and parent and child != parent:
            parent_by_child.setdefault(child, set()).add(parent)

    if isinstance(overrides_obj, dict):
        if "parent_to_children" in overrides_obj or "child_to_parents" in overrides_obj:
            p2c = overrides_obj.get("parent_to_children")
            if isinstance(p2c, dict):
                for parent_token, children in p2c.items():
                    for child_token in _safe_list(children):
                        add_edge(child_token, parent_token)
            c2p = overrides_obj.get("child_to_parents")
            if isinstance(c2p, dict):
                for child_token, parents in c2p.items():
                    for parent_token in _safe_list(parents):
                        add_edge(child_token, parent_token)
        else:
            for parent_token, children in overrides_obj.items():
                for child_token in _safe_list(children):
                    add_edge(child_token, parent_token)

    return parent_by_child


def _expand_groups_with_ancestors(group_ids: Set[str], parent_by_child: Dict[str, Set[str]]) -> Set[str]:
    if not group_ids or not parent_by_child:
        return set(group_ids)
    out = set(group_ids)
    stack = list(group_ids)
    while stack:
        gid = stack.pop()
        for parent in parent_by_child.get(gid, set()):
            if parent in out:
                continue
            out.add(parent)
            stack.append(parent)
    return out


def _extract_user_site_pins(detail: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not isinstance(detail, dict):
        return out

    # Most common field in observed payloads.
    entry_code = first_non_empty_str(detail, ("entry_code", "pin", "alarm_pin"))
    if entry_code:
        out["All Sites"] = entry_code

    for key in ("site_entry_codes", "site_pins", "alarm_site_pins", "alarm_codes"):
        rows = detail.get(key)
        for row in _safe_list(rows):
            if not isinstance(row, dict):
                continue
            site_name = first_non_empty_str(row, ("site_name", "site", "name")) or "Unknown Site"
            pin = first_non_empty_str(row, ("entry_code", "pin", "code", "alarm_pin"))
            if pin:
                out[site_name] = pin
    return out


def _build_user_pin_rows(
    user_name: str,
    user_id: str,
    detail: Any,
    associated_sites: Set[str],
    excluded_sites: Optional[Set[str]] = None,
) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    if not isinstance(detail, dict):
        return rows
    excluded_sites = excluded_sites or set()

    explicit_site_rows: List[Tuple[str, str]] = []
    for key in ("site_entry_codes", "site_pins", "alarm_site_pins", "alarm_codes"):
        for item in _safe_list(detail.get(key)):
            if not isinstance(item, dict):
                continue
            site_name = first_non_empty_str(item, ("site_name", "site", "name")) or "Unknown Site"
            pin = first_non_empty_str(item, ("entry_code", "pin", "code", "alarm_pin"))
            if pin:
                explicit_site_rows.append((site_name, pin))

    for site_name, pin in explicit_site_rows:
        rows.append(
            {
                "user_name": user_name,
                "user_id": user_id,
                "site_name": site_name,
                "pin_code": pin,
                "pin_source": "explicit_site_pin",
            }
        )

    entry_code = first_non_empty_str(detail, ("entry_code", "pin", "alarm_pin"))
    if entry_code:
        if associated_sites:
            for site_name in sorted(associated_sites):
                if site_name in excluded_sites:
                    continue
                rows.append(
                    {
                        "user_name": user_name,
                        "user_id": user_id,
                        "site_name": site_name,
                        "pin_code": entry_code,
                        "pin_source": "inferred_from_entry_code",
                    }
                )
        else:
            rows.append(
                {
                    "user_name": user_name,
                    "user_id": user_id,
                    "site_name": "Unknown Site",
                    "pin_code": entry_code,
                    "pin_source": "entry_code_no_site_context",
                }
            )

    unique: Dict[Tuple[str, str, str, str, str], Dict[str, str]] = {}
    for row in rows:
        key = (row["user_name"], row["user_id"], row["site_name"], row["pin_code"], row["pin_source"])
        unique[key] = row
    return list(unique.values())


def _flatten_candidate_records(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("keycodes", "users", "items", "results", "data", "entries"):
            value = payload.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
    return []


def _parse_alarm_keycode_rows(site_obj: Dict[str, Any]) -> List[Dict[str, str]]:
    site_name = str(site_obj.get("site_name") or "Unknown Site")
    site_id = str(site_obj.get("site_id") or "")
    endpoint_path = str(site_obj.get("endpoint_path") or "")
    payload = site_obj.get("payload")

    rows: List[Dict[str, str]] = []
    for item in _flatten_candidate_records(payload):
        user_obj = item.get("user") if isinstance(item.get("user"), dict) else {}
        user_id = first_non_empty_str(item, ("user_id", "access_user_id", "member_id")) or first_non_empty_str(
            user_obj, ("user_id", "id", "userId")
        )
        user_name = first_non_empty_str(item, ("user_name", "full_name", "name")) or first_non_empty_str(
            user_obj, ("full_name", "name", "user_name")
        )
        keycode = first_non_empty_str(item, ("keycode", "code", "entry_code", "pin", "alarm_pin")) or ""
        status = first_non_empty_str(item, ("status", "state")) or ""

        part_raw = item.get("partitions")
        if part_raw is None:
            for key in ("partition", "partition_names", "partitions_to_arm_disarm", "arm_disarm_partitions"):
                if key in item:
                    part_raw = item.get(key)
                    break

        partition_values: List[str] = []
        for p in _safe_list(part_raw):
            if isinstance(p, str) and p.strip():
                partition_values.append(p.strip())
            elif isinstance(p, dict):
                pname = first_non_empty_str(p, ("name", "partition_name", "partition"))
                if pname:
                    partition_values.append(pname)
        partitions = ", ".join(partition_values)

        if not user_id and not user_name:
            continue
        rows.append(
            {
                "site_name": site_name,
                "site_id": site_id,
                "user_name": user_name or "",
                "user_id": user_id or "",
                "partitions": partitions,
                "keycode": keycode,
                "status": status,
                "keycode_masked": "yes" if keycode and set(keycode) == {"*"} else "no",
                "source_endpoint": endpoint_path,
            }
        )

    return rows


def _extract_site_address(site_obj: Any, fallback_obj: Any = None) -> str:
    def _from_obj(obj: Any) -> str:
        if not isinstance(obj, dict):
            return ""
        direct = first_non_empty_str(
            obj,
            (
                "address",
                "site_address",
                "full_address",
                "formatted_address",
                "address_string",
            ),
        )
        if direct:
            return direct

        line1 = first_non_empty_str(obj, ("address_line1", "line1", "street", "street_1", "street1")) or ""
        line2 = first_non_empty_str(obj, ("address_line2", "line2", "street_2", "street2")) or ""
        city = first_non_empty_str(obj, ("city",)) or ""
        state = first_non_empty_str(obj, ("state", "region", "province")) or ""
        postal = first_non_empty_str(obj, ("postal_code", "zip", "zip_code")) or ""
        country = first_non_empty_str(obj, ("country",)) or ""

        street = " ".join(x for x in (line1, line2) if x).strip()
        locality = ", ".join(x for x in (city, state) if x).strip()
        tail = " ".join(x for x in (postal, country) if x).strip()
        chunks = [x for x in (street, locality, tail) if x]
        return ", ".join(chunks)

    a = _from_obj(site_obj)
    if a:
        return a
    return _from_obj(fallback_obj)


def _split_group_names(cell: str) -> List[str]:
    raw = (cell or "").strip()
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


def _normalize_serial_token(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "", (value or "").strip()).upper()


def _serial_token_variants(serial_normalized: str) -> List[str]:
    token = _normalize_serial_token(serial_normalized)
    if not token:
        return []
    variants = [token]
    if len(token) == 12:
        variants.append(f"{token[0:4]}-{token[4:8]}-{token[8:12]}")
    return variants


def _load_camera_asset_map(root_dir: Path) -> Dict[str, Dict[str, str]]:
    path = root_dir / "camera_asset_map.csv"
    if not path.exists() or not path.is_file():
        return {}
    out: Dict[str, Dict[str, str]] = {}
    with path.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            if not isinstance(row, dict):
                continue
            serial = (
                str(row.get("serial_normalized") or "").strip()
                or _normalize_serial_token(str(row.get("serial") or ""))
                or _normalize_serial_token(str(row.get("serial_number") or ""))
            )
            if not serial:
                continue
            out[serial] = {
                "camera_model": str(
                    row.get("camera_model")
                    or row.get("model")
                    or row.get("model_override")
                    or ""
                ).strip(),
                "camera_mac": str(row.get("camera_mac") or row.get("mac") or row.get("mac_address") or "").strip(),
                "camera_ip": str(row.get("camera_ip") or row.get("ip") or row.get("ip_address") or "").strip(),
                "network_connectivity": str(
                    row.get("network_connectivity")
                    or row.get("network_port")
                    or row.get("network_notes")
                    or row.get("physical_network_port_connectivity")
                    or ""
                ).strip(),
                "mount_image_path": str(
                    row.get("mount_image_path")
                    or row.get("mount_image")
                    or row.get("physical_mount_image")
                    or ""
                ).strip(),
            }
    return out


def _resolve_mount_image_path(root_dir: Path, serial_normalized: str, mapped_path: str = "") -> str:
    candidate_paths: List[Path] = []
    if mapped_path:
        mapped = Path(mapped_path)
        candidate_paths.append(mapped if mapped.is_absolute() else (root_dir / mapped))

    token_variants = _serial_token_variants(serial_normalized)
    if token_variants:
        for folder in ("camera_mount_images", "mount_photos", "physical_camera_images", ""):
            base = root_dir / folder if folder else root_dir
            for token in token_variants:
                for ext in (".png", ".jpg", ".jpeg"):
                    candidate_paths.append(base / f"{token}{ext}")

    for p in candidate_paths:
        if p.exists() and p.is_file():
            return str(p)
    return ""


def _resolve_reference_image_path(root_dir: Path, raw_path: str) -> str:
    value = str(raw_path or "").strip()
    if not value:
        return ""
    path = Path(value).expanduser()
    candidate_paths: List[Path] = [path if path.is_absolute() else (root_dir / path)]
    if path.is_absolute():
        candidate_paths.append(path)
    for candidate in candidate_paths:
        if candidate.exists() and candidate.is_file():
            return str(candidate)
    # Return project-root absolute path for relative input so downstream DOCX/image checks
    # can use a stable location even when invoked from a different cwd.
    return str((root_dir / path) if not path.is_absolute() else path)


def _load_manual_context(root_dir: Path) -> Dict[str, Any]:
    path = root_dir / "manual_context.normalized.json"
    data = read_json(path)
    if not isinstance(data, dict):
        return {"sites": []}
    sites = data.get("sites")
    if not isinstance(sites, list):
        return {"sites": []}
    return {"sites": sites}


def _manual_site_by_name(manual_context: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for site in _safe_list(manual_context.get("sites")):
        if not isinstance(site, dict):
            continue
        site_name = str(site.get("site_name") or "").strip()
        if site_name:
            out[site_name] = site
    return out


def _write_site_status_reports(
    run_folder: Path,
    door_schedule_rows: List[Dict[str, Any]],
    camera_rows: List[Dict[str, Any]],
    effective_rows: List[Dict[str, Any]],
    alarm_keycode_rows: List[Dict[str, Any]],
    site_address_by_name: Optional[Dict[str, str]] = None,
    manual_site_by_name: Optional[Dict[str, Dict[str, Any]]] = None,
) -> None:
    project_root = run_folder.parent.parent
    out_dir = run_folder / "site_reports"
    docx_dir = out_dir / "docx"
    ensure_dir(out_dir)
    ensure_dir(docx_dir)

    site_names: Set[str] = set()
    for row in door_schedule_rows:
        site_names.add(str(row.get("site_name") or "Unknown Site"))
    for row in camera_rows:
        site_names.add(str(row.get("site_name") or "Unknown Site"))
    for row in effective_rows:
        site_names.add(str(row.get("site_name") or "Unknown Site"))

    index_lines: List[str] = []
    index_lines.append("# Site Status Reports")
    index_lines.append("")
    index_lines.append(f"- Generated: {dt.datetime.now().isoformat(timespec='seconds')}")
    index_lines.append("")

    for site_name in sorted(site_names):
        slug = _slug(site_name)
        site_file = out_dir / f"{slug}.md"
        site_docx = docx_dir / f"{slug}.docx"
        site_address = (site_address_by_name or {}).get(site_name, "").strip() or "Address unavailable"
        report_date = dt.date.today().isoformat()

        site_door_rows = [r for r in door_schedule_rows if str(r.get("site_name") or "") == site_name]
        site_camera_rows = [r for r in camera_rows if str(r.get("site_name") or "") == site_name]
        site_access_rows = [r for r in effective_rows if str(r.get("site_name") or "") == site_name]
        site_keycodes = [r for r in alarm_keycode_rows if str(r.get("site_name") or "") == site_name]
        manual_site = (manual_site_by_name or {}).get(site_name, {})
        manual_floorplans = _safe_list(manual_site.get("floorplans")) if isinstance(manual_site, dict) else []
        manual_site_comments = _safe_list(manual_site.get("comments")) if isinstance(manual_site, dict) else []

        users_in_site: Dict[str, str] = {}
        group_to_users: DefaultDict[str, Set[str]] = defaultdict(set)
        for row in site_access_rows:
            uid = str(row.get("user_id") or "")
            uname = str(row.get("user_name") or uid)
            if uid:
                users_in_site[uid] = uname
            for group_name in _split_group_names(str(row.get("granting_groups") or "")):
                group_to_users[group_name].add(uname)

        camera_with_snapshot = sum(1 for r in site_camera_rows if str(r.get("snapshot_path") or "").strip())
        masked_keycodes = sum(1 for r in site_keycodes if str(r.get("keycode_masked") or "").lower() == "yes")

        lines: List[str] = []
        docx_blocks: List[Dict[str, Any]] = []
        lines.append(f"# {site_name} Building Status")
        docx_blocks.append({"type": "heading1", "text": f"{site_name} Building Status"})
        lines.append("")
        lines.append(f"- Report generated: {dt.datetime.now().isoformat(timespec='seconds')}")
        docx_blocks.append({"type": "paragraph", "text": f"Report generated: {dt.datetime.now().isoformat(timespec='seconds')}"})
        lines.append("- Intended cadence: weekly/monthly operational status")
        docx_blocks.append({"type": "paragraph", "text": "Intended cadence: weekly/monthly operational status"})
        lines.append("")
        lines.append("## Snapshot")
        docx_blocks.append({"type": "heading2", "text": "Snapshot"})
        lines.append("")
        lines.append(f"- Users with access: {len(users_in_site)}")
        docx_blocks.append({"type": "paragraph", "text": f"Users with access: {len(users_in_site)}"})
        lines.append(f"- Doors tracked: {len({str(r.get('door_id') or '') for r in site_door_rows if str(r.get('door_id') or '')})}")
        docx_blocks.append({"type": "paragraph", "text": f"Doors tracked: {len({str(r.get('door_id') or '') for r in site_door_rows if str(r.get('door_id') or '')})}"})
        lines.append(f"- Cameras tracked: {len(site_camera_rows)}")
        docx_blocks.append({"type": "paragraph", "text": f"Cameras tracked: {len(site_camera_rows)}"})
        lines.append(f"- Cameras with snapshot image: {camera_with_snapshot}")
        docx_blocks.append({"type": "paragraph", "text": f"Cameras with snapshot image: {camera_with_snapshot}"})
        lines.append(f"- Alarm keycode rows: {len(site_keycodes)} (masked={masked_keycodes})")
        docx_blocks.append({"type": "paragraph", "text": f"Alarm keycode rows: {len(site_keycodes)} (masked={masked_keycodes})"})
        lines.append("")

        lines.append("## Users Grouped By Access Group")
        docx_blocks.append({"type": "heading2", "text": "Users Grouped By Access Group"})
        lines.append("")
        if group_to_users:
            for group_name in sorted(group_to_users.keys()):
                lines.append(f"### {group_name}")
                docx_blocks.append({"type": "heading3", "text": group_name})
                for uname in sorted(group_to_users[group_name]):
                    lines.append(f"- {uname}")
                    docx_blocks.append({"type": "paragraph", "text": f"- {uname}"})
                lines.append("")
        else:
            lines.append("No access-group mappings available for this site.")
            docx_blocks.append({"type": "paragraph", "text": "No access-group mappings available for this site."})
        lines.append("")

        lines.append("## Physical Site Context")
        docx_blocks.append({"type": "heading2", "text": "Physical Site Context"})
        lines.append("")
        if manual_site_comments:
            for c in manual_site_comments:
                if isinstance(c, str) and c.strip():
                    lines.append(f"- {c.strip()}")
                    docx_blocks.append({"type": "paragraph", "text": f"- {c.strip()}"})
        else:
            lines.append("No site-level manual comments captured.")
            docx_blocks.append({"type": "paragraph", "text": "No site-level manual comments captured."})
        lines.append("")
        lines.append("### Floorplans")
        docx_blocks.append({"type": "heading3", "text": "Floorplans"})
        if manual_floorplans:
            for fp in manual_floorplans:
                if not isinstance(fp, dict):
                    continue
                fp_name = str(fp.get("name") or "Unnamed Floorplan")
                fp_img = _resolve_reference_image_path(project_root, str(fp.get("image_path") or ""))
                fp_notes = str(fp.get("notes") or "")
                lines.append(f"- {fp_name}: {fp_notes or 'No notes'}")
                docx_blocks.append({"type": "paragraph", "text": f"{fp_name}: {fp_notes or 'No notes'}"})
                if fp_img:
                    lines.append(f"  - Image: `{fp_img}`")
                    docx_blocks.append({"type": "paragraph", "text": f"Image: {fp_img}"})
                    docx_blocks.append({"type": "image", "path": fp_img, "caption": fp_name})
        else:
            lines.append("No floorplans captured.")
            docx_blocks.append({"type": "paragraph", "text": "No floorplans captured."})
        lines.append("")

        lines.append("## Doors And Schedules")
        docx_blocks.append({"type": "heading2", "text": "Doors And Schedules"})
        lines.append("")
        if site_door_rows:
            lines.append("| Door | Schedule | Granting Groups |")
            lines.append("| --- | --- | --- |")
            docx_blocks.append({"type": "paragraph", "text": "Door | Schedule | Granting Groups"})
            seen: Set[Tuple[str, str, str]] = set()
            for row in sorted(site_door_rows, key=lambda r: (str(r.get("door_name") or ""), str(r.get("access_level_name") or ""))):
                key = (
                    str(row.get("door_name") or ""),
                    str(row.get("schedule") or ""),
                    str(row.get("granting_groups") or ""),
                )
                if key in seen:
                    continue
                seen.add(key)
                lines.append(
                    f"| {key[0]} | {key[1]} | {key[2]} |"
                )
                docx_blocks.append({"type": "paragraph", "text": f"{key[0]} | {key[1]} | {key[2]}"})
        else:
            lines.append("No door schedule data.")
            docx_blocks.append({"type": "paragraph", "text": "No door schedule data."})
        lines.append("")

        lines.append("## Cameras And Latest Snapshot")
        docx_blocks.append({"type": "heading2", "text": "Cameras And Latest Snapshot"})
        lines.append("")
        if site_camera_rows:
            for cam in sorted(site_camera_rows, key=lambda r: str(r.get("camera_name") or "")):
                cam_name = str(cam.get("camera_name") or "")
                cam_id = str(cam.get("camera_id") or "")
                snap = str(cam.get("snapshot_path") or "")
                lines.append(f"### {cam_name}")
                docx_blocks.append({"type": "heading3", "text": cam_name})
                lines.append(f"- Camera ID: {cam_id}")
                docx_blocks.append({"type": "paragraph", "text": f"Camera ID: {cam_id}"})
                if snap:
                    lines.append(f"- Snapshot file: `{snap}`")
                    lines.append(f"![{cam_name}](../{snap})")
                    docx_blocks.append({"type": "paragraph", "text": f"Snapshot file: {snap}"})
                    docx_blocks.append({"type": "image", "path": snap, "caption": cam_name})
                else:
                    lines.append("- Snapshot unavailable (endpoint unsupported or insufficient scope).")
                    docx_blocks.append({"type": "paragraph", "text": "Snapshot unavailable (endpoint unsupported or insufficient scope)."})
                lines.append("")
        else:
            lines.append("No camera data for this site.")
            docx_blocks.append({"type": "paragraph", "text": "No camera data for this site."})
            lines.append("")

        lines.append("## Alarm Keycodes")
        docx_blocks.append({"type": "heading2", "text": "Alarm Keycodes"})
        lines.append("")
        if site_keycodes:
            lines.append("| User | Partitions | Keycode | Status | Masked |")
            lines.append("| --- | --- | --- | --- | --- |")
            docx_blocks.append({"type": "paragraph", "text": "User | Partitions | Keycode | Status | Masked"})
            for row in sorted(site_keycodes, key=lambda r: (str(r.get("user_name") or ""), str(r.get("status") or ""))):
                lines.append(
                    f"| {row.get('user_name','')} | {row.get('partitions','')} | {row.get('keycode','')} | {row.get('status','')} | {row.get('keycode_masked','')} |"
                )
                docx_blocks.append(
                    {
                        "type": "paragraph",
                        "text": f"{row.get('user_name','')} | {row.get('partitions','')} | {row.get('keycode','')} | {row.get('status','')} | {row.get('keycode_masked','')}",
                    }
                )
        else:
            lines.append("No keycode rows returned by API for this site.")
            docx_blocks.append({"type": "paragraph", "text": "No keycode rows returned by API for this site."})
        lines.append("")

        lines.append("## Recommended Operational Checks")
        docx_blocks.append({"type": "heading2", "text": "Recommended Operational Checks"})
        lines.append("")
        lines.append("- Verify offline/unknown cameras are investigated.")
        docx_blocks.append({"type": "paragraph", "text": "- Verify offline/unknown cameras are investigated."})
        lines.append("- Review users with broad/full-access groups and confirm still required.")
        docx_blocks.append({"type": "paragraph", "text": "- Review users with broad/full-access groups and confirm still required."})
        lines.append("- Confirm door schedules align to current business-hours policy.")
        docx_blocks.append({"type": "paragraph", "text": "- Confirm door schedules align to current business-hours policy."})
        lines.append("- Audit alarm keycode coverage and rotate stale keycodes.")
        docx_blocks.append({"type": "paragraph", "text": "- Audit alarm keycode coverage and rotate stale keycodes."})
        lines.append("")

        # Business-style DOCX layout: title page + TOC + sectioned report.
        docx_blocks = []
        docx_blocks.append({"type": "heading1", "text": "Building Security Status Report"})
        docx_blocks.append({"type": "paragraph", "text": f"Site Name: {site_name}"})
        docx_blocks.append({"type": "paragraph", "text": f"Site Address: {site_address}"})
        docx_blocks.append({"type": "paragraph", "text": f"Report Date: {report_date}"})
        docx_blocks.append({"type": "paragraph", "text": "Prepared by: Verkada AsBuilt v2"})
        docx_blocks.append({"type": "page_break"})

        docx_blocks.append({"type": "heading1", "text": "Table of Contents"})
        docx_blocks.append({"type": "paragraph", "text": "1. Executive Summary"})
        docx_blocks.append({"type": "paragraph", "text": "2. Users and Access Groups"})
        docx_blocks.append({"type": "paragraph", "text": "3. Doors and Schedules"})
        docx_blocks.append({"type": "paragraph", "text": "4. Access Levels"})
        docx_blocks.append({"type": "paragraph", "text": "5. Camera Health and Snapshots"})
        docx_blocks.append({"type": "paragraph", "text": "6. Alarm Keycodes"})
        docx_blocks.append({"type": "paragraph", "text": "7. Operational Recommendations"})
        docx_blocks.append({"type": "page_break"})

        docx_blocks.append({"type": "heading1", "text": "1. Executive Summary"})
        docx_blocks.append({"type": "paragraph", "text": f"Users with access: {len(users_in_site)}"})
        docx_blocks.append(
            {
                "type": "paragraph",
                "text": f"Doors tracked: {len({str(r.get('door_id') or '') for r in site_door_rows if str(r.get('door_id') or '')})}",
            }
        )
        docx_blocks.append({"type": "paragraph", "text": f"Cameras tracked: {len(site_camera_rows)}"})
        docx_blocks.append({"type": "paragraph", "text": f"Cameras with snapshot image: {camera_with_snapshot}"})
        docx_blocks.append({"type": "paragraph", "text": f"Alarm keycode rows: {len(site_keycodes)} (masked={masked_keycodes})"})
        docx_blocks.append({"type": "page_break"})

        docx_blocks.append({"type": "heading1", "text": "2. Users and Access Groups"})
        if group_to_users:
            for group_name in sorted(group_to_users.keys()):
                docx_blocks.append({"type": "heading3", "text": group_name})
                for uname in sorted(group_to_users[group_name]):
                    docx_blocks.append({"type": "bullet", "text": uname})
        else:
            docx_blocks.append({"type": "paragraph", "text": "No access-group mappings available for this site."})
        docx_blocks.append({"type": "page_break"})

        docx_blocks.append({"type": "heading1", "text": "3. Doors and Schedules"})
        if site_door_rows:
            seen: Set[Tuple[str, str, str]] = set()
            table_rows: List[List[str]] = []
            for row in sorted(site_door_rows, key=lambda r: (str(r.get("door_name") or ""), str(r.get("access_level_name") or ""))):
                key = (
                    str(row.get("door_name") or ""),
                    str(row.get("schedule") or ""),
                    str(row.get("granting_groups") or ""),
                )
                if key in seen:
                    continue
                seen.add(key)
                table_rows.append([key[0], key[1], key[2]])
            docx_blocks.append(
                {
                    "type": "table",
                    "headers": ["Door", "Schedule", "Granting Groups"],
                    "rows": table_rows,
                }
            )
        else:
            docx_blocks.append({"type": "paragraph", "text": "No door schedule data."})
        docx_blocks.append({"type": "page_break"})

        docx_blocks.append({"type": "heading1", "text": "4. Access Levels"})
        access_level_rows: Set[Tuple[str, str, str]] = set()
        for row in site_door_rows:
            access_level_rows.add(
                (
                    str(row.get("access_level_name") or ""),
                    str(row.get("schedule") or ""),
                    str(row.get("granting_groups") or ""),
                )
            )
        if access_level_rows:
            level_table_rows: List[List[str]] = []
            for level_name, sched, groups in sorted(access_level_rows):
                level_table_rows.append([level_name, sched, groups])
            docx_blocks.append(
                {
                    "type": "table",
                    "headers": ["Access Level", "Schedule", "Granting Groups"],
                    "rows": level_table_rows,
                }
            )
        else:
            docx_blocks.append({"type": "paragraph", "text": "No access level rows available for this site."})
        docx_blocks.append({"type": "page_break"})

        docx_blocks.append({"type": "heading1", "text": "5. Camera Health and Snapshots"})
        docx_blocks.append(
            {
                "type": "paragraph",
                "text": "Camera health endpoint collection is disabled; this section reports snapshot availability as the health proxy.",
            }
        )
        if site_camera_rows:
            for cam in sorted(site_camera_rows, key=lambda r: str(r.get("camera_name") or "")):
                cam_name = str(cam.get("camera_name") or "")
                cam_id = str(cam.get("camera_id") or "")
                cam_serial = str(cam.get("camera_serial") or "")
                cam_model = str(cam.get("camera_model") or "")
                cam_mac = str(cam.get("camera_mac") or "")
                cam_ip = str(cam.get("camera_ip") or "")
                cam_network = str(cam.get("network_connectivity") or "")
                snap = str(cam.get("snapshot_path") or "")
                mount_path = str(cam.get("mount_image_path") or "")
                docx_blocks.append({"type": "heading3", "text": cam_name})
                docx_blocks.append(
                    {
                        "type": "table",
                        "headers": ["Field", "Value"],
                        "rows": [
                            ["Camera Name", cam_name],
                            ["Camera ID", cam_id],
                            ["Serial", cam_serial],
                            ["Model", cam_model],
                            ["MAC Address", cam_mac],
                            ["IP Address", cam_ip],
                            ["Network Connectivity", cam_network],
                        ],
                    }
                )
                docx_blocks.append({"type": "paragraph", "text": "Live Snapshot"})
                if snap:
                    docx_blocks.append({"type": "image", "path": snap, "caption": cam_name})
                else:
                    docx_blocks.append({"type": "paragraph", "text": "Snapshot unavailable (endpoint unsupported or insufficient scope)."})
                docx_blocks.append({"type": "paragraph", "text": "Physical Mount Location"})
                if mount_path:
                    docx_blocks.append({"type": "image", "path": mount_path, "caption": f"{cam_name} Mount Location"})
                else:
                    docx_blocks.append({"type": "paragraph", "text": "Mount-location image unavailable (expected by normalized serial filename)."})
                docx_blocks.append({"type": "page_break"})
        else:
            docx_blocks.append({"type": "paragraph", "text": "No camera data for this site."})
            docx_blocks.append({"type": "page_break"})

        docx_blocks.append({"type": "heading1", "text": "6. Alarm Keycodes"})
        if site_keycodes:
            docx_blocks.append({"type": "paragraph", "text": "User | Partitions | Keycode | Status | Masked"})
            for row in sorted(site_keycodes, key=lambda r: (str(r.get("user_name") or ""), str(r.get("status") or ""))):
                docx_blocks.append(
                    {
                        "type": "paragraph",
                        "text": f"{row.get('user_name','')} | {row.get('partitions','')} | {row.get('keycode','')} | {row.get('status','')} | {row.get('keycode_masked','')}",
                    }
                )
        else:
            docx_blocks.append({"type": "paragraph", "text": "No keycode rows returned by API for this site."})
        docx_blocks.append({"type": "page_break"})

        docx_blocks.append({"type": "heading1", "text": "7. Operational Recommendations"})
        docx_blocks.append({"type": "bullet", "text": "Verify offline/unknown cameras are investigated."})
        docx_blocks.append({"type": "bullet", "text": "Review users with broad/full-access groups and confirm still required."})
        docx_blocks.append({"type": "bullet", "text": "Confirm door schedules align to current business-hours policy."})
        docx_blocks.append({"type": "bullet", "text": "Audit alarm keycode coverage and rotate stale keycodes."})

        site_file.write_text("\n".join(lines), encoding="utf-8")
        try:
            _write_site_docx_report(site_docx, docx_blocks, run_folder)
        except Exception as exc:
            (docx_dir / f"{slug}.error.txt").write_text(str(exc), encoding="utf-8")
        index_lines.append(f"- [{site_name}](./{site_file.name})")
        index_lines.append(f"- [DOCX: {site_name}](./docx/{site_docx.name})")

    (out_dir / "index.md").write_text("\n".join(index_lines), encoding="utf-8")


def _infer_site_from_group_name(group_name: str, known_site_names: Iterable[str]) -> Optional[str]:
    if not group_name:
        return None
    site_token = group_name.split("[", 1)[0].strip().strip("-").strip()
    if not site_token:
        return None
    by_lower = {s.lower(): s for s in known_site_names}
    if site_token.lower() in by_lower:
        return by_lower[site_token.lower()]
    return None


def _infer_schedule_from_group_name(group_name: str) -> Optional[str]:
    g = group_name.lower()
    if "full access" in g or "all access" in g or "24/7" in g:
        return "MO-SU 00:00-23:59 (inferred)"
    if "business hours" in g:
        return "Business Hours (inferred)"
    return None


def _matrix_markdown(
    site_name: str,
    users_sorted: List[str],
    doors_sorted: List[str],
    cell_map: Dict[Tuple[str, str], Set[Tuple[str, str]]],
) -> str:
    group_key: Dict[str, str] = {}
    time_key: Dict[str, str] = {}

    def group_code(group_name: str) -> str:
        if group_name not in group_key:
            group_key[group_name] = f"G{len(group_key) + 1:02d}"
        return group_key[group_name]

    def time_code(time_text: str) -> str:
        if time_text not in time_key:
            time_key[time_text] = f"T{len(time_key) + 1:02d}"
        return time_key[time_text]

    lines: List[str] = []
    lines.append(f"### {site_name}")
    header = ["User"] + doors_sorted
    lines.append("| " + " | ".join(header) + " |")
    lines.append("| " + " | ".join(["---"] * len(header)) + " |")

    for user in users_sorted:
        row = [user]
        for door in doors_sorted:
            grants = sorted(cell_map.get((user, door), set()))
            if not grants:
                row.append("")
                continue
            chunks = [f"{group_code(g)}/{time_code(t)}" for g, t in grants]
            row.append(", ".join(chunks))
        lines.append("| " + " | ".join(row) + " |")

    if group_key:
        lines.append("")
        lines.append("Group key:")
        for group_name, code in sorted(group_key.items(), key=lambda x: x[1]):
            lines.append(f"- {code}: {group_name}")
    if time_key:
        lines.append("")
        lines.append("Time key:")
        for time_text, code in sorted(time_key.items(), key=lambda x: x[1]):
            lines.append(f"- {code}: {time_text}")

    lines.append("")
    return "\n".join(lines)


def _write_csv(path: Path, rows: List[Dict[str, Any]], fieldnames: List[str]) -> None:
    ensure_dir(path.parent)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _sheet_name(base: str, used: Set[str]) -> str:
    cleaned = re.sub(r"[\[\]\*\?/:\\]", "-", base).strip() or "Sheet"
    candidate = cleaned[:31]
    idx = 2
    while candidate in used:
        suffix = f"_{idx}"
        candidate = f"{cleaned[: max(1, 31 - len(suffix))]}{suffix}"
        idx += 1
    used.add(candidate)
    return candidate


def _xml_escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _docx_paragraph_xml(text: str, kind: str = "paragraph") -> str:
    t = _xml_escape(text)
    if kind == "heading1":
        return '<w:p><w:r><w:rPr><w:b/><w:sz w:val="36"/></w:rPr><w:t>' + t + "</w:t></w:r></w:p>"
    if kind == "heading2":
        return '<w:p><w:r><w:rPr><w:b/><w:sz w:val="30"/></w:rPr><w:t>' + t + "</w:t></w:r></w:p>"
    if kind == "heading3":
        return '<w:p><w:r><w:rPr><w:b/><w:sz w:val="26"/></w:rPr><w:t>' + t + "</w:t></w:r></w:p>"
    if kind == "bullet":
        return '<w:p><w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr><w:r><w:t xml:space="preserve">• ' + t + "</w:t></w:r></w:p>"
    return '<w:p><w:r><w:t xml:space="preserve">' + t + "</w:t></w:r></w:p>"


def _image_dimensions(path: Path) -> Optional[Tuple[int, int]]:
    try:
        with path.open("rb") as handle:
            data = handle.read()
    except OSError:
        return None
    if len(data) < 10:
        return None

    # PNG: width/height are big-endian uint32 in IHDR.
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        try:
            width, height = struct.unpack(">II", data[16:24])
            if width > 0 and height > 0:
                return (width, height)
        except struct.error:
            return None

    # GIF: width/height are little-endian uint16 at bytes 6..10.
    if data[:6] in {b"GIF87a", b"GIF89a"}:
        try:
            width, height = struct.unpack("<HH", data[6:10])
            if width > 0 and height > 0:
                return (width, height)
        except struct.error:
            return None

    # JPEG: scan markers for SOF segment containing dimensions.
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        sof_markers = {
            0xC0,
            0xC1,
            0xC2,
            0xC3,
            0xC5,
            0xC6,
            0xC7,
            0xC9,
            0xCA,
            0xCB,
            0xCD,
            0xCE,
            0xCF,
        }
        while i + 9 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in {0xD8, 0xD9}:
                continue
            if i + 1 >= n:
                break
            seg_len = (data[i] << 8) + data[i + 1]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in sof_markers and seg_len >= 7:
                height = (data[i + 3] << 8) + data[i + 4]
                width = (data[i + 5] << 8) + data[i + 6]
                if width > 0 and height > 0:
                    return (width, height)
            i += seg_len
    return None


def _docx_image_extent_for_path(path: Path) -> Tuple[int, int]:
    # Keep images compact to avoid unnecessary page breaks:
    # portrait <= 4in x 5in, landscape <= 5in x 4in.
    emu_per_inch = 914400
    dims = _image_dimensions(path)
    if not dims:
        return (int(5 * emu_per_inch), int(4 * emu_per_inch))
    width, height = dims
    if height > width:
        max_cx = int(4 * emu_per_inch)
        max_cy = int(5 * emu_per_inch)
    else:
        max_cx = int(5 * emu_per_inch)
        max_cy = int(4 * emu_per_inch)
    scale = min(max_cx / float(width), max_cy / float(height))
    cx = max(1, int(round(width * scale)))
    cy = max(1, int(round(height * scale)))
    return (cx, cy)


def _docx_image_xml(rel_id: str, docpr_id: int, name: str, cx: int = 5486400, cy: int = 3086100) -> str:
    img_name = _xml_escape(name)
    return (
        "<w:p><w:r><w:drawing>"
        + f'<wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="{cx}" cy="{cy}"/>'
        + '<wp:effectExtent l="0" t="0" r="0" b="0"/>'
        + f'<wp:docPr id="{docpr_id}" name="{img_name}"/>'
        + '<wp:cNvGraphicFramePr><a:graphicFrameLocks noChangeAspect="1"/></wp:cNvGraphicFramePr>'
        + '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        + "<pic:pic><pic:nvPicPr>"
        + f'<pic:cNvPr id="{docpr_id}" name="{img_name}"/>'
        + "<pic:cNvPicPr/></pic:nvPicPr>"
        + '<pic:blipFill><a:blip r:embed="' + rel_id + '"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        + '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="' + str(cx) + '" cy="' + str(cy) + '"/></a:xfrm>'
        + '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        + "</pic:pic></a:graphicData></a:graphic></wp:inline>"
        + "</w:drawing></w:r></w:p>"
    )


def _docx_page_break_xml() -> str:
    return "<w:p><w:r><w:br w:type=\"page\"/></w:r></w:p>"


def _docx_table_xml(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    def _cell(text: str, bold: bool = False) -> str:
        t = _xml_escape(text)
        rpr = "<w:rPr><w:b/></w:rPr>" if bold else ""
        return (
            "<w:tc><w:tcPr><w:tcW w:w=\"0\" w:type=\"auto\"/></w:tcPr>"
            "<w:p><w:r>" + rpr + "<w:t xml:space=\"preserve\">" + t + "</w:t></w:r></w:p></w:tc>"
        )

    out: List[str] = []
    out.append(
        "<w:tbl>"
        "<w:tblPr><w:tblW w:w=\"0\" w:type=\"auto\"/>"
        "<w:tblBorders>"
        "<w:top w:val=\"single\" w:sz=\"6\" w:space=\"0\" w:color=\"auto\"/>"
        "<w:left w:val=\"single\" w:sz=\"6\" w:space=\"0\" w:color=\"auto\"/>"
        "<w:bottom w:val=\"single\" w:sz=\"6\" w:space=\"0\" w:color=\"auto\"/>"
        "<w:right w:val=\"single\" w:sz=\"6\" w:space=\"0\" w:color=\"auto\"/>"
        "<w:insideH w:val=\"single\" w:sz=\"4\" w:space=\"0\" w:color=\"auto\"/>"
        "<w:insideV w:val=\"single\" w:sz=\"4\" w:space=\"0\" w:color=\"auto\"/>"
        "</w:tblBorders></w:tblPr>"
    )
    out.append("<w:tr>" + "".join(_cell(str(h), bold=True) for h in headers) + "</w:tr>")
    for row in rows:
        row_vals = [str(x) for x in row]
        if len(row_vals) < len(headers):
            row_vals.extend([""] * (len(headers) - len(row_vals)))
        out.append("<w:tr>" + "".join(_cell(x) for x in row_vals[: len(headers)]) + "</w:tr>")
    out.append("</w:tbl>")
    return "".join(out)


def _docx_header_image_xml(rel_id: str, docpr_id: int, name: str, cx: int = 2286000, cy: int = 685800) -> str:
    img_name = _xml_escape(name)
    return (
        '<w:p><w:pPr><w:jc w:val="center"/></w:pPr><w:r><w:drawing>'
        + f'<wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="{cx}" cy="{cy}"/>'
        + '<wp:effectExtent l="0" t="0" r="0" b="0"/>'
        + f'<wp:docPr id="{docpr_id}" name="{img_name}"/>'
        + '<wp:cNvGraphicFramePr><a:graphicFrameLocks noChangeAspect="1"/></wp:cNvGraphicFramePr>'
        + '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        + "<pic:pic><pic:nvPicPr>"
        + f'<pic:cNvPr id="{docpr_id}" name="{img_name}"/>'
        + "<pic:cNvPicPr/></pic:nvPicPr>"
        + '<pic:blipFill><a:blip r:embed="' + rel_id + '"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        + '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="' + str(cx) + '" cy="' + str(cy) + '"/></a:xfrm>'
        + '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        + "</pic:pic></a:graphicData></a:graphic></wp:inline>"
        + "</w:drawing></w:r></w:p>"
    )


def _write_site_docx_report(path: Path, blocks: List[Dict[str, Any]], run_folder: Path) -> None:
    ensure_dir(path.parent)
    rels: List[str] = []
    body_parts: List[str] = []
    media_entries: List[Tuple[str, bytes]] = []
    next_rid = count(1)
    next_img = count(1)
    next_docpr = count(1)
    header_logo_rel_id: Optional[str] = None

    # Optional logo shown in default header (page 2+).
    logo_path = run_folder.parent.parent / "headerlogo.png"
    if logo_path.exists() and logo_path.is_file():
        rid = f"rId{next(next_rid)}"
        image_name = f"image{next(next_img)}.png"
        rels.append(
            '<Relationship Id="'
            + rid
            + '" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/>'
        )
        header_logo_rel_id = rid
        media_entries.append((f"media/{image_name}", logo_path.read_bytes()))

    for block in blocks:
        btype = block.get("type", "paragraph")
        if btype in {"heading1", "heading2", "heading3", "paragraph", "bullet"}:
            body_parts.append(_docx_paragraph_xml(block.get("text", ""), btype))
            continue
        if btype == "table":
            headers = block.get("headers", [])
            rows = block.get("rows", [])
            if isinstance(headers, list) and isinstance(rows, list) and headers:
                body_parts.append(_docx_table_xml([str(h) for h in headers], [[str(x) for x in r] for r in rows if isinstance(r, list)]))
            continue
        if btype == "page_break":
            body_parts.append(_docx_page_break_xml())
            continue
        if btype != "image":
            continue

        rel_path = str(block.get("path") or "").strip()
        if not rel_path:
            continue
        raw_path = Path(rel_path).expanduser()
        img_path = raw_path if raw_path.is_absolute() else (run_folder / raw_path)
        if not img_path.exists() or not img_path.is_file():
            # Also support image paths expressed relative to project root.
            project_root_path = run_folder.parent.parent / raw_path
            if project_root_path.exists() and project_root_path.is_file():
                img_path = project_root_path
        if not img_path.exists() or not img_path.is_file():
            continue
        suffix = img_path.suffix.lower()
        if suffix not in {".jpg", ".jpeg", ".png", ".gif"}:
            continue

        rid = f"rId{next(next_rid)}"
        image_name = f"image{next(next_img)}{suffix}"
        target = f"media/{image_name}"
        rels.append(
            '<Relationship Id="'
            + rid
            + '" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="'
            + target
            + '"/>'
        )
        media_entries.append((target, img_path.read_bytes()))
        cx, cy = _docx_image_extent_for_path(img_path)
        body_parts.append(_docx_image_xml(rid, next(next_docpr), block.get("caption", "snapshot"), cx=cx, cy=cy))
        caption = block.get("caption")
        if caption:
            body_parts.append(_docx_paragraph_xml(f"Snapshot: {caption}", "paragraph"))

    sect_header_xml = ""
    header_part_xml = ""
    header_rels_xml = ""
    if header_logo_rel_id:
        # Header relationship lives on document.xml.rels.
        logo_media_target = "media/image1.png"
        # If there were pre-existing media entries, find the header logo media entry.
        for target, _ in media_entries:
            if target.endswith(".png"):
                logo_media_target = target
                break
        header_rid = "rId1"
        header_part_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            + _docx_header_image_xml(header_rid, next(next_docpr), "Header Logo")
            + "</w:hdr>"
        )
        header_rels_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="'
            + logo_media_target
            + '"/>'
            "</Relationships>"
        )
        sect_header_xml = f'<w:headerReference w:type="default" r:id="{header_logo_rel_id}"/><w:titlePg/>'

    body_parts.append(
        '<w:sectPr>'
        + sect_header_xml
        + '<w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="1440" w:right="1440" '
        'w:bottom="1440" w:left="1440" w:header="708" w:footer="708" w:gutter="0"/></w:sectPr>'
    )

    core_created = dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"
    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Default Extension="png" ContentType="image/png"/>',
        '<Default Extension="jpg" ContentType="image/jpeg"/>',
        '<Default Extension="jpeg" ContentType="image/jpeg"/>',
        '<Default Extension="gif" ContentType="image/gif"/>',
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>',
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>',
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>',
        "</Types>",
    ]
    if header_part_xml:
        content_types.insert(
            -3,
            '<Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>',
        )

    with zipfile.ZipFile(path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "".join(content_types))
        zf.writestr(
            "_rels/.rels",
            "".join(
                [
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
                    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>',
                    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>',
                    '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>',
                    "</Relationships>",
                ]
            ),
        )
        zf.writestr(
            "word/document.xml",
            "".join(
                [
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" ',
                    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" ',
                    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" ',
                    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" ',
                    'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">',
                    "<w:body>",
                    "".join(body_parts),
                    "</w:body></w:document>",
                ]
            ),
        )
        zf.writestr(
            "word/_rels/document.xml.rels",
            "".join(
                [
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
                    "".join(rels),
                    "</Relationships>",
                ]
            ),
        )
        if header_part_xml:
            zf.writestr("word/header1.xml", header_part_xml)
        if header_rels_xml:
            zf.writestr("word/_rels/header1.xml.rels", header_rels_xml)
        for target, data in media_entries:
            zf.writestr(f"word/{target}", data)
        zf.writestr(
            "docProps/core.xml",
            "".join(
                [
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                    '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" ',
                    'xmlns:dc="http://purl.org/dc/elements/1.1/" ',
                    'xmlns:dcterms="http://purl.org/dc/terms/" ',
                    'xmlns:dcmitype="http://purl.org/dc/dcmitype/" ',
                    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">',
                    "<dc:title>Site Status Report</dc:title>",
                    "<dc:creator>verkada_asbuilt_v2</dc:creator>",
                    f'<dcterms:created xsi:type="dcterms:W3CDTF">{core_created}</dcterms:created>',
                    f'<dcterms:modified xsi:type="dcterms:W3CDTF">{core_created}</dcterms:modified>',
                    "</cp:coreProperties>",
                ]
            ),
        )
        zf.writestr(
            "docProps/app.xml",
            "".join(
                [
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                    '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" ',
                    'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">',
                    "<Application>Verkada AsBuilt v2</Application>",
                    "</Properties>",
                ]
            ),
        )


def _xlsx_col_ref(idx_1based: int) -> str:
    n = idx_1based
    out = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _sheet_xml(rows: List[List[str]]) -> str:
    lines: List[str] = []
    lines.append('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>')
    lines.append('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">')
    lines.append("<sheetData>")
    for r_idx, row in enumerate(rows, start=1):
        lines.append(f'<row r="{r_idx}">')
        for c_idx, value in enumerate(row, start=1):
            cell_ref = f"{_xlsx_col_ref(c_idx)}{r_idx}"
            esc = _xml_escape(value)
            lines.append(f'<c r="{cell_ref}" t="inlineStr"><is><t>{esc}</t></is></c>')
        lines.append("</row>")
    lines.append("</sheetData>")
    lines.append("</worksheet>")
    return "".join(lines)


def _rows_from_dict_rows(rows: List[Dict[str, Any]], fieldnames: List[str]) -> List[List[str]]:
    out: List[List[str]] = [fieldnames]
    for row in rows:
        out.append([str(row.get(key, "")) for key in fieldnames])
    return out


def _write_xlsx_workbook(
    run_folder: Path,
    door_schedule_rows: List[Dict[str, Any]],
    camera_rows: List[Dict[str, Any]],
    user_summary_rows: List[Dict[str, Any]],
    user_pin_rows: List[Dict[str, Any]],
    alarm_keycode_rows: List[Dict[str, Any]],
    effective_rows: List[Dict[str, Any]],
    matrix_rows_by_site: Dict[str, List[Dict[str, Any]]],
    matrix_headers_by_site: Dict[str, List[str]],
) -> Path:
    used_names: Set[str] = set()
    sheets: List[Tuple[str, List[List[str]]]] = []

    sheets.append(
        (
            _sheet_name("Summary", used_names),
            [
                ["Section", "Rows"],
                ["Doors with schedules", str(len(door_schedule_rows))],
                ["Cameras by site", str(len(camera_rows))],
                ["Users access summary", str(len(user_summary_rows))],
                ["User site alarm pins", str(len(user_pin_rows))],
                ["Alarm keycodes (explicit)", str(len(alarm_keycode_rows))],
                ["Effective user door access", str(len(effective_rows))],
            ],
        )
    )
    sheets.append(
        (
            _sheet_name("Doors_Schedules", used_names),
            _rows_from_dict_rows(
                door_schedule_rows,
                ["site_name", "door_name", "door_id", "access_level_name", "schedule", "granting_groups"],
            ),
        )
    )
    sheets.append(
        (
            _sheet_name("Cameras", used_names),
            _rows_from_dict_rows(
                camera_rows,
                [
                    "site_name",
                    "camera_name",
                    "camera_id",
                    "camera_serial",
                    "camera_model",
                    "camera_mac",
                    "camera_ip",
                    "network_connectivity",
                    "mount_image_path",
                    "snapshot_path",
                ],
            ),
        )
    )
    sheets.append(
        (
            _sheet_name("Users_Summary", used_names),
            _rows_from_dict_rows(user_summary_rows, ["user_name", "user_id", "email", "sites", "doors", "pin_codes"]),
        )
    )
    sheets.append(
        (
            _sheet_name("User_Site_Pins", used_names),
            _rows_from_dict_rows(user_pin_rows, ["user_name", "user_id", "site_name", "pin_code", "pin_source"]),
        )
    )
    sheets.append(
        (
            _sheet_name("Alarm_Keycodes", used_names),
            _rows_from_dict_rows(
                alarm_keycode_rows,
                ["site_name", "user_name", "user_id", "partitions", "keycode", "status", "keycode_masked", "source_endpoint"],
            ),
        )
    )
    sheets.append(
        (
            _sheet_name("User_Door_Access", used_names),
            _rows_from_dict_rows(
                effective_rows,
                ["site_name", "door_name", "door_id", "user_name", "user_id", "granting_groups", "schedule", "access_level_name"],
            ),
        )
    )

    for site_name in sorted(matrix_rows_by_site.keys()):
        sheets.append(
            (
                _sheet_name(f"Matrix_{site_name}", used_names),
                _rows_from_dict_rows(matrix_rows_by_site[site_name], matrix_headers_by_site[site_name]),
            )
        )

    path = run_folder / "report.xlsx"
    rels = []
    workbook_sheet_nodes = []
    for idx, (sheet_name, _rows) in enumerate(sheets, start=1):
        rels.append(
            f'<Relationship Id="rId{idx}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )
        workbook_sheet_nodes.append(
            f'<sheet name="{_xml_escape(sheet_name)}" sheetId="{idx}" r:id="rId{idx}"/>'
        )

    core_created = dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"

    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>',
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>',
    ]
    for idx in range(1, len(sheets) + 1):
        content_types.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
            f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    content_types.append("</Types>")

    with zipfile.ZipFile(path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "".join(content_types))
        zf.writestr(
            "_rels/.rels",
            "".join(
                [
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
                    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>',
                    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>',
                    '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>',
                    "</Relationships>",
                ]
            ),
        )
        zf.writestr(
            "docProps/core.xml",
            "".join(
                [
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                    '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" ',
                    'xmlns:dc="http://purl.org/dc/elements/1.1/" ',
                    'xmlns:dcterms="http://purl.org/dc/terms/" ',
                    'xmlns:dcmitype="http://purl.org/dc/dcmitype/" ',
                    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">',
                    "<dc:title>Verkada AsBuilt Report</dc:title>",
                    "<dc:creator>verkada_asbuilt_v2</dc:creator>",
                    f'<dcterms:created xsi:type="dcterms:W3CDTF">{core_created}</dcterms:created>',
                    f'<dcterms:modified xsi:type="dcterms:W3CDTF">{core_created}</dcterms:modified>',
                    "</cp:coreProperties>",
                ]
            ),
        )
        zf.writestr(
            "docProps/app.xml",
            "".join(
                [
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                    '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" ',
                    'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">',
                    "<Application>Verkada AsBuilt v2</Application>",
                    "</Properties>",
                ]
            ),
        )
        zf.writestr(
            "xl/workbook.xml",
            "".join(
                [
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" ',
                    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">',
                    "<sheets>",
                    "".join(workbook_sheet_nodes),
                    "</sheets>",
                    "</workbook>",
                ]
            ),
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            "".join(
                [
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
                    "".join(rels),
                    "</Relationships>",
                ]
            ),
        )
        for idx, (_sheet_name_value, rows) in enumerate(sheets, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", _sheet_xml(rows))

    return path


def generate_report(run_folder: Path) -> Path:
    project_root = run_folder.parent.parent
    raw = run_folder / "raw"
    csv_dir = run_folder / "csv"
    matrix_dir = csv_dir / "matrices"
    ensure_dir(csv_dir)
    ensure_dir(matrix_dir)

    users_raw = read_json(raw / "access_users.json")
    doors_raw = read_json(raw / "doors.json")
    groups_raw = read_json(raw / "access_groups.json")
    levels_raw = read_json(raw / "access_levels.json")
    level_details_rows = _safe_list(read_json(raw / "access_level_details_by_id.json"))
    user_details_rows = _safe_list(read_json(raw / "user_details_by_id.json"))
    group_details_rows = _safe_list(read_json(raw / "access_group_details_by_id.json"))
    hierarchy_overrides = read_json(raw / "group_hierarchy_overrides.json")
    alarm_keycodes_by_site_rows = _safe_list(read_json(raw / "alarm_keycodes_by_site.json"))
    camera_snapshot_rows = _safe_list(read_json(raw / "camera_snapshots.json"))
    cameras_raw = read_json(raw / "cameras.json")
    manual_context = _load_manual_context(project_root)
    manual_site_lookup = _manual_site_by_name(manual_context)

    users_list = normalize_list_response(users_raw, ("access_members", "users", "items", "results", "data"))
    doors_list = normalize_list_response(doors_raw, ("doors", "items", "results", "data"))
    groups_list = normalize_list_response(groups_raw, ("access_groups", "groups", "items", "results", "data"))
    levels_list = normalize_list_response(levels_raw, ("access_levels", "levels", "items", "results", "data"))

    cameras_payload = _as_path_payload(cameras_raw)
    cameras_list = normalize_list_response(cameras_payload, ("cameras", "devices", "items", "results", "data"))

    doors_by_id: Dict[str, DoorInfo] = {}
    site_address_by_name: Dict[str, str] = {}
    for door in doors_list:
        if not isinstance(door, dict):
            continue
        door_id = first_non_empty_str(door, ("door_id", "id", "doorId"))
        if not door_id:
            continue
        site_obj = door.get("site")
        site_name = "Unknown Site"
        site_id = "unknown-site"
        if isinstance(site_obj, dict):
            site_name = first_non_empty_str(site_obj, ("name", "site_name", "siteName")) or site_name
            site_id = first_non_empty_str(site_obj, ("site_id", "id", "siteId")) or site_id
        else:
            site_name = first_non_empty_str(door, ("site_name", "siteName")) or site_name
            site_id = first_non_empty_str(door, ("site_id", "siteId")) or site_id
        site_address = _extract_site_address(site_obj, fallback_obj=door)
        if site_address and site_name not in site_address_by_name:
            site_address_by_name[site_name] = site_address
        doors_by_id[door_id] = DoorInfo(
            door_id=door_id,
            door_name=first_non_empty_str(door, ("name", "door_name", "doorName")) or door_id,
            site_id=site_id,
            site_name=site_name,
            timezone=first_non_empty_str(door, ("timezone", "tz")) or "Unknown",
        )

    group_name_by_id: Dict[str, str] = {}
    for group in groups_list:
        if not isinstance(group, dict):
            continue
        gid = first_non_empty_str(group, ("group_id", "id", "groupId"))
        if not gid:
            continue
        group_name_by_id[gid] = first_non_empty_str(group, ("name", "group_name")) or gid
    group_id_by_name: Dict[str, str] = {name: gid for gid, name in group_name_by_id.items()}

    level_detail_by_id: Dict[str, Dict[str, Any]] = {}
    for row in level_details_rows:
        if not isinstance(row, dict):
            continue
        lid = first_non_empty_str(row, ("access_level_id", "id", "level_id", "accessLevelId"))
        detail = row.get("detail")
        if lid and isinstance(detail, dict):
            level_detail_by_id[lid] = detail

    access_levels: List[AccessLevelInfo] = []
    door_schedule_rows: List[Dict[str, Any]] = []
    for level in levels_list:
        if not isinstance(level, dict):
            continue
        level_id = first_non_empty_str(level, ("access_level_id", "id", "level_id", "accessLevelId"))
        if not level_id:
            continue
        level_name = first_non_empty_str(level, ("name", "level_name")) or level_id
        src = level_detail_by_id.get(level_id, level)
        group_tokens = _normalize_group_tokens_from_level(src)
        group_ids = _resolve_group_ids(group_tokens, group_id_by_name)
        if not group_ids:
            group_ids = _resolve_group_ids(_normalize_group_tokens_from_level(level), group_id_by_name)
        door_ids = _extract_door_ids(src.get("doors") if isinstance(src, dict) else None)
        if not door_ids:
            door_ids = _extract_door_ids(level.get("doors") or level.get("door_ids") or level.get("doorIds"))
        schedule_text = _schedule_from_events(_safe_list(src.get("access_schedule_events") if isinstance(src, dict) else None))
        if schedule_text == "Always/Unknown":
            schedule_text = _schedule_from_events(_safe_list(level.get("access_schedule_events")))
        access_levels.append(
            AccessLevelInfo(
                level_id=level_id,
                level_name=level_name,
                door_ids=door_ids,
                group_ids=group_ids,
                schedule_text=schedule_text,
            )
        )
        for door_id in door_ids:
            door = doors_by_id.get(door_id)
            door_schedule_rows.append(
                {
                    "site_name": door.site_name if door else "Unknown Site",
                    "door_name": door.door_name if door else door_id,
                    "door_id": door_id,
                    "access_level_name": level_name,
                    "schedule": schedule_text,
                    "granting_groups": ", ".join(sorted(group_name_by_id.get(g, g) for g in group_ids)),
                }
            )

    users_by_id: Dict[str, Dict[str, Any]] = {}
    for user in users_list:
        if not isinstance(user, dict):
            continue
        uid = first_non_empty_str(user, ("user_id", "id", "userId"))
        if not uid:
            continue
        users_by_id[uid] = user

    user_detail_by_id: Dict[str, Any] = {}
    for row in user_details_rows:
        if not isinstance(row, dict):
            continue
        uid = first_non_empty_str(row, ("user_id", "id", "userId"))
        if uid:
            user_detail_by_id[uid] = row.get("detail")

    user_groups: DefaultDict[str, Set[str]] = defaultdict(set)
    for user_id, detail in user_detail_by_id.items():
        groups = _extract_user_groups_from_user_detail(detail)
        # Also resolve by group name when payload only returns names.
        if isinstance(detail, dict):
            for g in _safe_list(detail.get("access_groups")):
                if isinstance(g, dict):
                    name = first_non_empty_str(g, ("name", "group_name", "groupName"))
                    if name and name in group_id_by_name:
                        groups.add(group_id_by_name[name])
                elif isinstance(g, str) and g in group_id_by_name:
                    groups.add(group_id_by_name[g])
        user_groups[user_id].update(groups)

    group_details_by_id: Dict[str, Dict[str, Any]] = {}
    for row in group_details_rows:
        if not isinstance(row, dict):
            continue
        group_id = first_non_empty_str(row, ("group_id", "id", "groupId"))
        detail = row.get("detail")
        if not group_id or not isinstance(detail, dict):
            continue
        group_details_by_id[group_id] = detail
        member_ids = set()
        for key in ("user_ids", "users", "members", "member_user_ids"):
            member_ids.update(_extract_user_ids(detail.get(key)))
        for user_id in member_ids:
            user_groups[user_id].add(group_id)

    parent_by_child = _build_group_parent_edges(
        group_details_by_id=group_details_by_id,
        group_id_by_name=group_id_by_name,
        known_group_ids=set(group_name_by_id.keys()),
        overrides_obj=hierarchy_overrides,
    )
    if parent_by_child:
        for user_id, groups in list(user_groups.items()):
            user_groups[user_id] = _expand_groups_with_ancestors(groups, parent_by_child)

    effective_rows: List[Dict[str, Any]] = []
    matrix_cells: DefaultDict[str, Dict[Tuple[str, str], Set[Tuple[str, str]]]] = defaultdict(lambda: defaultdict(set))
    site_doors: DefaultDict[str, Set[str]] = defaultdict(set)
    site_users: DefaultDict[str, Set[str]] = defaultdict(set)

    for user_id in sorted(users_by_id.keys()):
        user = users_by_id[user_id]
        user_name = first_non_empty_str(user, ("full_name", "name")) or user_id
        groups = user_groups.get(user_id, set())
        for level in access_levels:
            if not level.group_ids:
                continue
            match_group_ids = groups.intersection(level.group_ids)
            if not match_group_ids:
                continue
            match_group_names = sorted(group_name_by_id.get(g, g) for g in match_group_ids)
            for door_id in level.door_ids:
                door = doors_by_id.get(door_id)
                site_name = door.site_name if door else "Unknown Site"
                door_name = door.door_name if door else door_id
                effective_rows.append(
                    {
                        "site_name": site_name,
                        "door_name": door_name,
                        "door_id": door_id,
                        "user_name": user_name,
                        "user_id": user_id,
                        "granting_groups": ", ".join(match_group_names),
                        "schedule": level.schedule_text,
                        "access_level_name": level.level_name,
                    }
                )
                matrix_cells[site_name][(user_name, door_name)].add((", ".join(match_group_names), level.schedule_text))
                site_doors[site_name].add(door_name)
                site_users[site_name].add(user_name)

    # Fallback inference for orgs where nested group-to-level links are not exposed.
    # We only infer when no explicit grants were found for that user/site.
    granted_user_sites: DefaultDict[str, Set[str]] = defaultdict(set)
    for row in effective_rows:
        granted_user_sites[str(row["user_id"])].add(str(row["site_name"]))

    doors_by_site: DefaultDict[str, List[DoorInfo]] = defaultdict(list)
    for door in doors_by_id.values():
        doors_by_site[door.site_name].append(door)

    known_site_names = set(doors_by_site.keys())
    for user_id in sorted(users_by_id.keys()):
        user = users_by_id[user_id]
        user_name = first_non_empty_str(user, ("full_name", "name")) or user_id
        group_ids = user_groups.get(user_id, set())
        for group_id in sorted(group_ids):
            group_name = group_name_by_id.get(group_id, group_id)
            schedule_inferred = _infer_schedule_from_group_name(group_name)
            if not schedule_inferred:
                continue
            site_name = _infer_site_from_group_name(group_name, known_site_names)
            if not site_name:
                continue
            if site_name in granted_user_sites.get(user_id, set()):
                continue
            for door in doors_by_site.get(site_name, []):
                effective_rows.append(
                    {
                        "site_name": site_name,
                        "door_name": door.door_name,
                        "door_id": door.door_id,
                        "user_name": user_name,
                        "user_id": user_id,
                        "granting_groups": group_name,
                        "schedule": schedule_inferred,
                        "access_level_name": "(inferred from group name)",
                    }
                )
                matrix_cells[site_name][(user_name, door.door_name)].add((group_name, schedule_inferred))
                site_doors[site_name].add(door.door_name)
                site_users[site_name].add(user_name)

    snapshot_by_camera_id: Dict[str, Dict[str, Any]] = {}
    for row in camera_snapshot_rows:
        if not isinstance(row, dict):
            continue
        cid = first_non_empty_str(row, ("camera_id", "id", "device_id"))
        if cid:
            snapshot_by_camera_id[cid] = row

    site_name_by_id: Dict[str, str] = {}
    for door in doors_by_id.values():
        if door.site_id and door.site_name and door.site_id not in site_name_by_id:
            site_name_by_id[door.site_id] = door.site_name

    door_camera_site_by_id: Dict[str, str] = {}
    for door in doors_list:
        if not isinstance(door, dict):
            continue
        site_obj = door.get("site")
        site_name = "Unknown Site"
        if isinstance(site_obj, dict):
            site_name = first_non_empty_str(site_obj, ("name", "site_name", "siteName")) or site_name
        else:
            site_name = first_non_empty_str(door, ("site_name", "siteName")) or site_name
        cinfo = door.get("camera_info")
        if not isinstance(cinfo, dict):
            continue
        for key in ("inside_camera_id", "outside_camera_id", "intercom_camera_id"):
            cid = cinfo.get(key)
            if isinstance(cid, str) and cid.strip() and site_name != "Unknown Site":
                door_camera_site_by_id[cid.strip()] = site_name

    camera_asset_map = _load_camera_asset_map(project_root)
    manual_camera_by_site: Dict[str, Dict[str, Dict[str, Any]]] = {}
    manual_doors_by_site: Dict[str, List[Dict[str, Any]]] = {}
    manual_floorplan_rows: List[Dict[str, Any]] = []
    for site_name, site_obj in manual_site_lookup.items():
        camera_lookup: Dict[str, Dict[str, Any]] = {}
        for cam in _safe_list(site_obj.get("cameras")):
            if not isinstance(cam, dict):
                continue
            for key in (
                str(cam.get("camera_id") or "").strip(),
                _normalize_serial_token(str(cam.get("camera_serial") or "")),
                str(cam.get("camera_name") or "").strip(),
            ):
                if key:
                    camera_lookup[key] = cam
        manual_camera_by_site[site_name] = camera_lookup
        manual_doors_by_site[site_name] = [d for d in _safe_list(site_obj.get("doors")) if isinstance(d, dict)]
        for fp in _safe_list(site_obj.get("floorplans")):
            if not isinstance(fp, dict):
                continue
            manual_floorplan_rows.append(
                {
                    "site_name": site_name,
                    "floorplan_name": str(fp.get("name") or ""),
                    "image_path": _resolve_reference_image_path(project_root, str(fp.get("image_path") or "")),
                    "notes": str(fp.get("notes") or ""),
                }
            )

    camera_rows: List[Dict[str, Any]] = []
    camera_ids_seen: Set[str] = set()
    for camera in cameras_list:
        if not isinstance(camera, dict):
            continue
        camera_id = first_non_empty_str(camera, ("camera_id", "device_id", "id")) or "unknown-camera-id"
        camera_ids_seen.add(camera_id)
        camera_name = first_non_empty_str(camera, ("name", "camera_name", "device_name")) or camera_id
        site_obj = camera.get("site")
        site_name = "Unknown Site"
        if isinstance(site_obj, dict):
            site_name = first_non_empty_str(site_obj, ("name", "site_name", "siteName")) or site_name
        elif isinstance(site_obj, str) and site_obj.strip():
            site_name = site_obj.strip()
        else:
            site_name = first_non_empty_str(camera, ("site_name", "siteName", "site")) or site_name
        if site_name == "Unknown Site":
            site_id = first_non_empty_str(camera, ("site_id", "siteId"))
            if site_id and site_id in site_name_by_id:
                site_name = site_name_by_id[site_id]
        if site_name == "Unknown Site" and camera_id in door_camera_site_by_id:
            site_name = door_camera_site_by_id[camera_id]

        camera_serial = first_non_empty_str(camera, ("serial", "camera_serial", "device_serial")) or ""
        serial_normalized = _normalize_serial_token(camera_serial)
        mapped = camera_asset_map.get(serial_normalized, {})
        camera_model = first_non_empty_str(camera, ("model", "camera_model", "device_model")) or ""
        camera_mac = first_non_empty_str(camera, ("mac", "mac_address", "camera_mac")) or ""
        camera_ip = first_non_empty_str(camera, ("ip", "ip_address", "camera_ip")) or ""
        network_connectivity = ""
        mount_image_path = ""
        if isinstance(mapped, dict):
            camera_model = str(mapped.get("camera_model") or camera_model)
            camera_mac = str(mapped.get("camera_mac") or camera_mac)
            camera_ip = str(mapped.get("camera_ip") or camera_ip)
            network_connectivity = str(mapped.get("network_connectivity") or "")
            mount_image_path = str(mapped.get("mount_image_path") or "")
        mount_image_path = _resolve_mount_image_path(project_root, serial_normalized, mount_image_path)
        manual_cam = (
            manual_camera_by_site.get(site_name, {}).get(camera_id)
            or manual_camera_by_site.get(site_name, {}).get(serial_normalized)
            or manual_camera_by_site.get(site_name, {}).get(camera_name)
        )
        if isinstance(manual_cam, dict):
            if str(manual_cam.get("switch_name") or "").strip():
                network_connectivity = f"{str(manual_cam.get('switch_name')).strip()}:{str(manual_cam.get('switch_port') or '').strip()}".strip(":")
            mount_images = _safe_list(manual_cam.get("image_paths"))
            if mount_images and str(mount_images[0] or "").strip():
                mount_image_path = _resolve_reference_image_path(project_root, str(mount_images[0]).strip())
            manual_comments = str(manual_cam.get("comments") or "")
            placement_notes = str(manual_cam.get("placement_notes") or "")
            switch_name = str(manual_cam.get("switch_name") or "")
            switch_port = str(manual_cam.get("switch_port") or "")
        else:
            manual_comments = ""
            placement_notes = ""
            switch_name = ""
            switch_port = ""

        camera_rows.append(
            {
                "site_name": site_name,
                "camera_name": camera_name,
                "camera_id": camera_id,
                "camera_serial": camera_serial,
                "camera_model": camera_model,
                "camera_mac": camera_mac,
                "camera_ip": camera_ip,
                "network_connectivity": network_connectivity,
                "switch_name": switch_name,
                "switch_port": switch_port,
                "placement_notes": placement_notes,
                "manual_comments": manual_comments,
                "mount_image_path": mount_image_path,
                "snapshot_path": str((snapshot_by_camera_id.get(camera_id) or {}).get("saved_path") or ""),
            }
        )

    # Fallback camera rows from door camera links when cameras endpoint is sparse.
    for door in doors_list:
        if not isinstance(door, dict):
            continue
        site_obj = door.get("site")
        site_name = "Unknown Site"
        if isinstance(site_obj, dict):
            site_name = first_non_empty_str(site_obj, ("name", "site_name", "siteName")) or site_name
        else:
            site_name = first_non_empty_str(door, ("site_name", "siteName")) or site_name

        cinfo = door.get("camera_info")
        if not isinstance(cinfo, dict):
            continue
        for key in ("inside_camera_id", "outside_camera_id", "intercom_camera_id"):
            cid = cinfo.get(key)
            if not isinstance(cid, str) or not cid.strip():
                continue
            camera_id = cid.strip()
            if camera_id in camera_ids_seen:
                continue
            camera_ids_seen.add(camera_id)
            camera_rows.append(
                {
                    "site_name": site_name,
                    "camera_name": f"{str(door.get('name') or 'Door')} ({key})",
                    "camera_id": camera_id,
                    "camera_serial": "",
                    "camera_model": "",
                    "camera_mac": "",
                    "camera_ip": "",
                    "network_connectivity": "",
                    "switch_name": "",
                    "switch_port": "",
                    "placement_notes": "",
                    "manual_comments": "",
                    "mount_image_path": "",
                    "snapshot_path": str((snapshot_by_camera_id.get(camera_id) or {}).get("saved_path") or ""),
                }
            )

    user_summary_rows: List[Dict[str, Any]] = []
    user_pin_rows: List[Dict[str, Any]] = []
    alarm_keycode_rows: List[Dict[str, Any]] = []
    explicit_keycode_sites_by_user: DefaultDict[str, Set[str]] = defaultdict(set)
    doors_by_user: DefaultDict[str, Set[str]] = defaultdict(set)
    sites_by_user: DefaultDict[str, Set[str]] = defaultdict(set)
    for row in effective_rows:
        user_id = str(row["user_id"])
        doors_by_user[user_id].add(str(row["door_name"]))
        sites_by_user[user_id].add(str(row["site_name"]))

    for site_obj in alarm_keycodes_by_site_rows:
        if not isinstance(site_obj, dict):
            continue
        for row in _parse_alarm_keycode_rows(site_obj):
            if row.get("user_id"):
                explicit_keycode_sites_by_user[row["user_id"]].add(row["site_name"])
            alarm_keycode_rows.append(row)

    for user_id in sorted(users_by_id.keys()):
        user = users_by_id[user_id]
        user_name = first_non_empty_str(user, ("full_name", "name")) or user_id
        detail = user_detail_by_id.get(user_id)
        site_pins = _extract_user_site_pins(detail)
        pin_parts = [f"{site}: {pin}" for site, pin in sorted(site_pins.items())]
        user_summary_rows.append(
            {
                "user_name": user_name,
                "user_id": user_id,
                "email": first_non_empty_str(user, ("email", "external_id")) or "",
                "sites": ", ".join(sorted(sites_by_user.get(user_id, set()))),
                "doors": ", ".join(sorted(doors_by_user.get(user_id, set()))),
                "pin_codes": "; ".join(pin_parts),
            }
        )
        user_pin_rows.extend(
            _build_user_pin_rows(
                user_name=user_name,
                user_id=user_id,
                detail=detail,
                associated_sites=sites_by_user.get(user_id, set()),
                excluded_sites=explicit_keycode_sites_by_user.get(user_id, set()),
            )
        )

    # Prefer explicit alarms keycodes when available.
    for row in alarm_keycode_rows:
        pin = str(row.get("keycode") or "")
        if not pin:
            continue
        user_pin_rows.append(
            {
                "user_name": str(row.get("user_name") or ""),
                "user_id": str(row.get("user_id") or ""),
                "site_name": str(row.get("site_name") or ""),
                "pin_code": pin,
                "pin_source": "explicit_alarm_keycode",
            }
        )

    _write_csv(
        csv_dir / "doors_with_schedules.csv",
        door_schedule_rows,
        ["site_name", "door_name", "door_id", "access_level_name", "schedule", "granting_groups"],
    )
    _write_csv(
        csv_dir / "cameras_by_site.csv",
        camera_rows,
        [
            "site_name",
            "camera_name",
            "camera_id",
            "camera_serial",
            "camera_model",
            "camera_mac",
            "camera_ip",
            "network_connectivity",
            "switch_name",
            "switch_port",
            "placement_notes",
            "manual_comments",
            "mount_image_path",
            "snapshot_path",
        ],
    )
    # Backward-compatible alias for previous output name.
    _write_csv(
        csv_dir / "cameras_health_by_site.csv",
        camera_rows,
        [
            "site_name",
            "camera_name",
            "camera_id",
            "camera_serial",
            "camera_model",
            "camera_mac",
            "camera_ip",
            "network_connectivity",
            "switch_name",
            "switch_port",
            "placement_notes",
            "manual_comments",
            "mount_image_path",
            "snapshot_path",
        ],
    )
    manual_door_rows: List[Dict[str, Any]] = []
    for site_name, rows in manual_doors_by_site.items():
        for row in rows:
            manual_door_rows.append(
                {
                    "site_name": site_name,
                    "door_name": str(row.get("door_name") or ""),
                    "door_id": str(row.get("door_id") or ""),
                    "placement_notes": str(row.get("placement_notes") or ""),
                    "switch_name": str(row.get("switch_name") or ""),
                    "switch_port": str(row.get("switch_port") or ""),
                    "image_paths": ", ".join(str(x) for x in _safe_list(row.get("image_paths")) if str(x).strip()),
                    "comments": str(row.get("comments") or ""),
                }
            )
    _write_csv(
        csv_dir / "manual_doors_context.csv",
        manual_door_rows,
        ["site_name", "door_name", "door_id", "placement_notes", "switch_name", "switch_port", "image_paths", "comments"],
    )
    _write_csv(
        csv_dir / "manual_floorplans.csv",
        manual_floorplan_rows,
        ["site_name", "floorplan_name", "image_path", "notes"],
    )
    _write_csv(
        csv_dir / "users_access_summary.csv",
        user_summary_rows,
        ["user_name", "user_id", "email", "sites", "doors", "pin_codes"],
    )
    _write_csv(
        csv_dir / "alarm_keycodes_by_site.csv",
        sorted(
            alarm_keycode_rows,
            key=lambda x: (
                str(x.get("site_name", "")),
                str(x.get("user_name", "")),
            ),
        ),
        ["site_name", "user_name", "user_id", "partitions", "keycode", "status", "keycode_masked", "source_endpoint"],
    )
    _write_csv(
        csv_dir / "user_site_alarm_pins.csv",
        sorted(
            user_pin_rows,
            key=lambda x: (
                str(x.get("site_name", "")),
                str(x.get("user_name", "")),
                str(x.get("pin_source", "")),
            ),
        ),
        ["user_name", "user_id", "site_name", "pin_code", "pin_source"],
    )
    _write_csv(
        csv_dir / "effective_user_door_access.csv",
        effective_rows,
        ["site_name", "door_name", "door_id", "user_name", "user_id", "granting_groups", "schedule", "access_level_name"],
    )
    _write_site_status_reports(
        run_folder=run_folder,
        door_schedule_rows=door_schedule_rows,
        camera_rows=camera_rows,
        effective_rows=effective_rows,
        alarm_keycode_rows=alarm_keycode_rows,
        site_address_by_name=site_address_by_name,
        manual_site_by_name=manual_site_lookup,
    )

    matrix_markdown_blocks: List[str] = []
    matrix_rows_by_site: Dict[str, List[Dict[str, Any]]] = {}
    matrix_headers_by_site: Dict[str, List[str]] = {}
    for site_name in sorted(matrix_cells.keys()):
        users_sorted = sorted(site_users[site_name])
        doors_sorted = sorted(site_doors[site_name])
        cell_map = matrix_cells[site_name]

        matrix_rows: List[Dict[str, Any]] = []
        for user_name in users_sorted:
            row: Dict[str, Any] = {"User": user_name}
            for door_name in doors_sorted:
                grants = sorted(cell_map.get((user_name, door_name), set()))
                if not grants:
                    row[door_name] = ""
                else:
                    row[door_name] = " || ".join(f"{times} via {group}" for group, times in grants)
            matrix_rows.append(row)

        matrix_rows_by_site[site_name] = matrix_rows
        matrix_headers_by_site[site_name] = ["User"] + doors_sorted
        _write_csv(matrix_dir / f"{_slug(site_name)}_door_user_matrix.csv", matrix_rows, ["User"] + doors_sorted)
        matrix_markdown_blocks.append(_matrix_markdown(site_name, users_sorted, doors_sorted, cell_map))

    report_lines: List[str] = []
    report_lines.append("# Verkada AsBuilt Report v2")
    report_lines.append("")
    report_lines.append(f"- Doors discovered: {len(doors_by_id)}")
    report_lines.append(f"- Users discovered: {len(users_by_id)}")
    report_lines.append(f"- Cameras discovered: {len(camera_rows)}")
    report_lines.append("")
    report_lines.append("## Doors and Associated Schedules")
    report_lines.append("")
    report_lines.append("See `csv/doors_with_schedules.csv` for full details.")
    report_lines.append("")
    report_lines.append("## Cameras, Sites, and Snapshots")
    report_lines.append("")
    report_lines.append("See `csv/cameras_by_site.csv` for full details.")
    report_lines.append("")
    report_lines.append("Manual physical context: `csv/manual_doors_context.csv`, `csv/manual_floorplans.csv`")
    report_lines.append("")
    report_lines.append("Per-site status docs: `site_reports/index.md`")
    report_lines.append("")
    report_lines.append("## Users, Sites, Doors, and PINs")
    report_lines.append("")
    report_lines.append(
        "See `csv/users_access_summary.csv`, `csv/alarm_keycodes_by_site.csv`, `csv/user_site_alarm_pins.csv`, and `csv/effective_user_door_access.csv` for full details."
    )
    report_lines.append("")
    report_lines.append("## Site Door/User Matrix")
    report_lines.append("")
    if matrix_markdown_blocks:
        report_lines.extend(matrix_markdown_blocks)
    else:
        report_lines.append("No user-door grants could be generated from available data.")

    report_path = run_folder / "report.md"
    report_path.write_text("\n".join(report_lines), encoding="utf-8")
    warning_path = run_folder / "_xlsx_warning.txt"
    try:
        _write_xlsx_workbook(
            run_folder=run_folder,
            door_schedule_rows=door_schedule_rows,
            camera_rows=camera_rows,
            user_summary_rows=user_summary_rows,
            user_pin_rows=user_pin_rows,
            alarm_keycode_rows=alarm_keycode_rows,
            effective_rows=effective_rows,
            matrix_rows_by_site=matrix_rows_by_site,
            matrix_headers_by_site=matrix_headers_by_site,
        )
        if warning_path.exists():
            warning_path.unlink()
    except Exception as exc:
        warning_path.write_text(str(exc), encoding="utf-8")
    return report_path
