"""After Effects: renders one comp with aerender, the render engine that ships with After Effects.

Job fields:
    rop                  the comp name
    app_args.output      where to write. Image sequences need a frame pattern such as
                         render/shot_[#####].png (added automatically if it's missing).
                         Movie files (.mov, .mp4 ...) can't be split, so they render as one task.
    app_args.rs_template render settings template (optional, e.g. "Best Settings")
    app_args.om_template output module template (optional, e.g. "TIFF Sequence with Alpha")
    app_args.frame_offset the comp's display start frame. Job frames are the numbers you see in
                         the comp; aerender counts from the comp's start, so this is subtracted.

Render nodes don't need an activated After Effects: install it, sign out, and follow Adobe's
render-only steps. Plugins and fonts must be installed on every node.
"""
import glob
import os
import re
import sys

from . import _shared

NAME = "aftereffects"
LABEL = "After Effects"
SHORT = "AE"
SCENE_EXTS = (".aep", ".aepx")
TARGET_LABEL = "Comp"
CONFIG_KEY = "aerender"
GUI_PROCESSES = (r"afterfx", r"after effects")

IMAGE_EXTS = (".png", ".exr", ".tif", ".tiff", ".jpg", ".jpeg", ".psd", ".dpx", ".tga", ".bmp", ".cin", ".hdr",
              ".sgi", ".iff")


def discover():
    if os.name == "nt":
        bases = {os.environ.get("ProgramFiles", r"C:\Program Files"), r"C:\Program Files"}
        pattern = [os.path.join(b, "Adobe", "Adobe After Effects *", "Support Files", "aerender.exe") for b in bases]
    elif sys.platform == "darwin":
        pattern = ["/Applications/Adobe After Effects */aerender"]
    else:
        pattern = []
    found = {}
    for pat in pattern:
        for path in glob.glob(pat):
            if os.path.isfile(path):
                found.setdefault(_shared.version_from_path(path), path)
    return found


def wanted_version(job):
    return job.get("app_version") or ""


def output_of(args):
    return str(args.get("output") or "").strip().strip('"')


def validate(job):
    args = _shared.app_args(job)
    if not str(job.get("rop") or "").strip():
        raise ValueError("Enter the name of the comp to render")
    out = output_of(args)
    if not out:
        raise ValueError("After Effects jobs need an output path, e.g. $DROPBOX/Projects/shot/render/shot_[#####].png")
    ext = os.path.splitext(out)[1].lower()
    if not ext:
        raise ValueError("The output path needs a file extension (.png, .exr, .mov ...)")


def single_task(job):
    return _shared.is_movie(output_of(_shared.app_args(job)))


def build_command(ctx):
    return _shared.runner_command(NAME, ctx)


# ---------------------------------------------------------------- used by app_runner.py (on the worker)

def sequence_path(out):
    """Add a [#####] frame pattern to an image sequence path that doesn't have one."""
    if re.search(r"\[#+\]", out) or _shared.is_movie(out):
        return out
    base, ext = os.path.splitext(out)
    if ext.lower() in IMAGE_EXTS:
        return base + ("" if base.endswith(("_", ".", "-")) else "_") + "[#####]" + ext
    return out


def render_command(exe, scene, target, start, end, step, args, output):
    offset = int(args.get("frame_offset") or 0)
    cmd = [exe, "-project", scene, "-comp", target,
           "-s", str(int(start) - offset), "-e", str(int(end) - offset)]
    if step and int(step) != 1:
        cmd += ["-i", str(int(step))]
    if args.get("rs_template"):
        cmd += ["-RStemplate", str(args["rs_template"])]
    if args.get("om_template"):
        cmd += ["-OMtemplate", str(args["om_template"])]
    if output:
        cmd += ["-output", output]
    cmd += ["-v", "ERRORS_AND_PROGRESS", "-close", "DO_NOT_SAVE_CHANGES", "-sound", "OFF"]
    return cmd


_FRAME = re.compile(r"^PROGRESS:\s+\S+\s+\((\d+)\):\s+[\d.]+\s+Seconds", re.I)
_START = re.compile(r"^PROGRESS:.*Starting composition", re.I)
_FATAL = [
    (re.compile(r"unable to obtain a licen[cs]e|licen[cs]e.*(expired|failed|not available|could not)", re.I),
     "After Effects couldn't get a licence on this machine. For a render-only node, install After Effects, "
     "sign out and follow Adobe's render-only steps"),
    (re.compile(r"no comp(osition)? was found with the given name|could not find a composition", re.I),
     "The comp wasn't found in the project - check the comp name"),
    (re.compile(r"output module template.*(not exist|not found|couldn.t be found)|"
                r"render settings template.*(not exist|not found|couldn.t be found)", re.I),
     "A render settings / output module template named in the job doesn't exist on this machine"),
]
_ERROR = re.compile(r"^(aerender ERROR|ERROR:|.*\bAfter Effects error\b)", re.I)
_MISSING = re.compile(r"missing|could not be found|can.t find", re.I)


def parse_line(line):
    """('start'|'done'|'error'|'fatal'|'hint', detail) for a line of aerender output, or None."""
    s = line.strip()
    for rx, msg in _FATAL:
        if rx.search(s):
            return "fatal", msg
    if _FRAME.match(s):
        return "done", None
    if _START.match(s):
        return "start", None
    if _ERROR.match(s):
        return "error", s
    if _MISSING.search(s) and ("footage" in s.lower() or "font" in s.lower() or "effect" in s.lower()):
        return "hint", s
    return None
