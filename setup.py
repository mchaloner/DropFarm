#!/usr/bin/env python3
"""Dropfarm setup.

Run once, on the first machine (usually the one that will run the manager):
    Windows: double-click setup.bat        Mac: double-click setup.command

It asks where the DROPFARM folder should live - Dropbox, Google Drive or a NAS - copies it
there and writes its shared settings (dropfarm.json). Every other machine then just waits for
the folder to sync (or mounts the NAS) and runs start_worker from inside it.

Running it again on a folder that's already installed updates the code and keeps the settings.
"""
import json
import os
import shutil
import socket
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "DROPFARM")
sys.path.insert(0, SRC)
import common  # noqa: E402
import apps    # noqa: E402

OS_KEY = "windows" if os.name == "nt" else "mac" if sys.platform == "darwin" else "linux"
SKIP = {"__pycache__", "dropfarm.json", ".DS_Store"}


# --------------------------------------------------------------------------- prompts

def ask(question, default=""):
    shown = " [%s]" % default if default else ""
    try:
        answer = input("%s%s: " % (question, shown)).strip().strip('"').strip("'")
    except EOFError:
        answer = ""
    return answer or default


def yes(question, default=True):
    answer = ask(question + (" (Y/n)" if default else " (y/N)")).lower()
    return default if not answer else answer.startswith("y")


def choose(question, options):
    """options: [(label, value)] -> value."""
    print("\n" + question)
    for i, (label, _value) in enumerate(options, 1):
        print("  %d) %s" % (i, label))
    while True:
        answer = ask("Choose 1-%d" % len(options), "1")
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1][1]
        print("  Please type a number from the list.")


def native(path):
    return os.path.normpath(path) if path else path


# --------------------------------------------------------------------------- storage

def other_os_guess(path):
    """A guess at how the other OS sees the same share: //nas/farm <-> /Volumes/farm."""
    p = common.norm_path(path)
    if p.startswith("//"):
        return "/Volumes/" + p.rstrip("/").split("/")[-1]
    if p.startswith("/Volumes/"):
        parts = p.split("/")
        return "//<nas-name>/" + parts[2] if len(parts) > 2 else ""
    return ""


def pick_storage():
    options = []
    for acc, path in common.detect_dropbox_roots({}).items():
        options.append(("Dropbox (%s): %s" % (acc, native(path)), {"kind": "dropbox", "account": acc, "root": path}))
    gdrive = common.detect_google_drive()
    if gdrive:
        options.append(("Google Drive: %s" % native(gdrive), {"kind": "gdrive", "root": gdrive}))
    options.append(("A NAS or network share", {"kind": "nas"}))
    options.append(("Another shared folder (synced some other way)", {"kind": "other"}))
    if not common.detect_dropbox_roots({}) and not gdrive:
        print("\nNo Dropbox or Google Drive folder was found on this computer. If you use one, sign in to its")
        print("desktop app first and run setup again - or carry on with a NAS.")
    storage = choose("Where should the farm's files live? Every render machine needs to see this storage.", options)

    if storage["kind"] in ("nas", "other"):
        example = "\\\\nas\\farm or Z:\\" if os.name == "nt" else "/Volumes/farm"
        while True:
            root = ask("\nPath to the share's top folder on this computer (e.g. %s)" % example)
            if root and os.path.isdir(root):
                break
            print("  That folder doesn't exist or can't be reached from here. Check the share is connected.")
        storage["root"] = common.norm_path(root if root.startswith(("\\\\", "//")) else os.path.abspath(root))
        other_key = "mac" if OS_KEY == "windows" else "windows"
        other = ask("How do %s machines reach the same folder? (blank if there are none)"
                    % ("Mac" if other_key == "mac" else "Windows"), other_os_guess(storage["root"]))
        storage["paths"] = {OS_KEY: storage["root"]}
        if other and "<" not in other:
            storage["paths"][other_key] = common.norm_path(other)
        storage["name"] = "nas" if storage["kind"] == "nas" else "shared"
    return storage


def storage_settings(storage):
    """The dropfarm.json lines for the chosen storage."""
    kind = storage["kind"]
    if kind == "dropbox":
        return {"dropbox_account": storage["account"]}
    if kind == "gdrive":
        return {"storage_roots": {"gdrive": {"type": "googledrive"}}, "primary_storage": "gdrive"}
    spec = dict(storage["paths"])
    if kind == "nas":
        spec["check"] = "size"      # nothing syncs on a NAS, so skip hashing the scene over the network
    return {"storage_roots": {storage["name"]: spec}, "primary_storage": storage["name"]}


def pick_destination(storage):
    root = storage["root"]
    while True:
        dest = ask("\nInstall the DROPFARM folder where? (a folder name inside %s, or a full path)"
                   % native(root), native(os.path.join(root, "DROPFARM")))
        if not os.path.isabs(dest) and not dest.startswith(("\\\\", "//")):
            dest = os.path.join(root, dest)
        dest = os.path.normpath(dest)
        if common.to_relative(dest, root) is None:
            print("  That's outside %s, so the other machines won't get it. Pick a folder inside it." % native(root))
            continue
        if os.path.normcase(os.path.abspath(dest)) == os.path.normcase(os.path.abspath(SRC)):
            print("  That's the setup folder itself - pick somewhere in your shared storage.")
            continue
        return dest


# --------------------------------------------------------------------------- install

