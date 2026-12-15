#!/usr/bin/env python3
"""Dropfarm worker: run one on every machine that should render.

    python3 worker.py                      # name = computer name
    python3 worker.py --name gpu-box-02 --pools gpu

It registers itself with the manager, asks for tasks, waits for Dropbox to
finish syncing the scene, renders the frames (hython for Houdini, aerender for
After Effects, Commandline for Cinema 4D), streams the log back and reports
success/failure. Jobs only go to workers that have the job's app installed. New machines appear in the monitor as soon
as their worker starts - there is nothing to add on the manager.
"""
import argparse
import glob
import hashlib
import json
import os
import platform
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import common  # noqa: E402
import apps  # noqa: E402
try:
    import hardware  # noqa: E402
except Exception:  # noqa: BLE001  (never stop a worker over hardware info)
    hardware = None

HEARTBEAT_SECONDS = 10       # idle
HEARTBEAT_RENDERING = 4      # while rendering, so cancels/suspends stop the render quickly
POLL_SECONDS = 5
GPU_STATS_SECONDS = 15       # how often live GPU load/temp is refreshed
SHUTDOWN_DELAY = common.SHUTDOWN_DELAY


# --------------------------------------------------------------------------- app discovery

_vkey = apps.vkey


def find_hythons():
    """{"20.5.410": "/path/to/hython", ...} - kept for older scripts; see apps/houdini.py."""
    return apps.APPS["houdini"].discover()


def pick_hython(override, found, wanted):
    return apps.pick(found, wanted, override)


def job_timeout_seconds(job, cfg):
    """Per-job frame timeout: >0 minutes = that, 0/blank = farm default, <0 = no limit."""
    try:
        minutes = float(job.get("timeout_minutes") or 0)
    except (TypeError, ValueError):
        minutes = 0
    if minutes == 0:
        minutes = float(cfg.get("frame_timeout_minutes") or 0)
    return minutes * 60 if minutes > 0 else 0


def _mins(seconds):
    m = seconds / 60.0
    return ("%d min" % round(m)) if m >= 1 else ("%ds" % round(seconds))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


# --------------------------------------------------------------------------- auto shutdown

parse_window = common.parse_window          # the window helpers live in common.py (the manager uses them too)
in_window = common.in_window
minutes_left_in_window = common.minutes_left_in_window


def runs_manager(url):
    """True if manager_url points at this machine - switching it off would stop the whole farm."""
    host = urllib.parse.urlparse(url).hostname or ""
    if host.lower() in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        target = socket.gethostbyname(host)
    except OSError:
        return False
    if target.startswith("127."):
        return True
    local = set()
    try:
        local.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    try:   # the address this machine uses to reach the manager (no packet is sent)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((target, 9))
        local.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return target in local


# --------------------------------------------------------------------------- worker

