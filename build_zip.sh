#!/bin/sh
# Build parallel_anything.zip, the file to upload to plugins.qgis.org.
# It packs the last commit, so uncommitted changes never get in by mistake.
set -e
cd "$(dirname "$0")"
git archive --format=zip --prefix=parallelrun/ --add-file=LICENSE --add-file=README.md \
  -o parallel_anything.zip HEAD:parallelrun
unzip -l parallel_anything.zip
