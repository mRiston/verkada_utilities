# Verkada AsBuilt v2

Fresh rewrite for generating clean AsBuilt reports from Verkada data.

## What this report includes

- Doors with their associated schedules
- Cameras, associated sites, and latest snapshot capture status
- Users with associated sites, granted doors, and PIN codes (when available from API payloads)
- Per-site Doors x Users matrix showing:
  - whether access exists
  - access time windows
  - granting group name(s)

## Project layout

- `src/verkada_asbuilt_v2/client.py`: API client and data collection
- `src/verkada_asbuilt_v2/reporting.py`: report and matrix generator
- `src/verkada_asbuilt_v2/main.py`: CLI entrypoint

## Setup

```bash
cd /Users/mike/Library/CloudStorage/OneDrive-Personal/vscode_mikerepo/mikerepo/Verkada-AsBuilt/Verkada-AsBuilt-v2
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Run

### Option A: Collect + report in one command

```bash
PYTHONPATH=src python -m verkada_asbuilt_v2.main all --api-key "YOUR_API_KEY"
```

### Option B: Collect first, then render report

```bash
PYTHONPATH=src python -m verkada_asbuilt_v2.main collect --api-key "YOUR_API_KEY"
PYTHONPATH=src python -m verkada_asbuilt_v2.main report --run-folder output/<timestamp>
```

### Option C: Camera-only diagnostics

```bash
PYTHONPATH=src python -m verkada_asbuilt_v2.main cameras --api-key "YOUR_API_KEY"
```

## Outputs

Per run folder:

- `raw/*.json` raw API responses
- `raw/camera_diagnostics_summary.json` camera discovery + snapshot diagnostics summary
- `csv/doors_with_schedules.csv`
- `csv/cameras_by_site.csv` (camera listing + snapshot path)
- `csv/manual_doors_context.csv` (manual door placement, switch port, comments, images)
- `csv/manual_floorplans.csv` (manual floorplan references)
- `csv/users_access_summary.csv`
- `csv/alarm_keycodes_by_site.csv`
- `csv/user_site_alarm_pins.csv`
- `csv/effective_user_door_access.csv`
- `csv/matrices/<site_slug>_door_user_matrix.csv`
- `report.md` human-readable report
- `report.xlsx` all sections + per-site matrices in one workbook
- `site_reports/index.md` plus one markdown status report per site
- `site_reports/docx/*.docx` one Word report per site
- `assets/camera_snapshots/*` camera snapshot images (when endpoint access is available)

## Manual Physical Context (floorplans, switch ports, door/camera placement)

1. Initialize template:
```bash
python tools/manual_context_tool.py init
```
2. Edit `manual_context.yaml` and add site floorplans, door/camera placement details, switch ports, free-form comments, and image paths.
3. Validate/build:
```bash
python tools/manual_context_tool.py validate --file manual_context.yaml
python tools/manual_context_tool.py build --file manual_context.yaml
```
4. Run report generation as normal. The report consumes `manual_context.normalized.json` automatically.

## Notes

- Camera APIs vary by org; collector tries multiple endpoint candidates by default.
- Camera snapshot APIs vary by org/permissions; snapshots are attempted via candidate endpoints and skipped gracefully when unavailable.
  - Default candidates are `cameras/v1/footage/thumbnails/latest`, `cameras/v1/footage/thumbnails`, and `cameras/v1/footage/thumbnails/link`.
  - Use `cameras` mode for verbose endpoint-by-endpoint diagnostics when troubleshooting.
  - Successful per-camera snapshot strategy is cached in `output/_camera_snapshot_strategy_cache.json` so future runs try the known-good method first and only fall back to full probing when needed.
- PIN output depends on what the tenant returns in user detail payloads.
- Alarm keycodes are collected per-site from candidate alarms endpoints and written to `csv/alarm_keycodes_by_site.csv`.
- Some tenants may return masked keycodes (for example `******`) instead of plaintext.
- If a camera endpoint is unavailable, report still renders from available access data.