def copy_code(dest):
    for dirpath, dirnames, filenames in os.walk(SRC):
        dirnames[:] = [d for d in dirnames if d not in SKIP]
        rel = os.path.relpath(dirpath, SRC)
        target = os.path.join(dest, rel) if rel != "." else dest
        os.makedirs(target, exist_ok=True)
        for name in filenames:
            if name in SKIP:
                continue
            shutil.copyfile(os.path.join(dirpath, name), os.path.join(target, name))   # data only, no download flags
            if name.endswith((".command", ".sh")) and os.name != "nt":
                os.chmod(os.path.join(target, name), 0o755)
    if sys.platform == "darwin":   # clear Gatekeeper's "downloaded from the internet" flag on the copy
        subprocess.run(["xattr", "-dr", "com.apple.quarantine", dest], capture_output=True)


def lan_ip():
    """This machine's address on the local network (the one other machines will use)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))    # no packet is sent; this just picks the outgoing interface
        return s.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())
    finally:
        s.close()


def manager_url(port):
    if yes("\nWill THIS computer run the manager (the job queue and web monitor)? It should be a machine "
           "that stays on.\n ", True):
        ip = lan_ip()
        print("  This computer's address is %s. Give it a fixed IP in your router (a DHCP reservation)" % ip)
        print("  so the address never changes.")
        return "http://%s:%d" % (ip, port), True
    host = ask("Address of the computer that will run the manager, e.g. 192.168.1.20 "
               "(blank to set it later in dropfarm.json)")
    if not host:
        return "http://localhost:%d" % port, False
    if not host.startswith("http"):
        host = "http://" + host
    if host.count(":") < 2:
        host += ":%d" % port
    return host.rstrip("/"), False


def run_py(dest, script, *args):
    subprocess.run([sys.executable, os.path.join(dest, script)] + list(args), cwd=dest)


def firewall_rule(port):
    if os.name != "nt":
        return
    cmd = ["netsh", "advfirewall", "firewall", "add", "rule", "name=Dropfarm manager", "dir=in",
           "action=allow", "protocol=TCP", "localport=%d" % port]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode == 0:
        print("  Added a Windows Firewall rule for port %d." % port)
    else:
        print("  Couldn't add the firewall rule (it needs admin rights). If workers can't reach the manager,")
        print("  open a Command Prompt as administrator and run:\n    %s" % " ".join(
            '"%s"' % c if " " in c else c for c in cmd))


def launch(path):
    if os.name == "nt":
        os.startfile(path)  # noqa: S606 - opens the .bat in its own window
    elif sys.platform == "darwin":
        subprocess.run(["open", path])
    else:
        subprocess.Popen(["bash", path])


# --------------------------------------------------------------------------- main

def main():
    print("Dropfarm %s setup\n%s" % (common.VERSION, "=" * 22))
    print("This puts the DROPFARM folder on storage that all your render machines share, and sets it up.")
    storage = pick_storage()
    dest = pick_destination(storage)
    config_path = os.path.join(dest, "dropfarm.json")

    updating = os.path.isfile(os.path.join(dest, "manager.py"))
    if updating:
        if not yes("\nDropfarm is already installed in %s. Update its code and keep its settings?" % dest, True):
            print("Nothing changed.")
            return 0
    elif os.path.isdir(dest) and os.listdir(dest):
        if not yes("\n%s already has other files in it. Install Dropfarm there anyway?" % dest, False):
            print("Nothing changed.")
            return 0

    print("\nCopying Dropfarm to %s ..." % dest)
    copy_code(dest)

    is_manager = False
    if updating and os.path.isfile(config_path):
        print("Kept your settings in %s" % config_path)
    else:
        with open(os.path.join(SRC, "dropfarm.example.json"), "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["_comment"] = ("Shared settings for every machine. This file lives in the DROPFARM folder next to the "
                           "code. Per-machine overrides go in ~/.dropfarm/config.json (see config.example.json).")
        port = int(cfg.get("manager_port") or 8090)
        cfg["manager_url"], is_manager = manager_url(port)
        cfg.update(storage_settings(storage))
        if yes("\nSwitch idle render machines off overnight (01:00-06:00) when there's nothing to render?", False):
            cfg["auto_shutdown"] = True
        with open(config_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
            fh.write("\n")
        print("Wrote %s" % config_path)
        if is_manager:
            firewall_rule(port)

    # The submit menus for the apps on this computer.
    found = apps.discover_all(dict(common.DEFAULTS))
    installers = [("houdini", "Houdini", "install_houdini.py"), ("aftereffects", "After Effects", "install_ae.py"),
                  ("cinema4d", "Cinema 4D", "install_c4d.py")]
    for key, label, script in installers:
        if found.get(key) and yes("\nAdd the Dropfarm submit menu to %s on this computer?" % label, True):
            run_py(dest, script)
    if os.name == "nt" and yes("\nAdd Dropfarm to the Start menu on this computer?", True):
        run_py(dest, "create_shortcuts.py")

    if is_manager and yes("\nStart the manager now?", True):
        launch(os.path.join(dest, "start_manager.bat" if os.name == "nt" else "start_manager.command"))

    worker = "start_worker.bat (Windows) or start_worker.command (Mac)"
    print("\nDone. On each render machine:")
    if storage["kind"] == "nas":
        print("  1. Connect the NAS share (at the same path as above, or the Mac path you gave).")
    else:
        print("  1. Let the DROPFARM folder sync, and set it and your project folders to 'Available offline'.")
    print("  2. Install the renderers it should run (Houdini + Redshift, After Effects, Cinema 4D) and their licences.")
    print("  3. Open the DROPFARM folder and double-click %s." % worker)
    if os.name == "nt":
        print("     Or run create_shortcuts.bat there once to add it to the Start menu.")
    print("\nThe web monitor is at %s once the manager is running." % (
        json.load(open(config_path, encoding="utf-8")).get("manager_url")))
    print("README.md in the DROPFARM folder covers everything else.")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except KeyboardInterrupt:
        code = 1
    if "--no-pause" not in sys.argv:
        try:
            input("\nPress Enter to close this window...")
        except EOFError:
            pass
    sys.exit(code)
