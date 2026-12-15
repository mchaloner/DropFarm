"""Submit ROPs from the current Houdini session to the Dropfarm manager.

Used by the Dropfarm main menu, the ROP right-click menu and the shelf tool:
    import dropfarm_submit; dropfarm_submit.submit()
"""
import getpass
import hashlib
import os
import shutil
import socket
import sys
import time
import webbrowser

import hou

ROOT = os.environ.get("DROPFARM") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import common  # noqa: E402

SNAPSHOT_DIR = "dropfarm_snapshots"


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _all_rops():
    rops = [n for n in hou.node("/").allSubChildren(recurse_in_locked_nodes=False) if isinstance(n, hou.RopNode)]
    rops.sort(key=lambda n: (0 if "redshift" in n.type().name().lower() else 1, n.path()))
    return rops


def _choose_rops(nodes):
    if nodes:
        return [n for n in nodes if isinstance(n, hou.RopNode)]
    selected = [n for n in hou.selectedNodes() if isinstance(n, hou.RopNode)]
    if selected:
        return selected
    rops = _all_rops()
    if not rops:
        hou.ui.displayMessage("No ROP nodes found in this scene.", severity=hou.severityType.Error)
        return []
    if len(rops) == 1:
        return rops
    picked = hou.ui.selectFromList([n.path() + "   (" + n.type().name() + ")" for n in rops],
                                   message="Choose the ROP(s) to render on the farm",
                                   title="Dropfarm", column_header="ROP", clear_on_cancel=True)
    return [rops[i] for i in picked]


def _frame_range(rop):
    trange = rop.parm("trange")
    if trange is not None and trange.eval() == 0:
        f = hou.frame()
        return f, f, 1
    if rop.parmTuple("f") is not None:
        start, end, step = rop.parmTuple("f").eval()
        return start, end, step or 1
    start, end = hou.playbar.frameRange()
    return start, end, 1


def _output_path(rop):
    for name in ("RS_outputFileNamePrefix", "picture", "vm_picture", "outputimage"):
        if rop.parm(name) is not None:
            return rop.parm(name).unexpandedString()
    return ""


def _snapshot(hip):
    """Copy the saved scene so the farm renders exactly what was submitted, even if you keep working."""
    folder = os.path.join(os.path.dirname(hip), SNAPSHOT_DIR)
    os.makedirs(folder, exist_ok=True)
    base, ext = os.path.splitext(os.path.basename(hip))
    snap = os.path.join(folder, "%s.%s%s" % (base, time.strftime("%Y%m%d_%H%M%S"), ext))
    shutil.copy2(hip, snap)
    return snap


