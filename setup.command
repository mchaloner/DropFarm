#!/bin/bash
# Dropfarm setup - double-click on macOS (the first time: right-click > Open).
cd "$(dirname "$0")"
source ./DROPFARM/_find_python.sh
"$PY" setup.py "$@"
