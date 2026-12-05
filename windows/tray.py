"""CCTV Bridge tray icon for Windows (open source, Apache-2.0).

Shows the state of the bridge service in the notification area and gives quick actions. It only reads the bridge's
local status page (http://localhost:47652, this computer only); it holds no keys and never talks to the portal itself.

Colours: green = connected and all cameras sending, amber = waiting for pairing / some cameras not sending,
red = portal not reachable, grey = the bridge service is not running.
"""
from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

import pystray
from PIL import Image, ImageDraw

STATUS_URL = "http://127.0.0.1:47652/api/status"
PAGE_URL = "http://localhost:47652/"
TASK = "CCTV Bridge"
COLORS = {"ok": (46, 160, 90), "warn": (230, 160, 30), "bad": (210, 60, 50), "off": (130, 136, 142)}
POLL_SEC = 5
CREATE_NO_WINDOW = 0x08000000


def fetch_status() -> dict | None:
    try:
        req = urllib.request.Request(STATUS_URL, headers={"Host": "localhost"})
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - service stopped, starting, or port busy
        return None


def classify(st: dict | None) -> tuple[str, str]:
    """(colour key, one-line text) for the current status."""
    if st is None:
        return "off", "Bridge service is not running"
    if not st.get("paired"):
        code = st.get("claim_code") or ""
        return "warn", f"Waiting to be added in the portal - code {code}" if code else "Not paired yet"
    hb = st.get("heartbeat_ago")
    if hb is None or hb > 60:
        return "bad", (st.get("message") or "Portal not reachable")[:120]
    cams = st.get("cameras") or []
    ok = sum(1 for c in cams if c.get("ok"))
    site = st.get("site") or "portal"
    if cams and ok < len(cams):
        return "warn", f"{site}: {ok}/{len(cams)} cameras sending"
    return "ok", f"{site}: {len(cams)} camera(s) sending" if cams else f"Connected to {site} - no cameras yet"


def make_icon(color: tuple[int, int, int], size: int = 64) -> Image.Image:
    """Coloured disc with a simple white camera (drawn at 256 px, scaled down)."""
    im = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.ellipse((8, 8, 248, 248), fill=color + (255,))
    d.rounded_rectangle((56, 88, 168, 176), radius=16, fill=(255, 255, 255, 255))
    d.polygon([(168, 116), (208, 92), (208, 172), (168, 148)], fill=(255, 255, 255, 255))
    return im if size == 256 else im.resize((size, size), Image.LANCZOS)


def restart_service() -> None:
    """Restart the scheduled task (asks for administrator rights through the normal Windows prompt)."""
    ps = (f"Stop-ScheduledTask -TaskName '{TASK}' -ErrorAction SilentlyContinue; "
          "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" | "
          "Where-Object { $_.CommandLine -like '*CCTVBridge*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }; "
          f"Start-Sleep 2; Start-ScheduledTask -TaskName '{TASK}'")
    ctypes.windll.shell32.ShellExecuteW(None, "runas", "powershell.exe",
                                        f'-NoProfile -WindowStyle Hidden -Command "{ps}"', None, 0)


class Tray:
    def __init__(self) -> None:
        self.status: dict | None = None
        self.state, self.text = "off", "Starting..."
        self.icons = {k: make_icon(v) for k, v in COLORS.items()}
        self.icon = pystray.Icon("cctv-bridge", self.icons["off"], "CCTV Bridge", menu=self.menu())
        self.stop = threading.Event()

    def menu(self) -> pystray.Menu:
        return pystray.Menu(
            pystray.MenuItem(lambda _: self.text, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Open status page", lambda: webbrowser.open(PAGE_URL), default=True),
            pystray.MenuItem("Open portal", self.open_portal, visible=lambda _: bool(self.portal())),
            pystray.MenuItem("Restart bridge", lambda: restart_service()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Hide this icon", self.quit),
        )

    def portal(self) -> str:
        s = (self.status or {}).get("server") or ""
        return s if s.startswith("https://") else ""

    def open_portal(self) -> None:
        if self.portal():
            webbrowser.open(self.portal() + "/#/cameras")

    def loop(self) -> None:
        last = None
        while not self.stop.is_set():
            self.status = fetch_status()
            self.state, self.text = classify(self.status)
            self.icon.icon = self.icons[self.state]
            self.icon.title = ("CCTV Bridge - " + self.text)[:127]
            self.icon.update_menu()
            if last is not None and self.state != last and self.state in ("bad", "off"):
                try:
                    self.icon.notify(self.text, "CCTV Bridge")
                except Exception:  # noqa: BLE001
                    pass
            last = self.state
            self.stop.wait(POLL_SEC)

    def quit(self) -> None:
        self.stop.set()
        self.icon.stop()

    def run(self) -> None:
        def setup(icon: pystray.Icon) -> None:
            icon.visible = True
            threading.Thread(target=self.loop, daemon=True).start()
        self.icon.run(setup)


def single_instance() -> bool:
    if sys.platform != "win32":
        return True
    ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\CCTVBridgeTray")
    return ctypes.windll.kernel32.GetLastError() != 183      # ERROR_ALREADY_EXISTS


if __name__ == "__main__":
    if "--check" in sys.argv:                                 # used by the build test: print state and exit
        st = fetch_status()
        print(json.dumps({"state": classify(st), "status": {k: (st or {}).get(k) for k in ("version", "paired", "message")}}))
        sys.exit(0)
    if single_instance():
        Tray().run()
