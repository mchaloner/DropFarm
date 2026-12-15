# Dropfarm

A small Deadline-style render farm for Houdini + Redshift, After Effects and Cinema 4D, built around Dropbox (Google Drive and NAS storage work too; see *Using Google Drive or a NAS* below).

- **Manager**: job queue, worker list, task logs and a web monitor at `http://<manager>:8090`.
- **Worker**: one per render machine (Mac or Windows). It picks up tasks, waits for Dropbox to finish syncing the scene, renders with `hython`, `aerender` or Cinema 4D's `Commandline`, and streams the log back. A job only goes to workers that have its app installed.
- **Submitters**: a Dropfarm menu in Houdini, plus "Submit to Dropfarm..." when you right-click a ROP; a script in After Effects; a script in Cinema 4D; and `submit_scene`, which you can drag any scene onto.

Everything is plain Python 3.8+ with no packages to install. The launchers use the Python that comes with Houdini, so machines with Houdini need nothing extra. A machine without Houdini (the manager, or an After Effects / Cinema 4D-only render node) needs Python from python.org; on Windows, tick "Add python.exe to PATH" when installing.

```
Houdini / AE / C4D ──submit──▶ Manager (web UI + queue) ◀──poll/heartbeat── Workers (Mac / Windows)
                                                         Dropbox keeps the scenes, caches and renders in sync
```

---

## 1. Install

Unzip the download anywhere and run **setup** once, on the first machine (ideally the one that will run the manager): double-click `setup.bat` on Windows, or `setup.command` on a Mac. The first time, macOS may say the file is from an unidentified developer; right-click it and choose **Open** instead.

Setup asks:

- **where the farm's files live:** a Dropbox or Google Drive folder it found on this computer, a NAS or network share, or another shared folder
- **where to put the DROPFARM folder** in that storage (`DROPFARM` at the top by default)
- **whether this computer runs the manager**. If it does, setup puts this computer's address in `dropfarm.json` and adds a Windows Firewall rule for the monitor's port (that needs admin rights; if it fails, setup prints the command to run). If not, give the manager's address, or leave it blank and fill in `manager_url` later.
- whether to add the submit menus for the Houdini, After Effects and Cinema 4D installs it finds, and the Start menu entries on Windows

It copies the code there and writes `dropfarm.json`. Every machine then runs the same code from that folder, and updates reach the whole farm automatically. On every other machine, wait for the folder to sync (or connect the NAS), then run `start_worker` from inside it (section 3).

**Updating to a new version:** run the new download's setup and pick the same folder. It replaces the code and keeps your `dropfarm.json`. Then restart the manager, and each worker once it's idle.

**Without setup:** copy the `DROPFARM` folder from the download into your shared storage yourself, and copy `dropfarm.example.json` to `dropfarm.json` beside it.

On the render nodes, make sure this folder and your project folders are set to **Available offline** (right-click in Finder/Explorer → Dropbox → Make available offline). An online-only placeholder can't be rendered from.

### Using Google Drive or a NAS (instead of Dropbox, or as well)

Dropbox needs no setup. For other shared storage, name it in **`dropfarm.json`** under `storage_roots`, with where it lives on each kind of machine:

```json
"storage_roots": {
  "nas":    {"windows": "//nas/farm", "mac": "/Volumes/farm", "linux": "/mnt/farm", "check": "size"},
  "gdrive": {"type": "googledrive", "folder": "My Drive/Farm"}
},
"primary_storage": "nas"
```