def submit(nodes=None):
    cfg = common.load_config()
    roots = common.detect_storage_roots(cfg)
    word = common.storage_word(cfg)
    root = next(iter(roots.values()), None)
    if not root:
        hou.ui.displayMessage("Couldn't find your %s folder. Set \"%s\" in %s." % (
            word, "dropbox_root" if word == "Dropbox" else "storage_roots", common.LOCAL_CONFIG),
                              severity=hou.severityType.Error)
        return

    rops = _choose_rops(nodes)
    if not rops:
        return

    hip = hou.hipFile.path()
    if hou.hipFile.isNewFile() or hou.hipFile.hasUnsavedChanges():
        choice = hou.ui.displayMessage("The scene must be saved before submitting.",
                                       buttons=("Save and submit", "Cancel"), default_choice=0, close_choice=1)
        if choice != 0:
            return
        if hou.hipFile.isNewFile():
            path = hou.ui.selectFile(start_directory=root, title="Save scene inside %s" % word,
                                     file_type=hou.fileType.Hip, chooser_mode=hou.fileChooserMode.Write)
            if not path:
                return
            hou.hipFile.save(hou.text.expandString(path))
        else:
            hou.hipFile.save()
        hip = hou.hipFile.path()

    account, original_rel = common.locate(hip, roots, cfg)
    if account is None:
        resolved = common._alias_candidates(hip, cfg)
        hou.ui.displayMessage(
            "This scene isn't inside any of your %s folders, so other machines can't see it.\n\n"
            "Scene:   %s\n%s\n%s folders found:\n%s\n\n"
            "Save it somewhere in %s and submit again. If it IS in %s through a drive letter "
            "Dropfarm can't see through, add  \"path_aliases\": {\"U:/\": \"<real %s path>/\"}  to %s."
            % (word, hip, ("Resolves to: %s\n" % ", ".join(resolved[1:])) if len(resolved) > 1 else "",
               word[0].upper() + word[1:], "\n".join("  %s: %s" % kv for kv in roots.items()),
               word, word, word, common.LOCAL_CONFIG),
            severity=hou.severityType.Error)
        return
    root = roots[account]

    render_hip = _snapshot(hip) if cfg.get("snapshot_scene", True) else hip
    render_rel = common.locate(render_hip, roots, cfg)[1] if render_hip != hip else original_rel
    aliases = common.path_aliases(roots, cfg)
    size, sha = os.path.getsize(render_hip), _sha256(render_hip)
    url = cfg["manager_url"].rstrip("/")
    submitted, previous_id = [], None

    for rop in rops:
        start, end, step = _frame_range(rop)
        labels = ("Job name", "Start frame", "End frame", "Step", "Frames per task (0 = auto)", "Priority (0-100)",
                  "Pool (blank = any)", "Machine limit (0 = none)", "Depends on job IDs",
                  "Frame timeout min (0 = default %s, -1 = none)" % common.fmt_frame(cfg.get("frame_timeout_minutes", 60)),
                  "Existing frames (overwrite / skip)", "Comment")
        defaults = ("%s - %s" % (os.path.splitext(os.path.basename(hip))[0], rop.name()),
                    common.fmt_frame(start), common.fmt_frame(end), common.fmt_frame(step),
                    str(cfg.get("default_chunk_size", 0)), str(cfg.get("default_priority", 50)), "", "0",
                    str(previous_id) if previous_id and len(rops) > 1 else "", "0",
                    common.existing_mode(cfg.get("default_existing_frames")), "")
        button, values = hou.ui.readMultiInput(
            "Submit %s (%s) to Dropfarm\nManager: %s" % (rop.path(), rop.type().name(), url),
            labels, buttons=("Submit", "Skip", "Cancel all"), default_choice=0, close_choice=2,
            initial_contents=defaults, title="Dropfarm submit")
        if button == 2:
            break
        if button == 1:
            continue
        name, s, e, st, chunk, pri, pool, limit, deps, timeout, existing, comment = values
        payload = {
            "app": "houdini", "app_version": hou.applicationVersionString(),
            "name": name, "user": getpass.getuser(), "host": socket.gethostname(), "comment": comment,
            "hip": render_rel, "original_hip": original_rel,
            "submit_root": root, "dropbox_account": account, "path_aliases": aliases, "rop": rop.path(),
            "frame_start": s, "frame_end": e, "frame_step": st, "chunk_size": chunk, "priority": pri,
            "pool": pool, "machine_limit": limit, "depends_on": deps, "timeout_minutes": timeout,
            "existing_frames": common.existing_mode(existing),
            "hip_size": size, "hip_sha256": sha,
            "houdini_version": hou.applicationVersionString(), "output_path": _output_path(rop),
        }
        try:
            resp = common.post_json(url + "/api/jobs", payload, timeout=15)
        except Exception as exc:  # noqa: BLE001
            hou.ui.displayMessage("Submission failed:\n%s\n\nIs the manager running at %s?" % (exc, url),
                                  severity=hou.severityType.Error)
            return
        previous_id = resp["job_id"]
        submitted.append("Job %d: %s" % (resp["job_id"], name))

    if submitted:
        choice = hou.ui.displayMessage("Submitted to Dropfarm:\n\n" + "\n".join(submitted),
                                       buttons=("OK", "Open monitor"), default_choice=0, close_choice=0)
        if choice == 1:
            open_monitor()


def open_monitor():
    webbrowser.open(common.load_config()["manager_url"])