class Worker:
    def __init__(self, cfg, args):
        self.cfg = cfg
        self.url = (args.manager or cfg["manager_url"]).rstrip("/")
        self.name = args.name or cfg.get("worker_name") or socket.gethostname().split(".")[0]
        pools = args.pools if args.pools is not None else cfg.get("worker_pools") or []
        self.pools = [p.strip() for p in (pools.split(",") if isinstance(pools, str) else pools) if p.strip()]
        self.dropbox_override = args.dropbox_root
        self.roots = common.detect_storage_roots(cfg, args.dropbox_root)   # {"personal": ..., "nas": ...}
        self.root = next(iter(self.roots.values()), None)                  # primary account
        if args.hython:
            cfg["hython"] = args.hython
        self.hython_override = cfg.get("hython") or ""
        self.apps = apps.discover_all(cfg)              # {"houdini": {"20.5.410": path}, "aftereffects": {...}}
        self.hythons = self.apps.get("houdini", {})
        self.lock = threading.Lock()
        self.task = None
        self.job = None
        self.proc = None
        self.progress = 0
        self.abort = False
        self.note = ""
        self.log_buf = []
        self.stop = threading.Event()
        self.wake = threading.Event()   # set to send a heartbeat right away (e.g. a frame finished)
        self._offline_reported = False
        self.hw = {}                    # CPU / RAM / GPUs, filled in by hardware_loop
        self.frame_clock = None         # when the current frame started (reset as each frame finishes)
        self.frame_timeout = 0          # seconds, 0 = no limit
        self.timed_out = False
        self.timing = None              # load/frame times of the current task, for the manager's task sizing
        # auto shutdown
        self.idle_since = time.time()   # reset whenever a task ends or the manager can't be reached
        self.shutdown_window = parse_window(cfg.get("auto_shutdown_window"))
        self.shutdown_idle = max(1.0, float(cfg.get("auto_shutdown_idle_minutes") or 20)) * 60
        self.is_manager = runs_manager(self.url)
        self.shutdown_off_reason = ""
        if not cfg.get("auto_shutdown"):
            self.shutdown_off_reason = "off"
        elif not self.shutdown_window:
            self.shutdown_off_reason = "off (can't read auto_shutdown_window %r, use e.g. \"01:00-06:00\")" \
                % cfg.get("auto_shutdown_window")
        elif self.is_manager:
            self.shutdown_off_reason = "off (this machine runs the manager)"
        # "Shut down when all jobs finish" in the monitor: the manager asks idle workers to power off
        self.farm_shutdown_ok = cfg.get("farm_shutdown", True) is not False and not self.is_manager
        self.farm_request = None        # token of the manager's current request
        self.farm_handled = None        # last token acted on (each request is tried once)
        self.shutdown_skip_until = 0    # don't try again before this (after a cancel/failure/someone at the desk)
        self.shutting_down = False

    # ------------------------------------------------------------ auto shutdown
    def skip_rest_of_window(self, why):
        if self.shutdown_window:
            self.shutdown_skip_until = time.time() + minutes_left_in_window(self.shutdown_window) * 60
        print("[worker] Auto shutdown: %s - not shutting down again tonight" % why)

    def maybe_shutdown(self):
        """Called while idle. Powers the machine off if (a) the manager asked because all jobs have
        finished, or (b) it's night and nothing has come in for a while - and nobody is using the
        machine. Returns True if a shutdown is under way."""
        if self.shutting_down or self.task:
            return False
        now = time.time()
        token = self.farm_request
        farm = bool(token) and self.farm_shutdown_ok and token != self.farm_handled \
            and (not self.shutdown_window or in_window(self.shutdown_window, now))   # night only, like the manager
        if farm:
            self.farm_handled = token
            why, note = "all jobs on the farm have finished", "Shutting down (all jobs finished)"
        else:
            if self.shutdown_off_reason or now < self.shutdown_skip_until:
                return False
            if not in_window(self.shutdown_window, now) or now - self.idle_since < self.shutdown_idle:
                return False
            why = "idle for %s inside %s" % (_mins(now - self.idle_since), self.cfg.get("auto_shutdown_window"))
            note = "Shutting down (idle overnight)"
        user_idle = common.user_idle_seconds()
        if user_idle is not None and user_idle < self.shutdown_idle:
            if farm:
                print("[worker] Auto shutdown: the manager asked, but someone is using this machine - staying on")
            else:
                self.idle_since = now - self.shutdown_idle + 60    # look again in a minute
            return False
        open_app = apps.interactive_app_running()
        if open_app:
            self.skip_rest_of_window("%s is open on this machine (it may have unsaved work)" % open_app)
            return False
        print("[worker] Auto shutdown: %s - powering off" % why)
        self.shutting_down = True
        self.set_note(note)
        self.wake.set()                 # tell the monitor before we go
        time.sleep(2)
        ok, detail = common.shutdown_machine("Dropfarm: no renders queued - shutting down")
        if not ok:
            self.shutting_down = False
            self.set_note("")
            self.skip_rest_of_window("the shutdown command failed (%s)" % detail)
            return False
        print("[worker] Auto shutdown: ran %s" % detail)
        return True

    def wait_for_shutdown(self):
        """Take no work while the OS shuts down. If it's cancelled (shutdown /a), carry on rendering."""
        self.stop.wait(SHUTDOWN_DELAY + 90)
        self.shutting_down = False
        self.set_note("")
        self.idle_since = time.time()
        self.skip_rest_of_window("shutdown was cancelled")

    # ------------------------------------------------------------ hardware
    def hardware_loop(self):
        """Read the hardware once, then keep the GPU load/temperature/memory figures fresh."""
        if hardware is None:
            return
        try:
            hw = hardware.collect()
        except Exception as exc:  # noqa: BLE001
            print("[worker] Couldn't read hardware info (%s)" % exc)
            return
        with self.lock:
            self.hw = hw
        for g in hw.get("gpus") or []:
            vram = (" %s GB" % g["vram_gb"]) if g.get("vram_gb") else ""
            print("  GPU:      %s%s" % (g.get("name"), vram))
        score, _ = hardware.estimate_score(hw.get("gpus"))
        if score:
            print("  Est. GPU score: %d" % score)
        while not self.stop.is_set() and any(g.get("vendor") == "nvidia" for g in hw.get("gpus") or []):
            self.stop.wait(GPU_STATS_SECONDS)
            try:
                live = hardware.live_gpu_stats() or []
            except Exception:  # noqa: BLE001
                continue
            with self.lock:
                gpus = self.hw.get("gpus") or []
                if len(live) == len(gpus):
                    for g, l in zip(gpus, live):
                        for k in ("util", "temp", "mem_used_gb", "power"):
                            g[k] = l.get(k)

    # ------------------------------------------------------------ comms
    def api(self, path, payload, timeout=20):
        return common.post_json(self.url + path, payload, timeout=timeout)

    def info(self):
        with self.lock:
            task_id = self.task["id"] if self.task else None
            progress, note = self.progress, self.note
            hw = json.loads(json.dumps(self.hw)) if self.hw else None   # copy, it changes in another thread
            timing = self.timing_summary()
        return {
            "name": self.name, "host": socket.gethostname(), "os": "%s %s" % (platform.system(), platform.release()),
            "version": common.VERSION, "dropbox_root": self.root or "", "dropbox_roots": self.roots,
            "pools": self.pools,
            "houdini_versions": sorted(self.hythons, key=_vkey, reverse=True),
            "apps": apps.versions_summary(self.apps),
            "cpu_count": os.cpu_count(), "task_id": task_id, "progress": progress, "note": note,
            "hardware": hw, "timing": timing,
        }

    def timing_summary(self):
        """Call with self.lock held. Setup = hython start + scene load up to the first frame;
        the first frame is kept apart because it carries the renderer's warm-up."""
        t = self.timing
        if not t or t["setup"] is None:
            return None
        frames = t["frames"]
        return {"setup": t["setup"], "first": frames[0] if frames else None,
                "rest_secs": round(sum(frames[1:]), 2), "rest_frames": max(0, len(frames) - 1),
                "skipped": t.get("skipped", 0)}

    def update_title(self):
        with self.lock:
            task, job, progress, note = self.task, self.job, self.progress, self.note
        if task and job:
            state = "rendering job %d task %d (%d/%d)" % (job["id"], task["idx"], progress, task["frame_count"])
            if note:
                state += " - " + note
        else:
            state = "idle"
        if self._offline_reported:
            state = "can't reach manager"
        common.set_console_title("Dropfarm worker %s - %s" % (self.name, state))

    def heartbeat_loop(self):
        while not self.stop.is_set():
            try:
                resp = self.api("/api/worker/heartbeat", self.info())
                if self._offline_reported:
                    print("[worker] Reconnected to manager")
                    self._offline_reported = False
                self.farm_request = resp.get("shutdown") or None   # acted on by the idle loop in run()
                if resp.get("abort") and self.task and not self.abort:
                    self.log("[dropfarm] Manager cancelled this task (suspended, requeued or deleted) - stopping render")
                    self.abort = True
                    self.kill()
            except Exception as exc:  # noqa: BLE001
                if not self._offline_reported:
                    print("[worker] Can't reach manager at %s (%s) - retrying" % (self.url, exc))
                    self._offline_reported = True
            self.check_timeout()
            self.flush_log()
            self.update_title()
            self.wake.wait(HEARTBEAT_RENDERING if self.task else HEARTBEAT_SECONDS)
            self.wake.clear()

    def check_timeout(self):
        """Stop a render whose current frame has run past the job's frame timeout."""
        clock, limit = self.frame_clock, self.frame_timeout
        if not (self.task and self.proc and clock and limit) or self.timed_out or self.abort:
            return
        if time.time() - clock > limit:
            self.timed_out = True
            self.log("[dropfarm] FRAME TIMEOUT: no frame finished in %s (limit %s) - stopping render so "
                     "the task can be requeued" % (_mins(time.time() - clock), _mins(limit)))
            self.kill()

    def log(self, line):
        line = line.rstrip("\r\n")
        print(line, flush=True)
        with self.lock:
            if self.task:
                self.log_buf.append(line + "\n")

    def flush_log(self):
        with self.lock:
            if not self.task or not self.log_buf:
                return
            text, task_id = "".join(self.log_buf), self.task["id"]
            self.log_buf = []
        try:
            self.api("/api/worker/log", {"name": self.name, "task_id": task_id, "text": text})
        except Exception:  # noqa: BLE001
            with self.lock:  # keep it for next time, but don't grow forever
                if len(text) < 4 * 1024 * 1024:
                    self.log_buf.insert(0, text)

    def set_note(self, note):
        with self.lock:
            self.note = note

    # ------------------------------------------------------------ process control
    def kill(self):
        proc = self.proc
        if not proc or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
            else:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
        except Exception:  # noqa: BLE001
            proc.kill()

    # ------------------------------------------------------------ rendering
    def wait_for_sync(self, hip, job):
        """Dropbox / Google Drive may still be downloading the scene: wait until size + hash match
        the submission. A storage with "check": "size" (a NAS) skips the hash."""
        account = job.get("dropbox_account") or next(iter(self.roots), "")
        label = common.storage_label(self.cfg, account)
        size, sha = job.get("hip_size"), job.get("hip_sha256")
        if sha and size and common.storage_check(self.cfg, account) == "size":
            sha = None
        timeout = float(self.cfg.get("sync_timeout_minutes") or 15) * 60
        t0, last_msg, last_sig = time.time(), 0, None
        while not self.abort:
            if os.path.isfile(hip):
                st = os.stat(hip)
                if not size or st.st_size == size:
                    if not sha:
                        return True
                    sig = (st.st_size, st.st_mtime)
                    if sig != last_sig:
                        last_sig = sig
                        if sha256_file(hip) == sha:
                            return True
            waited = time.time() - t0
            if waited > timeout:
                return False
            if time.time() - last_msg > 30:
                self.log("[dropfarm] Waiting for %s to sync %s (%ds so far)" % (label, hip, waited))
                self.set_note("Waiting for %s sync" % label)
                last_msg = time.time()
            time.sleep(3)
        return False

    def run_task(self, task, job, roots, root_pairs=None):
        account = job.get("dropbox_account") or ""
        root = self.roots.get(account) if account else self.root
        if not root:
            # The drive / NAS / Drive folder may have appeared since this worker started - look again.
            self.roots = common.detect_storage_roots(self.cfg, self.dropbox_override)
            self.root = next(iter(self.roots.values()), None)
            root = self.roots.get(account) if account else self.root
        if not self.root:
            return False, ("No %s folder found on %s - set dropbox_root (or storage_roots) in %s"
                           % (common.storage_word(self.cfg), self.name, common.LOCAL_CONFIG))
        if not root and account.startswith("drive "):
            return False, ("This job's scene is on the %s drive, which doesn't exist on %s. Map %s the same "
                           "way as on the submitting machine (subst) before starting the worker"
                           % (account[6:], self.name, account[6:]))
        if not root and account in ("personal", "business"):
            return False, ("This job's scene is in the %s Dropbox, which isn't linked on %s. Sign into that "
                           "account in Dropbox, or set \"dropbox_roots\": {\"%s\": \"<path>\"} in %s"
                           % (account, self.name, account, common.LOCAL_CONFIG))
        if not root:
            return False, ("This job's scene is on %s (storage \"%s\"), which wasn't found on %s. Check it's "
                           "connected / mounted, or set its path for this machine: \"storage_roots\": "
                           "{\"%s\": \"<path>\"} in %s" % (common.storage_label(self.cfg, account), account,
                                                         self.name, account, common.LOCAL_CONFIG))
        hip = common.to_local(job["hip_rel"], root)
        original = common.to_local(job.get("original_hip_rel") or job["hip_rel"], root)
        self.log("[dropfarm] Job %d '%s' - task %d, frames %s-%s" % (
            job["id"], job["name"], task["idx"], common.fmt_frame(task["frame_start"]),
            common.fmt_frame(task["frame_end"])))
        self.log("[dropfarm] Scene: %s" % hip)

        if not self.wait_for_sync(hip, job):
            if self.abort:
                return None, None
            if os.path.isfile(hip):
                return False, "Scene on this machine doesn't match the submitted one (still syncing, or edited after submit)"
            return False, "Scene not found after waiting for %s: %s" % (
                common.storage_label(self.cfg, account or next(iter(self.roots), "")), hip)

        app = apps.get(job.get("app"))
        if not apps.known(job.get("app")):
            return False, "This job is for '%s', which this worker doesn't know - update Dropfarm on %s" % (
                job.get("app"), self.name)
        wanted = app.wanted_version(job)
        exe = apps.pick(self.apps.get(app.NAME) or {}, wanted, self.cfg.get(app.CONFIG_KEY) or "")
        if not exe or not os.path.isfile(exe):
            return False, ("%s's renderer wasn't found on %s - install %s or set \"%s\" in %s"
                           % (app.LABEL, self.name, app.LABEL, app.CONFIG_KEY, common.LOCAL_CONFIG))
        if wanted and str(wanted) not in exe:
            self.log("[dropfarm] Note: scene saved with %s %s, rendering with %s" % (app.LABEL, wanted, exe))

        cmd = app.build_command({
            "exe": exe, "scene": hip, "original": original, "job": job, "task": task, "root": root,
            "roots": roots, "local_roots": self.roots, "root_pairs": root_pairs or [],
            "skip_existing": common.existing_mode(job.get("existing_frames")) == "skip",
            "fmt_frame": common.fmt_frame, "python": sys.executable,
        })

        env = os.environ.copy()
        env.update({"DROPBOX": root, "FARMROOT": root, "DROPFARM_JOB_ID": str(job["id"]),
                    "DROPFARM_TASK": str(task["idx"]), "DROPFARM_WORKER": self.name,
                    "PYTHONUNBUFFERED": "1"})
        env.update({str(k): str(v) for k, v in (job.get("env") or {}).items()})

        self.log("[dropfarm] Running: %s" % " ".join('"%s"' % c if " " in c else c for c in cmd))
        self.frame_timeout = job_timeout_seconds(job, self.cfg)
        if self.frame_timeout:
            self.log("[dropfarm] Frame timeout: %s per frame" % _mins(self.frame_timeout))
        self.set_note("")
        self.frame_clock = launched = time.time()
        with self.lock:
            self.timing = timing = {"setup": None, "frames": [], "skipped": 0}
        kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     env=env, cwd=os.path.dirname(hip), text=True, encoding="utf-8",
                                     errors="replace", bufsize=1, **kwargs)
        last_error = None
        completed = False
        for line in self.proc.stdout:
            self.log(line)
            if line.startswith("DROPFARM_TASK_COMPLETE"):
                completed = True
            elif line.startswith("DROPFARM_FRAME_START"):
                if timing["setup"] is None:
                    timing["setup"] = round(time.time() - launched, 2)
            elif line.startswith("DROPFARM_FRAME_SKIP"):
                # Output already on disk (skip-existing job): counts as progress, not as a timed frame.
                self.frame_clock = time.time()
                m = re.search(r"(\d+)/(\d+)", line)
                with self.lock:
                    if timing["setup"] is None:
                        timing["setup"] = round(time.time() - launched, 2)
                    timing["skipped"] += 1
                    if m:
                        self.progress = int(m.group(1))
                self.wake.set()
            elif line.startswith("DROPFARM_FRAME_DONE"):
                self.frame_clock = time.time()
                secs = re.search(r"([\d.]+)s\s*$", line)
                if secs:
                    with self.lock:
                        timing["frames"].append(float(secs.group(1)))
                m = re.search(r"(\d+)/(\d+)", line)
                if m:
                    with self.lock:
                        self.progress = int(m.group(1))
                    self.wake.set()
            elif line.startswith("DROPFARM_ERROR"):
                last_error = line[len("DROPFARM_ERROR"):].strip()
        rc = self.proc.wait()
        self.proc = None
        self.frame_clock = None
        if self.abort:
            return None, None
        if self.timed_out:
            return False, "Frame timed out (no frame finished within %s)" % _mins(self.frame_timeout)
        if rc == 0:
            return True, None
        if completed:
            # Every frame rendered and was verified; the renderer only crashed while shutting down.
            self.log("[dropfarm] %s exited with code %s after finishing all frames "
                     "(crash during shutdown) - treating the task as successful" % (app.LABEL, rc))
            return True, None
        return False, last_error or "%s exited with code %s" % (app.LABEL, rc)

    def report(self, task, success, error, requeue=False):
        for attempt in range(30):
            try:
                with self.lock:
                    timing = self.timing_summary()
                self.api("/api/worker/complete", {"name": self.name, "task_id": task["id"], "success": success,
                                                  "error": error, "requeue": requeue, "timing": timing})
                return
            except Exception as exc:  # noqa: BLE001
                if attempt == 0:
                    print("[worker] Couldn't report result (%s) - retrying" % exc)
                time.sleep(10)

    def run(self):
        print("Dropfarm worker %s" % common.VERSION)
        print("  Name:     %s   pools: %s" % (self.name, ", ".join(self.pools) or "(none)"))
        print("  Manager:  %s" % self.url)
        if self.roots:
            for acc, path in self.roots.items():
                print("  %-9s %s (%s)" % ("Storage:" if common.storage_word(self.cfg) != "Dropbox" else "Dropbox:",
                                          path, acc))
        else:
            print("  %-9s NOT FOUND - set %s in %s" % (
                "Dropbox:" if common.storage_word(self.cfg) == "Dropbox" else "Storage:",
                "dropbox_root" if common.storage_word(self.cfg) == "Dropbox" else "storage_roots",
                common.LOCAL_CONFIG))
        if self.apps:
            for name, found in self.apps.items():
                app = apps.get(name)
                override = self.cfg.get(app.CONFIG_KEY)
                for v in sorted(found, key=_vkey, reverse=True):
                    print("  %-9s %s  %s%s" % (app.SHORT + ":", v, found[v], " (from config)" if override else ""))
        else:
            print("  Apps:     NONE FOUND - install Houdini, After Effects or Cinema 4D, or set the renderer's "
                  "path (\"hython\", \"aerender\", \"c4d_commandline\") in %s" % common.LOCAL_CONFIG)
        disabled = self.cfg.get("disabled_apps") or []
        if disabled:
            print("  Not taking jobs for: %s (disabled_apps)" % ", ".join(disabled))
        if self.shutdown_off_reason:
            print("  Auto shutdown: %s%s" % (self.shutdown_off_reason,
                                             "; still follows the monitor's 'shut down when jobs finish'"
                                             if self.farm_shutdown_ok else ""))
        else:
            print("  Auto shutdown: %s, after %s idle" % (self.cfg.get("auto_shutdown_window"),
                                                         _mins(self.shutdown_idle)))
        threading.Thread(target=self.hardware_loop, daemon=True).start()
        threading.Thread(target=self.heartbeat_loop, daemon=True).start()

        while True:
            try:
                resp = self.api("/api/worker/request", self.info())
            except Exception:  # noqa: BLE001
                self.idle_since = time.time()   # can't tell whether work is waiting, so stay on
                time.sleep(POLL_SECONDS * 2)
                continue
            task, job = resp.get("task"), resp.get("job")
            if not task:
                if self.maybe_shutdown():
                    self.wait_for_shutdown()
                    continue
                time.sleep(POLL_SECONDS)
                continue
            with self.lock:
                self.task, self.job, self.progress, self.abort, self.log_buf = task, job, 0, False, []
                self.timing = None
                self.timed_out, self.frame_clock = False, None
            self.wake.set()
            try:
                ok, err = self.run_task(task, job, resp.get("dropbox_roots") or [],
                                        resp.get("dropbox_root_pairs") or [])
            except KeyboardInterrupt:
                self.kill()
                self.flush_log()
                self.report(task, False, "Worker stopped by user", requeue=True)
                raise
            except Exception as exc:  # noqa: BLE001
                self.log(traceback.format_exc())
                ok, err = False, "Worker error: %s" % exc
            if ok is False:
                self.log("[dropfarm] TASK FAILED: %s" % err)
            elif ok:
                self.log("[dropfarm] Task finished OK")
            self.flush_log()
            if ok is not None and not self.abort:
                self.report(task, ok, err)
            with self.lock:
                self.task, self.job, self.progress, self.note, self.timing = None, None, 0, "", None
            self.idle_since = time.time()


