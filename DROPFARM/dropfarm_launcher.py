"""Start Dropfarm on this machine - what the Start-menu "Dropfarm" shortcut runs.

- Starts the manager in its own window, if this is the manager machine and it isn't already running.
- Starts a worker in its own window, unless one is already running here.
- Opens the monitor in your browser.

Options:  --no-manager   --no-worker   --no-browser   --manager (force: this is the manager machine)
"""
import argparse
import os
import shlex
import socket
import subprocess
import sys
import time
import webbrowser
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import common  # noqa: E402


def local_addresses():
    addrs = {"localhost", "127.0.0.1", socket.gethostname().lower(), socket.gethostname().split(".")[0].lower()}
    try:
        addrs |= set(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        addrs.add(s.getsockname()[0])
    except OSError:
        pass
    finally:
        s.close()
    return addrs


def manager_up(url):
    try:
        common.get_json(url.rstrip("/") + "/api/ping", timeout=2)
        return True
    except Exception:  # noqa: BLE001
        return False


def open_window(script, extra=()):
    """Run a Dropfarm script in a new, visible console window that outlives this launcher."""
    args = [sys.executable, os.path.join(HERE, script), "--hold"] + list(extra)
    if os.name == "nt":
        subprocess.Popen(args, cwd=HERE, creationflags=subprocess.CREATE_NEW_CONSOLE)
    elif sys.platform == "darwin":
        cmd = "cd %s && %s" % (shlex.quote(HERE), " ".join(shlex.quote(a) for a in args))
        cmd = cmd.replace("\\", "\\\\").replace('"', '\\"')
        subprocess.Popen(["osascript", "-e", 'tell application "Terminal" to do script "%s"' % cmd,
                          "-e", 'tell application "Terminal" to activate'])
    else:
        subprocess.Popen(args, cwd=HERE, start_new_session=True)


def main():
    cfg = common.load_config()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manager", action="store_true", help="This machine runs the manager")
    ap.add_argument("--no-manager", action="store_true")
    ap.add_argument("--no-worker", action="store_true")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    url = cfg["manager_url"].rstrip("/")
    host = (urlparse(url).hostname or "").lower()
    port = int(cfg.get("manager_port") or 8090)
    unconfigured = host in ("", "change-me")
    is_manager_machine = args.manager or cfg.get("run_manager") or unconfigured or host in local_addresses()
    local_url = "http://127.0.0.1:%d" % port
    monitor_url = local_url if (is_manager_machine and unconfigured) else url

    if is_manager_machine and not args.no_manager:
        if manager_up(local_url):
            print("Manager is already running.")
        else:
            print("Starting the manager...")
            open_window("manager.py")
            for _ in range(30):
                time.sleep(0.5)
                if manager_up(local_url):
                    break
            else:
                print("The manager didn't start - check its window for the error.")
        if unconfigured:
            print('\nNOTE: set "manager_url" in dropfarm.json to this machine\'s address '
                  "(shown in the manager window) so other machines can find it.")

    if not args.no_worker:
        if common.worker_running_here():
            print("A worker is already running on this machine.")
        else:
            print("Starting the worker...")
            open_window("worker.py")

    if not args.no_browser:
        webbrowser.open(monitor_url)
    time.sleep(1)


if __name__ == "__main__":
    main()
