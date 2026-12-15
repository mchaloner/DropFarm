"""Shared helpers for Dropfarm: config loading, shared-storage path handling (Dropbox,
Google Drive, NAS), HTTP.

Standard library only, so it can be imported by the manager, the workers,
the Houdini submitter and hython alike, on macOS, Windows and Linux.
"""
import json
import math
import os
import re
import socket
import time
import subprocess
import sys
import traceback
import urllib.error
import urllib.request

VERSION = "1.2.0"

HERE = os.path.dirname(os.path.abspath(__file__))
SHARED_CONFIG = os.path.join(HERE, "dropfarm.json")          # lives in Dropbox, same on every machine
LOCAL_DIR = os.path.join(os.path.expanduser("~"), ".dropfarm")
LOCAL_CONFIG = os.path.join(LOCAL_DIR, "config.json")         # per-machine overrides, NOT in Dropbox

SHUTDOWN_DELAY = 120   # Windows: seconds of warning before power-off (cancel with "shutdown /a")

WORKER_LOCK_PORT = 47821   # a worker holds this localhost port so only one runs per machine

DEFAULTS = {
    "manager_url": "http://localhost:8090",
    "manager_port": 8090,
    "dropbox_account": "personal",      # "personal" or "business" when both are linked
    "dropbox_root": "",                 # leave empty to auto-detect
    "dropbox_roots": {},                # per-account overrides, e.g. {"business": "D:/Dropbox (Team)"}
    "use_dropbox": True,                # False: ignore Dropbox on every machine (Google Drive / NAS only)
    "storage_roots": {},                # other shared storage, e.g. {"nas": {"windows": "//nas/farm", "mac": "/Volumes/farm"}}
    "primary_storage": "",              # storage used for paths that don't say which, e.g. "nas" (default: Dropbox)
    "path_aliases": {},                 # extra aliases, e.g. {"U:/": "D:/Dropbox (Team)/"} if U: isn't auto-detected
    "shared_drives": [],                # drives mapped identically on every node, e.g. ["U:"] - used as-is
    "drive_wait_seconds": 120,          # at startup, wait this long for shared_drives to appear
    "default_priority": 50,
    "default_chunk_size": 0,            # frames per task; 0 = auto-size from measured load/render times
    "task_target_minutes": 15,          # auto-sized tasks aim for about this long (longer if scenes load slowly)
    "max_task_retries": 3,
    "sync_timeout_minutes": 15,
    "frame_timeout_minutes": 60,        # a frame taking longer than this is stopped and the task requeued
    "default_existing_frames": "overwrite",   # submit default: "overwrite", or "skip" frames already on disk
    "snapshot_scene": True,
    "worker_name": "",
    "worker_pools": [],
    "hython": "",                       # leave empty to auto-detect
    "aerender": "",                     # After Effects' aerender, if it isn't found automatically
    "c4d_commandline": "",              # Cinema 4D's Commandline renderer, if it isn't found automatically
    "disabled_apps": [],                # apps this machine shouldn't take jobs for, e.g. ["cinema4d"]
    "manager_data_dir": "",             # leave empty for ~/.dropfarm/manager
    "auto_shutdown": False,             # power off an idle worker during auto_shutdown_window
    "auto_shutdown_window": "01:00-06:00",   # local time on each worker; may cross midnight, e.g. "23:00-06:00"
    "auto_shutdown_idle_minutes": 20,   # how long the worker (and keyboard/mouse) must be idle first
    "workday_hours": "06:00-20:00",     # monitor's "Shut down when done" is cancelled if the jobs finish in these hours
}


def existing_mode(value):
    """'skip' or 'overwrite' from whatever was typed in a submit dialog (s, skip, Skip existing, 1...)."""
    v = str(value or "").strip().lower()
    return "skip" if v[:1] == "s" or v in ("1", "true", "yes", "y") else "overwrite"


