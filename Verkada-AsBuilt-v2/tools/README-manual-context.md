# Manual Context Tool

This tool manages extra physical metadata not available from Verkada APIs.

## What it captures
- Site floorplans (image files + notes)
- Door placement notes, switch port mapping, and photos
- Camera placement notes, switch port mapping, and photos
- Free-form comments

## Quick start
```bash
cd /Users/mike/Library/CloudStorage/OneDrive-Personal/vscode_mikerepo/mikerepo/Verkada-AsBuilt/Verkada-AsBuilt-v2
python3 tools/manual_context_tool.py init
cp manual_context.yaml.example manual_context.yaml
# edit manual_context.yaml
python3 tools/manual_context_tool.py validate --file manual_context.yaml
python3 tools/manual_context_tool.py build --file manual_context.yaml
```

`build` writes `manual_context.normalized.json`, which is consumed by report generation.
