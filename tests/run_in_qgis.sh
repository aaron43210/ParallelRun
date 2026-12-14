#!/bin/sh
# Run a Python file with the Python that QGIS uses, on macOS and Linux.
# Usage: tests/run_in_qgis.sh tests/smoke_plugin.py

# own settings folder, so a test never touches the real QGIS profile
export QGIS_CUSTOM_CONFIG_PATH="${TMPDIR:-/tmp}/parallelrun_test_profile"
export QT_QPA_PLATFORM=offscreen

# Linux: QGIS uses the Python of the system
if [ "$(uname)" != "Darwin" ]; then
  export QGIS_PREFIX_PATH="${QGIS_PREFIX_PATH:-/usr}"
  export PYTHONPATH="$QGIS_PREFIX_PATH/share/qgis/python:$QGIS_PREFIX_PATH/share/qgis/python/plugins"
  exec python3 "$@"
fi

# macOS: QGIS brings its own Python.
# uses QGIS_APP if set, otherwise the first QGIS*.app in /Applications
if [ -z "$QGIS_APP" ]; then
  for candidate in /Applications/QGIS*.app; do QGIS_APP="$candidate"; break; done
fi
app="$QGIS_APP/Contents"
lib=$(dirname "$(find "$app/Resources" -type d -name encodings | head -1)")
export PYTHONPATH="$lib:$lib/lib-dynload:$lib/site-packages:$app/Resources/qgis/python:$app/Resources/qgis/python/plugins"
export PROJ_DATA=$(dirname "$(find "$app/Resources" -name proj.db | head -1)")
python=$(ls "$app"/MacOS/python3.[0-9]* | grep -v -- -config | head -1)
exec "$python" "$@"
