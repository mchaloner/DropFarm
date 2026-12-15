"""Renders a frame range with After Effects (aerender) or Cinema 4D (Commandline). Launched by worker.py.

It plays the same part as render_task.py does inside hython: it runs the real renderer, follows
its output and prints the DROPFARM_ lines the worker reads for progress, timing and errors:

    DROPFARM_FRAME_START <frame>
    DROPFARM_FRAME_DONE  <frame> <n>/<total> <secs>s
    DROPFARM_FRAME_SKIP  <frame> <n>/<total> exists: <path>
    DROPFARM_ERROR       <message>
    DROPFARM_TASK_COMPLETE

Everything else is passed through as log output.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import common  # noqa: E402
import apps  # noqa: E402
from render_task import build_mapping, already_rendered  # noqa: E402  (no hou needed for these)


def say(*parts):
    print(" ".join(str(p) for p in parts), flush=True)


def fail(msg, proc=None):
    if proc is not None:
        kill_tree(proc)
    say("DROPFARM_ERROR", msg)
    sys.stdout.flush()
    sys.exit(1)


def kill_tree(proc):
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
    except Exception:  # noqa: BLE001
        proc.kill()


# ---------------------------------------------------------------- output paths

def localize_output(raw, scene_dir, local_root, mapping):
    """The job's output path as it should be on this machine.

    $DROPBOX/... (or $FARMROOT/...) uses this machine's copy of the job's storage; another machine's Dropbox (or a virtual drive)
    is swapped for this one's; a relative path is relative to the scene's folder."""
    if not raw:
        return ""
    out = str(raw).strip().strip('"')
    out = re.sub(r"^\$\{?(?:DROPBOX|FARMROOT)\}?", lambda m: common.norm_path(local_root), out)
    norm = out.replace("\\", "/")
    for src, dst in mapping:
        if norm.lower() == src.lower() or norm.lower().startswith(src.lower() + "/"):
            norm = dst + norm[len(src):]
            break
    if not common.is_absolute_any(norm):
        norm = common.norm_path(os.path.join(scene_dir, norm))
    return os.path.normpath(norm)


class FrameFiles:
    """Finds the file a frame was written to. Handles AE-style patterns (shot_[#####].png) and
    renderers that append the number themselves (C4D: shot0012.png, shot_0012.exr)."""

    def __init__(self, out, offset=0):
        self.out = out
        self.offset = int(offset or 0)
        self.pattern = re.search(r"\[#+\]", out or "") is not None
        self.index = None

    def refresh(self):
        self.index = None

    def _build(self):
        self.index = {}
        folder = os.path.dirname(self.out)
        stem, ext = os.path.splitext(os.path.basename(self.out))
        try:
            names = os.listdir(folder)
        except OSError:
            return
        sl, el = stem.lower(), ext.lower()
        for name in names:
            base, e = os.path.splitext(name)
            if el and e.lower() != el:
                continue
            if not base.lower().startswith(sl):
                continue
            m = re.fullmatch(r"[._\- ]?(-?\d+)", base[len(stem):])
            if m:
                self.index.setdefault(int(m.group(1)), os.path.join(folder, name))

    def find(self, frame):
        frame = int(frame)
        candidates = [frame] + ([frame - self.offset] if self.offset else [])
        if self.pattern:
            for f in candidates:
                path = re.sub(r"\[(#+)\]", lambda m: str(f).zfill(len(m.group(1))), self.out)
                if os.path.isfile(path):
                    return path
            return None
        if self.index is None:
            self._build()
        for f in candidates:
            if f in self.index:
                return self.index[f]
        return None


def runs_of(frames, step):
    """Split frames into runs the renderer can do in one go (consecutive in the job's step)."""
    runs, cur = [], []
    for f in frames:
        if cur and abs(f - cur[-1] - step) > 1e-6:
            runs.append(cur)
            cur = []
        cur.append(f)
    if cur:
        runs.append(cur)
    return runs


# ---------------------------------------------------------------- render

def render_run(app, args, app_args, run, position, total, output):
    """Render one run of frames, printing DROPFARM_FRAME_START/DONE as the renderer reports them.

    The first frame is marked as started when the renderer launches, so its time includes loading
    the scene; the manager separates that out (first frame minus a typical frame = load/warm-up).
    Returns (exit code, {frame: secs} for every frame of the run, error lines)."""
    cmd = app.render_command(args.exe, args.scene, args.target, run[0], run[-1], args.step, app_args, output)
    say("[dropfarm] Running: %s" % " ".join('"%s"' % c if " " in str(c) else str(c) for c in cmd))
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000   # CREATE_NO_WINDOW
    launched = time.time()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            cwd=os.path.dirname(args.scene), text=True, encoding="utf-8", errors="replace",
                            bufsize=1, **kwargs)
    st = {"frame": None, "mark": launched, "next": 0}
    done, errors, hints = {}, [], [0]

    def start(frame):
        st["frame"], st["mark"] = frame, time.time()
        st["next"] = run.index(frame) + 1
        say("DROPFARM_FRAME_START %s" % common.fmt_frame(frame))

    def finish(secs=None):
        frame = st["frame"]
        now = time.time()
        done[frame] = now - st["mark"] if secs is None else secs
        say("DROPFARM_FRAME_DONE %s %d/%d %.1fs" % (common.fmt_frame(frame), position[frame], total, done[frame]))
        st["frame"], st["mark"] = None, now

    start(run[0])
    for line in proc.stdout:
        sys.stdout.write(line if line.endswith("\n") else line + "\n")
        sys.stdout.flush()
        ev = app.parse_line(line)
        if not ev:
            continue
        kind, detail = ev
        if kind == "fatal":
            fail(detail + "  (renderer said: %s)" % line.strip()[:300], proc)
        elif kind == "error":
            errors.append(detail)
        elif kind == "hint":
            hints[0] += 1
            if hints[0] == 1:
                say("[dropfarm] Note: something looks missing - check the scene's files are in Dropbox (or use "
                    "relative paths), and that plugins and fonts are installed on this node")
        elif kind == "start":
            # "Rendering frame N": if it's a new frame, the previous one has finished.
            if detail is None or detail not in position or detail == st["frame"] or detail in done:
                continue
            if st["frame"] is not None:
                finish()
            start(detail)
        elif kind == "done":
            if st["frame"] is None:
                continue
            finish()
            if st["next"] < len(run):
                start(run[st["next"]])
    rc = proc.wait()
    # Frames the renderer didn't report one by one (some only say "successful" once, at the end).
    # On success they share the time since the last reported frame; main() still checks the files.
    left = [f for f in run if f not in done]
    if rc == 0 and left:
        since = st["mark"] if done else launched
        share = max(0.0, time.time() - since) / len(left)
        for f in left:
            if st["frame"] != f:
                say("DROPFARM_FRAME_START %s" % common.fmt_frame(f))
            st["frame"] = f
            finish(share)
    return rc, len(left), errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", required=True)
    ap.add_argument("--exe", required=True)
    ap.add_argument("--scene", required=True)
    ap.add_argument("--original", default="")
    ap.add_argument("--target", default="")
    ap.add_argument("--start", type=float, required=True)
    ap.add_argument("--end", type=float, required=True)
    ap.add_argument("--step", type=float, default=1)
    ap.add_argument("--app-args", default="{}")
    ap.add_argument("--local-root", default="")
    ap.add_argument("--roots", default="[]")
    ap.add_argument("--local-roots", default="{}")
    ap.add_argument("--root-pairs", default="[]")
    ap.add_argument("--aliases", default="[]")
    ap.add_argument("--no-output-check", action="store_true")
    ap.add_argument("--existing", choices=("overwrite", "skip"), default="overwrite")
    args = ap.parse_args()

    app = apps.get(args.app)
    app_args = json.loads(args.app_args or "{}")
    t0 = time.time()
    say("[dropfarm] %s: %s" % (app.LABEL, args.exe))
    say("[dropfarm] %s: %s" % (app.TARGET_LABEL, args.target or "(scene default)"))
    if any(f != int(f) for f in (args.start, args.end, args.step)):
        fail("%s can only render whole frames" % app.LABEL)
    args.step = int(args.step or 1)

    mapping = []
    if args.local_root:
        mapping = build_mapping(args.local_root, json.loads(args.roots or "[]"), json.loads(args.local_roots or "{}"),
                                json.loads(args.root_pairs or "[]"), json.loads(args.aliases or "[]"))
    scene_dir = os.path.dirname(args.original or args.scene)
    output = localize_output(app.output_of(app_args), scene_dir, args.local_root, mapping)
    if output:
        output = app.sequence_path(output)
        say("[dropfarm] Output: %s" % output)
        folder = os.path.dirname(output)
        if folder and not os.path.isdir(folder):
            try:
                os.makedirs(folder, exist_ok=True)
                say("[dropfarm] Created output folder %s" % folder)
            except OSError as exc:
                say("[dropfarm] Couldn't create the output folder %s (%s)" % (folder, exc))
    else:
        say("[dropfarm] Output: the path saved in the scene")
    movie = output and os.path.splitext(output)[1].lower() in apps._shared.MOVIE_EXTS
    tokens = output and re.search(r"\$[A-Za-z]", output)   # e.g. C4D's $take / $frame, resolved by the renderer
    if tokens:
        say("[dropfarm] The output path has render tokens (%s), so Dropfarm can't check or skip frames"
            % tokens.group(0))
    files = FrameFiles(output, app_args.get("frame_offset")) if output and not movie and not tokens else None

    frames = [int(f) for f in common.frame_list(args.start, args.end, args.step)]
    position = {f: i for i, f in enumerate(frames, 1)}
    todo = frames
    if args.existing == "skip":
        if files is None:
            say("[dropfarm] Can't tell where each frame is written%s, so nothing can be skipped - rendering"
                % (" (it's a movie file)" if movie else " (no output path in the job)"))
        else:
            say("[dropfarm] Existing frames: skip (frames already on disk are not rendered)")
            todo = []
            for f in frames:
                path = files.find(f)
                if path and already_rendered(path):
                    say("DROPFARM_FRAME_SKIP %s %d/%d exists: %s" % (common.fmt_frame(f), position[f], len(frames), path))
                else:
                    todo.append(f)

    rendered = 0
    for run in runs_of(todo, args.step):
        rc, unreported, errors = render_run(app, args, app_args, run, position, len(frames), output)
        if rc != 0:
            fail(errors[-1] if errors else "%s exited with code %s" % (app.LABEL, rc))
        if files is not None and not args.no_output_check:
            files.refresh()
            for _ in range(5):              # give the file system a moment to show the last frames
                lost = [f for f in run if not files.find(f)]
                if not lost:
                    break
                time.sleep(2)
                files.refresh()
            if lost:
                fail("%d frame(s) finished but no image was written, e.g. frame %s (expected next to %s)"
                     % (len(lost), common.fmt_frame(lost[0]), output))
        elif unreported and errors:
            # Can't check the files and the renderer complained without reporting frames: don't trust it.
            fail(errors[-1])
        if errors:
            say("[dropfarm] %s reported %d error line(s) but finished and wrote its frames" % (app.LABEL, len(errors)))
        rendered += len(run)

    if movie and todo and not tokens and not args.no_output_check:
        if not (os.path.isfile(output) and os.path.getsize(output) > 0):
            fail("The render finished but the movie file wasn't written: %s" % output)
    skipped = len(frames) - len(todo)
    say("[dropfarm] %d frame(s) rendered%s in %.1fs" % (
        rendered, ", %d skipped (already on disk)" % skipped if skipped else "", time.time() - t0))
    say("DROPFARM_TASK_COMPLETE")
    sys.stdout.flush()
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        traceback.print_exc()
        say("DROPFARM_ERROR", "Unexpected error: %s" % exc)
        sys.exit(1)
