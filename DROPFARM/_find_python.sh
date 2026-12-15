# Sourced by the .command launchers: sets PY to a working Python 3.
PY=""
for p in /Applications/Houdini/Houdini*/Frameworks/Python.framework/Versions/3.*/bin/python3; do
  [ -x "$p" ] && PY="$p"
done
if [ -z "$PY" ]; then
  for p in /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    [ -x "$p" ] && { PY="$p"; break; }
  done
fi
# Apple's /usr/bin/python3 only works once the Xcode command line tools are installed.
if [ -z "$PY" ] && xcode-select -p >/dev/null 2>&1 && [ -x /usr/bin/python3 ]; then PY=/usr/bin/python3; fi
if [ -z "$PY" ]; then
  echo "No Python 3 found. Install Houdini, or Python from https://www.python.org/downloads/"
  read -n1 -p "Press any key to close"; exit 1
fi
