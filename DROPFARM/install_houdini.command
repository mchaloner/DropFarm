#!/bin/bash
# Double-click on macOS.
cd "$(dirname "$0")"
source ./_find_python.sh
"$PY" install_houdini.py "$@"
