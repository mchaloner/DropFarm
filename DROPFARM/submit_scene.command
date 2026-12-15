#!/bin/bash
# Double-click on macOS, then drag your .aep / .c4d / .hip into the window when asked.
cd "$(dirname "$0")"
source ./_find_python.sh
"$PY" submit.py "$@"
read -n1 -p "Press any key to close"
