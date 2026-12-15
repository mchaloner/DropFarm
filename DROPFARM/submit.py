#!/usr/bin/env python3
"""Submit a scene to Dropfarm from outside Houdini: After Effects, Cinema 4D (or a Houdini ROP).

Drag a .aep / .c4d / .hip onto submit_scene.bat (Windows) or submit_scene.command (Mac),
or run it yourself:

    python3 submit.py "Projects/shot010/shot010_comp.aep"                 # asks for the rest
    python3 submit.py shot.aep --target "Main" --start 0 --end 120 \\
        --output '$DROPBOX/Projects/shot010/render/shot010_[#####].png' --yes
    python3 submit.py shot.c4d --start 0 --end 250 --yes                  # current take, scene's output

The After Effects and Cinema 4D scripts (aftereffects/, cinema4d/) call this with the comp,
frame range and output already filled in, so you only confirm and press Enter.

Like the Houdini submitter, it checks the scene is in Dropbox and saves a snapshot of it, so the
farm renders exactly what you submitted while you carry on working.
"""
import argparse
import getpass
import hashlib
import os
import shutil
import socket
import sys
import time
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import common  # noqa: E402
import apps  # noqa: E402

SNAPSHOT_DIR = "dropfarm_snapshots"   # Houdini only; AE/C4D snapshots sit beside the scene (see snapshot())

COMMON_FIELDS = [
    # (key, prompt)
    ("name", "Job name"),
    ("chunk", "Frames per task (0 = auto)"),
    ("priority", "Priority (0-100)"),
    ("pool", "Pool (blank = any)"),
    ("limit", "Machine limit (0 = none)"),
    ("deps", "Depends on job IDs"),
    ("timeout", "Frame timeout in minutes (0 = farm default, -1 = none)"),
    ("existing", "Existing frames (overwrite / skip)"),
    ("comment", "Comment"),
]
APP_FIELDS = {
    "houdini": [("target", "ROP node path, e.g. /out/Redshift_ROP1"), ("start", "Start frame"),
                ("end", "End frame"), ("step", "Step")],
    "aftereffects": [("target", "Comp name"), ("start", "Start frame (as shown in the comp)"),
                     ("end", "End frame"), ("step", "Step"),
                     ("output", "Output (image sequence with [#####], or a .mov/.mp4)"),
                     ("rs_template", "Render settings template (blank = default)"),
                     ("om_template", "Output module template (blank = default)"),
                     ("frame_offset", "Comp start frame (Composition Settings)")],
    "cinema4d": [("target", "Take (blank = the scene's current take)"), ("start", "Start frame"),
                 ("end", "End frame"), ("step", "Step"),
                 ("output", "Output path (blank = the path saved in the scene)")],
}
REQUIRED = {"houdini": ("target", "start", "end"), "aftereffects": ("target", "start", "end", "output"),
            "cinema4d": ("start", "end")}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def snapshot(scene, app):
    """Copy the saved scene so the farm renders exactly what was submitted.

    Houdini snapshots go in dropfarm_snapshots/ (the renderer restores the original $HIP).
    AE and C4D find footage and textures relative to the project's own folder, so their
    snapshots sit beside the original: shot_comp.dropfarm-20261113-153000.aep"""
    base, ext = os.path.splitext(os.path.basename(scene))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if app.NAME == "houdini":
        folder = os.path.join(os.path.dirname(scene), SNAPSHOT_DIR)
        os.makedirs(folder, exist_ok=True)
        snap = os.path.join(folder, "%s.%s%s" % (base, stamp.replace("-", "_", 1).replace("-", ""), ext))
    else:
        snap = os.path.join(os.path.dirname(scene), "%s.dropfarm-%s%s" % (base, stamp, ext))
    n, first = 1, snap
    while os.path.exists(snap):        # two submissions in the same second
        n += 1
        snap = "%s-%d%s" % (os.path.splitext(first)[0], n, ext)
    shutil.copy2(scene, snap)
    return snap


