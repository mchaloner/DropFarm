"""Hardware info for Dropfarm workers: CPU, RAM, GPUs (with live load) and an estimated
GPU render score.

Standard library only. Every probe is best-effort: if a tool is missing or slow,
the field is just left out, and a worker never fails to start because of this.

    python3 hardware.py        # print what this machine reports
"""
import json
import os
import platform
import re
import shutil
import subprocess
import sys

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW: no console flashing up


def _run(cmd, timeout=10):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8",
                             errors="replace", stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        return out.stdout if out.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------------------- CPU / RAM

def cpu_name():
    try:
        if os.name == "nt":
            import winreg
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            return re.sub(r"\s+", " ", winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
        if sys.platform == "darwin":
            return _run(["sysctl", "-n", "machdep.cpu.brand_string"]).strip() or platform.processor()
        with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except Exception:  # noqa: BLE001
        pass
    return platform.processor() or ""


def ram_gb():
    try:
        if os.name == "nt":
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]
            st = MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return round(st.ullTotalPhys / 1024 ** 3)
        elif sys.platform == "darwin":
            return round(int(_run(["sysctl", "-n", "hw.memsize"]).strip()) / 1024 ** 3)
        else:
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemTotal"):
                        return round(int(line.split()[1]) / 1024 ** 2)
    except Exception:  # noqa: BLE001
        pass
    return None


# --------------------------------------------------------------------------- GPUs

def _nvidia_smi():
    exe = shutil.which("nvidia-smi")
    if not exe and os.name == "nt":
        for p in (os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "nvidia-smi.exe"),
                  r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"):
            if os.path.isfile(p):
                return p
    return exe


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


NVIDIA_FIELDS = ["index", "name", "memory.total", "memory.used", "utilization.gpu", "temperature.gpu",
                 "power.draw", "driver_version"]


def nvidia_gpus():
    """[{name, vram_gb, mem_used_gb, util, temp, power, driver}, ...] or None if nvidia-smi isn't there."""
    exe = _nvidia_smi()
    if not exe:
        return None
    out = _run([exe, "--query-gpu=" + ",".join(NVIDIA_FIELDS), "--format=csv,noheader,nounits"], timeout=8)
    if not out.strip():
        return None
    gpus = []
    for line in out.strip().splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) < len(NVIDIA_FIELDS):
            continue
        row = dict(zip(NVIDIA_FIELDS, cols))
        total, used = _num(row["memory.total"]), _num(row["memory.used"])
        gpus.append({
            "name": row["name"].replace("NVIDIA ", "", 1),
            "vram_gb": round(total / 1024, 1) if total else None,
            "mem_used_gb": round(used / 1024, 1) if used is not None else None,
            "util": _num(row["utilization.gpu"]),
            "temp": _num(row["temperature.gpu"]),
            "power": _num(row["power.draw"]),
            "driver": row["driver_version"],
            "vendor": "nvidia",
        })
    return gpus


def mac_gpus():
    out = _run(["system_profiler", "SPDisplaysDataType", "-json"], timeout=20)
    try:
        items = json.loads(out).get("SPDisplaysDataType") or []
    except ValueError:
        return []
    gpus = []
    for it in items:
        name = it.get("sppci_model") or it.get("_name") or "GPU"
        vram = it.get("spdisplays_vram") or it.get("spdisplays_vram_shared") or ""
        m = re.search(r"([\d.]+)\s*(GB|MB)", vram)
        gb = (float(m.group(1)) / (1024 if m.group(2) == "MB" else 1)) if m else None
        g = {"name": name, "vram_gb": round(gb, 1) if gb else None, "vendor": "apple" if "Apple" in name else "other"}
        if it.get("sppci_cores"):
            g["cores"] = int(_num(it["sppci_cores"]) or 0) or None
        if g["vendor"] == "apple":
            g["unified"] = True        # shares system RAM
        gpus.append(g)
    return gpus


def windows_gpus():
    """Non-NVIDIA fallback (names only; Windows caps AdapterRAM at 4 GB so it isn't trusted)."""
    out = _run(["powershell", "-NoProfile", "-Command",
                "Get-CimInstance Win32_VideoController | Select-Object Name | ConvertTo-Json"], timeout=20)
    try:
        data = json.loads(out)
    except ValueError:
        return []
    data = data if isinstance(data, list) else [data]
    skip = ("Microsoft Basic", "Remote Display", "Parsec", "Virtual")
    return [{"name": d.get("Name"), "vendor": "other"} for d in data
            if d.get("Name") and not any(s in d["Name"] for s in skip)]


