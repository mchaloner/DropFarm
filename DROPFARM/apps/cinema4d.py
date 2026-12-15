"""Cinema 4D: renders with the Commandline renderer that ships with Cinema 4D.

Job fields:
    rop                  the take to render (blank = the scene's current take)
    app_args.output      optional: overrides the scene's image save path (-oimage). C4D adds the
                         frame numbers itself. Blank = the path saved in the scene's render settings.
    app_args.multipass   optional: overrides the multi-pass save path (-omultipass)

Licensing: Commandline needs a Commandline licence (or it takes a Cinema 4D / Maxon One seat).
Sign the Commandline renderer in once on each node (Maxon App, account or licence server) and
set up automatic login, so it never stops at a login prompt.
"""
import glob
import os
import re
import sys

from . import _shared

NAME = "cinema4d"
LABEL = "Cinema 4D"
SHORT = "C4D"
SCENE_EXTS = (".c4d",)
TARGET_LABEL = "Take"
CONFIG_KEY = "c4d_commandline"
GUI_PROCESSES = (r"cinema 4d", r"cinema4d")


def discover():
    if os.name == "nt":
        bases = {os.environ.get("ProgramFiles", r"C:\Program Files"), r"C:\Program Files"}
        patterns = []
        for b in bases:
            patterns += [os.path.join(b, "Maxon Cinema 4D *", "Commandline.exe"),
                         os.path.join(b, "Maxon", "Cinema 4D *", "Commandline.exe"),
                         os.path.join(b, "Maxon", "Maxon Cinema 4D *", "Commandline.exe")]
    elif sys.platform == "darwin":
        patterns = ["/Applications/Maxon Cinema 4D */Commandline.app/Contents/MacOS/Commandline",
                    "/Applications/Maxon/Cinema 4D */Commandline.app/Contents/MacOS/Commandline"]
    else:
        patterns = ["/opt/maxon/cinema4d/*/bin/Commandline"]
    found = {}
    for pat in patterns:
        for path in glob.glob(pat):
            if os.path.isfile(path):
                found.setdefault(_shared.version_from_path(path), path)
    return found


def wanted_version(job):
    return job.get("app_version") or ""


def output_of(args):
    return str(args.get("output") or "").strip().strip('"')


def validate(job):
    pass


def single_task(job):
    return _shared.is_movie(output_of(_shared.app_args(job)))


def build_command(ctx):
    return _shared.runner_command(NAME, ctx)


# ---------------------------------------------------------------- used by app_runner.py (on the worker)

def sequence_path(out):
    return out


def render_command(exe, scene, target, start, end, step, args, output):
    cmd = [exe, "-render", scene, "-frame", str(int(start)), str(int(end))]
    if step and int(step) != 1:
        cmd.append(str(int(step)))
    if target:
        cmd += ["-take", target]
    if output:
        cmd += ["-oimage", output]
    if args.get("multipass"):
        cmd += ["-omultipass", str(args["multipass"])]
    if args.get("threads"):
        cmd += ["-threads", str(int(args["threads"]))]
    return cmd


_START = re.compile(r"^Rendering frame (-?\d+)", re.I)
_DONE = re.compile(r"^Rendering successful", re.I)
_FATAL = [
    (re.compile(r"(no|invalid|missing) (valid )?licen[cs]e|licen[cs]e\S*\s.*(fail|denied|expired|not available|"
                r"could not|couldn.t)|please (log|sign) ?in|login (failed|required)", re.I),
     "Cinema 4D's Commandline renderer couldn't get a licence on this machine. Run Commandline once by "
     "hand to sign in, and set up automatic login (see Maxon's guide)"),
    (re.compile(r"(could not|couldn.t|unable to) (load|open) (the )?(scene|project|document)\b|"
                r"project not found|scene not found", re.I),
     "Cinema 4D couldn't open the scene"),
    (re.compile(r"take .*(not found|does not exist|couldn.t be found)", re.I),
     "The take wasn't found in the scene - check the take name"),
]
_ERROR = re.compile(r"(rendering failed|error rendering|render(ing)? error|^error\b|\[error\])", re.I)
_MISSING = re.compile(r"(missing|could not (load|find)|not found).*(texture|asset|plugin|bitmap|file)", re.I)


def parse_line(line):
    s = line.strip()
    for rx, msg in _FATAL:
        if rx.search(s):
            return "fatal", msg
    m = _START.match(s)
    if m:
        return "start", int(m.group(1))
    if _DONE.match(s):
        return "done", None
    if _ERROR.search(s):
        return "error", s
    if _MISSING.search(s):
        return "hint", s
    return None
