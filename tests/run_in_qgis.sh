#!/bin/sh
# Run a Python file with the Python bundled in QGIS on macOS.
# Usage: tests/run_in_qgis.sh tests/smoke_plugin.py
app="${QGIS_APP:-/Applications/QGIS-LTR.app}/Contents"
lib=$(dirname "$(find "$app/Resources" -type d -name encodings | head -1)")
export PYTHONPATH="$lib:$lib/lib-dynload:$lib/site-packages:$app/Resources/qgis/python:$app/Resources/qgis/python/plugins"
export PROJ_DATA=$(dirname "$(find "$app/Resources" -name proj.db | head -1)")
export QT_QPA_PLATFORM=offscreen
exec "$app/MacOS/python3.12" "$@"
