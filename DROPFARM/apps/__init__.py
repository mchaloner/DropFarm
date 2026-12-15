"""The applications Dropfarm can render with, one module each.

Every app module provides:

    NAME, LABEL, SHORT     "aftereffects", "After Effects", "AE"
    SCENE_EXTS             file extensions it renders (".aep", ...)
    TARGET_LABEL           what the job's "rop" field means for it (ROP, comp, take)
    CONFIG_KEY             per-machine config key that points at the renderer by hand
    GUI_PROCESSES          interactive app processes (auto shutdown never powers off under them)
    discover()             {version: renderer path} for every install on this machine
    build_command(ctx)     the command a worker runs for one task (see worker.run_task)
    validate(job)          raise ValueError with a friendly message if a submission can't work
    single_task(job)       True if the job can't be split across machines (e.g. a movie file)

Standard library only: the manager, workers and submitters all import this.
"""
import os
import re
import subprocess

from . import houdini, aftereffects, cinema4d

APPS = {m.NAME: m for m in (houdini, aftereffects, cinema4d)}
DEFAULT = "houdini"


def get(name):
    """App module for a job's app name ('' / None = Houdini, for jobs from before apps existed)."""
    return APPS.get((name or DEFAULT).strip().lower()) or APPS[DEFAULT]


def known(name):
    return (name or DEFAULT).strip().lower() in APPS


def from_scene(path):
    """Guess the app from a scene file's extension, or None."""
    ext = os.path.splitext(str(path or ""))[1].lower()
    for app in APPS.values():
        if ext in app.SCENE_EXTS:
            return app
    return None


def vkey(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))) or (0,)


def pick(found, wanted=None, override=None):
    """Renderer to use: the configured override, else the install matching `wanted`
    (exact, then same major.minor, then same major), else the newest."""
    if override:
        return override
    if not found:
        return None
    if wanted:
        wanted = str(wanted)
        if wanted in found:
            return found[wanted]
        for depth in (2, 1):
            prefix = ".".join(re.findall(r"\d+", wanted)[:depth])
            same = [v for v in found if prefix and ".".join(re.findall(r"\d+", v)[:depth]) == prefix]
            if same:
                return found[max(same, key=vkey)]
    return found[max(found, key=vkey)]


def discover_all(cfg=None):
    """{app: {version: path}} for this machine. Apps listed in "disabled_apps" are left out,
    and a renderer set by hand in config ("hython", "aerender", "c4d_commandline") counts
    as installed even if the scan finds nothing."""
    cfg = cfg or {}
    disabled = {str(a).strip().lower() for a in cfg.get("disabled_apps") or []}
    out = {}
    for name, app in APPS.items():
        if name in disabled:
            continue
        try:
            found = app.discover()
        except Exception:  # noqa: BLE001  (a broken install must not stop the worker)
            found = {}
        override = cfg.get(app.CONFIG_KEY) or ""
        if override and not found:
            found = {"custom": override}
        if found:
            out[name] = found
    return out


def interactive_app_running():
    """Name of an open interactive Houdini / After Effects / Cinema 4D, or None.
    They may hold unsaved work, so nothing powers the machine off under them."""
    patterns = [(app.LABEL, p) for app in APPS.values() for p in app.GUI_PROCESSES]
    try:
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                                 timeout=20).stdout
            names = {line.split(",")[0].strip('"').lower() for line in out.splitlines() if line}
            for label, pat in patterns:
                if any(re.fullmatch(pat + r"\.exe", n) for n in names):
                    return label
            return None
        out = subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True, timeout=10).stdout
        names = {os.path.basename(line.strip()).lower() for line in out.splitlines() if line.strip()}
        for label, pat in patterns:
            if any(re.fullmatch(pat, n) for n in names):
                return label
    except Exception:  # noqa: BLE001
        return None
    return None


def versions_summary(apps_found):
    """{"houdini": {"20.5.410": path}} -> {"houdini": ["20.5.410"]}, newest first."""
    return {name: sorted(found, key=vkey, reverse=True) for name, found in (apps_found or {}).items()}