def load_config():
    """Shared dropfarm.json, then ~/.dropfarm/config.json on top, then env vars."""
    cfg = dict(DEFAULTS)
    for path in (SHARED_CONFIG, LOCAL_CONFIG):
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                data = {k: v for k, v in data.items() if not k.startswith("_")}
                if isinstance(data.get("storage_roots"), dict):   # a machine overrides single entries, not all
                    data["storage_roots"] = dict(cfg.get("storage_roots") or {}, **data["storage_roots"])
                cfg.update(data)
            except Exception as exc:  # noqa: BLE001
                print("[dropfarm] Could not read config %s: %s" % (path, exc))
    if os.environ.get("DROPFARM_MANAGER_URL"):
        cfg["manager_url"] = os.environ["DROPFARM_MANAGER_URL"]
    return cfg


# --------------------------------------------------------------------------- paths

def norm_path(path):
    """Forward slashes, no trailing slash (except a bare drive/root)."""
    if not path:
        return ""
    p = str(path).replace("\\", "/")
    while len(p) > 1 and p.endswith("/") and not re.fullmatch(r"[A-Za-z]:/", p):
        p = p[:-1]
    return p


def is_absolute_any(path):
    """True for an absolute path from *any* OS (so a Mac path is absolute on Windows)."""
    p = str(path)
    return p.startswith("/") or p.startswith("\\\\") or bool(re.match(r"^[A-Za-z]:[\\/]", p))


def _dropbox_info_files():
    home = os.path.expanduser("~")
    files = [os.path.join(home, ".dropbox", "info.json")]
    for var in ("LOCALAPPDATA", "APPDATA"):
        base = os.environ.get(var)
        if base:
            files.append(os.path.join(base, "Dropbox", "info.json"))
    return files


