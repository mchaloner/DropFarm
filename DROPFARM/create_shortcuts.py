"""Add Dropfarm to the Windows Start menu (run via create_shortcuts.bat).

Creates a "Dropfarm" folder in the Start menu with:
  Dropfarm           - starts the manager (on the manager machine) + worker, opens the monitor
  Dropfarm Worker    - starts only the worker
  Dropfarm Monitor   - opens the web monitor
and can also start Dropfarm automatically when you log in.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import common  # noqa: E402

PS_SCRIPT = r"""
$ws = New-Object -ComObject WScript.Shell
$s = $ws.CreateShortcut($env:DF_LINK)
$s.TargetPath = $env:DF_TARGET
$s.Arguments = $env:DF_ARGS
$s.WorkingDirectory = $env:DF_DIR
$s.IconLocation = $env:DF_ICON + ",0"
$s.WindowStyle = 7
$s.Description = $env:DF_DESC
$s.Save()
"""


def make_link(path, args, description):
    env = dict(os.environ, DF_LINK=path, DF_TARGET=os.path.join(HERE, "start_dropfarm.bat"), DF_ARGS=args,
               DF_DIR=HERE, DF_ICON=os.path.join(HERE, "dropfarm.ico"), DF_DESC=description)
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", PS_SCRIPT],
                   env=env, check=True)
    print("  " + path)


def make_url(path, url):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("[InternetShortcut]\nURL=%s\nIconFile=%s\nIconIndex=0\n" % (url, os.path.join(HERE, "dropfarm.ico")))
    print("  " + path)


def main():
    if os.name != "nt":
        print("This sets up Windows Start-menu shortcuts. On a Mac, drag start_dropfarm.command into the Dock.")
        return
    appdata = os.environ["APPDATA"]
    programs = os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs")
    folder = os.path.join(programs, "Dropfarm")
    os.makedirs(folder, exist_ok=True)
    url = common.load_config()["manager_url"]

    print("Creating Start menu shortcuts:")
    make_link(os.path.join(folder, "Dropfarm.lnk"), "",
              "Start the Dropfarm manager and worker and open the monitor")
    make_link(os.path.join(folder, "Dropfarm Worker.lnk"), "--no-manager --no-browser",
              "Start only the Dropfarm render worker")
    make_url(os.path.join(folder, "Dropfarm Monitor.url"), url)

    startup = os.path.join(programs, "Startup", "Dropfarm.lnk")
    answer = input("\nStart Dropfarm automatically when you log in to this PC? [y/N] ").strip().lower()
    if answer.startswith("y"):
        make_link(startup, "--no-browser", "Start Dropfarm at login")
    elif os.path.exists(startup):
        os.remove(startup)
        print("  Removed the login shortcut.")

    print("\nDone. Open Start and type 'Dropfarm'. Right-click it -> Pin to Start or Pin to taskbar if you like.")


if __name__ == "__main__":
    main()
