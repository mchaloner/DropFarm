#!/bin/bash
# Double-click on macOS.
cd "$(dirname "$0")"
source ./_find_python.sh
"$PY" dropfarm_launcher.py "$@"
