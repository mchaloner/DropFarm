"""Helpers shared by the apps that render through app_runner.py (After Effects, Cinema 4D)."""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER = os.path.join(HERE, "app_runner.py")

MOVIE_EXTS = (".mov", ".mp4", ".m4v", ".avi", ".mxf", ".wmv", ".webm", ".gif", ".mkv")


def app_args(job):
    """The job's app-specific settings as a dict (stored as JSON text in the database)."""
    raw = job.get("app_args")
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}") or {}
    except (TypeError, ValueError):
        return {}


def is_movie(path):
    return os.path.splitext(str(path or "").strip().strip('"'))[1].lower() in MOVIE_EXTS


def runner_command(app_name, ctx):
    """Command for a worker: this Python runs app_runner.py, which drives the real renderer."""
    job, task, fmt = ctx["job"], ctx["task"], ctx["fmt_frame"]
    cmd = [ctx.get("python") or sys.executable, RUNNER, "--app", app_name, "--exe", ctx["exe"],
           "--scene", ctx["scene"], "--original", ctx["original"],
           "--start", fmt(task["frame_start"]), "--end", fmt(task["frame_end"]),
           "--step", fmt(job["frame_step"] or 1), "--target", job.get("rop") or "",
           "--app-args", json.dumps(app_args(job)),
           "--local-root", ctx["root"], "--roots", json.dumps(ctx["roots"]),
           "--local-roots", json.dumps(ctx["local_roots"]), "--root-pairs", json.dumps(ctx["root_pairs"]),
           "--aliases", json.dumps(job.get("path_aliases") or [])]
    if not job.get("output_check", 1):
        cmd.append("--no-output-check")
    if ctx["skip_existing"]:
        cmd += ["--existing", "skip"]
    return cmd


def version_from_path(path, default="custom"):
    m = re.search(r"(20\d\d(?:\.\d+)*|\bR\d\d(?:\.\d+)*)", path)
    return m.group(1) if m else default
