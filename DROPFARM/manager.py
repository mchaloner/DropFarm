#!/usr/bin/env python3
"""Dropfarm manager: job queue, worker registry, task logs and the web monitor.

Run one of these on the machine that is always on (it can also be a worker):

    python3 manager.py            # uses manager_port from dropfarm.json (8090)
    python3 manager.py --port 9000

Then open http://<this-machine>:8090 in any browser on your network.

The database and logs live in ~/.dropfarm/manager on THIS machine, deliberately
outside Dropbox (syncing a live SQLite file corrupts it).
"""
import argparse
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402
import apps  # noqa: E402
try:
    import hardware  # noqa: E402
except Exception:  # noqa: BLE001
    hardware = None

WEB_DIR = os.path.join(common.HERE, "web")
WORKER_TIMEOUT = 60          # seconds without a heartbeat before a worker is offline
SWEEP_INTERVAL = 10
MAX_LOG_RETURN = 768 * 1024  # bytes of a task log sent to the browser
SPEED_WINDOW_DAYS = 30       # render history used for each worker's measured speed
SPEED_CACHE_SECONDS = 30
SHUTDOWN_GRACE = 300         # "shut down when jobs finish": wait this long after the last job, in case more arrive
SHUTDOWN_WORKERS_WAIT = 60   # ...then give idle workers this long to switch off before the manager does
TIMEOUT_GRACE = 300          # the worker enforces frame timeouts itself; the manager steps in this much later
# Auto-sized tasks (frames per task = 0): see Farm.dynamic_frames
DEFAULT_TASK_MINUTES = 15    # aim for tasks about this long (task_target_minutes in dropfarm.json)
MAX_OVERHEAD_SHARE = 0.05    # ...but long enough that scene load + warm-up is at most ~5% of a task
PROBE_FRAMES = 2             # first task on a job before anything is measured (2 frames separates warm-up)
TAIL_SHARE = 1.0             # near the end, share of "frames that fit before everyone finishes together" (<1 = hedge)
TIMING_TASKS = 3             # recent tasks per worker used for its per-job estimate

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT, user TEXT, host TEXT, comment TEXT,
    hip_rel TEXT NOT NULL, original_hip_rel TEXT, rop TEXT NOT NULL,
    frame_start REAL, frame_end REAL, frame_step REAL, chunk_size INTEGER,
    priority INTEGER DEFAULT 50, pool TEXT DEFAULT '', machine_limit INTEGER DEFAULT 0,
    depends_on TEXT DEFAULT '', state TEXT DEFAULT 'active',
    hip_size INTEGER, hip_sha256 TEXT, submit_root TEXT, houdini_version TEXT,
    output_path TEXT, ignore_inputs INTEGER DEFAULT 1, output_check INTEGER DEFAULT 1,
    max_retries INTEGER DEFAULT 3, env TEXT DEFAULT '{}',
    submitted_at REAL, started_at REAL, completed_at REAL
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL, idx INTEGER NOT NULL,
    frame_start REAL, frame_end REAL, frame_count INTEGER,
    status TEXT DEFAULT 'queued', worker TEXT, errors INTEGER DEFAULT 0,
    frames_done INTEGER DEFAULT 0, started_at REAL, completed_at REAL, error TEXT
);
CREATE INDEX IF NOT EXISTS tasks_job ON tasks(job_id);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status);
CREATE TABLE IF NOT EXISTS workers (
    name TEXT PRIMARY KEY, host TEXT, ip TEXT, os TEXT, version TEXT,
    dropbox_root TEXT, houdini_versions TEXT, cpu_count INTEGER,
    enabled INTEGER DEFAULT 1, pools TEXT DEFAULT '',
    status TEXT DEFAULT 'idle', task_id INTEGER, note TEXT,
    last_seen REAL, first_seen REAL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
"""

# Columns added after 1.0 - existing databases get them on startup.
MIGRATIONS = [
    ("jobs", "dropbox_account TEXT DEFAULT ''"),     # which Dropbox hip_rel is relative to ('' = worker's primary)
    ("jobs", "path_aliases TEXT DEFAULT '[]'"),      # submitter's virtual drives, e.g. [["U:", "business", ""]]
    ("workers", "dropbox_roots TEXT DEFAULT '{}'"),  # {"personal": "...", "business": "..."}
    ("workers", "hardware TEXT DEFAULT '{}'"),       # {"cpu", "ram_gb", "gpus": [...]} from hardware.py
    ("jobs", "timeout_minutes REAL DEFAULT 0"),       # per-frame timeout: 0 = farm default, <0 = none
    ("tasks", "progress_at REAL"),                    # last time this task made progress (frame done / syncing)
    ("tasks", "setup_secs REAL"),                     # hython start + scene load, up to the first frame starting
    ("tasks", "first_frame_secs REAL"),               # first frame (includes renderer/texture warm-up)
    ("tasks", "rest_secs REAL"),                      # total render time of the frames after the first
    ("tasks", "rest_frames INTEGER"),
    ("jobs", "existing_frames TEXT DEFAULT 'overwrite'"),   # 'skip' = don't render frames already on disk
    ("tasks", "skipped_frames INTEGER DEFAULT 0"),    # frames this task found on disk and didn't render
    ("jobs", "app TEXT DEFAULT 'houdini'"),           # houdini / aftereffects / cinema4d (see apps/)
    ("jobs", "app_version TEXT DEFAULT ''"),          # version the scene was made with, if known
    ("jobs", "app_args TEXT DEFAULT '{}'"),           # app-specific settings, e.g. AE output path/templates
    ("workers", "apps TEXT DEFAULT '{}'"),            # {"houdini": ["20.5.410"], "aftereffects": ["2025"]}
]


def worker_apps(w):
    """{app: [versions]} a worker can render with. Workers from before apps existed only report
    Houdini versions, so they're treated as Houdini-only."""
    try:
        found = json.loads(w.get("apps") or "{}") or {}
    except (TypeError, ValueError):
        found = {}
    if not found:
        try:
            hv = json.loads(w.get("houdini_versions") or "[]")
        except (TypeError, ValueError):
            hv = []
        found = {"houdini": hv} if hv else {}
    return found


def can_render(w, job):
    return bool(worker_apps(w).get(job.get("app") or apps.DEFAULT))


class ApiError(Exception):
    pass


def _ids(value):
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = re.split(r"[\s,]+", str(value or ""))
    return [int(i) for i in items if str(i).strip().isdigit()]


def _pools(value):
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = re.split(r"[\s,]+", str(value or ""))
    return sorted({str(p).strip().lower() for p in items if str(p).strip()})


class Farm:
    def __init__(self, data_dir, cfg):
        self.cfg = cfg
        self.data_dir = data_dir
        self.log_dir = os.path.join(data_dir, "logs")
        os.makedirs(self.log_dir, exist_ok=True)
        self.lock = threading.RLock()
        self.log_lock = threading.Lock()
        self.db = sqlite3.connect(os.path.join(data_dir, "dropfarm.db"), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self._speed_cache = (0, {})
        self._skip_noted = set()     # (job, worker) pairs already logged as "leaving the last frames to a faster machine"
        self.sd_finished_at = None   # when every job was last seen finished (shut down when jobs finish)
        self.sd_workers_at = None    # when idle workers were asked to switch off (also the request token)
        self.sd_status = ""
        self.sd_seen_busy = False    # jobs were running while the box was ticked (so "they finished" means something)
        self.sd_lock = threading.Lock()
        self.sd_at = None            # when the manager expects to power off, for the monitor's countdown
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            for table, column in MIGRATIONS:
                cols = {r[1] for r in self.db.execute("PRAGMA table_info(%s)" % table)}
                if column.split()[0] not in cols:
                    self.db.execute("ALTER TABLE %s ADD COLUMN %s" % (table, column))
            self.db.commit()

    # ------------------------------------------------------------------ db helpers
    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def q1(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    # ------------------------------------------------------------------ logs
    def log_path(self, job_id, task_id):
        return os.path.join(self.log_dir, "job_%d" % job_id, "task_%d.log" % task_id)

    def append_log(self, job_id, task_id, text):
        path = self.log_path(job_id, task_id)
        with self.log_lock:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8", errors="replace") as fh:
                fh.write(text)

    def note(self, task, msg):
        self.append_log(task["job_id"], task["id"],
                        "\n[%s] [manager] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))

    # ------------------------------------------------------------------ helpers
    def known_roots(self):
        roots = {r["dropbox_root"] for r in self.q(
            "SELECT DISTINCT dropbox_root FROM workers WHERE dropbox_root IS NOT NULL AND dropbox_root != ''")}
        roots |= {r["submit_root"] for r in self.q(
            "SELECT DISTINCT submit_root FROM jobs WHERE submit_root IS NOT NULL AND submit_root != ''")}
        return sorted(roots, key=len, reverse=True)

    def known_root_pairs(self):
        """[[account, root], ...] for every Dropbox folder seen on the farm, so workers can remap
        e.g. one machine's business Dropbox to their own business Dropbox (not their personal one)."""
        pairs = set()
        for r in self.q("SELECT dropbox_roots FROM workers WHERE dropbox_roots IS NOT NULL"):
            try:
                pairs |= {(a, common.norm_path(p)) for a, p in json.loads(r["dropbox_roots"] or "{}").items() if p}
            except (ValueError, AttributeError):
                pass
        for r in self.q("SELECT DISTINCT dropbox_account, submit_root FROM jobs "
                        "WHERE dropbox_account != '' AND submit_root IS NOT NULL AND submit_root != ''"):
            pairs.add((r["dropbox_account"], r["submit_root"]))
        return sorted([list(p) for p in pairs], key=lambda p: len(p[1]), reverse=True)

    def completed_job_ids(self):
        rows = self.q("SELECT job_id FROM tasks GROUP BY job_id HAVING SUM(status != 'completed') = 0")
        return {r["job_id"] for r in rows}

    def requeue_worker_tasks(self, worker, reason):
        with self.lock:
            tasks = self.q("SELECT * FROM tasks WHERE worker=? AND status='rendering'", (worker,))
            for t in tasks:
                self.db.execute("UPDATE tasks SET status='queued', frames_done=0 WHERE id=?", (t["id"],))
                self.note(t, "%s - task requeued" % reason)
            self.db.commit()
        return len(tasks)

    def _maybe_finish_job(self, job_id):
        left = self.q1("SELECT COUNT(*) AS n FROM tasks WHERE job_id=? AND status != 'completed'", (job_id,))
        if left and left["n"] == 0:
            self.db.execute("UPDATE jobs SET completed_at=? WHERE id=? AND completed_at IS NULL",
                            (time.time(), job_id))

    # ------------------------------------------------------------------ jobs
    def submit_job(self, d):
        hip = str(d.get("hip") or "").strip()
        if not hip:
            raise ApiError("A scene (hip) path is required")
        rel = self._resolve_rel(hip, d.get("submit_root"))
        original = d.get("original_hip")
        original_rel = self._resolve_rel(original, d.get("submit_root")) if original else rel

        rop = str(d.get("rop") or "").strip()
        app_name = str(d.get("app") or "").strip().lower()
        if not app_name:
            guess = apps.from_scene(original or hip)
            app_name = guess.NAME if guess else apps.DEFAULT
        if not apps.known(app_name):
            raise ApiError("Unknown app '%s' (known: %s)" % (app_name, ", ".join(apps.APPS)))
        app = apps.get(app_name)
        app_args = d.get("app_args") or {}
        if isinstance(app_args, str):
            try:
                app_args = json.loads(app_args or "{}")
            except ValueError:
                raise ApiError("app_args must be JSON")
        if not isinstance(app_args, dict):
            raise ApiError("app_args must be a JSON object")
        try:
            app.validate({"rop": rop, "app_args": app_args})
        except ValueError as exc:
            raise ApiError(str(exc))
        try:
            start = float(d.get("frame_start"))
            end = float(d.get("frame_end"))
            step = float(d.get("frame_step") or 1)
            raw_chunk = d.get("chunk_size")
            if raw_chunk is None or str(raw_chunk).strip() == "":
                raw_chunk = self.cfg.get("default_chunk_size", 0)
            chunk = 0 if str(raw_chunk).strip().lower() == "auto" else max(0, int(float(raw_chunk)))
            priority = min(100, max(0, int(d.get("priority", self.cfg["default_priority"]))))
            machine_limit = max(0, int(d.get("machine_limit") or 0))
            max_retries = max(1, int(d.get("max_retries") or self.cfg["max_task_retries"]))
            timeout = float(d.get("timeout_minutes") or 0)
        except (TypeError, ValueError):
            raise ApiError("Frame range, chunk size, priority and limits must be numbers")
        raw_existing = d.get("existing_frames")
        if raw_existing is None or str(raw_existing).strip() == "":
            raw_existing = self.cfg.get("default_existing_frames")
        existing = common.existing_mode(raw_existing)
        if end < start:
            raise ApiError("End frame is before start frame")
        frames = common.frame_list(start, end, step)
        if len(frames) > 100000:
            raise ApiError("Too many frames")
        if app.NAME != "houdini" and any(float(f) != int(f) for f in (start, end, step)):
            raise ApiError("%s can only render whole frames" % app.LABEL)
        single = app.single_task({"rop": rop, "app_args": app_args})
        if single:
            chunk = len(frames)    # e.g. a movie file: one machine has to write the whole thing
            if existing == "skip":
                existing = "overwrite"
        # 0 = auto: one queued task holding every frame, split off as workers ask for work.
        per_task = chunk or len(frames)

        name = str(d.get("name") or "").strip() or ("%s %s" % (os.path.basename(original_rel or rel), rop)).strip()
        pools = _pools(d.get("pool"))
        now = time.time()
        with self.lock:
            cur = self.db.execute(
                """INSERT INTO jobs (name, user, host, comment, hip_rel, original_hip_rel, rop,
                   frame_start, frame_end, frame_step, chunk_size, priority, pool, machine_limit,
                   depends_on, hip_size, hip_sha256, submit_root, houdini_version, output_path,
                   ignore_inputs, output_check, max_retries, env, submitted_at,
                   dropbox_account, path_aliases, timeout_minutes, existing_frames, app, app_version, app_args)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (name, d.get("user") or "", d.get("host") or "", d.get("comment") or "",
                 rel, original_rel, rop, start, end, step, chunk, priority,
                 pools[0] if pools else "", machine_limit,
                 ",".join(str(i) for i in _ids(d.get("depends_on"))),
                 d.get("hip_size"), d.get("hip_sha256"), common.norm_path(d.get("submit_root") or ""),
                 d.get("houdini_version") or "", d.get("output_path") or app_args.get("output") or "",
                 1 if d.get("ignore_inputs", True) else 0, 1 if d.get("output_check", True) else 0,
                 max_retries, json.dumps(d.get("env") or {}), now,
                 str(d.get("dropbox_account") or ""), json.dumps(d.get("path_aliases") or []), timeout, existing,
                 app.NAME, str(d.get("app_version") or d.get("houdini_version") or ""), json.dumps(app_args)))
            job_id = cur.lastrowid
            for idx, i in enumerate(range(0, len(frames), per_task)):
                part = frames[i:i + per_task]
                self.db.execute(
                    "INSERT INTO tasks (job_id, idx, frame_start, frame_end, frame_count) VALUES (?,?,?,?,?)",
                    (job_id, idx, part[0], part[-1], len(part)))
            self.db.commit()
        print("[manager] Job %d submitted: %s %s (%d frames, %s%s)" % (
            job_id, app.LABEL, name, len(frames),
            "one task (movie output)" if single else "%d per task" % chunk if chunk else "auto-sized tasks",
            ", skipping existing frames" if existing == "skip" else ""))
        if not any(can_render(w, {"app": app.NAME}) for w in self.q("SELECT * FROM workers")):
            print("[manager] Note: no worker has reported %s yet - job %d waits until one does" % (app.LABEL, job_id))
        return {"ok": True, "job_id": job_id}

    def _resolve_rel(self, path, submit_root=None):
        path = str(path).strip().strip('"')
        if is_abs := common.is_absolute_any(path):
            for root in [submit_root] + self.known_roots():
                rel = common.to_relative(path, root) if root else None
                if rel:
                    return rel
        looks_machine_specific = not path.startswith("/") or re.match(r"^/(Users|Volumes|home|mnt)/", path)
        if is_abs and looks_machine_specific:
            raise ApiError("That path isn't inside any shared folder (Dropbox, Google Drive, NAS) the farm "
                           "knows about. Use a path relative to that folder, e.g. Projects/shot010/shot010.hip")
        return common.norm_path(path).lstrip("/")

    def list_jobs(self):
        jobs = self.q("""
            SELECT j.*, COUNT(t.id) AS tasks_total,
              COALESCE(SUM(t.status='completed'),0) AS tasks_completed,
              COALESCE(SUM(t.status='queued'),0) AS tasks_queued,
              COALESCE(SUM(t.status='rendering'),0) AS tasks_rendering,
              COALESCE(SUM(t.status='failed'),0) AS tasks_failed,
              COALESCE(SUM(t.errors),0) AS errors, MAX(t.completed_at) AS last_task_end,
              COALESCE(SUM(t.frame_count),0) AS frames_total,
              COALESCE(SUM(CASE WHEN t.status IN ('completed','rendering') THEN t.skipped_frames ELSE 0 END),0)
                AS frames_skipped,
              COALESCE(SUM(CASE WHEN t.status='completed' THEN t.frame_count ELSE t.frames_done END),0) AS frames_done
            FROM jobs j LEFT JOIN tasks t ON t.job_id = j.id
            GROUP BY j.id ORDER BY j.id DESC""")
        existing = {j["id"] for j in jobs}
        done = {j["id"] for j in jobs if j["tasks_total"] and j["tasks_completed"] == j["tasks_total"]}
        for j in jobs:
            deps = _ids(j["depends_on"])
            waiting = [d for d in deps if d in existing and d not in done]
            j["waiting_on"] = waiting
            if j["state"] == "suspended":
                status = "suspended"
            elif j["tasks_total"] and j["tasks_completed"] == j["tasks_total"]:
                status = "completed"
            elif j["tasks_rendering"]:
                status = "rendering"
            elif j["tasks_queued"]:
                status = "pending" if waiting else "queued"
            elif j["tasks_failed"]:
                status = "failed"
            else:
                status = "queued"
            j["status"] = status
            j["timeout_effective"] = self.timeout_minutes(j)
            j["app"] = j.get("app") or apps.DEFAULT
            try:
                j["app_args"] = json.loads(j.get("app_args") or "{}")
            except ValueError:
                j["app_args"] = {}
            j.pop("env", None)
        return jobs

    def job_action(self, job_id, d):
        action = d.get("action")
        job = self.q1("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not job:
            raise ApiError("Job %d not found" % job_id)
        with self.lock:
            if action == "suspend":
                self.db.execute("UPDATE jobs SET state='suspended' WHERE id=?", (job_id,))
                for t in self.q("SELECT * FROM tasks WHERE job_id=? AND status='rendering'", (job_id,)):
                    self.db.execute("UPDATE tasks SET status='queued', frames_done=0 WHERE id=?", (t["id"],))
                    self.note(t, "Job suspended - render stopped")
            elif action == "resume":
                self.db.execute("UPDATE jobs SET state='active' WHERE id=?", (job_id,))
            elif action == "requeue":
                for t in self.q("SELECT * FROM tasks WHERE job_id=? AND status='rendering'", (job_id,)):
                    self.note(t, "Job requeued - render stopped")
                self.db.execute("""UPDATE tasks SET status='queued', errors=0, frames_done=0, error=NULL,
                                   worker=NULL, started_at=NULL, completed_at=NULL WHERE job_id=?""", (job_id,))
                self.db.execute("UPDATE jobs SET state='active', started_at=NULL, completed_at=NULL WHERE id=?",
                                (job_id,))
            elif action == "requeue_failed":
                self.db.execute("""UPDATE tasks SET status='queued', errors=0, frames_done=0, error=NULL
                                   WHERE job_id=? AND status='failed'""", (job_id,))
            elif action == "delete":
                self.db.execute("DELETE FROM tasks WHERE job_id=?", (job_id,))
                self.db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
                shutil.rmtree(os.path.join(self.log_dir, "job_%d" % job_id), ignore_errors=True)
            elif action == "update":
                fields, args = [], []
                if "priority" in d:
                    fields.append("priority=?"); args.append(min(100, max(0, int(d["priority"]))))
                if "pool" in d:
                    p = _pools(d["pool"]); fields.append("pool=?"); args.append(p[0] if p else "")
                if "machine_limit" in d:
                    fields.append("machine_limit=?"); args.append(max(0, int(d["machine_limit"] or 0)))
                if "name" in d and str(d["name"]).strip():
                    fields.append("name=?"); args.append(str(d["name"]).strip())
                if "depends_on" in d:
                    fields.append("depends_on=?"); args.append(",".join(str(i) for i in _ids(d["depends_on"])))
                if "existing_frames" in d:
                    fields.append("existing_frames=?"); args.append(common.existing_mode(d["existing_frames"]))
                if "timeout_minutes" in d:
                    try:
                        fields.append("timeout_minutes=?"); args.append(float(d["timeout_minutes"] or 0))
                    except (TypeError, ValueError):
                        raise ApiError("Timeout must be a number of minutes")
                if fields:
                    self.db.execute("UPDATE jobs SET %s WHERE id=?" % ", ".join(fields), args + [job_id])
            else:
                raise ApiError("Unknown job action: %s" % action)
            self.db.commit()
        return {"ok": True}

    def list_tasks(self, job_id):
        return self.q("SELECT * FROM tasks WHERE job_id=? ORDER BY idx", (job_id,))

    def task_action(self, task_id, d):
        action = d.get("action")
        t = self.q1("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not t:
            raise ApiError("Task not found")
        with self.lock:
            if action == "requeue":
                if t["status"] == "rendering":
                    self.note(t, "Task requeued by user - render stopped")
                self.db.execute("""UPDATE tasks SET status='queued', errors=0, frames_done=0, error=NULL,
                                   completed_at=NULL WHERE id=?""", (task_id,))
                self.db.execute("UPDATE jobs SET completed_at=NULL WHERE id=?", (t["job_id"],))
            elif action == "complete":
                self.db.execute("""UPDATE tasks SET status='completed', frames_done=frame_count,
                                   completed_at=? WHERE id=?""", (time.time(), task_id))
                self.note(t, "Task marked complete by user")
                self._maybe_finish_job(t["job_id"])
            else:
                raise ApiError("Unknown task action: %s" % action)
            self.db.commit()
        return {"ok": True}

    def read_log(self, task_id):
        t = self.q1("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not t:
            raise ApiError("Task not found")
        path = self.log_path(t["job_id"], task_id)
        if not os.path.isfile(path):
            return "(no log yet)"
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > MAX_LOG_RETURN:
                fh.seek(size - MAX_LOG_RETURN)
                head = "(log truncated - showing the last %d KB)\n" % (MAX_LOG_RETURN // 1024)
            else:
                head = ""
            return head + fh.read().decode("utf-8", errors="replace")

    # ------------------------------------------------------------------ workers
    def measured_speed(self):
        """Each worker's speed from real renders, relative to the farm.

        For every job that two or more workers rendered, a worker's seconds per frame is
        compared with that job's average across its workers, so a heavy scene doesn't
        count against whoever happened to render it. 100 = farm average, 150 = renders
        frames in two thirds of the time. Cached for a few seconds.
        """
        stamp, cached = self._speed_cache
        if time.time() - stamp < SPEED_CACHE_SECONDS:
            return cached
        # Frames skipped because they were already on disk aren't renders: leave them out.
        rows = self.q("""SELECT job_id, worker, SUM(completed_at - started_at) AS secs,
                                SUM(frame_count - COALESCE(skipped_frames, 0)) AS frames
                         FROM tasks WHERE status='completed' AND worker IS NOT NULL AND started_at IS NOT NULL
                           AND completed_at > started_at AND completed_at > ?
                           AND frame_count > COALESCE(skipped_frames, 0)
                         GROUP BY job_id, worker""", (time.time() - SPEED_WINDOW_DAYS * 86400,))
        by_job, totals = {}, {}
        for r in rows:
            if not r["frames"] or not r["secs"]:
                continue
            spf = r["secs"] / r["frames"]
            by_job.setdefault(r["job_id"], []).append((r["worker"], spf, r["frames"]))
            t = totals.setdefault(r["worker"], {"frames": 0, "secs": 0.0})
            t["frames"] += r["frames"]
            t["secs"] += r["secs"]
        logsum, weight, jobs = {}, {}, {}
        for entries in by_job.values():
            if len(entries) < 2:
                continue
            ref = math.exp(sum(math.log(spf) for _, spf, _ in entries) / len(entries))   # geometric mean
            for worker, spf, frames in entries:
                logsum[worker] = logsum.get(worker, 0.0) + math.log(ref / spf) * frames
                weight[worker] = weight.get(worker, 0) + frames
                jobs[worker] = jobs.get(worker, 0) + 1
        out = {}
        for worker, t in totals.items():
            out[worker] = {"frames": t["frames"], "sec_per_frame": round(t["secs"] / t["frames"], 1),
                           "speed": round(100 * math.exp(logsum[worker] / weight[worker])) if weight.get(worker) else None,
                           "shared_jobs": jobs.get(worker, 0)}
        self._speed_cache = (time.time(), out)
        return out

    def list_workers(self):
        rows = self.q("SELECT * FROM workers ORDER BY name COLLATE NOCASE")
        speed = self.measured_speed()
        for w in rows:
            w["apps"] = worker_apps(w)
            w["houdini_versions"] = json.loads(w["houdini_versions"] or "[]")
            try:
                w["hardware"] = json.loads(w.get("hardware") or "{}")
            except ValueError:
                w["hardware"] = {}
            gpus = w["hardware"].get("gpus") or []
            if hardware:
                for g in gpus:
                    g["score"] = hardware.gpu_score(g.get("name"))
            w["est_score"] = hardware.estimate_score(gpus)[0] if hardware else None
            w["measured"] = speed.get(w["name"]) or {}
            if w["status"] != "offline" and not w["enabled"]:
                w["display_status"] = "disabled" if w["status"] == "idle" else w["status"]
            else:
                w["display_status"] = w["status"]
            w["job_id"] = None
            if w["task_id"]:
                t = self.q1("SELECT job_id, idx FROM tasks WHERE id=?", (w["task_id"],))
                if t:
                    w["job_id"], w["task_idx"] = t["job_id"], t["idx"]
        return rows

    def worker_action(self, name, d):
        action = d.get("action")
        if not self.q1("SELECT name FROM workers WHERE name=?", (name,)):
            raise ApiError("Worker not found")
        if action == "enable":
            self.x("UPDATE workers SET enabled=1 WHERE name=?", (name,))
        elif action == "disable":
            self.x("UPDATE workers SET enabled=0 WHERE name=?", (name,))
        elif action == "set_pools":
            self.x("UPDATE workers SET pools=? WHERE name=?", (",".join(_pools(d.get("pools"))), name))
        elif action == "delete":
            self.requeue_worker_tasks(name, "Worker removed from farm")
            self.x("DELETE FROM workers WHERE name=?", (name,))
        else:
            raise ApiError("Unknown worker action: %s" % action)
        return {"ok": True}

    # ------------------------------------------------------------------ worker protocol
    def heartbeat(self, d, ip):
        name = str(d.get("name") or "").strip()
        if not name:
            raise ApiError("Worker name missing")
        now = time.time()
        task_id = d.get("task_id")
        with self.lock:
            w = self.q1("SELECT * FROM workers WHERE name=?", (name,))
            info = (d.get("host") or "", ip, d.get("os") or "", d.get("version") or "",
                    common.norm_path(d.get("dropbox_root") or ""),
                    json.dumps(d.get("houdini_versions") or []), d.get("cpu_count"),
                    json.dumps(d.get("dropbox_roots") or {}))
            if w is None:
                self.db.execute(
                    """INSERT INTO workers (host, ip, os, version, dropbox_root, houdini_versions, cpu_count,
                       dropbox_roots, name, pools, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    info + (name, ",".join(_pools(d.get("pools"))), now, now))
                print("[manager] New worker registered: %s (%s, %s)" % (name, d.get("os"), ip))
                w = {"enabled": 1}
            else:
                self.db.execute(
                    """UPDATE workers SET host=?, ip=?, os=?, version=?, dropbox_root=?, houdini_versions=?,
                       cpu_count=?, dropbox_roots=? WHERE name=?""", info + (name,))
            if d.get("hardware"):
                self.db.execute("UPDATE workers SET hardware=? WHERE name=?", (json.dumps(d["hardware"]), name))
            if "apps" in d:   # newer workers; older ones only send houdini_versions
                self.db.execute("UPDATE workers SET apps=? WHERE name=?", (json.dumps(d.get("apps") or {}), name))
            abort = False
            if task_id:
                t = self.q1("SELECT * FROM tasks WHERE id=?", (task_id,))
                job = self.q1("SELECT state FROM jobs WHERE id=?", (t["job_id"],)) if t else None
                if not t or not job or t["status"] != "rendering" or t["worker"] != name:
                    abort = True
                else:
                    done = min(int(d.get("progress") or 0), t["frame_count"])
                    moving = done > (t["frames_done"] or 0) or bool(re.match(r"Waiting for .* sync", str(d.get("note") or "")))
                    self.db.execute("UPDATE tasks SET frames_done=?, progress_at=CASE WHEN ? THEN ? "
                                    "ELSE COALESCE(progress_at, started_at) END WHERE id=?",
                                    (done, 1 if moving else 0, now, task_id))
                    self._store_timing(task_id, d.get("timing"))
            active = bool(task_id) and not abort
            self.db.execute("UPDATE workers SET status=?, task_id=?, note=?, last_seen=? WHERE name=?",
                            ("rendering" if active else "idle", task_id if active else None,
                             str(d.get("note") or "")[:200], now, name))
            self.db.commit()
        return {"ok": True, "abort": abort, "enabled": bool(w["enabled"]),
                "shutdown": self.sd_workers_at if self.sd_workers_at and not active else None}

    def request_task(self, d, ip):
        name = str(d.get("name") or "").strip()
        self.heartbeat(dict(d, task_id=None), ip)
        with self.lock:
            w = self.q1("SELECT * FROM workers WHERE name=?", (name,))
            if not w or not w["enabled"]:
                return {"task": None}
            # The worker says it's idle; anything still assigned to it was abandoned (crash/restart).
            self.requeue_worker_tasks(name, "Worker %s restarted or lost the task" % name)
            pools = set(_pools(w["pools"]))
            done = self.completed_job_ids()
            now = time.time()
            existing = {r["id"] for r in self.q("SELECT id FROM jobs")}
            jobs = self.q("""
                SELECT j.*, (SELECT COUNT(*) FROM tasks t WHERE t.job_id=j.id AND t.status='rendering') AS active
                FROM jobs j WHERE j.state='active'
                  AND EXISTS (SELECT 1 FROM tasks t WHERE t.job_id=j.id AND t.status='queued')
                ORDER BY j.priority DESC, j.id ASC""")
            for job in jobs:
                if job["pool"] and job["pool"] not in pools:
                    continue
                if not can_render(w, job):
                    continue
                if any(dep in existing and dep not in done for dep in _ids(job["depends_on"])):
                    continue
                if job["machine_limit"] and job["active"] >= job["machine_limit"]:
                    continue
                task = self.q1("SELECT * FROM tasks WHERE job_id=? AND status='queued' ORDER BY idx LIMIT 1",
                               (job["id"],))
                why = None
                if not job["chunk_size"]:
                    n, why = self.dynamic_frames(job, name, now)
                    if n == 0:
                        if (job["id"], name) not in self._skip_noted:
                            self._skip_noted.add((job["id"], name))
                            print("[manager] Job %d: %s skipped - %s" % (job["id"], name, why))
                        continue
                    if n < task["frame_count"]:
                        self._split_task(job, task, n)
                self.db.execute("""UPDATE tasks SET status='rendering', worker=?, started_at=?, completed_at=NULL,
                                   frames_done=0, error=NULL, progress_at=?, setup_secs=NULL, first_frame_secs=NULL,
                                   rest_secs=NULL, rest_frames=NULL, skipped_frames=0 WHERE id=?""",
                                (name, now, now, task["id"]))
                if not job["started_at"]:
                    self.db.execute("UPDATE jobs SET started_at=? WHERE id=?", (now, job["id"]))
                self.db.execute("UPDATE workers SET status='rendering', task_id=? WHERE name=?",
                                (task["id"], name))
                self.db.commit()
                task = self.q1("SELECT * FROM tasks WHERE id=?", (task["id"],))
                self.append_log(job["id"], task["id"], "\n%s\n=== %s | worker %s | frames %s-%s | attempt %d\n%s\n" % (
                    "=" * 78, time.strftime("%Y-%m-%d %H:%M:%S"), name, common.fmt_frame(task["frame_start"]),
                    common.fmt_frame(task["frame_end"]), task["errors"] + 1, "=" * 78))
                if why:
                    self.note(task, "Auto-sized task: %s" % why)
                job.pop("active", None)
                job["env"] = json.loads(job.get("env") or "{}")
                job["path_aliases"] = json.loads(job.get("path_aliases") or "[]")
                job["app"] = job.get("app") or apps.DEFAULT
                job["app_args"] = json.loads(job.get("app_args") or "{}")
                print("[manager] Job %d task %d -> %s" % (job["id"], task["idx"], name))
                return {"task": task, "job": job, "dropbox_roots": self.known_roots(),
                        "dropbox_root_pairs": self.known_root_pairs()}
        return {"task": None}

    # ------------------------------------------------------------------ auto-sized tasks
    def _store_timing(self, task_id, tm):
        """Timing the worker measured for this task: {"setup", "first", "rest_secs", "rest_frames"}."""
        if not isinstance(tm, dict) or tm.get("setup") is None:
            return
        try:
            vals = (float(tm["setup"]),
                    None if tm.get("first") is None else float(tm["first"]),
                    float(tm.get("rest_secs") or 0), int(tm.get("rest_frames") or 0))
        except (TypeError, ValueError):
            return
        try:
            skipped = max(0, int(tm.get("skipped") or 0))
        except (TypeError, ValueError):
            skipped = 0
        self.db.execute("""UPDATE tasks SET setup_secs=?, first_frame_secs=?, rest_secs=?, rest_frames=?,
                           skipped_frames=? WHERE id=?""", vals + (skipped, task_id))

    def job_timing(self, job_id):
        """Per worker on this job: {"overhead": s per task, "spf": s per frame, "frames": frames measured}.

        Overhead is everything a task pays once however many frames it has: hython start-up, loading
        the scene and its assets, path mapping, and the extra time the first frame takes over the
        others (Redshift start-up, shader compile, texture cache). Uses each worker's most recent
        tasks, so it follows the shot if frames get heavier."""
        rows = self.q("""SELECT worker, frame_count, frames_done, status, started_at, completed_at,
                                setup_secs, first_frame_secs, rest_secs, rest_frames, skipped_frames
                         FROM tasks WHERE job_id=? AND worker IS NOT NULL AND started_at IS NOT NULL
                         ORDER BY started_at DESC""", (job_id,))
        per = {}
        for r in rows:
            items = per.setdefault(r["worker"], [])
            if len(items) >= TIMING_TASKS:
                continue
            if r["setup_secs"] is not None and r["first_frame_secs"] is not None:
                if r["rest_frames"]:
                    spf = r["rest_secs"] / r["rest_frames"]
                    items.append((r["setup_secs"] + max(0.0, r["first_frame_secs"] - spf), spf, r["rest_frames"]))
                else:   # one frame so far: can't separate warm-up from render, so count it all as render
                    items.append((r["setup_secs"], r["first_frame_secs"], 0.5))
            elif r["status"] == "completed" and r["completed_at"] and r["completed_at"] > r["started_at"] \
                    and r["setup_secs"] is None and not r["skipped_frames"]:   # older worker without timing: whole task time per frame
                items.append((0.0, (r["completed_at"] - r["started_at"]) / max(1, r["frame_count"]), r["frame_count"]))
        out = {}
        for worker, items in per.items():
            if not items:
                continue
            weight = sum(n for _, _, n in items)
            overheads = sorted(o for o, _, _ in items)
            out[worker] = {"overhead": overheads[len(overheads) // 2],
                           "spf": max(0.1, sum(f * n for _, f, n in items) / weight),
                           "frames": weight}
        return out

    def _speed_of(self, worker, workers, measured):
        """(source, value) for comparing two workers: measured Speed if both have one, else Est. score."""
        m = (measured.get(worker) or {}).get("speed")
        w = workers.get(worker) or {}
        est = None
        if hardware:
            try:
                est = hardware.estimate_score((json.loads(w.get("hardware") or "{}")).get("gpus") or [])[0]
            except (ValueError, TypeError, AttributeError):
                est = None
        return m, est

    def estimate(self, worker, timing, workers, measured):
        """(overhead, sec_per_frame, measured_here) for a worker on a job, or None if nothing is known.
        Workers that haven't rendered this job yet are scaled from the ones that have."""
        if worker in timing:
            t = timing[worker]
            return t["overhead"], t["spf"], True
        if not timing:
            return None
        mine = self._speed_of(worker, workers, measured)
        spfs, overheads = [], []
        for other, t in timing.items():
            theirs = self._speed_of(other, workers, measured)
            ratio = 1.0
            for a, b in zip(mine, theirs):   # measured speed first, then Est. score
                if a and b:
                    ratio = b / a
                    break
            spfs.append(t["spf"] * ratio)
            overheads.append(t["overhead"])   # loading is mostly disk/network, so not scaled by GPU speed
        overheads.sort()
        return overheads[len(overheads) // 2], sum(spfs) / len(spfs), False

    def dynamic_frames(self, job, name, now):
        """How many frames to give `name` from an auto-sized job, and a line for the task log.

        - Long enough that the per-task overhead (scene load, warm-up) is small: about
          task_target_minutes of work, or more if loading is slow. Faster machines get more frames.
        - Near the end, only as many frames as fit before the whole farm would finish together,
          allowing for when busy machines free up and each machine's load time. Re-worked on every
          request, so estimates that were off get corrected by the next tasks.
        - Returns 0 (skip this job) if machines already rendering it would finish ALL the remaining
          frames before this one could finish its share."""
        queued = self.q1("SELECT COALESCE(SUM(frame_count),0) AS n FROM tasks WHERE job_id=? AND status='queued'",
                         (job["id"],))["n"]
        timing = self.job_timing(job["id"])
        measured = self.measured_speed()
        workers = {w["name"]: w for w in self.q("SELECT * FROM workers")}
        rendering_here = {t["worker"]: t for t in self.q(
            "SELECT * FROM tasks WHERE job_id=? AND status='rendering'", (job["id"],))}
        eligible = [n for n, w in workers.items()
                    if w["enabled"] and w["status"] != "offline" and now - (w["last_seen"] or 0) < WORKER_TIMEOUT
                    and (not job["pool"] or job["pool"] in _pools(w["pools"])) and can_render(w, job)
                    and (n == name or w["status"] == "idle" or n in rendering_here)]
        if name not in eligible:
            eligible.append(name)

        est = self.estimate(name, timing, workers, measured)
        if est is None:
            # Skip-existing job whose tasks so far found every frame on disk: nothing has been measured
            # yet, so double the probe each time rather than reloading the scene for every 2 frames.
            blank = self.q1("""SELECT COUNT(*) AS n FROM tasks WHERE job_id=? AND status='completed'
                               AND frame_count > 0 AND skipped_frames >= frame_count""", (job["id"],))["n"]
            probe = PROBE_FRAMES * 2 ** min(blank, 8)
            n = max(1, min(probe, math.ceil(queued / max(1, len(eligible)))))
            if blank:
                return n, ("%d frame(s): every frame so far was already on disk, so nothing is measured yet"
                           % n)
            return n, "%d frame(s) to measure load and render time on this job" % n
        overhead, spf, here = est

        target = float(self.cfg.get("task_target_minutes") or DEFAULT_TASK_MINUTES) * 60
        work = max(target - overhead, overhead * (1 - MAX_OVERHEAD_SHARE) / MAX_OVERHEAD_SHARE, spf)
        n_target = max(1, int(work // spf))

        # Who will share the frames still queued, and when each is free to start on them.
        plan = {}
        for other in eligible:
            e = est if other == name else self.estimate(other, timing, workers, measured)
            o_over, o_spf = (e[0], e[1]) if e else (overhead, spf)
            free_at = now
            t = rendering_here.get(other)
            if t and other != name:
                expected = t["started_at"] + o_over + t["frame_count"] * o_spf
                free_at = expected if expected > now else now + min(o_spf, max(0.0, now - expected))
            plan[other] = (free_at, o_over, o_spf, bool(e and e[2]))

        end_all = _finish_time(plan.values(), queued)
        my_frames = (end_all - now - overhead) / spf     # frames that fit before everyone finishes together
        n_tail = max(1, int(my_frames * TAIL_SHARE + 0.5))
        n = min(n_target, n_tail, queued) if queued else 1

        # Last frames: would the machines already measured on this job finish ALL of them before
        # this one could finish even one? Then leave them to those machines.
        if here and my_frames < 1.5:
            # Only machines rendering this job right now - an idle one may be skipping it too.
            others = [v for k, v in plan.items() if k != name and v[3] and k in rendering_here]
            if others and _finish_time(others, queued) < now + overhead + n * spf:
                return 0, ("the other machines should finish the last %d frame(s) in ~%s; "
                           "this one would need ~%s" % (queued, _dur(_finish_time(others, queued) - now),
                                                        _dur(overhead + n * spf)))
        self._skip_noted.discard((job["id"], name))
        reason = "tail" if n < n_target else "target"
        return n, ("%d frame(s): ~%s load/warm-up + ~%s per frame%s; %s" % (
            n, _dur(overhead), _dur(spf), "" if here else " (estimated from other machines)",
            "aiming for ~%s tasks" % _dur(overhead + n_target * spf) if reason == "target"
            else "smaller near the end so machines finish together (%d frames left)" % queued))

    def _split_task(self, job, task, n):
        """Keep the first n frames in `task`; the rest become a new queued task right after it."""
        frames = common.frame_list(task["frame_start"], task["frame_end"], job["frame_step"] or 1)
        head, tail = frames[:n], frames[n:]
        if not tail:
            return
        self.db.execute("UPDATE tasks SET idx=idx+1 WHERE job_id=? AND idx>?", (job["id"], task["idx"]))
        self.db.execute("UPDATE tasks SET frame_end=?, frame_count=? WHERE id=?", (head[-1], len(head), task["id"]))
        self.db.execute("INSERT INTO tasks (job_id, idx, frame_start, frame_end, frame_count) VALUES (?,?,?,?,?)",
                        (job["id"], task["idx"] + 1, tail[0], tail[-1], len(tail)))

    def worker_log(self, d):
        t = self.q1("SELECT * FROM tasks WHERE id=?", (d.get("task_id"),))
        if t and d.get("text"):
            self.append_log(t["job_id"], t["id"], d["text"])
        return {"ok": True}

    def complete_task(self, d):
        name = d.get("name")
        with self.lock:
            t = self.q1("SELECT * FROM tasks WHERE id=?", (d.get("task_id"),))
            self.db.execute("UPDATE workers SET status='idle', task_id=NULL WHERE name=?", (name,))
            if not t or t["status"] != "rendering" or t["worker"] != name:
                self.db.commit()
                return {"ok": True, "ignored": True}
            job = self.q1("SELECT * FROM jobs WHERE id=?", (t["job_id"],))
            now = time.time()
            self._store_timing(t["id"], d.get("timing"))
            if d.get("success"):
                self.db.execute("""UPDATE tasks SET status='completed', frames_done=frame_count, completed_at=?,
                                   error=NULL WHERE id=?""", (now, t["id"]))
                self._maybe_finish_job(t["job_id"])
            elif d.get("requeue"):
                self.db.execute("UPDATE tasks SET status='queued', frames_done=0 WHERE id=?", (t["id"],))
                self.note(t, "Worker stopped - task requeued (%s)" % (d.get("error") or "no reason"))
            else:
                errors = t["errors"] + 1
                status = "failed" if errors >= (job["max_retries"] if job else 1) else "queued"
                self.db.execute("""UPDATE tasks SET status=?, errors=?, error=?, completed_at=?, frames_done=0
                                   WHERE id=?""", (status, errors, str(d.get("error") or "Unknown error")[:500],
                                                    now, t["id"]))
                self.note(t, "Task error %d/%d: %s -> %s" % (errors, job["max_retries"] if job else 1,
                                                             d.get("error"), status))
            self.db.commit()
        return {"ok": True}

    def timeout_minutes(self, job):
        """Effective per-frame timeout for a job, in minutes (0 = no limit)."""
        try:
            m = float(job.get("timeout_minutes") or 0)
        except (TypeError, ValueError):
            m = 0
        if m == 0:
            m = float(self.cfg.get("frame_timeout_minutes") or 0)
        return m if m > 0 else 0

    def sweep_timeouts(self):
        """Backstop for frame timeouts: if a worker hasn't stopped a stuck frame itself (old worker
        code, or the worker is wedged), fail this attempt here. The worker sees the task is no longer
        its own on its next heartbeat and kills the render."""
        now = time.time()
        with self.lock:
            rows = self.q("""SELECT t.*, j.timeout_minutes, j.max_retries FROM tasks t JOIN jobs j ON j.id=t.job_id
                             WHERE t.status='rendering'""")
            for t in rows:
                limit = self.timeout_minutes(t) * 60
                since = t["progress_at"] or t["started_at"]
                if not limit or not since or now - since < limit + TIMEOUT_GRACE:
                    continue
                errors = t["errors"] + 1
                status = "failed" if errors >= (t["max_retries"] or 1) else "queued"
                msg = "Frame timed out (no frame finished within %d min on %s)" % (round(limit / 60), t["worker"])
                self.db.execute("""UPDATE tasks SET status=?, errors=?, error=?, completed_at=?, frames_done=0
                                   WHERE id=?""", (status, errors, msg + (" - requeued" if status == "queued" else ""),
                                                   now, t["id"]))
                self.db.execute("UPDATE workers SET status='idle', task_id=NULL WHERE name=? AND task_id=?",
                                (t["worker"], t["id"]))
                self.note(t, "%s - attempt %d/%d -> %s" % (msg, errors, t["max_retries"] or 1, status))
                print("[manager] Job %d task %d: %s -> %s" % (t["job_id"], t["idx"], msg, status))
            self.db.commit()

    def sweep(self):
        self.sweep_timeouts()
        try:
            self.sweep_shutdown()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        cutoff = time.time() - WORKER_TIMEOUT
        with self.lock:
            stale = self.q("SELECT name FROM workers WHERE last_seen < ? AND status != 'offline'", (cutoff,))
            for w in stale:
                self.db.execute("UPDATE workers SET status='offline', task_id=NULL WHERE name=?", (w["name"],))
                self.db.commit()
                n = self.requeue_worker_tasks(w["name"], "Worker %s stopped responding" % w["name"])
                print("[manager] Worker %s went offline (%d task(s) requeued)" % (w["name"], n))

    # ------------------------------------------------------------------ shut down when jobs finish
    def get_setting(self, key, default=None):
        r = self.q1("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(r["value"]) if r else default

    def set_setting(self, key, value):
        self.x("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, json.dumps(value)))

    def shutdown_settings(self):
        return {"armed": bool(self.get_setting("shutdown_when_done", False)),
                "workers": bool(self.get_setting("shutdown_workers_too", True))}

    def set_shutdown(self, d):
        if "armed" in d:
            self.set_setting("shutdown_when_done", bool(d["armed"]))
            print("[manager] Shut down when all jobs finish: %s" % ("ON" if d["armed"] else "off"))
        if "workers" in d:
            self.set_setting("shutdown_workers_too", bool(d["workers"]))
        self.sweep_shutdown()
        return self.shutdown_state()

    def shutdown_state(self):
        return dict(self.shutdown_settings(), status=self.sd_status, at=self.sd_at, grace=SHUTDOWN_GRACE,
                    window=self.cfg.get("auto_shutdown_window"), workday=self.cfg.get("workday_hours"))

    def shutdown_hours(self):
        """(night window, workday hours) as minute ranges. Bad or missing values fall back to the defaults."""
        night = common.parse_window(self.cfg.get("auto_shutdown_window")) \
            or common.parse_window(common.DEFAULTS["auto_shutdown_window"])
        day = common.parse_window(self.cfg.get("workday_hours")) \
            or common.parse_window(common.DEFAULTS["workday_hours"])
        return night, day

    def _sd_reset(self, status=""):
        self.sd_finished_at = self.sd_workers_at = self.sd_at = None
        self.sd_status = status

    def _sd_cancel(self, status):
        self.set_setting("shutdown_when_done", False)
        self.sd_seen_busy = False
        self._sd_reset(status)
        print("[manager] Shut down when done: %s" % status)

    def sweep_shutdown(self):
        with self.sd_lock:
            self._sweep_shutdown()

    def _sweep_shutdown(self):
        """Power this machine off once every job has finished, if the monitor's checkbox is ticked -
        but only at night (auto_shutdown_window, 01:00-06:00 by default). If the jobs finish during
        the working day (workday_hours) instead, the shutdown is cancelled and the box unticks.
        Failed and suspended jobs count as finished - they won't move on their own."""
        s = self.shutdown_settings()
        if not s["armed"]:   # keep the last outcome on show until the box is ticked again
            keep = self.sd_status if self.sd_status.startswith(("Shutdown failed", "Shutting down (", "Cancelled")) \
                else ""
            self.sd_seen_busy = False
            return self._sd_reset(keep)
        now = time.time()
        night, day = self.shutdown_hours()
        night_txt = "%02d:%02d-%02d:%02d" % (night[0] // 60, night[0] % 60, night[1] // 60, night[1] % 60)
        busy = [j for j in self.list_jobs() if j["status"] in ("queued", "rendering", "pending")]
        rendering = self.q1("SELECT COUNT(*) AS n FROM workers WHERE status='rendering'")["n"]
        if busy or rendering:
            self.sd_seen_busy = True
            return self._sd_reset("Waiting for %d job%s to finish" % (len(busy), "" if len(busy) == 1 else "s")
                                  if busy else "Waiting for renders to finish")
        in_night = common.in_window(night, now)
        if not in_night and common.in_window(day, now):
            if self.sd_seen_busy:   # finished (or still not shut down) during the working day: leave it all on
                if self.sd_finished_at and common.in_window(night, self.sd_finished_at):
                    return self._sd_cancel("Cancelled - the night window ended before it could shut down")
                return self._sd_cancel("Cancelled - jobs finished at %s, during the working day"
                                       % time.strftime("%H:%M", time.localtime(self.sd_finished_at or now)))
            # ticked with nothing running: wait for something to be submitted (or for the night)
            self._sd_reset("No jobs running - will shut down between %s" % night_txt)
            return
        if self.sd_finished_at is None:
            self.sd_finished_at = now
            print("[manager] All jobs finished - the manager will shut down %s" %
                  ("in %d min unless more work arrives" % (SHUTDOWN_GRACE // 60) if in_night
                   else "after %02d:%02d" % (night[0] // 60, night[0] % 60)))
        extra = SHUTDOWN_WORKERS_WAIT if s["workers"] else 0
        if not in_night:   # evening: hold until the night window opens
            self.sd_at = now + common.seconds_until(night[0], now) + extra
            self.sd_status = "All jobs finished - shutting down at %02d:%02d" % (night[0] // 60, night[0] % 60)
            self.sd_workers_at = None
            return
        start = self.sd_finished_at + SHUTDOWN_GRACE   # finished in the evening: no extra wait at 01:00
        if now < start:
            self.sd_at = start + extra
            self.sd_status = "All jobs finished - shutting down"
            return
        if s["workers"] and self.sd_workers_at is None:
            self.sd_workers_at = now
            print("[manager] Asking idle workers to shut down")
        go_at = (self.sd_workers_at or start) + extra   # the manager goes last, a minute after the workers
        self.sd_at = go_at
        if now < go_at:
            self.sd_status = "Shutting down workers" if s["workers"] else "All jobs finished - shutting down"
            return
        open_app = apps.interactive_app_running()
        if open_app:
            self.sd_at = None
            self.sd_status = "Jobs finished, but %s is open on the manager machine - staying on" % open_app
            return
        self.set_setting("shutdown_when_done", False)   # one-shot: don't power off again after the next boot
        self.sd_seen_busy = False
        print("[manager] All jobs finished - powering off this machine")
        ok, detail = common.shutdown_machine("Dropfarm: all jobs finished - shutting down")
        self._sd_reset()
        self.sd_status = ("Shutting down (%s)" % detail) if ok else ("Shutdown failed: %s" % detail)
        print("[manager] %s" % self.sd_status)

    def state(self):
        jobs = self.list_jobs()
        workers = self.list_workers()
        return {
            "version": common.VERSION,
            "server_time": time.time(),
            "apps": {n: {"label": a.LABEL, "short": a.SHORT, "target": a.TARGET_LABEL} for n, a in apps.APPS.items()},
            "jobs": jobs,
            "workers": workers,
            "shutdown": self.shutdown_state(),
            "stats": {
                "workers_online": sum(1 for w in workers if w["status"] != "offline"),
                "workers_rendering": sum(1 for w in workers if w["status"] == "rendering"),
                "workers_total": len(workers),
                "jobs_active": sum(1 for j in jobs if j["status"] in ("queued", "rendering", "pending")),
                "tasks_queued": sum(j["tasks_queued"] for j in jobs if j["state"] == "active"),
            },
        }


class Handler(BaseHTTPRequestHandler):
    farm = None
    server_version = "Dropfarm/" + common.VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the console readable
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else (
            body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8"))
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            raise ApiError("Request body is not valid JSON")

    def _guard(self, fn):
        try:
            fn()
        except ApiError as exc:
            self._send(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._send(500, {"error": "Server error: %s" % exc})

    def do_GET(self):
        self._guard(self._get)

    def do_POST(self):
        self._guard(self._post)

    def _get(self):
        path = urlparse(self.path).path
        f = self.farm
        if path in ("/", "/index.html"):
            with open(os.path.join(WEB_DIR, "index.html"), "rb") as fh:
                return self._send(200, fh.read(), "text/html; charset=utf-8")
        if path == "/api/state":
            return self._send(200, f.state())
        if path == "/api/jobs":
            return self._send(200, f.list_jobs())
        if path == "/api/workers":
            return self._send(200, f.list_workers())
        m = re.fullmatch(r"/api/jobs/(\d+)/tasks", path)
        if m:
            return self._send(200, f.list_tasks(int(m.group(1))))
        m = re.fullmatch(r"/api/tasks/(\d+)/log", path)
        if m:
            return self._send(200, f.read_log(int(m.group(1))), "text/plain; charset=utf-8")
        if path == "/api/ping":
            return self._send(200, {"ok": True, "version": common.VERSION})
        self._send(404, {"error": "Not found"})

    def _post(self):
        path = urlparse(self.path).path
        f, d, ip = self.farm, self._body(), self.client_address[0]
        routes = {
            "/api/jobs": lambda: f.submit_job(d),
            "/api/worker/heartbeat": lambda: f.heartbeat(d, ip),
            "/api/worker/request": lambda: f.request_task(d, ip),
            "/api/worker/log": lambda: f.worker_log(d),
            "/api/worker/complete": lambda: f.complete_task(d),
            "/api/shutdown": lambda: f.set_shutdown(d),
        }
        if path in routes:
            return self._send(200, routes[path]())
        m = re.fullmatch(r"/api/jobs/(\d+)/action", path)
        if m:
            return self._send(200, f.job_action(int(m.group(1)), d))
        m = re.fullmatch(r"/api/tasks/(\d+)/action", path)
        if m:
            return self._send(200, f.task_action(int(m.group(1)), d))
        m = re.fullmatch(r"/api/workers/([^/]+)/action", path)
        if m:
            from urllib.parse import unquote
            return self._send(200, f.worker_action(unquote(m.group(1)), d))
        self._send(404, {"error": "Not found"})


def _finish_time(plan, frames):
    """When `frames` frames would all be done if the workers in `plan` [(free_at, overhead, spf, _)]
    share them so they all finish together. Each worker pays its overhead once (one more task)."""
    plan = list(plan)
    if not plan or frames <= 0:
        return min((p[0] for p in plan), default=0.0)

    def done_by(t):
        return sum(max(0.0, t - free - over) / spf for free, over, spf, _ in plan)
    lo = min(free + over for free, over, _, _ in plan)
    hi = max(free + over for free, over, _, _ in plan) + frames * min(spf for _, _, spf, _ in plan)
    for _ in range(60):
        mid = (lo + hi) / 2
        if done_by(mid) >= frames:
            hi = mid
        else:
            lo = mid
    return hi


def _dur(secs):
    secs = max(0, int(round(secs)))
    if secs < 90:
        return "%ds" % secs
    if secs < 5400:
        return "%dm" % round(secs / 60)
    return "%.1fh" % (secs / 3600)


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    cfg = common.load_config()
    ap = argparse.ArgumentParser(description="Dropfarm manager")
    ap.add_argument("--port", type=int, default=int(cfg.get("manager_port") or 8090))
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--data-dir", default=cfg.get("manager_data_dir") or os.path.join(common.LOCAL_DIR, "manager"))
    args = ap.parse_args()

    farm = Farm(os.path.expanduser(args.data_dir), cfg)
    Handler.farm = farm

    def sweeper():
        while True:
            time.sleep(SWEEP_INTERVAL)
            try:
                farm.sweep()
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    threading.Thread(target=sweeper, daemon=True).start()
    try:
        server = ThreadingHTTPServer((args.bind, args.port), Handler)
    except OSError as exc:
        raise SystemExit("Can't start the manager on port %d (%s).\nIs the manager already running? "
                         "Otherwise change manager_port in dropfarm.json." % (args.port, exc))
    server.daemon_threads = True
    print("Dropfarm manager %s" % common.VERSION)
    print("  Data:     %s" % farm.data_dir)
    print("  Monitor:  http://localhost:%d   (other machines: http://%s:%d)" % (args.port, lan_ip(), args.port))
    print("  Set \"manager_url\": \"http://%s:%d\" in dropfarm.json so workers and Houdini can find it."
          % (lan_ip(), args.port))
    common.set_console_title("Dropfarm manager - http://%s:%d" % (lan_ip(), args.port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nManager stopped.")


if __name__ == "__main__":
    common.run_main(main)
