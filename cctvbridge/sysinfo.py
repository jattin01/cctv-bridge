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


def uptime_process() -> float:
    return time.time() - _START
