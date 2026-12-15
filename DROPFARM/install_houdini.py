#!/usr/bin/env python3
"""Adds the Dropfarm menu, shelf and ROP right-click entry to Houdini on this machine.

Run once per machine you submit from (re-run after installing a new Houdini version):
    python3 install_houdini.py

It writes a small package file into each Houdini preferences folder it finds:
    macOS:   ~/Library/Preferences/houdini/<version>/packages/dropfarm.json
    Windows: ~/Documents/houdini<version>/packages/dropfarm.json
pointing at this Dropfarm folder, so updates in Dropbox reach Houdini automatically.
"""
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__)).replace("\\", "/")


def pref_dirs():
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        pattern = os.path.join(home, "Library", "Preferences", "houdini", "[0-9]*.[0-9]*")
    elif os.name == "nt":
        docs = os.path.join(os.environ.get("USERPROFILE", home), "Documents")
        pattern = os.path.join(docs, "houdini[0-9]*.[0-9]*")
    else:
        pattern = os.path.join(home, "houdini[0-9]*.[0-9]*")
    return sorted(d for d in glob.glob(pattern) if os.path.isdir(d))


def main():
    package = {
        "env": [
            {"DROPFARM": HERE},
            {"PYTHONPATH": {"value": "$DROPFARM/houdini/python", "method": "append"}},
        ],
        "path": "$DROPFARM/houdini",
    }
    dirs = pref_dirs()
    if not dirs:
        print("No Houdini preference folders found. Start Houdini once, then run this again.")
        return 1
    for d in dirs:
        pkg_dir = os.path.join(d, "packages")
        os.makedirs(pkg_dir, exist_ok=True)
        path = os.path.join(pkg_dir, "dropfarm.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(package, fh, indent=2)
        print("Installed: %s" % path)
    print("\nRestart Houdini. You'll get a 'Dropfarm' menu, a 'Submit to Dropfarm...' entry when you")
    print("right-click a ROP, and a Dropfarm shelf (add it with the + on any shelf tab bar).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
