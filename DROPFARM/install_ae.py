#!/usr/bin/env python3
"""Adds the Dropfarm Submit panel to After Effects on this machine (Window > Dropfarm Submit, dockable).

Run once per machine you submit from (re-run after installing a new After Effects version):
    python3 install_ae.py

It writes a small stub into your own After Effects scripts folder - no admin rights needed:
    Windows: %APPDATA%/Adobe/After Effects/<version>/Scripts/ScriptUI Panels/Dropfarm Submit.jsx
    macOS:   ~/Library/Preferences/Adobe/After Effects/<version>/Scripts/ScriptUI Panels/Dropfarm Submit.jsx
The stub loads aftereffects/Dropfarm.jsx from this Dropfarm folder, so updates in Dropbox reach
After Effects automatically (at its next start). It never overwrites a panel it didn't install
(e.g. your own Dropfarm.jsx job browser).
"""
import glob
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__)).replace("\\", "/")

MARKER = "installed by install_ae.py"
NAME = "Dropfarm Submit.jsx"
OLD_NAME = "Dropfarm.jsx"        # name used by the first version of this installer

STUB = """// Dropfarm Submit panel - installed by install_ae.py. The real panel lives in the Dropfarm folder,
// so updates in Dropbox reach After Effects at its next start.
(function (thisObj) {
    var root = "%(root)s";
    var panel = File(root + "/aftereffects/Dropfarm.jsx");
    if (!panel.exists) {
        var p = thisObj instanceof Panel ? thisObj : new Window("palette", "Dropfarm Submit");
        p.add("statictext", undefined, "Dropfarm folder not found: " + root + "  (re-run install_ae)");
        if (p instanceof Window) p.show(); else p.layout.layout(true);
        return;
    }
    $.global.__dropfarmRoot = root;
    $.global.__dropfarmPanelHost = thisObj instanceof Panel ? thisObj : null;
    $.evalFile(panel);
})(this);
"""


def is_ours(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return MARKER in fh.read(400)
    except OSError:
        return False


def version_dirs():
    if os.name == "nt":
        base = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "Adobe", "After Effects")
    elif sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Preferences", "Adobe", "After Effects")
    else:
        base = os.path.join(os.path.expanduser("~"), ".config", "Adobe", "After Effects")
    return sorted(d for d in glob.glob(os.path.join(base, "*"))
                  if os.path.isdir(d) and re.fullmatch(r"\d+\.\d+", os.path.basename(d)))


def main():
    dirs = version_dirs()
    if not dirs:
        print("No After Effects preference folders found. Start After Effects once, quit it, then run this again.")
        return 1
    stub = STUB % {"root": HERE.replace('"', '\\"')}
    for d in dirs:
        panels = os.path.join(d, "Scripts", "ScriptUI Panels")
        os.makedirs(panels, exist_ok=True)
        # Tidy up a stub from the first version of this installer - but only if it's ours.
        old = os.path.join(panels, OLD_NAME)
        if is_ours(old):
            os.remove(old)
            print("Removed the old stub: %s" % old)
        path = os.path.join(panels, NAME)
        if os.path.exists(path) and not is_ours(path):
            print("Skipped (a different %s is already there): %s" % (NAME, path))
            continue
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(stub)
        print("Installed: %s" % path)
    print("\nRestart After Effects and open Window > Dropfarm Submit, then dock the panel wherever you like.")
    print("Also turn on Settings > Scripting & Expressions > 'Allow Scripts to Write Files and Access Network'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
