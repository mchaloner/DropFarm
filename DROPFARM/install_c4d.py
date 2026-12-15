#!/usr/bin/env python3
"""Adds "Dropfarm Submit" to Cinema 4D's Extensions > User Scripts menu on this machine.

Run once per machine you submit from (re-run after installing a new Cinema 4D version):
    python3 install_c4d.py

It writes a two-line stub into each Cinema 4D preferences folder it finds:
    Windows: %APPDATA%/Maxon/Maxon Cinema 4D 2026_XXXXXXXX/library/scripts/Dropfarm Submit.py
    macOS:   ~/Library/Preferences/Maxon/Maxon Cinema 4D 2026_XXXXXXXX/library/scripts/...
The stub runs cinema4d/dropfarm_submit_c4d.py from this Dropfarm folder, so updates in Dropbox
reach Cinema 4D automatically.

For After Effects, run install_ae.py instead (adds a Window > Dropfarm Submit panel).
"""
import glob
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__)).replace("\\", "/")

STUB = '''# Dropfarm submit - installed by install_c4d.py. The real script lives in the Dropfarm folder:
import os
DROPFARM = r"%s"
_path = os.path.join(DROPFARM, "cinema4d", "dropfarm_submit_c4d.py")
_g = dict(globals(), DROPFARM=DROPFARM, __file__=_path)
exec(compile(open(_path, encoding="utf-8").read(), _path, "exec"), _g)
'''


def pref_dirs():
    if os.name == "nt":
        base = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "Maxon")
    elif sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Preferences", "Maxon")
    else:
        base = os.path.join(os.path.expanduser("~"), ".config", "Maxon")
    dirs = []
    for d in sorted(glob.glob(os.path.join(base, "*"))):
        # GUI prefs end in an 8-character id; Commandline (_x), c4dpy (_p) etc. have suffixes.
        if os.path.isdir(d) and "cinema 4d" in os.path.basename(d).lower() \
                and re.search(r"_[0-9A-Fa-f]{8}$", os.path.basename(d)):
            dirs.append(d)
    return dirs


def main():
    dirs = pref_dirs()
    if not dirs:
        print("No Cinema 4D preference folders found. Start Cinema 4D once, then run this again.")
        return 1
    for d in dirs:
        scripts = os.path.join(d, "library", "scripts")
        os.makedirs(scripts, exist_ok=True)
        path = os.path.join(scripts, "Dropfarm Submit.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(STUB % HERE)
        print("Installed: %s" % path)
    print("\nRestart Cinema 4D. You'll find 'Dropfarm Submit' under Extensions > User Scripts")
    print("(you can drag it from the Script Manager onto a palette for a button).")
    print("\nFor After Effects, run install_ae (adds a Window > Dropfarm Submit panel).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