def detect_dropbox_root(account=None, override=None):
    """Find this machine's Dropbox folder.

    Order: explicit override -> DROPFARM_DROPBOX_ROOT env -> Dropbox's own
    info.json (knows the real location, incl. ~/Library/CloudStorage on newer
    Macs and team folders) -> common default locations.
    """
    for candidate in (override, os.environ.get("DROPFARM_DROPBOX_ROOT")):
        if candidate:
            return norm_path(os.path.abspath(os.path.expanduser(candidate)))

    order = []
    if account:
        order.append(account)
    order += [a for a in ("personal", "business") if a not in order]
    for info in _dropbox_info_files():
        if not os.path.isfile(info):
            continue
        try:
            with open(info, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:  # noqa: BLE001
            continue
        for acc in order:
            path = (data.get(acc) or {}).get("path")
            if path and os.path.isdir(path):
                return norm_path(path)

    home = os.path.expanduser("~")
    for guess in (os.path.join(home, "Library", "CloudStorage", "Dropbox"),
                  os.path.join(home, "Dropbox")):
        if os.path.isdir(guess):
            return norm_path(guess)
    return None


def detect_dropbox_roots(cfg=None, override=None):
    """Just the Dropbox folders on this machine, as {account: root}, primary account first.
    (Everything else should call detect_storage_roots, which adds Google Drive, NAS and drives.)

    account is "personal" or "business" (Dropbox's own names in info.json).
    A machine signed into both a personal and a team account has two roots,
    e.g. D:/Dropbox (Personal) and D:/Dropbox (Studio).
    Per-machine "dropbox_roots": {"business": "D:/Dropbox (Team)"} overrides detection.
    """
    cfg = cfg or {}
    primary = cfg.get("dropbox_account") or "personal"
    roots = {}
    first = detect_dropbox_root(primary, override or cfg.get("dropbox_root"))
    if first:
        roots[primary] = first
    for info in _dropbox_info_files():
        if not os.path.isfile(info):
            continue
        try:
            with open(info, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:  # noqa: BLE001
            continue
        for acc in ("personal", "business"):
            path = (data.get(acc) or {}).get("path")
            if acc not in roots and path and os.path.isdir(path):
                roots[acc] = norm_path(path)
    return roots


def _os_key():
    return "windows" if os.name == "nt" else "mac" if sys.platform == "darwin" else "linux"


def _windows_drives():
    """Drive letters that exist right now ('C:/', 'G:/'...), without touching each one."""
    try:
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
    except Exception:  # noqa: BLE001
        return []
    return ["%s:/" % chr(65 + i) for i in range(26) if mask & (1 << i)]


def detect_google_drive(folder="My Drive", account=""):
    """This machine's Google Drive folder (Drive for desktop), e.g. G:/My Drive, or None.

    Streaming mode shows up as a drive letter (G: by default) on Windows and as
    ~/Library/CloudStorage/GoogleDrive-<email>/ on a Mac; mirror mode puts My Drive in the
    home folder. folder can also be "Shared drives/<name>". account picks one Google
    account on a Mac signed into several (part of the email is enough).
    """
    folder = norm_path(folder or "My Drive").strip("/")
    home = os.path.expanduser("~")
    bases = []
    if os.name == "nt":
        bases += [d for d in _windows_drives() if d[0] not in "AB"]
        bases.append(os.environ.get("USERPROFILE") or home)
    elif sys.platform == "darwin":
        import glob
        found = sorted(glob.glob(os.path.join(home, "Library", "CloudStorage", "GoogleDrive-*")))
        if account:
            found = [b for b in found if account.lower() in os.path.basename(b).lower()]
        bases += found + [home]
    else:
        bases.append(home)
    for base in bases:
        path = os.path.join(base, *folder.split("/"))
        try:
            if os.path.isdir(path):
                return norm_path(path)
        except OSError:
            continue
    return None


def storage_spec(cfg, name):
    """The storage_roots entry for name as a dict ({} for Dropbox accounts and shared drives)."""
    spec = ((cfg or {}).get("storage_roots") or {}).get(name)
    if isinstance(spec, str):
        return {"type": "googledrive"} if spec.strip().lower() in ("googledrive", "google drive", "gdrive") \
            else {"path": spec}
    return dict(spec) if isinstance(spec, dict) else {}


def resolve_storage(spec):
    """A storage_roots entry -> this machine's folder for it, or None if it isn't here.

    {"path": "//nas/farm"}                           same path on every machine
    {"windows": "//nas/farm", "mac": "/Volumes/farm"} a path per OS ("linux" too)
    {"type": "googledrive", "folder": "My Drive"}    find Google Drive (folder is optional)
    """
    if (spec.get("type") or "").lower() in ("googledrive", "gdrive", "google drive"):
        return detect_google_drive(spec.get("folder") or "My Drive", spec.get("account") or "")
    path = spec.get(_os_key()) or spec.get("path")
    if not path:
        return None
    path = os.path.expanduser(str(path))
    try:
        if os.path.isdir(path):
            return norm_path(path if path.startswith(("\\\\", "//")) else os.path.abspath(path))
    except OSError:
        pass
    return None


def storage_label(cfg, name):
    """What to call a storage in messages: 'Dropbox', 'Google Drive', or its name ('nas')."""
    if not name or name in ("personal", "business"):
        return "Dropbox"
    if name.startswith("drive "):
        return "the %s drive" % name[6:]
    spec = storage_spec(cfg, name)
    if (spec.get("type") or "").lower() in ("googledrive", "gdrive", "google drive"):
        return "Google Drive"
    return spec.get("label") or name


def storage_check(cfg, name):
    """How a worker checks the scene arrived: 'hash' (size + SHA-256, the default) or 'size'.
    'size' suits a NAS, where nothing syncs and hashing reads the whole scene over the network."""
    check = str(storage_spec(cfg, name).get("check") or "hash").lower()
    return "size" if check == "size" else "hash"


def storage_word(cfg):
    """'Dropbox' on a Dropbox-only farm (so messages read as before), else 'shared storage'."""
    cfg = cfg or {}
    return "Dropbox" if cfg.get("use_dropbox", True) and not cfg.get("storage_roots") else "shared storage"


def detect_storage_roots(cfg=None, override=None):
    """Every shared-storage folder on this machine, as {name: root}, primary first.

    Dropbox accounts are named "personal" / "business" (Dropbox's own names); entries in
    storage_roots use their own names ("nas", "gdrive"...); shared drives are "drive U:".
    The name travels with each job, so every worker opens the scene from its own copy of
    the same storage.
    """
    cfg = cfg or {}
    roots = detect_dropbox_roots(cfg, override) if cfg.get("use_dropbox", True) else {}
    for name, _spec in (cfg.get("storage_roots") or {}).items():
        path = resolve_storage(storage_spec(cfg, name))
        if path:
            roots[name] = path
    for acc, path in (cfg.get("dropbox_roots") or {}).items():   # per-machine overrides win
        if path and (cfg.get("use_dropbox", True) or acc not in ("personal", "business")):
            roots[acc] = norm_path(os.path.abspath(os.path.expanduser(path)))
    for drive in cfg.get("shared_drives") or []:
        letter = str(drive).strip().rstrip(":\\/")[:1].upper()
        if letter and os.path.isdir(letter + ":/"):
            roots["drive " + letter + ":"] = letter + ":/"
    primary = cfg.get("primary_storage") or ""
    if primary in roots:
        roots = dict([(primary, roots[primary])] + [(k, v) for k, v in roots.items() if k != primary])
    return roots


def _drive_letter(drive):
    return str(drive).strip().rstrip(":\\/")[:1].upper()


def drive_exists(drive):
    letter = _drive_letter(drive)
    return bool(letter) and os.path.isdir(letter + ":/")


def wait_for_drives(cfg, log=print, title=None):
    """At startup, wait for the shared drives (e.g. a subst U: made by a login script) to exist.
    Returns the drives still missing after drive_wait_seconds (empty list = all there)."""
    import time
    drives = [_drive_letter(d) + ":" for d in (cfg or {}).get("shared_drives") or [] if _drive_letter(d)]
    drives = sorted(set(drives))
    if os.name != "nt" or not drives:
        return []
    limit = float((cfg or {}).get("drive_wait_seconds") or 0)
    t0, said = time.time(), False
    while True:
        missing = [d for d in drives if not drive_exists(d)]
        if not missing:
            if said:
                log("[dropfarm] %s ready after %ds" % (", ".join(drives), time.time() - t0))
            return []
        waited = time.time() - t0
        if waited >= limit:
            log("[dropfarm] %s still missing after %ds - starting anyway. Jobs on %s will fail on this "
                "machine until it appears (the worker checks again before each task)."
                % (", ".join(missing), waited, ", ".join(missing)))
            return missing
        if not said:
            log("[dropfarm] Waiting for %s (up to %ds) - it's mapped by a startup script that may still be running"
                % (", ".join(missing), limit))
            said = True
        if title:
            set_console_title("%s - waiting for %s (%ds)" % (title, ", ".join(missing), limit - waited))
        time.sleep(2)


def _subst_target(drive):
    """'U:' -> 'D:/Dropbox (Team)' if U: is a subst/virtual drive (Windows), else None."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        if not ctypes.windll.kernel32.QueryDosDeviceW(drive, buf, 1024):
            return None
        target = buf.value
    except Exception:  # noqa: BLE001
        return None
    if target.startswith("\\??\\"):              # subst / DefineDosDevice: \??\D:\Dropbox (Team)
        target = target[4:]
        if target.upper().startswith("UNC\\"):
            target = "\\\\" + target[4:]
        return norm_path(target)
    return None


def _network_target(drive):
    """'U:' mapped with 'Map network drive' to \\\\localhost\\N$\\... -> 'N:/...' (same PC only)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        size = ctypes.c_ulong(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.mpr.WNetGetConnectionW(drive, buf, ctypes.byref(size)) != 0:
            return None
        unc = buf.value
    except Exception:  # noqa: BLE001
        return None
    m = re.match(r"^[\\/]{2}([^\\/]+)[\\/]([A-Za-z])\$(.*)$", unc)
    if m and m.group(1).lower() in ("localhost", "127.0.0.1", socket.gethostname().lower()):
        return norm_path(m.group(2).upper() + ":" + (m.group(3) or "/"))
    return norm_path(unc)


def _alias_candidates(path, cfg=None):
    """The same file spelled other ways: config aliases, virtual drives resolved, links resolved."""
    p = norm_path(path)
    out = [p]
    for alias, target in ((cfg or {}).get("path_aliases") or {}).items():
        a = norm_path(alias).rstrip("/")
        if a and (p.lower() == a.lower() or p.lower().startswith(a.lower() + "/")):
            out.append(norm_path(target).rstrip("/") + p[len(a):])
    cur = p
    for _ in range(5):                             # nested virtual drives
        m = re.match(r"^([A-Za-z]:)(/.*|)$", cur)
        if not m:
            break
        target = _subst_target(m.group(1).upper()) or _network_target(m.group(1).upper())
        if not target or target.lower() == m.group(1).lower():
            break
        cur = target.rstrip("/") + m.group(2)
        out.append(cur)
    try:
        out.append(norm_path(os.path.realpath(path)))
    except Exception:  # noqa: BLE001
        pass
    seen, unique = set(), []
    for c in out:
        if c and c.lower() not in seen:
            seen.add(c.lower())
            unique.append(c)
    return unique


def locate(path, roots, cfg=None):
    """Find which Dropbox a path is in, seeing through virtual drives.

    Returns (account, relative_path), or (None, None) if it's outside every Dropbox.
    """
    for candidate in _alias_candidates(path, cfg):
        for acc, root in sorted(roots.items(), key=lambda kv: len(kv[1]), reverse=True):
            rel = to_relative(candidate, root)
            if rel is not None:
                return acc, rel
    return None, None


def path_aliases(roots, cfg=None):
    """This machine's virtual drives / aliases that point into Dropbox.

    [["U:", "business", "Projects"], ...] - sent with each job so workers can
    rewrite U:/... paths in the scene to their own Dropbox, even with no U: drive.
    """
    found = []
    drives = ["%s:" % chr(c) for c in range(ord("A"), ord("Z") + 1)] if os.name == "nt" else []
    prefixes = [d for d in drives if _subst_target(d) or _network_target(d)]
    prefixes += [norm_path(a).rstrip("/") for a in ((cfg or {}).get("path_aliases") or {})]
    for prefix in prefixes:
        for candidate in _alias_candidates(prefix + "/", cfg)[1:]:
            acc, rel = locate(candidate, roots)
            if acc:
                found.append([prefix, acc, rel.rstrip("/")])
                break
    return found


def to_relative(path, root):
    """Absolute path -> path relative to the Dropbox root ('Projects/shot/a.hip'), or None."""
    if not path or not root:
        return None
    p, r = norm_path(path), norm_path(root).rstrip("/")   # 'U:/' -> 'U:' so 'U:/x' matches
    if not r:
        return None
    if p.lower() in (r.lower(), r.lower() + "/"):
        return ""
    if p.lower().startswith(r.lower() + "/"):
        return p[len(r) + 1:]
    return None


def to_local(rel, root):
    """Dropbox-relative path -> absolute native path on this machine."""
    parts = [s for s in norm_path(rel).split("/") if s]
    return os.path.normpath(os.path.join(root, *parts))


# --------------------------------------------------------------------------- frames

def frame_list(start, end, step=1):
    start, end, step = float(start), float(end), float(step or 1)
    if step <= 0:
        raise ValueError("Frame step must be positive")
    count = int(math.floor((end - start) / step + 1e-6)) + 1
    frames = []
    for i in range(max(count, 0)):
        f = round(start + i * step, 4)
        frames.append(int(f) if f == int(f) else f)
    return frames


def fmt_frame(f):
    f = float(f)
    return str(int(f)) if f == int(f) else ("%g" % f)


# --------------------------------------------------------------------------- http

def post_json(url, payload, timeout=20):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    return _open(req, timeout)


def get_json(url, timeout=20):
    return _open(urllib.request.Request(url), timeout)


def _open(req, timeout):
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8") or "{}"
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        try:
            msg = json.loads(exc.read().decode("utf-8")).get("error")
        except Exception:  # noqa: BLE001
            msg = None
        raise RuntimeError(msg or "HTTP %s from manager" % exc.code)


# --------------------------------------------------------------------------- console helpers

# --------------------------------------------------------------------------- power

def parse_window(text):
    """'01:00-06:00' -> (60, 360) in minutes after midnight, or None if it can't be read."""
    m = re.fullmatch(r"\s*(\d{1,2}):?(\d{2})\s*-\s*(\d{1,2}):?(\d{2})\s*", str(text or ""))
    if not m:
        return None
    a = int(m.group(1)) * 60 + int(m.group(2))
    b = int(m.group(3)) * 60 + int(m.group(4))
    if not (0 <= a < 1440 and 0 <= b <= 1440) or a == b:
        return None
    return a, b % 1440


def minutes_now(now=None):
    t = time.localtime(now)
    return t.tm_hour * 60 + t.tm_min


def in_window(window, now=None):
    a, b, m = window[0], window[1], minutes_now(now)
    return a <= m < b if a < b else (m >= a or m < b)   # second form crosses midnight


def minutes_left_in_window(window, now=None):
    return (window[1] - minutes_now(now)) % 1440


def seconds_until(minute_of_day, now=None):
    """Seconds from now until the next time the clock reads minute_of_day (0 if it's that minute now)."""
    now = time.time() if now is None else now
    t = time.localtime(now)
    return ((minute_of_day - minutes_now(now)) % 1440) * 60 - t.tm_sec if minute_of_day != minutes_now(now) else 0



def user_idle_seconds():
    """Seconds since anyone touched the keyboard or mouse, or None if it can't be told."""
    try:
        if os.name == "nt":
            import ctypes

            class LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

            lii = LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(lii)
            if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
                return None
            ctypes.windll.kernel32.GetTickCount.restype = ctypes.c_uint
            return ((ctypes.windll.kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF) / 1000.0
        if sys.platform == "darwin":
            out = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True, timeout=10).stdout
            m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out)
            return int(m.group(1)) / 1e9 if m else None
    except Exception:  # noqa: BLE001
        return None
    return None


def houdini_gui_running():
    """True if an interactive Houdini is open - it may hold unsaved work, so never power off under it.
    (Workers and the manager now use apps.interactive_app_running(), which also covers AE and C4D.)"""
    try:
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=20).stdout
            names = {line.split(",")[0].strip('"').lower() for line in out.splitlines() if line}
            return any(re.fullmatch(r"houdini(fx|core)?\.exe", n) for n in names)
        r = subprocess.run(["pgrep", "-i", "-x", "houdini(fx|core)?"], capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def shutdown_machine(msg="Dropfarm: shutting down", delay=SHUTDOWN_DELAY):
    """Ask the OS to power off. Returns (ok, detail)."""
    if os.name == "nt":
        cmds = [["shutdown", "/s", "/t", str(delay), "/c", msg + ". Run 'shutdown /a' to cancel."]]
    elif sys.platform == "darwin":
        cmds = [["osascript", "-e", 'tell application "System Events" to shut down'],
                ["shutdown", "-h", "+%d" % max(1, delay // 60)]]
    else:
        cmds = [["systemctl", "poweroff"], ["shutdown", "-h", "+%d" % max(1, delay // 60)]]
    errors = []
    for cmd in cmds:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                return True, " ".join(cmd)
            errors.append("%s: %s" % (cmd[0], (r.stderr or r.stdout).strip() or "exit code %d" % r.returncode))
        except Exception as exc:  # noqa: BLE001
            errors.append("%s: %s" % (cmd[0], exc))
    return False, "; ".join(errors)


def set_console_title(text):
    """Show live status in the window's title bar (Windows console / macOS Terminal)."""
    try:
        if os.name == "nt":
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW(str(text))
        elif sys.stdout.isatty():
            sys.stdout.write("\33]0;%s\a" % text)
            sys.stdout.flush()
    except Exception:  # noqa: BLE001
        pass


def acquire_worker_lock():
    """Return a socket holding the per-machine worker lock, or None if another worker has it."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        sock.bind(("127.0.0.1", WORKER_LOCK_PORT))
        sock.listen(1)
        return sock
    except OSError:
        sock.close()
        return None


def worker_running_here():
    lock = acquire_worker_lock()
    if lock is None:
        return True
    lock.close()
    return False


def run_main(fn):
    """Run fn(); with --hold (used by the Start-menu launcher) keep the window open on exit
    so errors stay readable instead of the window vanishing."""
    hold = "--hold" in sys.argv
    if hold:
        sys.argv.remove("--hold")
    code = 0
    try:
        fn()
    except KeyboardInterrupt:
        pass
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        if exc.code not in (None, 0) and not isinstance(exc.code, int):
            print(exc.code)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        code = 1
    if hold:
        try:
            input("\nStopped. Press Enter to close this window...")
        except Exception:  # noqa: BLE001
            pass
    sys.exit(code)