def default_name(scene, v, app):
    target = v.get("target") or ""
    if app.NAME == "houdini":
        target = target.rstrip("/").split("/")[-1]
    return "%s - %s" % (os.path.splitext(os.path.basename(scene))[0], target or app.SHORT)


def read_args_file(path):
    """key=value lines written by the AE / C4D scripts (UTF-8, '#' comments)."""
    out = {}
    with open(path, "r", encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v
    return out


def ask(label, default):
    shown = " [%s]" % default if default not in (None, "") else ""
    try:
        value = input("  %s%s: " % (label, shown))
    except EOFError:
        value = ""
    return value.strip() if value.strip() else ("" if default is None else str(default))


def main():
    cfg = common.load_config()
    ap = argparse.ArgumentParser(description="Submit an After Effects, Cinema 4D or Houdini scene to Dropfarm",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("scene", nargs="?", help="The scene file (.aep, .c4d, .hip)")
    ap.add_argument("--args-file", help="key=value file with any of these options (used by the app scripts)")
    ap.add_argument("--app", choices=sorted(apps.APPS), help="Default: from the file extension")
    ap.add_argument("--target", help="AE: comp name. C4D: take (blank = current). Houdini: ROP path")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--step")
    ap.add_argument("--output", help="Output path. $DROPBOX/... works on every machine")
    ap.add_argument("--rs-template", dest="rs_template")
    ap.add_argument("--om-template", dest="om_template")
    ap.add_argument("--frame-offset", dest="frame_offset", help="AE: the comp's start frame")
    ap.add_argument("--app-version", dest="app_version")
    ap.add_argument("--name")
    ap.add_argument("--chunk", help="Frames per task, 0 = auto")
    ap.add_argument("--priority")
    ap.add_argument("--pool")
    ap.add_argument("--limit", help="Machine limit")
    ap.add_argument("--deps", help="Job IDs this one waits for")
    ap.add_argument("--timeout", help="Frame timeout in minutes")
    ap.add_argument("--existing", help="overwrite / skip")
    ap.add_argument("--comment")
    ap.add_argument("--yes", "-y", action="store_true", help="Don't ask, use the values given")
    ap.add_argument("--no-snapshot", action="store_true")
    ap.add_argument("--open-monitor", action="store_true")
    args = ap.parse_args()
    v = {k: val for k, val in vars(args).items() if val is not None and val is not False}
    if args.args_file:
        for k, val in read_args_file(args.args_file).items():
            v.setdefault(k, val)
        try:
            os.remove(args.args_file)
        except OSError:
            pass
    yes = bool(v.get("yes")) and str(v.get("yes")).lower() not in ("0", "false", "no")

    scene = v.get("scene") or ""
    if not scene and not yes:
        print("Dropfarm submit\n")
        scene = ask("Scene file (drag it into this window)", "")
    scene = scene.strip().strip('"').strip("'")
    if not scene:
        raise SystemExit("No scene given.")
    roots = common.detect_storage_roots(cfg)
    word = common.storage_word(cfg)
    if not os.path.isabs(scene) and not os.path.isfile(scene):   # Dropbox-relative
        for root in roots.values():
            if os.path.isfile(common.to_local(scene, root)):
                scene = common.to_local(scene, root)
                break
    scene = os.path.abspath(scene)
    if not os.path.isfile(scene):
        raise SystemExit("Scene not found: %s" % scene)

    app = apps.get(v["app"]) if v.get("app") else apps.from_scene(scene)
    if app is None:
        raise SystemExit("Can't tell which app %s is for - add --app aftereffects / cinema4d / houdini" % scene)
    account, original_rel = common.locate(scene, roots, cfg)
    if account is None:
        raise SystemExit("This scene isn't inside any of your %s folders, so other machines can't see it.\n"
                         "  Scene:   %s\n  %-8s %s\nSave it in %s and submit again."
                         % (word, scene, "Dropbox:" if word == "Dropbox" else "Storage:",
                            ", ".join("%s (%s)" % (p, a) for a, p in roots.items()) or "not found", word))
    root = roots[account]
    url = cfg["manager_url"].rstrip("/")

    defaults = {"start": "", "end": "", "step": "1", "target": "", "frame_offset": "0",
                "name": "", "chunk": str(cfg.get("default_chunk_size", 0)),
                "priority": str(cfg.get("default_priority", 50)), "pool": "", "limit": "0", "deps": "",
                "timeout": "0", "existing": common.existing_mode(cfg.get("default_existing_frames")), "comment": ""}
    for k, val in defaults.items():
        v.setdefault(k, val)

    print("Dropfarm submit - %s" % app.LABEL)
    print("  Scene:   %s" % scene)
    print("  %-8s %s (%s)" % ("Dropbox:" if word == "Dropbox" else "Storage:", root, account))
    print("  Manager: %s" % url)
    if not yes:
        print("\nPress Enter to keep the value in [brackets].\n")
        for key, label in APP_FIELDS[app.NAME]:
            v[key] = ask(label, v.get(key))
        if not v.get("name"):
            v["name"] = default_name(scene, v, app)
        for key, label in COMMON_FIELDS:
            v[key] = ask(label, v.get(key))
    if not v.get("name"):
        v["name"] = default_name(scene, v, app)
    missing = [k for k in REQUIRED[app.NAME] if not str(v.get(k) or "").strip()]
    if missing:
        raise SystemExit("Missing: %s" % ", ".join(missing))

    app_args = {}
    if app.NAME != "houdini":
        if v.get("output"):
            app_args["output"] = v["output"].strip().strip('"')
            # Make the output portable: a path inside Dropbox becomes $DROPBOX/... (or stays relative).
            acc, rel = common.locate(app_args["output"], roots, cfg) if common.is_absolute_any(app_args["output"]) \
                else (None, None)
            if acc == account and rel is not None:
                app_args["output"] = "$DROPBOX/" + rel
    if app.NAME == "aftereffects":
        for k in ("rs_template", "om_template"):
            if v.get(k):
                app_args[k] = v[k]
        try:
            app_args["frame_offset"] = int(float(v.get("frame_offset") or 0))
        except ValueError:
            raise SystemExit("Comp start frame must be a number")

    use_snapshot = cfg.get("snapshot_scene", True) and not v.get("no_snapshot")
    render_scene = snapshot(scene, app) if use_snapshot else scene
    render_rel = common.locate(render_scene, roots, cfg)[1] if render_scene != scene else original_rel
    payload = {
        "app": app.NAME, "app_version": v.get("app_version") or "", "app_args": app_args,
        "name": v.get("name") or "", "user": getpass.getuser(), "host": socket.gethostname(),
        "comment": v.get("comment") or "", "hip": render_rel, "original_hip": original_rel,
        "submit_root": root, "dropbox_account": account, "path_aliases": common.path_aliases(roots, cfg),
        "rop": v.get("target") or "", "frame_start": v["start"], "frame_end": v["end"], "frame_step": v["step"],
        "chunk_size": v["chunk"], "priority": v["priority"], "pool": v["pool"], "machine_limit": v["limit"],
        "depends_on": v["deps"], "timeout_minutes": v["timeout"],
        "existing_frames": common.existing_mode(v["existing"]),
        "hip_size": os.path.getsize(render_scene), "hip_sha256": sha256(render_scene),
    }
    try:
        resp = common.post_json(url + "/api/jobs", payload, timeout=15)
    except Exception as exc:  # noqa: BLE001
        if render_scene != scene:
            try:
                os.remove(render_scene)
            except OSError:
                pass
        raise SystemExit("Submission failed: %s\nIs the manager running at %s?" % (exc, url))
    print("\nSubmitted job %d: %s" % (resp["job_id"], payload["name"] or os.path.basename(scene)))
    if render_scene != scene:
        print("  Snapshot: %s (delete it once the job has finished)" % render_scene)
    if v.get("open_monitor") or (not yes and ask("Open the farm monitor? (y/n)", "n").lower().startswith("y")):
        webbrowser.open(url)


if __name__ == "__main__":
    common.run_main(main)
