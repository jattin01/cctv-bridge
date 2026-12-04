"""CCTV Bridge launcher (installed once, rarely changes). The service manager (systemd / launchd / Windows task)
runs this; it runs the current bridge version and handles updates and rollbacks:

  exit 3  -> the bridge installed an update or was asked to restart: start <app>/current again
  exit 0  -> stopped on purpose: stop
  crash   -> start again after a short wait; 3 crashes within 60 s after an update -> back to <app>/previous
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

APP = Path(__file__).resolve().parent
child: subprocess.Popen | None = None
stopping = False


def read(name: str) -> str:
    try:
        return (APP / name).read_text().strip()
    except OSError:
        return ""


def write(name: str, text: str) -> None:
    tmp = APP / f"{name}.tmp"
    tmp.write_text(text)
    os.replace(tmp, APP / name)


def on_stop(*_):
    global stopping
    stopping = True
    if child and child.poll() is None:
        child.terminate()


def main() -> int:
    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)
    global child
    crashes: list[float] = []
    while not stopping:
        ver = read("current")
        vdir = APP / "versions" / ver
        if not ver or not vdir.is_dir():
            print(f"launcher: version '{ver}' not found in {APP / 'versions'}", file=sys.stderr)
            return 1
        env = {**os.environ, "PYTHONPATH": str(vdir), "CCTV_BRIDGE_APP": str(APP), "PYTHONUNBUFFERED": "1"}
        started = time.time()
        child = subprocess.Popen([sys.executable, "-m", "cctvbridge", "run", *sys.argv[1:]], env=env, cwd=str(vdir))
        code = child.wait()
        if stopping or code == 0:
            return 0
        if code == 3:
            crashes.clear()
            continue
        if time.time() - started < 60:
            crashes.append(time.time())
            crashes[:] = [t for t in crashes if time.time() - t < 300]
            prev = read("previous")
            if len(crashes) >= 3 and prev and prev != ver and (APP / "versions" / prev).is_dir():
                print(f"launcher: {ver} keeps crashing - going back to {prev}", file=sys.stderr)
                blocked = set(read("blocked_versions").split())
                write("blocked_versions", " ".join(sorted(blocked | {ver})))    # never installed again
                write("current", prev)
                write("previous", ver)
                crashes.clear()
        time.sleep(min(60, 3 * (len(crashes) + 1)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