def main():
    cfg = common.load_config()
    ap = argparse.ArgumentParser(description="Dropfarm render worker")
    ap.add_argument("--manager", help="Manager URL, e.g. http://192.168.1.20:8090")
    ap.add_argument("--name", help="Worker name (default: computer name)")
    ap.add_argument("--pools", help="Comma separated pools, e.g. gpu,fast (first registration only)")
    ap.add_argument("--dropbox-root", help="Override the detected Dropbox folder")
    ap.add_argument("--hython", help="Path to hython if it isn't found automatically")
    ap.add_argument("--aerender", help="Path to After Effects' aerender if it isn't found automatically")
    ap.add_argument("--c4d", help="Path to Cinema 4D's Commandline renderer if it isn't found automatically")
    args = ap.parse_args()
    if args.aerender:
        cfg["aerender"] = args.aerender
    if args.c4d:
        cfg["c4d_commandline"] = args.c4d
    lock = common.acquire_worker_lock()
    if lock is None:
        raise SystemExit("A Dropfarm worker is already running on this machine - only one is allowed, "
                         "so two renders don't fight over the GPU.")
    common.wait_for_drives(cfg, title="Dropfarm worker")
    worker = Worker(cfg, args)
    try:
        worker.run()
    except KeyboardInterrupt:
        print("\nWorker stopped.")
    finally:
        lock.close()


if __name__ == "__main__":
    common.run_main(main)