- **NAS:** give the share's path per OS (a UNC path like `//nas/farm` or a mapped drive like `Z:/` on Windows). Every Mac needs the share mounted at the same `/Volumes/...` name. `"check": "size"` skips the SHA-256 check, which would otherwise read the whole scene over the network before each task. Nothing syncs on a NAS, so the size check is enough.
- **Google Drive** (Drive for desktop) is found automatically: the `G:` drive (or whichever letter it uses) on Windows, `~/Library/CloudStorage/GoogleDrive-<email>` on a Mac, or `My Drive` in your home folder in mirror mode. `folder` defaults to `My Drive`; use `Shared drives/<name>` for a shared drive. On a Mac signed into several Google accounts, add `"account": "you@studio.com"`. Render nodes need the farm folders set to **Available offline** (or Drive set to mirror files), just as with Dropbox. Google Drive has no LAN sync, so large caches take longer to reach each node than with Dropbox.
- **`primary_storage`** is the storage used when a path doesn't say which, e.g. a relative path typed into the web monitor. Leave it out to keep Dropbox as the default.
- **`"use_dropbox": false`** ignores Dropbox on every machine, for a farm that doesn't use it.
- **One machine is different?** Set just its path in its `~/.dropfarm/config.json`, e.g. `"storage_roots": {"nas": "D:/FarmShare"}`. The other entries still come from `dropfarm.json`.

Each job remembers which storage its scene is on, and every worker opens it from its own path to that storage. Paths inside the scene that point at another machine's copy are rewritten, exactly as for Dropbox. **`$FARMROOT`** works everywhere `$DROPBOX` does (both are set to the job's storage on the worker), so `$FARMROOT/Projects/shot010/render/$HIPNAME.$F4.exr` reads better on a NAS. The Dropfarm code folder itself can live on any of these. The worker window and the monitor list each machine's storage, and a job on storage a worker can't see fails with a message saying which path to set.

The manager's database still stays on the manager machine (`~/.dropfarm/manager`), never on the NAS or Drive.

## 2. Start the manager

Pick a machine that stays on (it can render too). Double-click `start_manager.command` (Mac) or `start_manager.bat` (Windows), or run:

```
python3 manager.py
```

It prints the address, e.g. `http://192.168.1.20:8090`. Setup has usually put this in **`dropfarm.json`** already; if not, add it there:

```json
"manager_url": "http://192.168.1.20:8090"
```

Because `dropfarm.json` lives in Dropbox, every machine picks it up. Give the manager machine a fixed IP (a DHCP reservation in your router) so this never changes.

The queue database and logs are kept in `~/.dropfarm/manager` on the manager machine, *not* in Dropbox, because syncing a live database corrupts it.

## 3. Start a worker on each render machine

Double-click `start_worker.command` / `start_worker.bat`, or:

```
python3 worker.py                        # name = computer name
python3 worker.py --name gpu-01 --pools gpu
```

The worker finds:

