"""Houdini: renders a ROP with hython, through render_task.py."""
import glob
import json
import os
import re
import sys

NAME = "houdini"
LABEL = "Houdini"
SHORT = "Houdini"
SCENE_EXTS = (".hip", ".hipnc", ".hiplc")
TARGET_LABEL = "ROP"
CONFIG_KEY = "hython"
GUI_PROCESSES = (r"houdini(fx|core)?",)

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RENDER_SCRIPT = os.path.join(HERE, "render_task.py")


def discover():
    """{"20.5.410": "/path/to/hython", ...} for every Houdini install found."""
    exe = "hython.exe" if os.name == "nt" else "hython"
    candidates = []
    if os.environ.get("HFS"):
        candidates.append(os.path.join(os.environ["HFS"], "bin", exe))
    if sys.platform == "darwin":
        candidates += glob.glob("/Applications/Houdini/Houdini*/Frameworks/Houdini.framework/"
                                "Versions/Current/Resources/bin/hython")
    elif os.name == "nt":
        bases = {os.environ.get("ProgramFiles", r"C:\Program Files"), r"C:\Program Files"}
        for base in bases:
            candidates += glob.glob(os.path.join(base, "Side Effects Software", "Houdini *", "bin", exe))
    else:
        candidates += glob.glob("/opt/hfs*/bin/hython")
    found = {}
    for path in candidates:
        if os.path.isfile(path):
            m = re.search(r"(\d+\.\d+\.\d+)", path)
            found.setdefault(m.group(1) if m else "custom", path)
    return found


def wanted_version(job):
    return job.get("app_version") or job.get("houdini_version") or ""


def validate(job):
    if not str(job.get("rop") or "").startswith("/"):
        raise ValueError("ROP must be a full node path, e.g. /out/Redshift_ROP1")


def single_task(job):
    return False


def build_command(ctx):
    job, task = ctx["job"], ctx["task"]
    fmt = ctx["fmt_frame"]
    cmd = [ctx["exe"], RENDER_SCRIPT,
           "--hip", ctx["scene"], "--rop", job["rop"],
           "--start", fmt(task["frame_start"]), "--end", fmt(task["frame_end"]),
           "--step", fmt(job["frame_step"] or 1),
           "--local-root", ctx["root"], "--roots", json.dumps(ctx["roots"]),
           "--local-roots", json.dumps(ctx["local_roots"]), "--root-pairs", json.dumps(ctx["root_pairs"]),
           "--aliases", json.dumps(job.get("path_aliases") or [])]
    if ctx["original"] != ctx["scene"]:
        cmd += ["--hip-name", ctx["original"]]
    if not job.get("ignore_inputs", 1):
        cmd.append("--with-inputs")
    if not job.get("output_check", 1):
        cmd.append("--no-output-check")
    if ctx["skip_existing"]:
        cmd += ["--existing", "skip"]
    return cmd