def gpus():
    found = nvidia_gpus()
    if found is not None:
        return found
    if sys.platform == "darwin":
        return mac_gpus()
    if os.name == "nt":
        return windows_gpus()
    return []


def live_gpu_stats():
    """Just the fast-changing numbers (load, temp, memory, power) - cheap enough to poll."""
    return nvidia_gpus()


def collect():
    """Everything a worker reports once at startup."""
    g = gpus()
    info = {"cpu": cpu_name(), "cpu_threads": os.cpu_count(), "ram_gb": ram_gb(), "gpus": g}
    drivers = sorted({x["driver"] for x in g if x.get("driver")})
    if drivers:
        info["driver"] = ", ".join(drivers)
    return info


# --------------------------------------------------------------------------- estimated score
#
# Approximate GPU render scores on an OctaneBench-2020-style scale (RTX 4090 ~ 1300),
# from public benchmark results. Redshift scales very similarly between cards, so this
# is a good guide to relative speed - but it's an estimate from the model name, not a
# measurement. The "Speed" column in the monitor is measured from real farm renders.
# First match wins, so more specific names come first. Edit freely.
GPU_SCORES = [
    (r"rtx pro 6000", 1800),
    (r"rtx 5090", 1650), (r"rtx 5080", 1050), (r"rtx 5070 ti", 900), (r"rtx 5070", 720),
    (r"rtx 5060 ti", 520), (r"rtx 5060", 430),
    (r"rtx 6000 ada", 1250), (r"rtx 5000 ada", 950), (r"rtx 4500 ada", 700), (r"rtx 4000 ada", 520),
    (r"rtx 4000 sff", 420),
    (r"rtx 4090", 1300), (r"rtx 4080 super", 1050), (r"rtx 4080", 1000),
    (r"rtx 4070 ti super", 850), (r"rtx 4070 ti", 780), (r"rtx 4070 super", 700), (r"rtx 4070", 620),
    (r"rtx 4060 ti", 450), (r"rtx 4060", 360),
    (r"rtx a6000", 680), (r"rtx a5500", 600), (r"rtx a5000", 560), (r"rtx a4500", 480), (r"rtx a4000", 400),
    (r"rtx a2000", 220),
    (r"rtx 3090 ti", 720), (r"rtx 3090", 650), (r"rtx 3080 ti", 630), (r"rtx 3080", 560),
    (r"rtx 3070 ti", 420), (r"rtx 3070", 400), (r"rtx 3060 ti", 360), (r"rtx 3060", 280), (r"rtx 3050", 170),
    (r"titan rtx", 380), (r"quadro rtx 8000|quadro rtx 6000|rtx 8000", 380), (r"quadro rtx 5000", 290),
    (r"rtx 2080 ti", 360), (r"rtx 2080 super", 290), (r"rtx 2080", 270), (r"rtx 2070 super", 260),
    (r"rtx 2070", 230), (r"rtx 2060 super", 210), (r"rtx 2060", 180),
    (r"titan v", 300), (r"gtx 1080 ti", 220), (r"titan xp", 220), (r"gtx 1080", 160),
    (r"gtx 1070 ti", 150), (r"gtx 1070", 130), (r"gtx 1660", 110),
]
MULTI_GPU_EFFICIENCY = 0.92   # extra cards don't quite add their full speed


def gpu_score(name):
    n = (name or "").lower()
    for pattern, score in GPU_SCORES:
        if re.search(pattern, n):
            if "laptop" in n or "mobile" in n or "max-q" in n:
                score = score * 0.6
            return int(round(score))
    return None


def estimate_score(gpu_list):
    """(total, known_count): total estimated score across this machine's GPUs."""
    scores = [s for s in (gpu_score(g.get("name")) for g in gpu_list or []) if s]
    if not scores:
        return None, 0
    scores.sort(reverse=True)
    total = scores[0] + sum(s * MULTI_GPU_EFFICIENCY for s in scores[1:])
    return int(round(total)), len(scores)


if __name__ == "__main__":
    data = collect()
    print(json.dumps(data, indent=2))
    print("Estimated score:", estimate_score(data["gpus"])[0])