- **Dropbox**, using Dropbox's own `info.json`. This handles `~/Library/CloudStorage/Dropbox`, `D:\Dropbox`, team folders and so on.
- **Houdini**, by scanning `/Applications/Houdini/…` and `C:\Program Files\Side Effects Software\…`. If several versions are installed, it picks the one matching the version the scene was saved with.
- **After Effects**, by looking for `aerender` in `C:\Program Files\Adobe\Adobe After Effects 20xx\Support Files\` or `/Applications/Adobe After Effects 20xx/`.
- **Cinema 4D**, by looking for the `Commandline` renderer in `C:\Program Files\Maxon Cinema 4D 20xx\` or `/Applications/Maxon Cinema 4D 20xx/`.

The worker window lists what it found, and the monitor's **Apps** column shows it for every worker. To keep an installed app off the farm on one machine (say Cinema 4D without a Commandline licence), put `"disabled_apps": ["cinema4d"]` in that machine's `~/.dropfarm/config.json`. If a renderer is installed somewhere unusual, set `"hython"`, `"aerender"` or `"c4d_commandline"` there instead.

**Adding a node later** means installing Houdini, Redshift and Python on it, letting Dropbox sync, and running the worker. It appears in the monitor straight away; there is nothing to configure on the manager.

**Drive letters at startup:** if scenes live on a drive mapped at login (e.g. a `subst U:` script, listed in `shared_drives`), the worker waits up to 2 minutes (`drive_wait_seconds`) for it before starting, and checks again before each task if it's still missing.

For per-machine settings (a name, pools, a non-standard Dropbox or Houdini location), copy `config.example.json` to `~/.dropfarm/config.json` on that machine. On Windows that folder is `C:\Users\<you>\.dropfarm\config.json`.

> **Licensing:** each worker runs `hython`, which needs a Houdini licence that allows batch rendering (Houdini Indie, Core or FX; Apprentice can't) and a Redshift licence on that machine. After Effects and Cinema 4D have their own rules, covered in their sections below.

## 4. Hook up Houdini

On each machine you submit from, double-click `install_houdini.command` (Mac) or `install_houdini.bat` (Windows) once. Run it again after installing a new Houdini version.

Restart Houdini. You get:

- a **Dropfarm** menu in the main menu bar, with Submit and Open Farm Monitor
- **Submit to Dropfarm...** when you right-click any ROP
- a **Dropfarm** shelf, which you add with the **+** on the shelf tab bar

To submit, save the scene inside Dropbox, select your Redshift ROP (or pick one from the list), and set the frame range, frames per task, priority and pool. If you select several ROPs, each later job defaults to depending on the previous one.

### Upgrading to Dropfarm 1.2

Nothing changes for a Dropbox-only farm, and no settings need changing. Restart the **manager** first, then each worker when it's idle. A worker still on 1.1 renders Dropbox jobs as before, but fails jobs on Google Drive or NAS storage until it's restarted on 1.2.

### Upgrading from Dropfarm 1.0

Restart the **manager** first: it adds the new database columns when it starts. Then restart each worker when it's idle. A worker still on the old code keeps rendering Houdini jobs, and is never given After Effects or Cinema 4D jobs until it's restarted. Re-run `install_houdini` only if you add a new Houdini version, as before.

## 5. After Effects

**Render nodes.** Install After Effects on each node. A node only renders, so it doesn't need an activated copy: Adobe's [render-only steps](https://helpx.adobe.com/after-effects/using/automated-rendering-network-rendering.html) are to install, start After Effects, choose Help > Sign Out, quit, and add the `ae_render_only_node.txt` file the page describes. Install every **plugin and font** the project uses on every node; some plugins need render-node licences of their own. Restart the worker afterwards and check that `AE` appears in its Apps column.

**Submitting.** On each machine you submit from, double-click `install_ae.bat` (Windows) or `install_ae.command` (Mac) once, and again after installing a new After Effects version. It needs no admin rights. Restart After Effects, open **Window > Dropfarm Submit** and dock the panel wherever you like. Also turn on **Allow Scripts to Write Files and Access Network** (Settings > Scripting & Expressions).

The panel stays open, so submitting is one click:

- **Comp:** *Active comp* (the default) submits whichever comp is open in the timeline. You can also pick a comp from the list. **Refresh** reloads the list after you open another project.
- **Frames / Output:** leave them blank to use the comp's work area and its render queue output. With no queue item, the output is `render/<comp>/<comp>_[#####].png` beside the project. **Fill from comp** puts those values in the fields so you can edit them.
- **Settings / Module:** render settings and output module templates, listed from your own After Effects. The module defaults to a sequence template, so renders can split across machines.
- **Per task, Priority, Pool, Existing:** the same options as in Houdini.
- **Submit to Dropfarm** saves the project, snapshots it and sends the job. The job number appears under the button, and **Open monitor** opens the web monitor.

The installed panel is a small stub that loads `aftereffects/Dropfarm.jsx` from Dropbox, so updates reach every machine the next time After Effects starts. Without installing, you can also run `aftereffects/Dropfarm.jsx` from File > Scripts > Run Script File... to get the same panel as a floating window.

Things to know:

- **Image sequences** split across machines like Houdini frames. The output needs a frame pattern such as `shot_[#####].png`; Dropfarm adds one if it's missing. Pick an output module template that writes a sequence (PNG, TIFF, EXR...).
- **Movie files** (.mov, .mp4...) can't be split, so the whole range renders as one task on one machine. For long renders, render a sequence on the farm and add a small job that encodes the movie afterwards.
- **Frame numbers** are the ones shown in the comp. If the comp's start frame isn't 0 (Composition Settings), the submitter records it and Dropfarm converts the frames for `aerender`. Check the first job from such a comp renders the frames you expect.
- **Footage paths** live inside the binary .aep and can't be rewritten like Houdini parameters. After Effects falls back to finding footage *relative to the project*, so keep footage in Dropbox alongside the project. For that reason the snapshot sits beside the project (`shot.dropfarm-20261113-153000.aep`) rather than in a subfolder.
- Missing-footage, font or effect messages in a task log are flagged with a note. A licence failure stops the task straight away with a clear message.

## 6. Cinema 4D

**Render nodes.** Cinema 4D renders with its `Commandline` renderer. On a farm that needs a **Commandline licence**; without one it falls back to a Cinema 4D / Maxon One seat, which may be the one an artist needs. On each node, run Commandline once by hand to sign in, and set up **automatic login** ([Maxon's guide](https://support.maxon.net/hc/en-us/articles/1500006333301)) so it never waits at a login prompt. A licence failure stops the task at once. Redshift needs to work on the node as it does for Houdini.

**Submitting.** Run `install_c4d.bat` / `install_c4d.command` once on each machine you submit from, then restart Cinema 4D. **Extensions > User Scripts > Dropfarm Submit** then reads the frame range, current take and save path from the render settings, saves the scene, and opens the submitter with those values filled in: press Enter to accept each one.

- **Take**: blank means the scene's current take. Otherwise it renders the named take (`-take`).
- **Output**: blank uses the save path stored in the scene. Fill it in (or let the script fill it) so Dropfarm can check each frame was written and skip existing frames. `$prj` is resolved to the scene's name when you submit, because the farm renders a snapshot with a different file name.
- **Textures** are found relative to the scene (and its `tex` folder), so keep assets in Dropbox beside the scene, or use **File > Save Project with Assets**.

## Submitting any scene without the app open

Drag a `.aep`, `.c4d` or `.hip` onto **`submit_scene.bat`** on Windows. On a Mac, double-click `submit_scene.command` and drag the scene into the window when asked. It asks for each setting, with defaults in brackets.

It also works from a terminal, e.g. for scripting:

```
python3 submit.py Projects/shot010/comp.aep --target "Main" --start 0 --end 120 \
    --output '$DROPBOX/Projects/shot010/render/comp_[#####].png' --om-template "PNG Sequence" --yes
python3 submit.py Projects/shot010/shot.c4d --start 0 --end 250 --yes
```

`python3 submit.py --help` lists every option. The web monitor's **Submit job** also has an app picker, but it can't snapshot the scene, so the worker renders the file as it is when the task starts.

## How it handles Dropbox paths

- **Scenes are stored relative to Dropbox.** `/Users/alex/Library/CloudStorage/Dropbox/Projects/x.hip` is stored as `Projects/x.hip`, and each worker rebuilds the full path with its own Dropbox location.
- **`$DROPBOX` is set on every worker** to that machine's Dropbox folder. The cleanest setup is to use it in your paths: `$DROPBOX/Projects/shot010/render/$HIPNAME.$OS.$F4.exr`. Paths using `$HIP` or `$JOB` also work everywhere.
- **Automatic path mapping.** The manager learns every machine's Dropbox location. Before rendering, any parameter holding *another machine's* Dropbox path is rewritten to the local one, e.g. `/Users/alex/Dropbox/...` becomes `C:/Users/Alex/Dropbox/...`. Every remap is listed in the task log. Parameters driven by expressions or keyframes are left alone.
- **Sync safety.** The submitter saves a **snapshot** of the scene to `dropfarm_snapshots/` beside your hip file, recording its size and SHA-256 hash. The worker waits until the hash matches before rendering, so you never render a half-synced or since-edited file, and you can keep working while the farm renders. The renderer restores the original scene name, so `$HIPNAME` and `$HIP` resolve as in your working file. Snapshots can be deleted once jobs finish.
- **Limitation:** absolute paths *inside* other files, such as USD layers, Redshift proxies or HDAs, aren't remapped. Use `$DROPBOX`, `$HIP` or relative paths in those.
- **After Effects and Cinema 4D:** the output path goes through the same mapping. A path inside your Dropbox is stored as `$DROPBOX/...`, and a relative path is relative to the scene's folder. Paths *inside* .aep and .c4d files (footage, textures) can't be rewritten, so keep them in Dropbox next to the scene, as described above.

## The monitor (Deadline-style)

- **Jobs:** app (Houdini / AE / C4D badge), status, progress, priority, pool, errors, elapsed time and target (ROP, comp or take). Right-click a job to suspend/resume, requeue failed or all tasks, set priority, pool, machine limit or dependencies, rename, resubmit or delete it.
- **Tasks:** one row per chunk of frames. Double-click a task for its live log; right-click to requeue it or mark it complete. Auto-sized jobs add rows as they go, and each task's log starts with a line explaining its size.
- **Workers:** status, current job, GPUs, estimated score, measured speed, live GPU load and temperature, OS, pools and apps with their versions. Double-click a worker for its full details (CPU, RAM, driver, each GPU's VRAM, load, temperature, memory and power). Right-click to disable a worker (it finishes its current task and takes no more), set pools, or remove it.

**Benchmark columns:**

- **Est. score** is worked out from the GPU models, on an OctaneBench-style scale (RTX 4090 ≈ 1300). Extra cards in the same machine count at 92%. It's a guide to relative speed, not a measurement; the table is at the bottom of `hardware.py` if you want to add or adjust a card. The header shows the total for online workers as **Farm score**.
- **Speed** is measured from real renders over the last 30 days. For each job rendered by two or more workers, a worker's seconds per frame is compared with the other workers on that job, so a heavy scene doesn't count against whoever rendered it. 100 is the farm average and 150 is 1.5× as fast. It shows "—" until a worker has shared a job with another.

GPU details come from `nvidia-smi` (Windows/Linux) or `system_profiler` (Mac), refreshed every 15 seconds. Run `python3 hardware.py` on a machine to see what it reports.

**Scheduling:** higher priority goes first, then older jobs. A job with a pool only runs on workers in that pool, while jobs with no pool run anywhere. A **machine limit** caps how many workers render a job at once, and **dependencies** hold a job until the jobs it depends on complete.

**Auto-sized tasks (frames per task = 0, the default):** every task pays a fixed cost before its first frame finishes: starting hython, loading the scene and its assets from Dropbox, and the slower first frame while Redshift warms up. Workers measure this separately from the per-frame render time and report both to the manager, which sizes each task when a worker asks for one:

- **First task on a job:** 2 frames, to measure that machine. Machines that haven't rendered the job yet are estimated from the ones that have, scaled by Speed (or Est. score).
- **During the job:** about `task_target_minutes` of work (15 by default in `dropfarm.json`), or longer if the scene loads slowly, so loading stays under about 5% of each task. Faster machines get more frames per task.
- **Near the end:** tasks shrink so every machine finishes at about the same time, allowing for when busy machines will be free and how long each takes to load. A slow machine leaves the last few frames alone if a faster one would finish all of them sooner, and moves on to the next job.

Set a fixed frames per task for sims, caches or anything that must render in one go (e.g. the whole range as one task). Older jobs keep their fixed chunks.

**Failures:** a task that errors is retried (3 attempts by default, set by `max_task_retries`) before being marked failed. A frame also fails if the render finished but its output file is missing, which catches licence and GPU failures that don't raise an error. For After Effects and Cinema 4D this check needs the output path in the job (always there for AE).

**Timeouts:** if no frame finishes within the frame timeout (1 hour by default, `frame_timeout_minutes` in `dropfarm.json`), the worker stops the render and the task goes back in the queue. This counts as one failed attempt, so a frame that always hangs ends up marked failed instead of looping forever. The clock restarts each time a frame finishes, so a chunk of 10 frames gets the timeout per frame, not in total. Dropbox sync waits don't count, because they have their own `sync_timeout_minutes`. Set a different timeout per job in the submit dialog (Houdini or web) or by right-clicking a job → Set frame timeout. 0 uses the farm default and -1 turns it off. If a worker is too stuck to stop the render itself, the manager requeues the task 5 minutes after the limit.

**Existing frames (overwrite or skip):** each job either overwrites whatever is on disk (the default) or skips frames that are already there, which saves re-rendering frames from a quick test or a half-finished job. Choose it in the submit dialog (Houdini: type `skip` or `overwrite` in *Existing frames*; web: the *Existing frames* dropdown), or right-click a job in the monitor to switch it. On a skip job:

- The worker checks each frame's output file just before rendering it. A frame is skipped only if the file is there and not empty; a file still being written is rendered again.
- Skipped frames count as done, are listed in the task log as `DROPFARM_FRAME_SKIP`, and the task's Message column shows how many were skipped.
- They are left out of the load/render timings and the Speed column, so they don't make a machine look faster than it is.
- Requeuing the job renders only the frames missing from disk.
- It only checks that the file exists, not which version of the scene made it, so version up the output (or use overwrite) when the scene changes. Only the ROP's main output is checked, not AOVs written to separate files.
- The scene still has to load before a worker can tell where the frames go, so a fully rendered range takes one scene load per task, not zero.

Set `"default_existing_frames": "skip"` in `dropfarm.json` to make skip the default in the submit dialogs.

**Crashes:** a worker that stops reporting for 60s is marked offline and its task goes back in the queue. Suspending, requeuing or deleting a job stops in-progress renders within a few seconds.

## Auto shutdown at night

Workers can switch their machine off when the farm runs dry overnight. Set this in `dropfarm.json`:

```json
"auto_shutdown": true,
"auto_shutdown_window": "01:00-06:00",
"auto_shutdown_idle_minutes": 20
```

A worker powers its machine off only when **all** of these are true:

- the local time on that machine is inside the window (it may cross midnight, e.g. `"23:00-06:00"`)
- it hasn't had a task for `auto_shutdown_idle_minutes`, and the manager was reachable the whole time
- nobody has used the keyboard or mouse for that long (Windows and Mac)
- no interactive Houdini, After Effects or Cinema 4D is open, because it might have unsaved work. If one is, the machine stays on until the next night.

It never shuts down mid-render, and never on the machine that runs the manager. The monitor shows *Shutting down (idle overnight)* just before it goes offline.

On Windows you get a 2-minute warning; run `shutdown /a` to cancel it, and the worker carries on and won't try again that night. On a Mac it uses System Events, so the first time macOS may ask to allow Terminal (or Python) to control System Events.

To keep one machine on, put `"auto_shutdown": false` in its `~/.dropfarm/config.json`. Workers read these settings when they start, so restart a worker after changing them.

### Shut down when done (manager)

Tick **Shut down when done** at the top of the monitor to power off the manager machine once every job has finished, **but only at night**. Failed and suspended jobs count as finished, because they won't progress on their own.

When the jobs finish decides what happens:

| Jobs finish | What happens |
|---|---|
| During the night window (`auto_shutdown_window`, 01:00-06:00) | Shuts down after a 5-minute grace period |
| In the evening (20:00-01:00) | Waits, then shuts down at 01:00. A job submitted in the meantime resets it. |
| During the working day (`workday_hours`, 06:00-20:00) | Cancelled: the box unticks and everything stays on |

- Both ranges are set in `dropfarm.json`. If the night window ends before it gets to shut down (say Houdini or After Effects was open), that's cancelled too.
- Ticking the box when nothing is running doesn't cancel it. It waits for work to be submitted, or shuts down at 01:00 if none arrives.
- A countdown appears next to the checkbox (hover over it on narrow screens). Submitting a job or unticking the box stops it.
- With **Workers too** ticked, idle workers are asked to power off a minute before the manager does, also only inside the night window. Otherwise they'd be stranded: they never auto shut down without a manager to talk to. A worker still stays on if someone is using it or Houdini, After Effects or Cinema 4D is open on it. Put `"farm_shutdown": false` in a machine's `~/.dropfarm/config.json` to make it ignore the request.
- It never powers off while Houdini, After Effects or Cinema 4D is open on the manager machine. The monitor says so instead.
- The box unticks itself when it fires, so the manager won't shut down again after the next boot. The setting is kept in the manager's database, so a manager restart doesn't lose it.

## Start menu shortcut (Windows)

Double-click `create_shortcuts.bat` once on each Windows machine. This adds a **Dropfarm** folder to the Start menu:

- **Dropfarm** opens the manager (only on the manager machine) and a worker, each in its own window, then opens the monitor. The window titles show live status, e.g. *Dropfarm worker RENDER01 - rendering job 12 task 3 (4/10)*. Clicking it again won't start duplicates.
- **Dropfarm Worker** starts just the worker. Use it on render boxes.
- **Dropfarm Monitor** opens the web monitor.

The setup also asks whether to start Dropfarm automatically when you log in. Right-click any of the entries to pin it to Start or the taskbar.

On a Mac, drag `start_dropfarm.command` into the Dock instead.

Only one worker can run per machine; a second one refuses to start, so two Redshift renders can't fight over the same GPU. Closing a window stops that process. Start it again from the Start menu.

## Security

The manager has no login. Keep it on your local network or a VPN such as Tailscale, and **don't port-forward it to the internet**.

## Files

| File | What it is |
|---|---|
| `manager.py` | Queue, API and web server |
| `web/index.html` | The monitor UI |
| `worker.py` | Render node agent |
| `render_task.py` | Runs inside hython: loads the scene, remaps paths, renders frames |
| `app_runner.py` | Runs `aerender` / Cinema 4D `Commandline` for a task: progress, timing, output checks, skip existing |
| `apps/` | One module per app (Houdini, After Effects, Cinema 4D): finding the renderer, building its command, rules for its jobs |
| `submit.py` | Submitter for any scene (behind `submit_scene` and the AE / C4D scripts) |
| `aftereffects/Dropfarm.jsx` | After Effects panel (Window > Dropfarm Submit), added by `install_ae.py` |
| `cinema4d/` | Cinema 4D submit script, added to the menu by `install_c4d.py` |
| `common.py` | Shared storage (Dropbox, Google Drive, NAS), config and HTTP helpers |
| `hardware.py` | CPU, RAM and GPU detection, plus the GPU score table |
| `dropfarm_launcher.py` | Starts the manager and worker in their own windows (behind the Start menu shortcut) |
| `create_shortcuts.py` | Adds the Start menu entries (run via `create_shortcuts.bat`) |
| `_find_python.bat` / `_find_python.sh` | Find a Python for the launchers (Houdini's bundled one first) |
| `houdini/` | Submitter, menus and shelf, loaded via `install_houdini.py` |
| `dropfarm.json` | Shared settings, stored with the code (written by setup) |
| `dropfarm.example.json` | Starting point for `dropfarm.json` |
| `config.example.json` | Template for per-machine settings |
| `LICENSE` | MIT License |

## Licence

Dropfarm is released under the MIT License (see `LICENSE`). Copyright (c) 2026 Marcus Chaloner.
