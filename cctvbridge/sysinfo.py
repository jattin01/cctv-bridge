"""Health numbers for the heartbeat (psutil when installed, else a smaller set from the standard library)."""
from __future__ import annotations

import os
import platform
import shutil
import sys
import threading
import time

_START = time.time()


def metrics(data_dir) -> dict:
    out: dict = {"python": sys.version.split()[0], "platform": platform.platform(terse=True)[:80],
                 "threads": threading.active_count()}
    model = device_model()
    if model:
        out["model"] = model
    try:
        from .discovery import addresses, lan_usable
        lan = [a for a in addresses(cache_sec=120) if lan_usable(a)]
        if lan:
            out["local_ip"], out["lan_type"] = lan[0]["ip"], lan[0].get("type") or "other"
    except Exception:  # noqa: BLE001 - health numbers never fail the heartbeat
        pass
    try:
        from .netbind import wifi_report
        out.update(wifi_report())                 # Android: wifi_state ok|left|off + the camera Wi-Fi's name
    except Exception:  # noqa: BLE001
        pass
    try:
        out["disk_free_mb"] = int(shutil.disk_usage(str(data_dir)).free / 1e6)
    except OSError:
        pass
    try:
        import psutil
        out["cpu"] = psutil.cpu_percent(interval=None)
        vm = psutil.virtual_memory()
        out["mem"], out["mem_total_mb"], out["mem_used_mb"] = vm.percent, vm.total / 1e6, (vm.total - vm.available) / 1e6
        p = psutil.Process()
        out["proc_mem_mb"] = p.memory_info().rss / 1e6
        out["proc_cpu"] = p.cpu_percent(interval=None)
        out["uptime_sec"] = time.time() - psutil.boot_time()
        net = psutil.net_io_counters()
        now = time.time()
        prev = getattr(metrics, "_net", None)
        if prev:
            out["net_tx_kbps"] = max(0.0, (net.bytes_sent - prev[0]) * 8 / 1000 / max(1e-3, now - prev[1]))
        metrics._net = (net.bytes_sent, now)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - psutil missing or not allowed
        if hasattr(os, "getloadavg"):
            out["load1"] = os.getloadavg()[0]
    return out


_model: list = []          # [value] once known; filled in the background (Windows / macOS ask a slow system tool)


def device_model() -> str:
    """What kind of machine this is ("MacBook Pro", "HP EliteDesk 800 G4", "Raspberry Pi 4 Model B"), for the
    portal's list of bridges. "" while unknown; Android says it in the OS name."""
    if _model:
        return _model[0]
    if not getattr(device_model, "_started", False):
        device_model._started = True  # type: ignore[attr-defined]
        threading.Thread(target=lambda: _model.append(_read_model()[:60]), daemon=True, name="model").start()
    return ""


def _read_model() -> str:
    import subprocess
    try:
        if sys.platform == "darwin":
            import json
            r = subprocess.run(["system_profiler", "SPHardwareDataType", "-json"], capture_output=True, text=True, timeout=20)
            hw = (json.loads(r.stdout or "{}").get("SPHardwareDataType") or [{}])[0]
            name, chip = hw.get("machine_name", ""), hw.get("chip_type") or hw.get("cpu_type", "")
            return f"{name} ({chip})" if name and chip else name
        if os.name == "nt":
            r = subprocess.run(["powershell", "-NoProfile", "-Command",
                                "$c=Get-CimInstance Win32_ComputerSystem; \"$($c.Manufacturer) $($c.Model)\""],
                               capture_output=True, text=True, timeout=30,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            text = " ".join(r.stdout.split())
            return "" if "To Be Filled" in text or "System Product Name" in text else text
        for f in ("/proc/device-tree/model", "/sys/class/dmi/id/product_name"):
            try:
                with open(f) as fh:
                    text = fh.read().strip("\x00 \n")
                if text and "To Be Filled" not in text:
                    vendor = ""
                    if f.endswith("product_name"):
                        try:
                            with open("/sys/class/dmi/id/sys_vendor") as fh:
                                vendor = fh.read().strip()
                        except OSError:
                            pass
                    return f"{vendor} {text}".strip() if vendor and vendor.lower() not in text.lower() else text
            except OSError:
                continue
    except Exception:  # noqa: BLE001
        pass
    return ""


def uptime_process() -> float:
    return time.time() - _START
