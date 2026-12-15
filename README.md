# Dropfarm

A small Deadline-style render farm for **Houdini + Redshift**, **After Effects** and **Cinema 4D**, for studios whose files live on Dropbox, Google Drive or a NAS. Plain Python 3.8+, nothing to install beyond Python (Houdini's own Python is used where Houdini is installed).

- **Manager:** job queue and a web monitor (`http://<manager>:8090`)
- **Workers:** one per render machine, Mac or Windows
- **Submitters:** Houdini menu and ROP right-click, an After Effects panel, a Cinema 4D script, and a drag-and-drop submitter for any scene

## Install

1. Download the repository (**Code > Download ZIP**, or a release) and unzip it.
2. On the first machine, ideally the one that will run the manager, run **setup**: `setup.bat` on Windows, `setup.command` on a Mac (the first time: right-click > Open). It asks where the farm's shared folder should live, copies `DROPFARM` there and writes its settings.
3. On each render machine, let that folder sync (or connect the NAS) and run `start_worker` inside it.

Full documentation: [DROPFARM/README.md](DROPFARM/README.md)

Keep the manager on your local network or a VPN: it has no login.

## Licence

MIT. See [LICENSE](LICENSE). Copyright (c) 2026 Marcus Chaloner.
