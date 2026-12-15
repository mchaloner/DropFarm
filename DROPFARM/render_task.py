"""Renders a frame range of one ROP. Runs inside hython, launched by worker.py.

Lines starting with DROPFARM_ are read by the worker for progress/errors;
everything else is just log output.
"""
import argparse
import json
import os
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402

OUTPUT_PARMS = ("RS_outputFileNamePrefix", "picture", "vm_picture", "outputimage", "sopoutput", "lopoutput")


def say(*parts):
    print(" ".join(str(p) for p in parts), flush=True)


def finish(code, msg=None):
    if msg:
        say("DROPFARM_ERROR", msg)
    sys.stdout.flush()
    sys.stderr.flush()
    # Skip all shutdown/cleanup: Redshift (and other GPU renderers) can hang or segfault
    # while unloading inside hython once rendering is done. The frames are already on disk.
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            # TerminateProcess skips DLL unload notifications, unlike os._exit/ExitProcess.
            k32.TerminateProcess(k32.GetCurrentProcess(), code)
        except Exception:  # noqa: BLE001
            pass
    os._exit(code)


def build_mapping(local_root, roots, local_roots=None, root_pairs=None, aliases=None):
    """[(foreign_prefix, local_replacement)], longest prefix first.

    - other machines' Dropbox roots -> this machine's root for the SAME account
      (business -> business, personal -> personal)
    - roots of unknown account (older workers/jobs) -> this job's root, as before
    - the submitter's virtual drives, e.g. U: -> this machine's business Dropbox
    """
    local = common.norm_path(local_root)
    local_roots = {a: common.norm_path(p) for a, p in (local_roots or {}).items() if p}
    mapping, paired = {}, set()
    for acc, root in root_pairs or []:
        root = common.norm_path(root)
        paired.add(root.lower())
        target = local_roots.get(acc)
        if target and root.lower() != target.lower():
            mapping[root] = target
    for root in roots or []:
        root = common.norm_path(root)
        if root and root.lower() not in paired and root.lower() != local.lower() \
                and root.lower() not in {p.lower() for p in local_roots.values()}:
            mapping.setdefault(root, local)
    for prefix, acc, rel in aliases or []:
        target = local_roots.get(acc)
        if target:
            mapping[common.norm_path(prefix).rstrip("/")] = (target + "/" + rel).rstrip("/") if rel else target
    return sorted(mapping.items(), key=lambda kv: len(kv[0]), reverse=True)


def remap_paths(hou, mapping):
    """Swap other machines' Dropbox roots (and virtual drives) for this machine's in every plain string parm.

    e.g. /Users/alex/Dropbox/Projects/tex.exr -> C:/Users/Alex/Dropbox/Projects/tex.exr
         U:/Production Files/render.exr        -> D:/Dropbox (Team)/Client Job/render.exr
    Parms driven by expressions/keyframes are left alone; $DROPBOX / $HIP based
    paths need no remapping at all.
    """
    if not mapping:
        return 0
    changed = 0
    for node in hou.node("/").allSubChildren(recurse_in_locked_nodes=False):
        for parm in node.parms():
            try:
                if parm.parmTemplate().type() != hou.parmTemplateType.String or parm.keyframes():
                    continue
                raw = parm.unexpandedString()
            except Exception:  # noqa: BLE001
                continue
            if not raw:
                continue
            norm = raw.replace("\\", "/")
            low = norm.lower()
            for root, target in mapping:
                rl = root.lower()
                if low == rl or low.startswith(rl + "/"):
                    new = target + norm[len(root):]
                    try:
                        parm.set(new)
                        changed += 1
                        say("[dropfarm] remap %s: %s -> %s" % (parm.path(), raw, new))
                    except Exception as exc:  # noqa: BLE001
                        say("[dropfarm] could not remap %s: %s" % (parm.path(), exc))
                    break
    return changed


def expected_output(rop, frame):
    """Image path the ROP should write for this frame, or None if we can't tell."""
    enable = rop.parm("RS_outputEnable")
    for name in OUTPUT_PARMS:
        parm = rop.parm(name)
        if parm is None:
            continue
        if name.startswith("RS_") and enable is not None and not enable.eval():
            return None
        try:
            value = parm.evalAtFrame(frame)
        except Exception:  # noqa: BLE001
            return None
        if value and not value.startswith(("ip", "md", "imdisplay")):
            return value
        return None
    return None


def already_rendered(path):
    """True if this frame's output is on disk and complete enough to keep (skip-existing jobs).

    Empty files don't count, and a file still being written (changed in the last 30s and
    still growing) is rendered again."""
    try:
        size = os.path.getsize(path)
        if size <= 0 or not os.path.isfile(path):
            return False
        if time.time() - os.path.getmtime(path) < 30:
            time.sleep(2)
            return os.path.getsize(path) == size
        return True
    except OSError:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hip", required=True)
    ap.add_argument("--hip-name", help="Original scene path, so $HIP/$HIPNAME match the artist's file")
    ap.add_argument("--rop", required=True)
    ap.add_argument("--start", type=float, required=True)
    ap.add_argument("--end", type=float, required=True)
    ap.add_argument("--step", type=float, default=1)
    ap.add_argument("--local-root", default="")
    ap.add_argument("--roots", default="[]")
    ap.add_argument("--local-roots", default="{}", help="This machine's Dropbox roots by account")
    ap.add_argument("--root-pairs", default="[]", help="[[account, root], ...] seen across the farm")
    ap.add_argument("--aliases", default="[]", help="Submitter's virtual drives [[prefix, account, rel], ...]")
    ap.add_argument("--with-inputs", action="store_true", help="Also render the ROP's input dependencies")
    ap.add_argument("--no-output-check", action="store_true")
    ap.add_argument("--existing", choices=("overwrite", "skip"), default="overwrite",
                    help="skip = don't render frames whose output file is already on disk")
    args = ap.parse_args()

    import hou  # noqa: E402  (only exists inside hython)

    say("[dropfarm] Houdini %s, Python %s" % (hou.applicationVersionString(), sys.version.split()[0]))
    if args.local_root:
        hou.putenv("DROPBOX", common.norm_path(args.local_root))
        hou.putenv("FARMROOT", common.norm_path(args.local_root))

    t0 = time.time()
    say("[dropfarm] Loading %s" % args.hip)
    try:
        hou.hipFile.load(args.hip, suppress_save_prompt=True, ignore_load_warnings=True)
    except hou.LoadWarning as warn:
        say("[dropfarm] Load warnings: %s" % warn)
    except Exception as exc:  # noqa: BLE001
        finish(1, "Could not load scene: %s" % exc)
    if args.hip_name:
        hou.hipFile.setName(args.hip_name)
        say("[dropfarm] Scene name set to %s ($HIP=%s)" % (args.hip_name, hou.getenv("HIP")))
    say("[dropfarm] Loaded in %.1fs" % (time.time() - t0))

    if args.local_root:
        mapping = build_mapping(args.local_root, json.loads(args.roots or "[]"),
                                json.loads(args.local_roots or "{}"), json.loads(args.root_pairs or "[]"),
                                json.loads(args.aliases or "[]"))
        for src, dst in mapping:
            say("[dropfarm] Path map: %s -> %s" % (src, dst))
        n = remap_paths(hou, mapping)
        say("[dropfarm] Path mapping: %d parameter(s) remapped" % n)

    rop = hou.node(args.rop)
    if rop is None:
        finish(1, "ROP %s does not exist in the scene" % args.rop)
    if not isinstance(rop, hou.RopNode):
        finish(1, "%s is not a ROP (type %s)" % (args.rop, rop.type().name()))
    if rop.isBypassed():
        finish(1, "%s is bypassed" % args.rop)
    say("[dropfarm] ROP %s (%s)" % (rop.path(), rop.type().name()))

    frames = common.frame_list(args.start, args.end, args.step)
    skip_existing, skipped = args.existing == "skip", 0
    if skip_existing:
        say("[dropfarm] Existing frames: skip (frames already on disk are not rendered)")
    for i, frame in enumerate(frames, 1):
        ft = time.time()
        if skip_existing:
            out = expected_output(rop, frame)
            if out is None:
                say("[dropfarm] Can't tell where %s writes its output, so nothing can be skipped - rendering"
                    % rop.path())
                skip_existing = False
            elif already_rendered(out):
                skipped += 1
                say("DROPFARM_FRAME_SKIP %s %d/%d exists: %s" % (common.fmt_frame(frame), i, len(frames), out))
                continue
        say("DROPFARM_FRAME_START %s" % common.fmt_frame(frame))
        try:
            rop.render(frame_range=(frame, frame, 1), ignore_inputs=not args.with_inputs,
                       verbose=True, output_progress=True)
        except hou.OperationFailed as exc:
            finish(1, "Render failed on frame %s: %s" % (common.fmt_frame(frame), exc))
        errors = rop.errors()
        if errors:
            finish(1, "ROP errors on frame %s: %s" % (common.fmt_frame(frame), " | ".join(errors)))
        if not args.no_output_check:
            out = expected_output(rop, frame)
            if out and not os.path.isfile(out):
                finish(1, "Frame %s finished but no image was written: %s" % (common.fmt_frame(frame), out))
        say("DROPFARM_FRAME_DONE %s %d/%d %.1fs" % (common.fmt_frame(frame), i, len(frames), time.time() - ft))

    say("[dropfarm] %d frame(s) rendered%s in %.1fs" % (
        len(frames) - skipped, ", %d skipped (already on disk)" % skipped if skipped else "", time.time() - t0))
    say("DROPFARM_TASK_COMPLETE")
    finish(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        traceback.print_exc()
        finish(1, "Unexpected error: %s" % exc)
